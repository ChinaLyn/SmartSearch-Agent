"""自评与速览：CRAG 式检索质量审核 + 带引用的流式回答。

两处关键设计：
- CRAG / Self-RAG 式自评：先问「这些候选够不够」，不够就把缺口变成新的检索式再搜一轮；
- Citation：速览必须带 [n] 引用，且引用编号要由程序校验，不能只信模型自觉。
"""

import re
from typing import AsyncIterator, Dict, List, Set, Tuple

from ..core.llm import LlmClient, LlmError
from ..core.models import ResultItem
from ..core.prompts import JUDGE_SYSTEM, JUDGE_USER, SUMMARY_SYSTEM, SUMMARY_USER, fill
from ..pipeline import guard

CITE_RE = re.compile(r"\[(\d{1,2})\]")


def check_citations(text: str, valid: Set[int]) -> Tuple[str, List[int]]:
    """把指向不存在编号的 [n] 删掉，返回 (清洗后文本, 越界编号)。

    这一步是「程序侧校验」：模型完全可能引一个没给它的编号，
    与其相信它，不如在渲染前把脏引用摘掉。
    """
    invalid: List[int] = []

    def repl(match: "re.Match[str]") -> str:
        number = int(match.group(1))
        if number in valid:
            return match.group(0)
        invalid.append(number)
        return ""

    cleaned = CITE_RE.sub(repl, text)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    # 删掉引用后常会留下「[7]，」变成「 ，」这类脏空白
    cleaned = re.sub(r"\s+([，。；：、！？])", r"\1", cleaned)
    cleaned = re.sub(r"([，。；：、])\1+", r"\1", cleaned)
    return cleaned.strip(), sorted(set(invalid))


def missing_citation(text: str, valid: Set[int]) -> bool:
    """速览完全没引用：保留给外部脚本用，主链路改由 citation_audit 统一判断。"""
    return not any(int(n) in valid for n in CITE_RE.findall(text))


class Reviewer:
    """先判「够不够」，再写「带引用的答案」。"""

    def __init__(self, llm: LlmClient):
        self.llm = llm
        self.judge_ms = 0
        self.summary_ms = 0

    # ---------------- 自评 ----------------
    async def judge(
        self, query: str, intent: str, queries: List[str], items: List[ResultItem]
    ) -> Tuple[Dict[str, object], str]:
        """返回 (判定结果, 警告)。判定失败时用规则兜底，不阻断主链路。"""
        import time

        started = time.perf_counter()
        fallback = self._rule_verdict(items)
        if not self.llm.ready or not items:
            self.judge_ms = int((time.perf_counter() - started) * 1000)
            return fallback, ""

        blocks = [
            guard.wrap(index + 1, item.title[:90], "", (item.snippet or "")[:140])
            for index, item in enumerate(items[:10])
        ]
        prompt = fill(
            JUDGE_USER,
            QUERY=query,
            INTENT=intent or "未明确",
            QUERIES="；".join(queries[:6]) or query,
            CANDIDATES="\n\n".join(blocks),
        )
        try:
            data = await self.llm.chat_json(JUDGE_SYSTEM, prompt)
        except LlmError as exc:
            self.judge_ms = int((time.perf_counter() - started) * 1000)
            return fallback, f"检索自评失败，已按规则判断：{exc}"

        self.judge_ms = int((time.perf_counter() - started) * 1000)
        if not isinstance(data, dict):
            return fallback, ""

        verdict = str(data.get("verdict") or "").strip().lower()
        if verdict not in {"sufficient", "partial", "poor"}:
            return fallback, ""

        refinements: List[str] = []
        for raw in data.get("refinements") or []:
            text = str(raw or "").strip()[:120]
            if text and text.lower() not in {q.lower() for q in queries} and text not in refinements:
                refinements.append(text)
            if len(refinements) >= 2:
                break

        return (
            {
                "verdict": verdict,
                "reason": str(data.get("reason") or "")[:60],
                "refinements": refinements if verdict != "sufficient" else [],
            },
            "",
        )

    @staticmethod
    def _rule_verdict(items: List[ResultItem]) -> Dict[str, object]:
        if not items:
            return {"verdict": "poor", "reason": "本轮没有任何召回结果", "refinements": []}
        if len(items) < 4:
            return {"verdict": "poor", "reason": f"只召回 {len(items)} 条，覆盖不足", "refinements": []}
        if len(items) < 10:
            return {"verdict": "partial", "reason": f"共 {len(items)} 条候选，可能有缺口", "refinements": []}
        return {"verdict": "sufficient", "reason": "候选充足", "refinements": []}

    # ---------------- 速览 ----------------
    async def summarize(
        self,
        query: str,
        intent: str,
        items: List[ResultItem],
        limit: int = 8,
    ) -> AsyncIterator[str]:
        """流式产出速览正文；调用方负责拼接与引用校验。"""
        if not self.llm.ready or not items:
            return

        import time

        started = time.perf_counter()
        picked = [item for item in items[:limit] if not item.flagged]
        if not picked:
            return
        # 引用编号与前端展示的序号保持一致
        # 若开启了 Deep Read，优先注入深读提取的高相关正文（≤900 字），否则回退到 300 字摘要
        blocks = [
            guard.wrap(
                item.ref or index + 1,
                item.title[:90],
                item.url[:150],
                str(item.extra.get("deep_content") or (item.snippet or "")[:300])[:900],
            )
            for index, item in enumerate(picked)
        ]
        prompt = fill(
            SUMMARY_USER,
            QUERY=query,
            INTENT=intent or "未明确",
            SOURCES="\n\n".join(blocks),
        )
        try:
            async for piece in self.llm.stream(SUMMARY_SYSTEM, prompt):
                yield piece
        except LlmError as exc:
            yield f"（速览生成失败：{exc}）"
        finally:
            self.summary_ms = int((time.perf_counter() - started) * 1000)


def decorate_refs(items: List[ResultItem], limit: int = 8) -> Set[int]:
    """给参与速览的结果打上引用编号，返回合法编号集合。"""
    valid: Set[int] = set()
    for index, item in enumerate(items[:limit]):
        if item.flagged:
            item.ref = 0
            continue
        item.ref = index + 1
        valid.add(item.ref)
    return valid


def citation_note(total: int, used: int, invalid: List[int]) -> str:
    """给前端一句人话说明引用情况，避免「看起来有引用其实是编的」。"""
    if not used:
        return "速览未标注引用，可信度需自行判断" if total else ""
    if invalid:
        return f"已移除 {len(invalid)} 个越界的引用编号（{[f'[{n}]' for n in invalid]}）"
    return ""