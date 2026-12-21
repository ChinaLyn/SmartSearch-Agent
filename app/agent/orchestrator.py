"""编排门面：SearchOrchestrator 对外只暴露 plan / search / stream。

一次检索的 Agent Loop 由 stages/ 下的各阶段依次完成：

    ② 召回 retrieve   —— 每个方向 × 每个数据源并发跑，谁先返回谁先上报
    ③ 融合 fuse       —— RRF + BM25 通道
    ④ 自评补检 refine —— 判断候选够不够，不够就补检一轮（受轮数与时间预算约束）
    ⑤ 重排 rerank     —— AI 排序 + 来源等级/时效加分 + 分数线过滤
    ⑥ 速览 summarize  —— 流式 [n] 引用速览 + 编号校验 + 引用体检

（① 规划在 optimizer.py，不属于一次 search 的循环。）

本文件负责把这些阶段串起来，以及跨阶段的事：缓存、取消/异常兜底、
指标记录与最终 SearchResponse 组装。
"""

import asyncio
from collections import OrderedDict
import time
from typing import AsyncIterator, Dict, List, Optional, Tuple

import httpx

from ..core.config import Settings
from ..core.events import emit
from ..core.llm import LlmClient, LlmError, track_usage
from ..core.session import SessionStore
from ..core.models import (
    PlanResponse,
    SearchRequest,
    SearchResponse,
    StepInfo,
)
from ..observability.metrics import MetricsStore
from ..observability.trace import Trace
from ..pipeline import authority
from .optimizer import QueryOptimizer
from .ranker import ResultRanker
from .reviewer import Reviewer
from .stages.fuse import fuse_round, partial_payload
from .stages.refine import Refiner
from .stages.rerank import RerankStage
from .stages.retrieve import Retriever, Round, collect_queries, format_source_errors
from .stages.state import SearchState
from .stages.summarize import SummaryStage


class SearchOrchestrator:
    def __init__(
        self,
        settings: Settings,
        llm: LlmClient,
        client: httpx.AsyncClient,
        metrics: Optional[MetricsStore] = None,
        sessions: Optional[SessionStore] = None,
    ):
        self.settings = settings
        if settings.authority_domains_file:
            authority.load_extra_domains(settings.authority_domains_file)
        self.client = client
        self.llm = llm
        self.optimizer = QueryOptimizer(llm)
        self.ranker = ResultRanker(llm, settings, client)
        self.reviewer = Reviewer(llm)
        self.metrics = metrics or MetricsStore(settings.trace_capacity)
        self.sessions = sessions or SessionStore(
            max_size=settings.session_max_size,
            ttl=settings.session_ttl,
            max_turns=settings.session_max_turns,
        )
        self._cache: OrderedDict[str, Tuple[float, SearchResponse]] = OrderedDict()
        # 各阶段只持有依赖，不存跨请求状态（中间状态都在每次运行新建的 SearchState 里）
        self.retriever = Retriever(settings, client)
        self.refiner = Refiner(settings, llm, self.reviewer)
        self.rerank_stage = RerankStage(settings, self.ranker)
        self.summary_stage = SummaryStage(settings, self.reviewer, client)

    # ---------------- 第一步：提示词优化 + 路由 ----------------
    async def plan(self, text: str, language: str = "zh", session_id: str = "") -> PlanResponse:
        trace = Trace(text, label="plan")
        sess = self.sessions.get(session_id) if session_id else None
        history = sess.history_text() if sess else ""
        active_sid = sess.session_id if sess else session_id
        with track_usage(
            self.settings.llm_price_input_per_1m,
            self.settings.llm_price_output_per_1m,
        ) as usage:
            with trace.span("optimize", kind="model") as span:
                result = await self.optimizer.plan(
                    text,
                    language,
                    self.settings.enabled_sources(),
                    history=history,
                    session_id=active_sid,
                )
                span.meta.update(
                    options=len(result.options),
                    degraded=result.degraded,
                    route=",".join(result.route),
                    need_clarification=result.need_clarification,
                )
        usage_dict = usage.to_dict()
        result.usage = usage_dict
        trace.attrs["usage"] = usage_dict
        self.metrics.record(
            trace.to_dict(),
            status="ok",
            results=len(result.options),
            candidates=0,
            usage=usage_dict,
        )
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
        with track_usage(
            self.settings.llm_price_input_per_1m,
            self.settings.llm_price_output_per_1m,
        ) as usage:
            try:
                async for event in self._run(req, trace, started, usage):
                    yield event
            except (asyncio.CancelledError, GeneratorExit):
                # 前端点了「停止」：真正取消下去，不再继续烧 token
                trace.attrs["cancelled"] = True
                trace.attrs["usage"] = usage.to_dict()
                self.metrics.record(
                    trace.to_dict(), status="cancelled", results=0, candidates=0, usage=usage.to_dict()
                )
                raise
            except Exception as exc:  # noqa: BLE001 - 任何异常都要变成前端能看懂的事件
                trace.attrs["error"] = str(exc)[:300]
                trace.attrs["usage"] = usage.to_dict()
                self.metrics.record(
                    trace.to_dict(), status="error", results=0, candidates=0, usage=usage.to_dict()
                )
                yield emit(
                    "run.failed",
                    {"run_id": trace.run_id, "error": str(exc)[:300] or "未知错误"},
                )

    async def _run(
        self, req: SearchRequest, trace: Trace, started: float, usage
    ) -> AsyncIterator[Dict]:
        # 多轮会话：存在历史时先做追问指代消解，再进入检索主链路
        effective_req = req
        rewritten_query = ""
        active_sid = (req.session_id or "").strip()
        if active_sid:
            sess = self.sessions.get_or_create(active_sid)
            active_sid = sess.session_id
            history = sess.history_text()
            if history:
                rewritten = await self.optimizer.rewrite_followup(req.query, history)
                if rewritten and rewritten != req.query:
                    rewritten_query = rewritten
                    effective_req = req.model_copy(update={"query": rewritten})

        state = SearchState(
            req=effective_req,
            queries=collect_queries(effective_req),
            deadline=started + self.settings.time_budget,
            rewritten_query=rewritten_query,
            session_id=active_sid,
        )
        cache_key = self._cache_key(
            state.queries, effective_req.sources, effective_req.rerank, effective_req.summarize, effective_req.deep_read
        )

        yield emit(
            "run.started",
            {
                "run_id": trace.run_id,
                "queries": state.queries,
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

        # ---------------- 召回 + 自评补检循环 ----------------
        while state.pending:
            result = Round()
            async for event in self.retriever.run_round(state, result, trace):
                yield event

            state.fused = fuse_round(self.settings, req.query, state.channels, trace)
            # 计时起点由 run_round 在 step.started 之后打点（result.started_at）
            latency_ms = int((time.perf_counter() - result.started_at) * 1000)
            state.steps.append(
                StepInfo(
                    name=f"retrieve#{state.round_no}",
                    status="ok" if state.fused else "degraded",
                    detail=f"{len(result.channels)} 路召回 → {result.total} 条 → 融合 {len(state.fused)} 条",
                    latency_ms=latency_ms,
                )
            )
            yield emit(
                "step.completed",
                {
                    "step": "retrieve",
                    "round": state.round_no,
                    "count": result.total,
                    "fused": len(state.fused),
                    "latency_ms": latency_ms,
                },
            )

            if state.round_no == 1:
                # 先把融合后的候选推给前端：这一步不用等大模型，首屏能快 2 秒以上
                yield emit("results.partial", partial_payload(state.fused, state.counts))

            if not self.refiner.can_refine(state):
                break
            async for event in self.refiner.run(state):
                yield event

        # 源错误排在第一句：它是后面「候选少」「没有一手来源」的前提
        if state.source_errors:
            state.warnings.insert(0, format_source_errors(state.source_errors))

        # ---------------- 重排 ----------------
        async for event in self.rerank_stage.run(state):
            yield event

        # ---------------- 引用式速览 ----------------
        async for event in self.summary_stage.run(state):
            yield event

        if state.verdict_reason and state.refined:
            state.warnings.append(f"已按缺口补检一轮（{state.verdict_reason}）")

        usage_dict = usage.to_dict()
        state.usage = usage_dict
        response = SearchResponse(
            query=req.query,
            results=state.results,
            summary=state.summary,
            total=len(state.fused),
            candidates=state.candidate_count,
            took_ms=int((time.perf_counter() - started) * 1000),
            sources=state.counts,
            source_mix=state.source_mix,
            citation_audit=state.citation_audit,
            warnings=state.warnings,
            refined=state.refined,
            run_id=trace.run_id,
            trace_url=f"/api/trace/{trace.run_id}",
            session_id=state.session_id,
            rewritten_query=state.rewritten_query,
            deep_read_count=state.deep_read_count,
            steps=state.steps,
            usage=usage_dict,
        )

        if state.session_id:
            self.sessions.append_turn(
                session_id=state.session_id,
                query=req.query,
                rewritten_query=state.rewritten_query or req.query,
                summary=state.summary,
                sources=[
                    {"title": r.title[:80], "url": r.url}
                    for r in state.results[:8]
                    if r.url
                ],
            )

        trace.attrs.update(
            {
                "queries": state.used_queries,
                "rounds": state.round_no,
                "refined": state.refined,
                "channels": len(state.channels),
                "candidates": state.candidate_count,
                "results": len(state.results),
                "deep_read_count": state.deep_read_count,
                "session_id": state.session_id,
                "usage": usage_dict,
            }
        )
        retrieve_ms = sum(
            step.latency_ms for step in state.steps if step.name.startswith("retrieve")
        )
        self.metrics.record(
            trace.to_dict(),
            status="ok",
            cached=False,
            refined=state.refined,
            results=len(state.results),
            candidates=state.candidate_count,
            retrieve_ms=retrieve_ms,
            rerank_ms=state.rerank_ms,
            summary_ms=state.summary_ms,
            usage=usage_dict,
        )
        if req.use_cache:
            self._cache_put(cache_key, response)
        yield emit("run.completed", response.model_dump())

    # ---------------- 缓存（LRU + TTL）----------------
    def _cache_key(
        self,
        queries: List[str],
        sources: List[str],
        rerank: bool,
        summarize: bool,
        deep_read: bool = False,
    ) -> str:
        flags = f"{int(rerank)}{int(summarize)}{int(deep_read)}"
        return "|".join(queries).lower() + "::" + ",".join(sorted(sources)) + "::" + flags

    def _cache_get(self, key: str) -> Optional[SearchResponse]:
        entry = self._cache.get(key)
        if not entry:
            return None
        expire_at, value = entry
        if expire_at < time.time():
            self._cache.pop(key, None)
            return None
        self._cache.move_to_end(key)
        return value.model_copy(deep=True)

    def _cache_put(self, key: str, value: SearchResponse) -> None:
        now = time.time()
        expired = [k for k, (exp, _) in self._cache.items() if exp < now]
        for k in expired:
            self._cache.pop(k, None)
        max_size = max(1, self.settings.cache_max_size)
        self._cache[key] = (now + self.settings.cache_ttl, value.model_copy(deep=True))
        self._cache.move_to_end(key)
        while len(self._cache) > max_size:
            self._cache.popitem(last=False)
