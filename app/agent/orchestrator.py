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
import time
from typing import AsyncIterator, Dict, List, Optional, Tuple

import httpx

from ..core.config import Settings
from ..core.events import emit
from ..core.llm import LlmClient, LlmError
from ..core.models import (
    PlanResponse,
    SearchRequest,
    SearchResponse,
    StepInfo,
)
from ..observability.metrics import MetricsStore
from ..observability.trace import Trace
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
    ):
        self.settings = settings
        self.client = client
        self.llm = llm
        self.optimizer = QueryOptimizer(llm)
        self.ranker = ResultRanker(llm, settings, client)
        self.reviewer = Reviewer(llm)
        self.metrics = metrics or MetricsStore(settings.trace_capacity)
        self._cache: Dict[str, Tuple[float, SearchResponse]] = {}
        # 各阶段只持有依赖，不存跨请求状态（中间状态都在每次运行新建的 SearchState 里）
        self.retriever = Retriever(settings, client)
        self.refiner = Refiner(settings, llm, self.reviewer)
        self.rerank_stage = RerankStage(settings, self.ranker)
        self.summary_stage = SummaryStage(settings, self.reviewer)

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
        state = SearchState(
            req=req,
            queries=collect_queries(req),
            deadline=started + self.settings.time_budget,
        )
        cache_key = self._cache_key(
            state.queries, req.sources, req.rerank, req.summarize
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
            steps=state.steps,
        )

        trace.attrs.update(
            {
                "queries": state.used_queries,
                "rounds": state.round_no,
                "refined": state.refined,
                "channels": len(state.channels),
                "candidates": state.candidate_count,
                "results": len(state.results),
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
            rerank_ms=self.ranker.last_ms,
            summary_ms=self.reviewer.summary_ms,
        )
        if req.use_cache:
            self._cache_put(cache_key, response)
        yield emit("run.completed", response.model_dump())

    # ---------------- 缓存 ----------------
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
