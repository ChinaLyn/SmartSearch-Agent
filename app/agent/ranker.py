"""结果重排：给候选网页打相关性分并排序。

两个安全细节：
1. 候选一律用 <untrusted-N> 包住传给模型，system 里声明不可执行；
2. 命中提示注入特征的条目直接判 0 分并从候选里剔除，不交给模型去「自己判断要不要听话」。

两种后端：
- `bocha`：博查语义排序模型（gte-rerank），30 条 265ms，分数量纲统一，但没有推荐理由；
- `llm`：一次性把候选塞进 prompt 让大模型打分，能写理由，30 条约 4s。
`RERANK_BACKEND=auto` 时博查可用就用博查，出错退回大模型，不让一次排序故障拖垮整次搜索。
"""

import asyncio
import time
from typing import Dict, List, Optional, Tuple

import httpx

from ..core.config import Settings
from ..core.llm import LlmClient
from ..core.models import ResultItem
from ..core.prompts import RANK_SYSTEM, RANK_USER, fill
from ..pipeline import guard
from ..sources import bocha
from ..sources.base import SourceError

# 一批超过 12 条时模型开始漏评（长 prompt 下很常见），分批并发比一次塞满更稳
BATCH_SIZE = 12


class ResultRanker:
    def __init__(
        self,
        llm: LlmClient,
        settings: Optional[Settings] = None,
        client: Optional[httpx.AsyncClient] = None,
    ):
        self.llm = llm
        self.settings = settings
        self.client = client
        self.last_ms = 0
        self.last_backend = "none"

    def _batch_size(self) -> int:
        """调大等于「一次塞满」，用于做分批效果的对照实验。"""
        return max(1, int(getattr(self.settings, "rerank_batch_size", 0) or BATCH_SIZE))

    def _bocha_ready(self) -> bool:
        return bool(
            self.settings
            and self.client
            and self.settings.bocha_ready
            and self.settings.rerank_backend in ("auto", "bocha")
        )

    async def rank(
        self, query: str, intent: str, items: List[ResultItem]
    ) -> Tuple[List[ResultItem], str]:
        """返回 (重排后的结果, 警告)。任何异常都退化为融合排序，不阻断主链路。"""
        ordered, warning, _, _ = await self.rank_with_meta(query, intent, items)
        return ordered, warning

    async def rank_with_meta(
        self, query: str, intent: str, items: List[ResultItem]
    ) -> Tuple[List[ResultItem], str, str, int]:
        """并发安全版重排：直接返回 (结果, 警告, 后端名, 耗时ms)，不依赖实例属性。"""
        if not items:
            return items, "", "none", 0
        started = time.perf_counter()
        if self._bocha_ready():
            try:
                ordered, warning = await self._rank_bocha(query, items)
                elapsed = int((time.perf_counter() - started) * 1000)
                return ordered, warning, "bocha", elapsed
            except SourceError as exc:
                if self.settings.rerank_backend == "bocha":
                    self.last_ms = 0
                    self.last_backend = "none"
                    return items, f"博查重排失败，已回退到融合排序：{exc}", "none", 0
                ranked, warning = await self._rank_llm(query, intent, items)
                elapsed = int((time.perf_counter() - started) * 1000)
                prefix = f"博查重排不可用（{exc}），已改用大模型"
                backend = "llm" if self.llm.ready else "none"
                return ranked, f"{prefix}{'；' + warning if warning else ''}", backend, elapsed
        ranked, warning = await self._rank_llm(query, intent, items)
        elapsed = int((time.perf_counter() - started) * 1000)
        backend = "llm" if self.llm.ready else "none"
        return ranked, warning, backend, elapsed

    async def _rank_llm(
        self, query: str, intent: str, items: List[ResultItem]
    ) -> Tuple[List[ResultItem], str]:
        """大模型重排：能看到全文片段、能写理由，代价是 30 条大约 4 秒。"""
        if not self.llm.ready:
            self.last_backend = "none"
            return items, "未配置 LLM_API_KEY，已跳过 AI 重排（当前按多路召回融合分排序）"

        started = time.perf_counter()
        self.last_backend = "llm"

        # 命中注入特征的条目先剔掉，剩下的按融合序编号传参
        safe = [item for item in items if not item.flagged]
        blocked = len(items) - len(safe)
        for item in items:
            if item.flagged and not item.score:
                item.score = 0
                item.reason = f"已排除：{item.flagged}"

        if not safe:
            self.last_ms = int((time.perf_counter() - started) * 1000)
            return items, "候选结果全部命中提示注入特征，已跳过重排"

        chunks = [
            safe[start : start + self._batch_size()]
            for start in range(0, len(safe), self._batch_size())
        ]
        outcomes = await asyncio.gather(
            *(self._score_batch(query, intent, chunk) for chunk in chunks),
            return_exceptions=True,
        )

        scores: Dict[int, Tuple[int, str]] = {}
        failed = 0
        for offset, outcome in enumerate(outcomes):
            if isinstance(outcome, BaseException) or not outcome:
                failed += 1
                continue
            for local, value in outcome.items():
                scores[offset * self._batch_size() + local] = value

        if not scores:
            self.last_ms = int((time.perf_counter() - started) * 1000)
            return items, "AI 未返回有效评分，已回退到融合排序"

        # 漏评不能判 0 分沉底：给「已打分的最低分 - 1」，同分时按融合分排，
        # 效果等于保留融合序，而不是凭空丢掉一批结果。
        graded = [score for score, _ in scores.values()]
        floor = max(0, min(graded) - 1)
        for index, item in enumerate(safe):
            score, reason = scores.get(index, (floor, "未评分，按融合序保留"))
            item.score = score
            item.reason = reason

        # 打过分按分数降序；没打分的（含被拦下的）保留在末尾，避免凭空消失
        ordered = sorted(
            enumerate(items),
            key=lambda pair: (-pair[1].score, -pair[1].fused, pair[0]),
        )
        self.last_ms = int((time.perf_counter() - started) * 1000)

        notes = []
        if blocked:
            notes.append(f"已剔除 {blocked} 条命中提示注入特征的候选")
        if failed:
            notes.append(f"{failed} 批重排失败，已按融合序保留")
        return [item for _, item in ordered], "；".join(notes)

    async def _score_batch(
        self, query: str, intent: str, batch: List[ResultItem]
    ) -> Dict[int, Tuple[int, str]]:
        """给一批候选打分。返回 {批内下标: (分数, 理由)}，失败由调用方 gather 兜住。"""
        candidates = [
            guard.wrap(
                index + 1,
                item.title[:120],
                item.url[:200],
                (item.snippet or "")[:220],
            )
            for index, item in enumerate(batch)
        ]
        prompt = fill(
            RANK_USER,
            QUERY=query,
            INTENT=intent or "未明确",
            CANDIDATES="\n\n".join(candidates),
        )
        data = await self.llm.chat_json(RANK_SYSTEM, prompt)

        scores: Dict[int, Tuple[int, str]] = {}
        if isinstance(data, dict):
            for raw in data.get("items") or []:
                if not isinstance(raw, dict):
                    continue
                try:
                    idx = int(raw.get("id")) - 1
                except (TypeError, ValueError):
                    continue
                if 0 <= idx < len(batch):
                    try:
                        score = max(0, min(100, int(round(float(raw.get("score", 0))))))
                    except (TypeError, ValueError):
                        score = 0
                    scores[idx] = (score, str(raw.get("reason") or "")[:80])
        return scores

    async def _rank_bocha(
        self, query: str, items: List[ResultItem]
    ) -> Tuple[List[ResultItem], str]:
        """博查语义排序：一次请求给全部候选打分，265ms 量级。

        不写推荐理由（排序模型只输出相关性分数），所以 reason 只放归一化后的分值；
        安全清理照旧：命中提示注入的条目直接置 0 并排在末尾。
        """
        started = time.perf_counter()

        safe = [item for item in items if not item.flagged]
        blocked = len(items) - len(safe)
        for item in items:
            if item.flagged and not item.score:
                item.score = 0
                item.reason = f"已排除：{item.flagged}"

        if not safe:
            self.last_ms = int((time.perf_counter() - started) * 1000)
            self.last_backend = "none"
            return items, "候选结果全部命中提示注入特征，已跳过重排"

        documents = [
            f"{item.title[:120]}\n{(item.snippet or '')[:220]}" for item in safe
        ]
        graded = await bocha.rerank(
            self.client, self.settings, query, documents
        )
        if not graded:
            raise SourceError("博查排序没有返回可用分数")

        for index, score in graded:
            item = safe[index]
            # 0~1 归一化到 0~100，和前置的 min_keep_score / 前端「分」对齐
            item.score = max(0, min(100, int(round(score * 100))))
            item.reason = f"语义相关性 {score:.2f}"

        # 排序模型没返回的条目同样不判 0，按融合序保留在已打分结果之后
        returned = {index for index, _ in graded}
        floor = max(0, min((safe[index].score for index in returned), default=0) - 1)
        for index, item in enumerate(safe):
            if index not in returned:
                item.score = floor
                item.reason = "未评分，按融合序保留"

        ordered = sorted(
            enumerate(items),
            key=lambda pair: (-pair[1].score, -pair[1].fused, pair[0]),
        )
        self.last_ms = int((time.perf_counter() - started) * 1000)
        self.last_backend = "bocha"

        warning = f"已剔除 {blocked} 条命中提示注入特征的候选" if blocked else ""
        return [item for _, item in ordered], warning