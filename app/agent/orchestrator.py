"""编排：多路召回 → RRF 融合 → 自评 → 补救检索 → 重排 → 引用速览。

三处升级对应讲义：
- 3.1 / 3.2 / 3.3  每个改写后的 query 是一条召回通道，用 RRF 融合，
                   而不是「按 URL 去重、保留最先出现的那条」；
- 4.4              显式 Agent Loop，带停止条件（轮数 / 时间预算 / 自评结论）；
- 6.3 / 7.2        全程产出事件与 span，前端可以边跑边看，出问题能定位到哪一跳。
"""

import asyncio
import time
from typing import Any, AsyncIterator, Awaitable, Dict, List, Optional, Tuple

import httpx

from .. import authority, bm25
from ..citation_audit import audit as audit_citations
from ..config import Settings
from ..events import delta_piece, emit
from ..fusion import Channel, fuse
from ..guard import scan
from ..llm import LlmClient, LlmError
from ..metrics import MetricsStore
from ..models import (
    PlanResponse,
    ResultItem,
    SearchRequest,
    SearchResponse,
    StepInfo,
)
from ..sources import bocha, picture, posts, searxng, users
from ..trace import Trace
from .optimizer import QueryOptimizer
from .ranker import ResultRanker
from .reviewer import Reviewer, check_citations, decorate_refs

SOURCE_LABELS = {
    "web": "网页",
    "picture": "图片",
    "post": "站内文章",
    "user": "站内用户",
}

MAX_QUERIES = 5
CONCURRENCY = 4

# 问题里出现这些词，说明用户在乎「新不新」，过期资料要降权
_FRESH_HINTS = (
    "最新", "最近", "新版", "新版本", "新特性", "升级", "迁移",
    "deprecated", "废弃", "latest", "2024", "2025", "2026",
)


def _format_source_errors(errors: List[Tuple[str, str, str]]) -> str:
    """同一条源失败 N 次只报一句。

    实测里 SearXNG 熔断后一次搜索能刷出 5 条几乎一样的红字（而且第 1 轮的
    「没有返回结果」和第 2 轮的「熔断跳过」其实是同一件事的两个阶段），
    用户既看不清也懒得看，反而盖住了「本次结果只有一路源」这个关键信息。
    """
    grouped: Dict[str, List[str]] = {}
    for label, _query, error in errors:
        grouped.setdefault(label, []).append(error)
    parts: List[str] = []
    for label, rows in grouped.items():
        # 「已暂停 298 秒 / 299 秒」只差个位数，取第一条足够
        first = rows[0]
        if len(rows) > 1:
            # 说「次」不说「方向」：补检轮会新增方向，跟用户勾的个数对不上
            parts.append(f"{label}共 {len(rows)} 次检索失败：{first}")
        else:
            parts.append(f"{label}检索失败：{first}")
    return "；".join(parts)


class _Round:
    """一轮召回的结果汇总。"""

    def __init__(self) -> None:
        self.channels: List[Channel] = []
        self.counts: Dict[str, int] = {}
        self.warnings: List[str] = []
        self.total = 0
        # 免费引擎单独计数：博查 head 还在的话整体不为空，但方向覆盖已经缺了
        self.searxng_total = 0


class SearchOrchestrator:
    def __init__(
        self,
        settings: Settings,
        llm: LlmClient,
        client: httpx.AsyncClient,
        metrics: Optional[MetricsStore] = None,
    ):
        self.settings = settings
        self.client = client
        self.llm = llm
        self.optimizer = QueryOptimizer(llm)
        self.ranker = ResultRanker(llm, settings, client)
        self.reviewer = Reviewer(llm)
        self.metrics = metrics or MetricsStore(settings.trace_capacity)
        self._cache: Dict[str, Tuple[float, SearchResponse]] = {}

    # ---------------- 第一步：提示词优化 + 路由 ----------------
    async def plan(self, text: str, language: str = "zh") -> PlanResponse:
        trace = Trace(text, label="plan")
        with trace.span("optimize", kind="model") as span:
            result = await self.optimizer.plan(text, language, self.settings.enabled_sources())
            span.meta.update(
                options=len(result.options),
                degraded=result.degraded,
                route=",".join(result.route),
            )
        self.metrics.record(trace.to_dict(), status="ok", results=len(result.options), candidates=0)
        return result

    # ---------------- 第二步：检索 + 重排（一次性返回）----------------
    async def search(self, req: SearchRequest) -> SearchResponse:
        final: Optional[Dict] = None
        async for event in self.stream(req):
            if event["event"] == "run.completed":
                final = event["data"]
            elif event["event"] == "run.failed":
                raise LlmError(event["data"].get("error") or "搜索失败")
        if final is None:
            raise LlmError("搜索未产出结果")
        return SearchResponse(**final)

    # ---------------- 第二步：检索 + 重排（事件流）----------------
    async def stream(self, req: SearchRequest) -> AsyncIterator[Dict]:
        trace = Trace(req.query, label="search")
        started = time.perf_counter()
        try:
            async for event in self._run(req, trace, started):
                yield event
        except (asyncio.CancelledError, GeneratorExit):
            # 前端点了「停止」：真正取消下去，不再继续烧 token
            trace.attrs["cancelled"] = True
            self.metrics.record(trace.to_dict(), status="cancelled", results=0, candidates=0)
            raise
        except Exception as exc:  # noqa: BLE001 - 任何异常都要变成前端能看懂的事件
            trace.attrs["error"] = str(exc)[:300]
            self.metrics.record(trace.to_dict(), status="error", results=0, candidates=0)
            yield emit(
                "run.failed",
                {"run_id": trace.run_id, "error": str(exc)[:300] or "未知错误"},
            )

    async def _run(
        self, req: SearchRequest, trace: Trace, started: float
    ) -> AsyncIterator[Dict]:
        deadline = started + self.settings.time_budget
        queries = self._collect_queries(req)
        cache_key = self._cache_key(queries, req.sources, req.rerank, req.summarize)

        yield emit(
            "run.started",
            {
                "run_id": trace.run_id,
                "queries": queries,
                "sources": req.sources,
                "started_at": trace.created_at,
            },
        )

        cached = self._cache_get(cache_key) if req.use_cache else None
        if cached is not None:
            with trace.span("cache", kind="cache") as span:
                span.meta["hit"] = True
            cached.cached = True
            cached.run_id = trace.run_id
            cached.trace_url = f"/api/trace/{trace.run_id}"
            cached.took_ms = int((time.perf_counter() - started) * 1000)
            self.metrics.record(
                trace.to_dict(),
                status="ok",
                cached=True,
                results=len(cached.results),
                candidates=cached.candidates,
                retrieve_ms=0,
            )
            yield emit("run.completed", cached.model_dump())
            return

        warnings: List[str] = []
        step_times: List[StepInfo] = []
        channels: List[Channel] = []
        counts: Dict[str, int] = {}
        used_queries = list(queries)
        fused: List[ResultItem] = []
        pending = list(queries)
        round_no = 0
        refine_round = 0
        refined = False
        verdict_reason = ""
        # 源错误跨轮收集：第 1 轮「没有返回结果」和第 2 轮「熔断跳过」是一件事，
        # 分两条播报只会让用户以为出了两种故障
        source_errors: List[Tuple[str, str, str]] = []

        # ---------------- 召回 + 自评循环 ----------------
        while pending:
            round_no += 1
            yield emit(
                "step.started",
                {"step": "retrieve", "round": round_no, "queries": pending},
            )
            round_started = time.perf_counter()
            result = _Round()

            async for outcome in self._gather(self._build_jobs(pending, req, round_no), trace):
                label = outcome["key"]
                display = SOURCE_LABELS.get(label, label)
                if outcome["error"]:
                    source_errors.append((display, outcome["query"], outcome["error"]))
                    yield emit(
                        "tool.completed",
                        {
                            "tool": label,
                            "query": outcome["query"],
                            "count": 0,
                            "latency_ms": outcome["latency_ms"],
                            "error": outcome["error"],
                        },
                    )
                    continue

                found: List[ResultItem] = self._prepare(outcome["items"])
                if outcome["channel"].startswith("Q"):
                    result.searxng_total += len(found)
                result.channels.append(Channel(name=outcome["channel"], items=found))
                result.counts[label] = result.counts.get(label, 0) + len(found)
                result.total += len(found)
                yield emit(
                    "tool.completed",
                    {
                        "tool": label,
                        "query": outcome["query"],
                        "count": len(found),
                        "latency_ms": outcome["latency_ms"],
                    },
                )

            # SearXNG 全挂时免费引擎会一条不出（限流/封禁），此时把博查从「只跑 head」
            # 升级成「跑满所有方向」，否则整次搜索只能靠一条残腿走路。
            if (
                round_no == 1
                and not result.searxng_total
                and self.settings.bocha_ready
                and not self.settings.bocha_all_queries
                and len(pending) > 1
            ):
                yield emit("step.started", {"step": "failover", "queries": pending[1:]})
                rescued = 0
                for query, items, error in await self._failover(pending[1:], req, trace):
                    if error:
                        result.warnings.append(f"博查兜底失败（{query[:20]}）：{error}")
                        continue
                    if not items:
                        continue
                    rescued += len(items)
                    result.channels.append(
                        Channel(name="博查·兜底", items=self._prepare(items))
                    )
                result.counts["web"] = result.counts.get("web", 0) + rescued
                result.total += rescued
                yield emit(
                    "step.completed", {"step": "failover", "count": rescued, "latency_ms": 0}
                )
                if rescued:
                    result.warnings.append(
                        f"免费引擎未返回结果，已自动改走博查补齐 {rescued} 条"
                    )

            # 单 query 时没有第二个方向可补，博查 head 已经在跑了；
            # 能做的不是假装兜底，而是把「只有一路源」这个事实说清楚
            if (
                round_no == 1
                and not result.searxng_total
                and result.total
                and len(pending) == 1
            ):
                result.warnings.append(
                    "免费引擎不可用，本次仅博查一路源，候选偏少属正常"
                )

            channels.extend(result.channels)
            warnings.extend(result.warnings)
            for key, value in result.counts.items():
                counts[key] = counts.get(key, 0) + value

            # BM25 作为额外一路通道再进融合：RRF 只管名次，这一路补内容相关性。
            # 只对网页生效（图片有独立通道），也不写回 channels，避免补检时重复计分。
            fuse_input = list(channels)
            if self.settings.bm25_enabled:
                web_items = [item for channel in channels for item in channel.items]
                graded = bm25.rank(req.query, web_items)
                if graded:
                    fuse_input.append(
                        Channel(name="BM25", items=graded, weight=self.settings.bm25_weight)
                    )

            with trace.span("fuse", kind="fusion") as span:
                fused = fuse(
                    fuse_input, self.settings.rrf_k, self.settings.title_dedupe
                )
                span.meta.update(channels=len(fuse_input), items=len(fused))
            step_times.append(
                StepInfo(
                    name=f"retrieve#{round_no}",
                    status="ok" if fused else "degraded",
                    detail=f"{len(result.channels)} 路召回 → {result.total} 条 → 融合 {len(fused)} 条",
                    latency_ms=int((time.perf_counter() - round_started) * 1000),
                )
            )
            yield emit(
                "step.completed",
                {
                    "step": "retrieve",
                    "round": round_no,
                    "count": result.total,
                    "fused": len(fused),
                    "latency_ms": int((time.perf_counter() - round_started) * 1000),
                },
            )

            if round_no == 1:
                # 先把融合后的候选推给前端：这一步不用等大模型，首屏能快 2 秒以上
                yield emit("results.partial", self._partial_payload(fused, counts))

            can_refine = (
                req.refine
                and self.llm.ready
                and refine_round < self.settings.max_refine_rounds
                and time.perf_counter() < deadline
            )
            if not can_refine:
                break

            yield emit("step.started", {"step": "judge", "round": round_no})
            judge_started = time.perf_counter()
            verdict, judge_warning = await self.reviewer.judge(
                req.query, req.intent, used_queries, fused[:10]
            )
            if judge_warning:
                warnings.append(judge_warning)
            state = str(verdict.get("verdict") or "partial")
            verdict_reason = str(verdict.get("reason") or "")
            refinements = [str(x) for x in (verdict.get("refinements") or [])]
            step_times.append(
                StepInfo(
                    name=f"judge#{round_no}",
                    status="ok",
                    detail=f"{state}：{verdict_reason}"[:80],
                    latency_ms=int((time.perf_counter() - judge_started) * 1000),
                )
            )
            yield emit(
                "step.completed",
                {
                    "step": "judge",
                    "verdict": state,
                    "reason": verdict_reason,
                    "refinements": refinements,
                    "latency_ms": int((time.perf_counter() - judge_started) * 1000),
                },
            )

            if state == "sufficient" or not refinements:
                break

            refine_round += 1
            refined = True
            pending = refinements[:2]
            used_queries.extend(pending)
            yield emit(
                "step.started",
                {"step": "refine", "round": refine_round, "queries": pending},
            )
            # 补救检索式已经生成好了，真正的重检在下一轮 retrieve
            yield emit(
                "step.completed",
                {"step": "refine", "count": len(pending), "latency_ms": 0},
            )

        # 源错误排在第一句：它是后面「候选少」「没有一手来源」的前提
        if source_errors:
            warnings.insert(0, _format_source_errors(source_errors))

        # ---------------- 重排 ----------------
        pictures = [item for item in fused if item.kind == "picture"]
        texts = [item for item in fused if item.kind != "picture"]
        candidates = texts[: self.settings.rerank_candidates]
        candidate_count = len(candidates)

        if req.rerank and candidates:
            yield emit("step.started", {"step": "rerank", "count": len(candidates)})
            candidates, rank_warning = await self.ranker.rank(req.query, req.intent, candidates)
            if rank_warning:
                warnings.append(rank_warning)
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
                    floor = min(authority.keep_floor(self.settings.min_keep_score, stats), max(0, top - 25))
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
            step_times.append(
                StepInfo(
                    name="rerank",
                    status="ok" if candidates and candidates[0].score else "degraded",
                    detail=f"{candidate_count} 条候选 → 保留 {len(candidates)} 条（{self.ranker.last_backend}）",
                    latency_ms=self.ranker.last_ms,
                )
            )
            yield emit(
                "step.completed",
                {
                    "step": "rerank",
                    "kept": len(candidates),
                    "latency_ms": self.ranker.last_ms,
                },
            )
        elif candidates:
            warnings.append("未开启 AI 重排，结果按多路召回融合分排序")

        page_size = req.page_size or self.settings.result_top_n
        # 图片与网页分数不可比，单独排序、单独展示，且不参与 AI 重排与引用编号
        results = candidates[:page_size] + pictures[: self.settings.picture_count]

        # 结果集成色：告诉用户这批里有没有一手来源，而不是只给逐条的分数
        mix = authority.summarize(results)
        if mix.get("total") and not mix.get("primary"):
            warnings.append(
                "本次结果未检索到一手来源（官方/规范），均为二手转述，建议核对官方文档"
            )

        # ---------------- 引用式速览 ----------------
        summary = ""
        citation_audit: Dict[str, Any] = {}
        valid_refs = decorate_refs(results, limit=min(8, page_size))
        if req.summarize and results:
            yield emit("step.started", {"step": "summarize", "refs": sorted(valid_refs)})
            pieces: List[str] = []
            async for piece in self.reviewer.summarize(
                req.query, req.intent, results, limit=min(8, page_size)
            ):
                pieces.append(piece)
                yield emit("summary.delta", delta_piece(piece))

            raw = "".join(pieces).strip()
            summary, invalid_refs = check_citations(raw, valid_refs)
            # 编号合法不等于证据成立：把转载合并、声称官方却没有官方引用都摊开
            citation_audit = audit_citations(summary, results, valid_refs)
            if invalid_refs:
                warnings.append(f"速览里有 {len(invalid_refs)} 个引用编号越界，已自动移除")
            step_times.append(
                StepInfo(
                    name="summarize",
                    status="ok" if summary else "skipped",
                    detail=f"{len(summary)} 字，引用 {len(valid_refs)} 条"
                    if summary
                    else "未生成速览（未配置 Key 或无可用结果）",
                    latency_ms=self.reviewer.summary_ms,
                )
            )
            yield emit(
                "step.completed",
                {"step": "summarize", "chars": len(summary), "latency_ms": self.reviewer.summary_ms},
            )

        if verdict_reason and refined:
            warnings.append(f"已按缺口补检一轮（{verdict_reason}）")

        response = SearchResponse(
            query=req.query,
            results=results,
            summary=summary,
            total=len(fused),
            candidates=candidate_count,
            took_ms=int((time.perf_counter() - started) * 1000),
            sources=counts,
            source_mix=mix,
            citation_audit=citation_audit,
            warnings=warnings,
            refined=refined,
            run_id=trace.run_id,
            trace_url=f"/api/trace/{trace.run_id}",
            steps=step_times,
        )

        trace.attrs.update(
            {
                "queries": used_queries,
                "rounds": round_no,
                "refined": refined,
                "channels": len(channels),
                "candidates": candidate_count,
                "results": len(results),
            }
        )
        retrieve_ms = sum(step.latency_ms for step in step_times if step.name.startswith("retrieve"))
        self.metrics.record(
            trace.to_dict(),
            status="ok",
            cached=False,
            refined=refined,
            results=len(results),
            candidates=candidate_count,
            retrieve_ms=retrieve_ms,
            rerank_ms=self.ranker.last_ms,
            summary_ms=self.reviewer.summary_ms,
        )
        if req.use_cache:
            self._cache_put(cache_key, response)
        yield emit("run.completed", response.model_dump())

    # ---------------- 内部工具 ----------------
    def _prepare(self, items: List[ResultItem]) -> List[ResultItem]:
        """召回后的统一处理：标注入风险、记引擎、标来源等级。"""
        for item in items:
            # 不可信内容先标记，重排时会被剔出候选
            item.flagged = scan(item.title, item.snippet)
            item.engine = str(item.extra.get("engine") or "")
            item.tier, item.tier_reason = authority.tier_detail(item.url)
        return items

    def _wants_fresh(self, req: SearchRequest) -> bool:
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

    async def _failover(
        self, pending: List[str], req: SearchRequest, trace: Trace
    ) -> List[Tuple[str, List[ResultItem], str]]:
        """SearXNG 一条都没返回时，用博查把每个方向补一遍。"""

        async def one(query: str) -> Tuple[str, List[ResultItem], str]:
            try:
                items = await bocha.search(
                    self.client, self.settings, query, time_range=req.time_range
                )
                return query, list(items), ""
            except Exception as exc:  # noqa: BLE001 - 兜底失败只降级，不能拖垮主链路
                return query, [], str(exc)[:160]

        outcomes = await asyncio.gather(*(one(query) for query in pending))
        trace.add_span("retrieve:bocha-failover", kind="retrieval", queries=len(pending))
        return list(outcomes)

    def _build_jobs(
        self, pending: List[str], req: SearchRequest, round_no: int
    ) -> List[Tuple[str, str, str, Awaitable]]:
        """组装本轮要跑的任务：(通道标签, 展示名, query, 协程)。"""
        semaphore = asyncio.Semaphore(CONCURRENCY)
        jobs: List[Tuple[str, str, str, Awaitable]] = []
        for offset, query in enumerate(pending, start=1):
            index = offset if round_no == 1 else round_no * 10 + offset
            jobs.append(
                (
                    "web",
                    f"Q{index}",
                    query,
                    self._web(query, req, semaphore),
                )
            )
            # 默认博查只跑 head 省配额（下面那段）；做源间对比时把它打开，
            # 让每个方向都有同等质量的付费召回，否则比较的不是「源」而是「一路 vs 多路」。
            if self.settings.bocha_ready and self.settings.bocha_all_queries:
                jobs.append(
                    (
                        "web",
                        f"博查Q{index}",
                        query,
                        bocha.search(
                            self.client, self.settings, query, time_range=req.time_range
                        ),
                    )
                )

        # 其他数据源只跑第一轮，且只用第一个（最贴近原意）的 query
        if round_no == 1 and pending:
            head = pending[0]
            # 博查是第二路网页召回；默认只跑 head 省配额，免费引擎被限流时靠它兼底
            if self.settings.bocha_ready and not self.settings.bocha_all_queries:
                jobs.append(
                    (
                        "web",
                        "网页·博查",
                        head,
                        bocha.search(
                            self.client, self.settings, head, time_range=req.time_range
                        ),
                    )
                )
            if "picture" in req.sources and self.settings.picture_enabled:
                # 两个图片引擎各算一条通道，同一张原图被两路都返回时会在 RRF 里合并且拿到更高分
                size = self.settings.picture_count * 2
                jobs.append(("picture", "图片·百度", head, picture.search_baidu(self.client, head, size)))
                jobs.append(("picture", "图片·360", head, picture.search_360(self.client, head, size)))
            if "post" in req.sources and self.settings.es_ready:
                jobs.append(("post", "站内文章", head, posts.search(self.client, self.settings, head)))
            if "user" in req.sources and self.settings.mysql_ready:
                jobs.append(("user", "站内用户", head, users.search(self.settings, head)))
        return jobs

    async def _gather(
        self, jobs: List[Tuple[str, str, str, Awaitable]], trace: Trace
    ) -> AsyncIterator[Dict]:
        """并发执行，谁先返回谁先上报——时间线才有意义。"""

        async def run(label: str, channel: str, query: str, coro: Awaitable) -> Dict:
            span = trace.add_span(f"retrieve:{channel}", kind="retrieval", query=query[:60])
            started = time.perf_counter()
            try:
                items = await coro
                span.meta["result_size"] = len(items)
                return {
                    "key": label,
                    "channel": channel,
                    "query": query,
                    "items": list(items),
                    "error": "",
                    "latency_ms": int((time.perf_counter() - started) * 1000),
                }
            except asyncio.CancelledError:
                trace.finish(span, status="cancelled")
                raise
            except Exception as exc:  # noqa: BLE001 - 单路失败不能拖垮整次搜索
                trace.finish(span, status="error", error=str(exc))
                return {
                    "key": label,
                    "channel": channel,
                    "query": query,
                    "items": [],
                    "error": str(exc)[:200],
                    "latency_ms": int((time.perf_counter() - started) * 1000),
                }
            finally:
                if span.end is None:
                    trace.finish(span)

        tasks = {asyncio.create_task(run(*job)) for job in jobs}
        try:
            while tasks:
                done, tasks = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    yield task.result()
        finally:
            for task in tasks:
                task.cancel()

    async def _web(
        self,
        query: str,
        req: SearchRequest,
        semaphore: asyncio.Semaphore,
    ) -> List[ResultItem]:
        async with semaphore:
            return await searxng.search(
                self.client,
                self.settings,
                query,
                time_range=req.time_range,
                site=req.site,
            )

    @staticmethod
    def _partial_payload(items: List[ResultItem], counts: Dict[str, int]) -> Dict:
        """召回阶段的预览：只给标题和融合分，不含 AI 评分。"""
        head = [item for item in items[:12]]
        return {
            "counts": counts,
            "candidates": len(items),
            "results": [item.model_dump(exclude={"reason"}) for item in head],
        }

    def _collect_queries(self, req: SearchRequest) -> List[str]:
        raw = [req.query] + list(req.queries or [])
        queries: List[str] = []
        seen = set()
        for item in raw:
            text = (item or "").strip()
            if not text or text.lower() in seen:
                continue
            seen.add(text.lower())
            queries.append(text[:200])
            if len(queries) >= MAX_QUERIES:
                break
        return queries or [req.query.strip()]

    def _cache_key(self, queries: List[str], sources: List[str], rerank: bool, summarize: bool) -> str:
        flags = f"{int(rerank)}{int(summarize)}"
        return "|".join(queries).lower() + "::" + ",".join(sorted(sources)) + "::" + flags

    def _cache_get(self, key: str) -> Optional[SearchResponse]:
        entry = self._cache.get(key)
        if not entry:
            return None
        expire_at, value = entry
        if expire_at < time.time():
            self._cache.pop(key, None)
            return None
        return value.model_copy(deep=True)

    def _cache_put(self, key: str, value: SearchResponse) -> None:
        # 简单的容量保护，避免内存无限增长
        if len(self._cache) > 200:
            self._cache.clear()
        self._cache[key] = (time.time() + self.settings.cache_ttl, value.model_copy(deep=True))