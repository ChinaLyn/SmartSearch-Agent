"""一次搜索运行的中间状态。

各阶段只读写这里的字段；跨阶段的汇总（通道、计数、告警、步骤）也都在这里，
由编排器在最后组装成 SearchResponse。
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Tuple

from ...core.models import ResultItem, SearchRequest, StepInfo
from ...pipeline.fusion import Channel


@dataclass
class SearchState:
    """一次搜索的中间状态，随阶段推进逐步填充。"""

    req: SearchRequest
    queries: List[str]
    deadline: float

    # ---- 跨轮累积：多轮召回 / 补检共用的账本 ----
    channels: List[Channel] = field(default_factory=list)
    counts: Dict[str, int] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)
    steps: List[StepInfo] = field(default_factory=list)
    # 源错误跨轮收集：第 1 轮「没有返回结果」和第 2 轮「熔断跳过」是一件事，
    # 分两条播报只会让用户以为出了两种故障
    source_errors: List[Tuple[str, str, str]] = field(default_factory=list)

    # ---- 召回—自评补检循环 ----
    used_queries: List[str] = field(default_factory=list)
    pending: List[str] = field(default_factory=list)
    round_no: int = 0
    refine_round: int = 0
    refined: bool = False
    verdict_reason: str = ""
    fused: List[ResultItem] = field(default_factory=list)

    # ---- 重排 / 速览产物（最终写入 SearchResponse）----
    candidate_count: int = 0
    results: List[ResultItem] = field(default_factory=list)
    source_mix: Dict[str, Any] = field(default_factory=dict)
    summary: str = ""
    citation_audit: Dict[str, Any] = field(default_factory=dict)
    # 请求级阶段耗时与后端，避免并发请求互相覆盖单例属性
    rerank_ms: int = 0
    rerank_backend: str = "none"
    summary_ms: int = 0
    deep_read_count: int = 0
    rewritten_query: str = ""
    session_id: str = ""
    usage: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.used_queries = list(self.queries)
        self.pending = list(self.queries)
