"""⑥ 速览生成：按需正文深读 → 流式带引用速览 → 引用编号校验 → 引用体检。

- 开启 deep_read 时，并发深读重排后 Top-K 网页（L1 直连 + L2 Reader + L3 摘要回退），
  为速览提供更完整的上下文；
- 引用编号由程序生成（decorate_refs），模型只能用已有编号；
- 越界编号直接剔除（check_citations），再跑纯规则体检（citation_audit）。
"""

import time
from typing import AsyncIterator, Dict, List, Optional

import httpx

from ...core.config import Settings
from ...core.events import delta_piece, emit
from ...core.models import StepInfo
from ...pipeline.citation_audit import audit as audit_citations, verify_claims_llm
from ...sources import reader
from ..reviewer import Reviewer, check_citations, decorate_refs
from .state import SearchState


class SummaryStage:
    """⑥ 速览生成阶段：最终给用户的是一段带 [n] 引用、可校验的速览。"""

    def __init__(
        self,
        settings: Settings,
        reviewer: Reviewer,
        client: Optional[httpx.AsyncClient] = None,
    ):
        self.settings = settings
        self.reviewer = reviewer
        self.client = client

    async def run(self, state: SearchState) -> AsyncIterator[Dict]:
        """按需深读 → 流式产出速览并落盘校验结果；没有可用结果或未开启时跳过。"""
        req = state.req
        results = state.results
        page_size = req.page_size or self.settings.result_top_n
        valid_refs = decorate_refs(results, limit=min(8, page_size))
        if not (req.summarize and results):
            return

        if req.deep_read and self.settings.reader_enabled and self.client is not None:
            yield emit("step.started", {"step": "deep_read", "top_k": self.settings.reader_top_k})
            dr_started = time.perf_counter()
            enriched = await reader.enrich_top_results(
                self.client, results, req.query, self.settings
            )
            dr_ms = int((time.perf_counter() - dr_started) * 1000)
            state.deep_read_count = enriched
            state.steps.append(
                StepInfo(
                    name="deep_read",
                    status="ok" if enriched else "skipped",
                    detail=f"深读成功 {enriched}/{self.settings.reader_top_k} 篇正文"
                    if enriched
                    else "正文深读未命中，已回退摘要",
                    latency_ms=dr_ms,
                )
            )
            yield emit(
                "step.completed",
                {"step": "deep_read", "enriched": enriched, "latency_ms": dr_ms},
            )

        yield emit("step.started", {"step": "summarize", "refs": sorted(valid_refs)})
        started = time.perf_counter()
        pieces: List[str] = []
        async for piece in self.reviewer.summarize(
            req.query, req.intent, results, limit=min(8, page_size)
        ):
            pieces.append(piece)
            yield emit("summary.delta", delta_piece(piece))
        summary_ms = int((time.perf_counter() - started) * 1000)
        state.summary_ms = summary_ms

        raw = "".join(pieces).strip()
        summary, invalid_refs = check_citations(raw, valid_refs)
        citation_audit = audit_citations(summary, results, valid_refs)
        if self.settings.citation_verify_enabled and summary:
            citation_audit = await verify_claims_llm(
                self.reviewer.llm, summary, results, valid_refs, citation_audit
            )
        if invalid_refs:
            state.warnings.append(f"速览里有 {len(invalid_refs)} 个引用编号越界，已自动移除")
        state.steps.append(
            StepInfo(
                name="summarize",
                status="ok" if summary else "skipped",
                detail=f"{len(summary)} 字，引用 {len(valid_refs)} 条"
                if summary
                else "未生成速览（未配置 Key 或无可用结果）",
                latency_ms=summary_ms,
            )
        )
        yield emit(
            "step.completed",
            {"step": "summarize", "chars": len(summary), "latency_ms": summary_ms},
        )
        state.summary = summary
        state.citation_audit = citation_audit
