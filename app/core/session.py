"""多轮会话管理（SessionStore）：LRU + TTL 内存存储。

支持多轮对话中的两类核心状态：
1. turns：历史问答记录（原始问句、改写后独立问句、速览答案），用于指代消解；
2. evidence：历史引用过的网页池，便于后续追问快速回溯。
"""

from collections import OrderedDict
from dataclasses import dataclass, field
import time
from typing import Any, Dict, List, Optional
import uuid


@dataclass
class TurnRecord:
    query: str
    rewritten_query: str = ""
    summary: str = ""
    sources: List[Dict[str, str]] = field(default_factory=list)
    at: int = field(default_factory=lambda: int(time.time()))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "query": self.query,
            "rewritten_query": self.rewritten_query,
            "summary": self.summary,
            "sources": self.sources,
            "at": self.at,
        }


@dataclass
class SessionData:
    session_id: str
    turns: List[TurnRecord] = field(default_factory=list)
    updated_at: float = field(default_factory=time.time)

    def history_text(self, max_turns: int = 3) -> str:
        """格式化最近 N 轮历史，供提示词做指代消解或上下文理解。"""
        recent = self.turns[-max_turns:]
        if not recent:
            return ""
        lines: List[str] = []
        for idx, turn in enumerate(recent, start=1):
            lines.append(f"第{idx}轮问题：{turn.rewritten_query or turn.query}")
            if turn.summary:
                lines.append(f"第{idx}轮结论：{turn.summary[:220]}")
        return "\n".join(lines)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "session_id": self.session_id,
            "turn_count": len(self.turns),
            "updated_at": int(self.updated_at),
            "turns": [t.to_dict() for t in self.turns],
        }


class SessionStore:
    """线程/协程安全的进程内多轮会话存储（LRU + TTL）。"""

    def __init__(self, max_size: int = 200, ttl: int = 1800, max_turns: int = 6):
        self.max_size = max(1, max_size)
        self.ttl = max(60, ttl)
        self.max_turns = max(1, max_turns)
        self._store: OrderedDict[str, SessionData] = OrderedDict()

    def _evict_expired(self) -> None:
        cutoff = time.time() - self.ttl
        expired = [sid for sid, sess in self._store.items() if sess.updated_at < cutoff]
        for sid in expired:
            self._store.pop(sid, None)

    def get(self, session_id: str) -> Optional[SessionData]:
        sid = (session_id or "").strip()
        if not sid:
            return None
        self._evict_expired()
        sess = self._store.get(sid)
        if sess is None:
            return None
        sess.updated_at = time.time()
        self._store.move_to_end(sid)
        return sess

    def get_or_create(self, session_id: str = "") -> SessionData:
        sid = (session_id or "").strip() or ("s" + uuid.uuid4().hex[:12])
        existing = self.get(sid)
        if existing is not None:
            return existing
        sess = SessionData(session_id=sid)
        self._store[sid] = sess
        self._store.move_to_end(sid)
        while len(self._store) > self.max_size:
            self._store.popitem(last=False)
        return sess

    def append_turn(
        self,
        session_id: str,
        query: str,
        rewritten_query: str = "",
        summary: str = "",
        sources: Optional[List[Dict[str, str]]] = None,
    ) -> SessionData:
        sess = self.get_or_create(session_id)
        sess.turns.append(
            TurnRecord(
                query=query[:300],
                rewritten_query=rewritten_query[:300],
                summary=summary[:800],
                sources=(sources or [])[:8],
            )
        )
        if len(sess.turns) > self.max_turns:
            sess.turns = sess.turns[-self.max_turns :]
        sess.updated_at = time.time()
        return sess

    def delete(self, session_id: str) -> bool:
        return self._store.pop((session_id or "").strip(), None) is not None
