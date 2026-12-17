"""Run 级 Trace（「日志 != Trace」：按 run 记录 span 树）。

一次搜索是一棵因果树，而不是几行日志：

    run
    ├── optimize      (LLM 改写)
    ├── retrieve:Q1   (searxng 召回)
    ├── retrieve:post (站内文章召回)
    ├── fuse          (RRF 融合)
    ├── judge         (自评：够不够)
    ├── refine        (补救检索)
    ├── rerank        (LLM 打分)
    └── summarize     (LLM 引用式速览)

每个 span 记 latency_ms / status / result_size。出问题时能直接回答
「是召回空了，还是重排把好结果压掉了，还是模型慢」。
"""

import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from typing import Any, Dict, Iterator, List, Optional


class Span:
    __slots__ = ("name", "kind", "start", "end", "status", "error", "meta", "parent")

    def __init__(self, name: str, kind: str, parent: Optional[str] = None):
        self.name = name
        self.kind = kind
        self.parent = parent
        self.start = time.perf_counter()
        self.end: Optional[float] = None
        self.status = "running"
        self.error = ""
        self.meta: Dict[str, Any] = {}

    @property
    def latency_ms(self) -> int:
        end = self.end if self.end is not None else time.perf_counter()
        return int((end - self.start) * 1000)

    def to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "name": self.name,
            "kind": self.kind,
            "status": self.status,
            "latency_ms": self.latency_ms,
        }
        if self.parent:
            data["parent"] = self.parent
        if self.error:
            data["error"] = self.error
        if self.meta:
            data["meta"] = self.meta
        return data


class Trace:
    """一次 run 的 span 容器。span 必须成对结束，否则 to_dict 里会显示 running。"""

    def __init__(self, query: str = "", label: str = ""):
        self.run_id = "r" + uuid.uuid4().hex[:10]
        self.query = query[:200]
        self.label = label
        self.created_at = int(time.time())
        self.spans: List[Span] = []
        self.attrs: Dict[str, Any] = {}
        self._stack: List[str] = []

    # ---------- 生命周期 ----------
    def start(self, name: str, kind: str = "step", **meta: Any) -> Span:
        parent = self._stack[-1] if self._stack else None
        span = Span(name, kind, parent)
        span.meta.update(meta)
        self.spans.append(span)
        self._stack.append(name)
        return span

    def finish(self, span: Span, status: Optional[str] = None, error: str = "") -> None:
        span.end = time.perf_counter()
        if status:
            span.status = status
        elif span.status == "running":
            span.status = "ok"
        if error:
            span.error = error[:300]
            span.status = status or "error"
        if span.name in self._stack:
            # 从栈顶回退到该 span，容忍乱序结束
            while self._stack and self._stack.pop() != span.name:
                pass

    def add_span(self, name: str, kind: str = "step", **meta: Any) -> Span:
        """并发场景用：只登记不压栈。

        asyncio 并发时多个任务会交错进出 span，用栈维护父子关系会串位；
        这类 span 直接挂在当前栈顶，名字保持唯一即可。
        """
        span = Span(name, kind, self._stack[-1] if self._stack else None)
        span.meta.update(meta)
        self.spans.append(span)
        return span

    @property
    def elapsed_ms(self) -> int:
        return int((time.time() - self.created_at) * 1000)

    def total_ms(self) -> int:
        if not self.spans:
            return 0
        return max((span.latency_ms for span in self.spans), default=0)

    # ---------- 便捷上下文 ----------
    @contextmanager
    def span(self, name: str, kind: str = "step", **meta: Any) -> Iterator[Span]:
        span = self.start(name, kind, **meta)
        try:
            yield span
        except Exception as exc:  # noqa: BLE001 - 要把异常记进 trace 再抛出
            self.finish(span, "error", str(exc))
            raise
        else:
            self.finish(span)

    @asynccontextmanager
    async def aspan(self, name: str, kind: str = "step", **meta: Any):
        span = self.start(name, kind, **meta)
        try:
            yield span
        except Exception as exc:  # noqa: BLE001
            self.finish(span, "error", str(exc))
            raise
        else:
            self.finish(span)

    # ---------- 输出 ----------
    def to_dict(self) -> Dict[str, Any]:
        return {
            "run_id": self.run_id,
            "query": self.query,
            "label": self.label,
            "created_at": self.created_at,
            "total_ms": self.total_ms(),
            "attrs": self.attrs,
            "spans": [span.to_dict() for span in self.spans],
        }

    def slowest(self, limit: int = 3) -> List[Dict[str, Any]]:
        ordered = sorted(self.spans, key=lambda s: s.latency_ms, reverse=True)
        return [span.to_dict() for span in ordered[:limit]]