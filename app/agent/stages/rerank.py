"""⑤ 重排：候选网页交给重排后端，叠加来源等级与时效，再按分数线过滤。

- 图片与网页分数不可比：单独排序、单独展示，不参与 AI 重排与引用编号；
- 排序分 rank_score = 模型分 + 来源等级加分 + 时效加减分，只用于排序，
  不改 item.score 的含义；
- 候选充足（>5 条）才按分数线过滤，且过滤后至少保留 5 条。
"""

from typing import AsyncIterator, Dict, List

from ...core.config import Settings
from ...core.events import emit
from ...core.models import ResultItem, SearchRequest, StepInfo
from ...pipeline import authority
from ..ranker import ResultRanker
from .state import SearchState

# 问题里出现这些词，说明用户在乎「新不新」，过期资料要降权
_FRESH_HINTS = (
    "最新", "最近", "新版", "新版本", "新特性", "升级", "迁移",
    "deprecated", "废弃", "latest", "2024", "2025", "2026",
)


class RerankStage:
    """⑤ 重排阶段：把融合候选变成最终展示列表。"""

    def __init__(self, settings: Settings, ranker: ResultRanker):
        self.settings = settings
        self.ranker = ranker

    @staticmethod
    def _wants_fresh(req: SearchRequest) -> bool:
        text = req.query.lower()
        return bool(req.time_range) or any(hint in text for hint in _FRESH_HINTS)

    def _boost(self, items: List[ResultItem], req: SearchRequest) -> List[ResultItem]:
        """在展示分之外算一个排序分：来源等级 + 时效；不改 item.score 的含义。"""
        if not self.settings.authority_boost:
            return items
        fresh = self._wants_fresh(req)
        for item in items:
            bonus = authority.bonus(item.tier)
            published = str(item.extra.get("published") or "")
            if fresh and published:
                bonus += -6 if authority.is_stale(published, 36) else 6
            item.extra["rank_score"] = item.score + bonus
        return sorted(items, key=lambda item: (-item.extra["rank_score"], -item.fused))

    async def run(self, state: SearchState) -> AsyncIterator[Dict]:
        """重排 → 来源加分 → 分数线过滤 → 组装最终结果与来源成色。"""
        req = state.req
        pictures = [item for item in state.fused if item.kind == "picture"]
        texts = [item for item in state.fused if item.kind != "picture"]
        candidates = texts[: self.settings.rerank_candidates]
        candidate_count = len(candidates)

        if req.rerank and candidates:
            yield emit("step.started", {"step": "rerank", "count": len(candidates)})
            candidates, rank_warning, backend, rerank_ms = await self.ranker.rank_with_meta(
                req.query, req.intent, candidates
            )
            state.rerank_ms = rerank_ms
            state.rerank_backend = backend
            if rank_warning:
                state.warnings.append(rank_warning)
            # 来源等级与时效参与最终排序：官方来源加分、内容农场减分，
            # 但幅度小于 LLM 的 20 分档位，只当 tiebreak 和阈值依据。
            candidates = self._boost(candidates, req)
            # 候选充足时丢掉明显凑数的低分项。分数线不再写死 40：
            # 有一手来源时严一点；全是二手时整批分数本来就低，必须放宽，
            # 同时不允许高过「最高分 - 25」，否则整批平庸时会被一刀砍光。
            if len(candidates) > 5:
                stats = authority.summarize(candidates)
                top = candidates[0].extra.get("rank_score", candidates[0].score)
                if self.settings.authority_boost:
                    floor = min(
                        authority.keep_floor(self.settings.min_keep_score, stats),
                        max(0, top - 25),
                    )
                else:
                    floor = self.settings.min_keep_score
                # 排序看的是 rank_score，过滤也必须用同一把尺，
                # 否则「官方 +8 排上去了」又会被原始分卡掉
                kept = [
                    item
                    for item in candidates
                    if item.extra.get("rank_score", item.score) >= floor
                ]
                if len(kept) >= 5:
                    candidates = kept
            state.steps.append(
                StepInfo(
                    name="rerank",
                    status="ok" if candidates and candidates[0].score else "degraded",
                    detail=f"{candidate_count} 条候选 → 保留 {len(candidates)} 条（{backend}）",
                    latency_ms=rerank_ms,
                )
            )
            yield emit(
                "step.completed",
                {
                    "step": "rerank",
                    "kept": len(candidates),
                    "latency_ms": rerank_ms,
                },
            )
        elif candidates:
            state.warnings.append("未开启 AI 重排，结果按多路召回融合分排序")

        page_size = req.page_size or self.settings.result_top_n
        # 图片与网页分数不可比，单独排序、单独展示，且不参与 AI 重排与引用编号
        results = candidates[:page_size] + pictures[: self.settings.picture_count]

        # 结果集成色：告诉用户这批里有没有一手来源，而不是只给逐条的分数
        mix = authority.summarize(results)
        if mix.get("total") and not mix.get("primary"):
            state.warnings.append(
                "本次结果未检索到一手来源（官方/规范），均为二手转述，建议核对官方文档"
            )

        state.results = results
        state.source_mix = mix
        state.candidate_count = candidate_count
