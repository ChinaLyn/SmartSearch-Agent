"""接口出入参模型。"""

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


# ---------------- 查询优化 ----------------
class PlanRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=500, description="用户原话")
    language: str = "zh"
    session_id: str = ""


class SearchOption(BaseModel):
    id: int
    title: str
    query: str
    keywords: List[str] = Field(default_factory=list)
    intent: str = ""
    preference: str = ""
    time_range: Optional[str] = None
    site: Optional[str] = None
    reason: str = ""
    # 改写策略（几种查询优化手段）
    strategy: str = "rewrite"   # rewrite | decompose | step_back | site_scoped | compare
    # 这个方向建议走哪些数据源，空表示沿用用户的勾选
    sources: List[str] = Field(default_factory=list)


class PlanResponse(BaseModel):
    text: str
    intent: str = ""
    options: List[SearchOption] = Field(default_factory=list)
    # 路由建议：这次该去哪些源找，以及为什么
    route: List[str] = Field(default_factory=list)
    route_reason: str = ""
    need_clarification: bool = False
    clarify_questions: List[str] = Field(default_factory=list)
    session_id: str = ""
    degraded: bool = False
    warning: str = ""
    took_ms: int = 0
    usage: Dict[str, Any] = Field(default_factory=dict)


# ---------------- 检索 ----------------
class SearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=300)
    queries: List[str] = Field(default_factory=list, description="勾选的多个优化后 query")
    page_size: int = Field(default=10, ge=1, le=20)
    time_range: Optional[str] = None
    site: Optional[str] = None
    sources: List[str] = Field(default_factory=lambda: ["web"])
    intent: str = ""
    rerank: bool = True
    summarize: bool = True
    # 是否允许「自评→补救检索」这一轮
    refine: bool = True
    # 按需开启重排 Top-K 网页正文深读
    deep_read: bool = False
    # 多轮会话 ID（留空表示单轮无状态）
    session_id: str = ""
    # 评测与调试时关掉缓存，否则拿到的延迟是假的
    use_cache: bool = True


class ResultItem(BaseModel):
    title: str
    url: str = ""
    snippet: str = ""
    source: str = ""          # 域名 / 「站内文章」/「用户」
    kind: str = "web"         # web | post | user | picture
    extra: Dict[str, Any] = Field(default_factory=dict)
    score: int = 0            # 大模型相关性分（0~100）
    reason: str = ""
    fused: float = 0.0        # RRF 融合分，仅用于排序与展示
    hits: List[str] = Field(default_factory=list)   # 被哪几路召回命中
    engine: str = ""          # 原始搜索引擎
    ref: int = 0              # 速览里的引用编号 [n]
    flagged: str = ""         # 不可信内容风险标签
    tier: str = "unknown"     # 来源等级：official/reference/repo/community/farm/unknown
    tier_reason: str = ""     # 凭什么算这个等级（给用户看的依据，如「机构域名（.gov.cn）」）


class StepInfo(BaseModel):
    """一个 Agent 步骤的最终状态，随结果一起返回，便于回看。"""

    name: str
    status: str = "ok"        # ok | skipped | degraded | error
    detail: str = ""
    latency_ms: int = 0


class SearchResponse(BaseModel):
    query: str
    results: List[ResultItem] = Field(default_factory=list)
    summary: str = ""
    total: int = 0
    candidates: int = 0       # 进重排前的候选条数
    took_ms: int = 0
    sources: Dict[str, int] = Field(default_factory=dict)
    # 这批结果的成色：各档条数、一手来源占比，以及一句人话结论
    source_mix: Dict[str, Any] = Field(default_factory=dict)
    # 速览的证据体检：几处引用、几个独立来源、多少转载、是否声称官方却无官方引用
    citation_audit: Dict[str, Any] = Field(default_factory=dict)
    warnings: List[str] = Field(default_factory=list)
    cached: bool = False
    refined: bool = False     # 是否触发了补救检索
    run_id: str = ""
    trace_url: str = ""
    session_id: str = ""
    rewritten_query: str = ""
    deep_read_count: int = 0
    steps: List[StepInfo] = Field(default_factory=list)
    usage: Dict[str, Any] = Field(default_factory=dict)


# ---------------- 健康检查 ----------------
class HealthResponse(BaseModel):
    llm_ready: bool
    llm_model: str
    searxng_ready: bool
    # 配置能连不等于当下能用：熔断期间这里会是 cooling_down
    searxng_state: Dict[str, Any] = Field(default_factory=dict)
    sources: List[str]
    notes: List[str] = Field(default_factory=list)
    features: Dict[str, Any] = Field(default_factory=dict)