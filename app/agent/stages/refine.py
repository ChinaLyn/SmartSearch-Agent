"""④ 自评补检：判断候选够不够，不够就把缺口转成下一轮检索式。

自评由 reviewer.judge 完成（CRAG 式：sufficient / partial / poor）；
本阶段负责预算检查、事件上报、步骤记录，以及决定下一轮跑哪些方向：
- 自评充分、没有补检方向或超出预算 → 清空 state.pending，循环结束；
- 否则把补检方向（最多 2 条）写回 state.pending，累加到 used_queries，进入下一轮召回。
"""

import time
from typing import AsyncIterator, Dict

from ...core.config import Settings
from ...core.events import emit
from ...core.llm import LlmClient
from ...core.models import StepInfo
from ..reviewer import Reviewer
from .state import SearchState


class Refiner:
    """④ 自评补检阶段。"""

    def __init__(self, settings: Settings, llm: LlmClient, reviewer: Reviewer):
        self.settings = settings
        self.llm = llm
        self.reviewer = reviewer

    def can_refine(self, state: SearchState) -> bool:
        """是否还有资格做一轮补检：开关、模型、轮次、时间预算四道闸。"""
        return bool(
            state.req.refine
            and self.llm.ready
            and state.refine_round < self.settings.max_refine_rounds
            and time.perf_counter() < state.deadline
        )

    async def run(self, state: SearchState) -> AsyncIterator[Dict]:
        """自评一轮并发布事件；决定继续补检时写回 state.pending，否则置空。"""
        req = state.req
        round_no = state.round_no
        yield emit("step.started", {"step": "judge", "round": round_no})
        judge_started = time.perf_counter()
        verdict, judge_warning = await self.reviewer.judge(
            req.query, req.intent, state.used_queries, state.fused[:10]
        )
        if judge_warning:
            state.warnings.append(judge_warning)
        verdict_state = str(verdict.get("verdict") or "partial")
        state.verdict_reason = str(verdict.get("reason") or "")
        refinements = [str(x) for x in (verdict.get("refinements") or [])]
        judge_ms = int((time.perf_counter() - judge_started) * 1000)
        state.steps.append(
            StepInfo(
                name=f"judge#{round_no}",
                status="ok",
                detail=f"{verdict_state}：{state.verdict_reason}"[:80],
                latency_ms=judge_ms,
            )
        )
        yield emit(
            "step.completed",
            {
                "step": "judge",
                "verdict": verdict_state,
                "reason": state.verdict_reason,
                "refinements": refinements,
                "latency_ms": judge_ms,
            },
        )

        if verdict_state == "sufficient" or not refinements:
            state.pending = []
            return

        state.refine_round += 1
        state.refined = True
        state.pending = refinements[:2]
        state.used_queries.extend(state.pending)
        yield emit(
            "step.started",
            {"step": "refine", "round": state.refine_round, "queries": state.pending},
        )
        # 补救检索式已经生成好了，真正的重检在下一轮 retrieve
        yield emit(
            "step.completed",
            {"step": "refine", "count": len(state.pending), "latency_ms": 0},
        )
