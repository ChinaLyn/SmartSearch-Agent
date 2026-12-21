"""提示词优化：把一句口语需求改写成 3~5 个可执行的搜索方案。"""

import re
import time
from datetime import datetime
from typing import List, Optional

from ..core.llm import LlmClient, LlmError
from ..core.models import PlanResponse, SearchOption
from ..core.prompts import (
    FOLLOWUP_REWRITE_SYSTEM,
    FOLLOWUP_REWRITE_USER,
    QUERY_OPTIMIZE_SYSTEM,
    QUERY_OPTIMIZE_USER,
    fill,
)

ALLOWED_TIME_RANGE = {"any", "year", "month"}
# 几种查询优化手段，用作方案分类
ALLOWED_STRATEGY = {"rewrite", "decompose", "step_back", "site_scoped", "compare"}

# 规则降级时去掉的口语噪音
FILLER_WORDS = [
    "帮我找一下", "帮我搜一下", "帮我", "找一下", "搜一下", "有没有",
    "请问", "我想知道", "想知道", "相关的", "相关资料", "相关资料",
    "怎么", "如何", "有哪些", "一些", "一下",
]


class QueryOptimizer:
    def __init__(self, llm: LlmClient):
        self.llm = llm

    async def plan(
        self,
        text: str,
        language: str = "zh",
        sources: Optional[List[str]] = None,
        history: str = "",
        session_id: str = "",
    ) -> PlanResponse:
        started = time.perf_counter()
        text = (text or "").strip()
        available = sources or ["web"]

        if not self.llm.ready:
            resp = self._degraded(
                text,
                started,
                "未配置 LLM_API_KEY，已降级为本地规则拆分关键词（结果质量有限）",
                available,
            )
            resp.session_id = session_id
            return resp

        user_prompt = fill(
            QUERY_OPTIMIZE_USER,
            NOW=datetime.now().strftime("%Y-%m-%d %H:%M"),
            HISTORY=history or "（无）",
            TEXT=text,
            LANG=language,
            SOURCES=", ".join(available),
        )
        try:
            data = await self.llm.chat_json(QUERY_OPTIMIZE_SYSTEM, user_prompt)
        except LlmError as exc:
            resp = self._degraded(text, started, f"大模型改写失败，已降级：{exc}", available)
            resp.session_id = session_id
            return resp

        options = self._normalize(data, available)
        if not options:
            resp = self._degraded(text, started, "大模型未给出有效方案，已降级为本地规则", available)
            resp.session_id = session_id
            return resp

        intent = str(data.get("intent") or "").strip()[:30]
        route, route_reason = self._route(data, available)
        need_clarify = bool(data.get("needClarification") or data.get("need_clarification"))
        raw_qs = data.get("clarifyQuestions") or data.get("clarify_questions") or []
        clarify_questions = [str(q).strip()[:80] for q in raw_qs if str(q).strip()][:3]
        if not clarify_questions:
            need_clarify = False
        return PlanResponse(
            text=text,
            intent=intent,
            options=options,
            route=route,
            route_reason=route_reason,
            need_clarification=need_clarify,
            clarify_questions=clarify_questions,
            session_id=session_id,
            took_ms=int((time.perf_counter() - started) * 1000),
        )

    async def rewrite_followup(self, query: str, history: str) -> str:
        """结合多轮历史做指代消解；无历史、无 LLM 或调用失败时返回原 query。"""
        if not history or not self.llm.ready:
            return query
        prompt = fill(FOLLOWUP_REWRITE_USER, HISTORY=history, QUERY=query)
        try:
            data = await self.llm.chat_json(FOLLOWUP_REWRITE_SYSTEM, prompt)
        except LlmError:
            return query
        if isinstance(data, dict):
            rewritten = str(data.get("standaloneQuery") or data.get("standalone_query") or "").strip()
            if rewritten:
                return rewritten[:200]
        return query

    @staticmethod
    def _route(data: dict, sources: List[str]) -> tuple:
        """校验模型给的路由建议：只能从真实可用的源里选，选不出来就退回 web。"""
        allowed = set(sources or [])
        route: List[str] = []
        for raw in data.get("route") or []:
            key = str(raw or "").strip().lower()
            if key in allowed and key not in route:
                route.append(key)
        if not route:
            route = ["web"] if "web" in allowed else (sources[:1] if sources else ["web"])
        reason = str(data.get("routeReason") or data.get("route_reason") or "").strip()[:40]
        return route, reason

    def _normalize(self, data, sources: Optional[List[str]] = None) -> List[SearchOption]:
        if not isinstance(data, dict):
            return []
        raw_options = data.get("options")
        if not isinstance(raw_options, list):
            return []
        allowed = set(sources or [])

        options: List[SearchOption] = []
        seen = set()
        for raw in raw_options:
            if not isinstance(raw, dict):
                continue
            query = str(raw.get("query") or "").strip()
            if not query or query.lower() in seen:
                continue
            seen.add(query.lower())

            time_range = str(raw.get("timeRange") or "any").strip().lower()
            if time_range not in ALLOWED_TIME_RANGE:
                time_range = "any"

            strategy = str(raw.get("strategy") or "rewrite").strip().lower()
            if strategy not in ALLOWED_STRATEGY:
                strategy = "rewrite"

            keywords = raw.get("keywords")
            if not isinstance(keywords, list):
                keywords = []

            # 方案自带的源建议，同样只能落在真实可用的源里
            picked: List[str] = []
            for item in raw.get("sources") or []:
                key = str(item or "").strip().lower()
                if key in allowed and key not in picked:
                    picked.append(key)

            # 模型可能把 null 写成字符串，这里统一清理
            raw_site = str(raw.get("site") or "").strip().lower()
            site = raw_site if raw_site and raw_site not in {"null", "none", "any"} else None

            options.append(
                SearchOption(
                    id=len(options) + 1,
                    title=str(raw.get("title") or query)[:40],
                    query=query[:200],
                    keywords=[str(k)[:30] for k in keywords[:5]],
                    intent=str(raw.get("intent") or "")[:40],
                    preference=str(raw.get("preference") or "")[:30],
                    time_range=time_range,
                    site=site,
                    reason=str(raw.get("reason") or "")[:60],
                    strategy=strategy,
                    sources=picked,
                )
            )
            if len(options) >= 5:
                break
        return options

    def _degraded(
        self,
        text: str,
        started: float,
        warning: str,
        sources: Optional[List[str]] = None,
    ) -> PlanResponse:
        available = sources or ["web"]
        return PlanResponse(
            text=text,
            intent="未识别",
            options=self._heuristic(text),
            route=["web"] if "web" in available else available[:1],
            route_reason="降级模式：未做路由判断，只走网页检索",
            degraded=True,
            warning=warning,
            took_ms=int((time.perf_counter() - started) * 1000),
        )

    def _heuristic(self, text: str) -> List[SearchOption]:
        """没有大模型时，用最少规则凑出 3 个方向，保证链路可跑通。"""
        base = text
        for word in FILLER_WORDS:
            base = base.replace(word, " ")
        base = re.sub(r"\s+", " ", base).strip() or text
        base = base[:80]

        presets = [
            ("原文检索", base, "通用", "直接使用你输入的原文", "通用", "rewrite"),
            ("补充原理方向", f"{base} 原理 机制", "原理背景", "先搞清楚机制再定位问题", "教程", "step_back"),
            ("补充排错方向", f"{base} 报错 解决", "问题排查", "找具体的报错与解决方案", "问题排查", "rewrite"),
        ]
        return [
            SearchOption(
                id=index + 1,
                title=title,
                query=query,
                keywords=query.split()[:3],
                intent=intent,
                preference=preference,
                time_range="any",
                reason=reason,
                strategy=strategy,
            )
            for index, (title, query, intent, reason, preference, strategy) in enumerate(presets)
        ]