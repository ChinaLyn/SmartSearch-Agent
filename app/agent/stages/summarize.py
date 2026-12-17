"""⑥ 速览生成：流式带引用速览 → 引用编号校验 → 引用体检。

- 引用编号由程序生成（decorate_refs），模型只能用已有编号；
- 越界编号直接剔除（check_citations），再跑纯规则体检（citation_audit）：
  转载合并、声称官方却没有官方引用、断言主体与域名错位。
"""

from typing import AsyncIterator, Dict, List

from ...core.config import Settings
from ...core.events import delta_piece, emit
from ...core.models import StepInfo
from ...pipeline.citation_audit import audit as audit_citations
from ..reviewer import Reviewer, check_citations, decorate_refs
from .state import SearchState


class SummaryStage:
    """⑥ 速览生成阶段：最终给用户的是一段带 [n] 引用、可校验的速览。"""

    def __init__(self, settings: Settings, reviewer: Reviewer):
        self.settings = settings
        self.reviewer = reviewer

    async def run(self, state: SearchState) -> AsyncIterator[Dict]:
        """流式产出速览并落盘校验结果；没有可用结果或未开启时跳过。"""
        req = state.req
        results = state.results
        page_size = req.page_size or self.settings.result_top_n
        valid_refs = decorate_refs(results, limit=min(8, page_size))
        if not (req.summarize and results):
            return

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
            state.warnings.append(f"速览里有 {len(invalid_refs)} 个引用编号越界，已自动移除")
        state.steps.append(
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
        state.summary = summary
        state.citation_audit = citation_audit
