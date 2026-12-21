"""全局配置，全部来自环境变量 / .env。"""

from functools import lru_cache
from typing import Optional
from urllib.parse import unquote, urlparse

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # ---------- 大模型（OpenAI 兼容协议）----------
    llm_base_url: str = "https://api.deepseek.com/v1"
    llm_api_key: str = ""
    llm_model: str = "deepseek-chat"
    llm_temperature: float = 0.2
    llm_timeout: float = 60.0
    # 弹性重试与并发限流（针对 429 / 5xx / 网络抖动）
    llm_max_retries: int = 2
    llm_retry_base_delay: float = 0.8
    llm_max_concurrency: int = 6
    # Token 成本估算单价（每百万 token，默认按 DeepSeek 人民币口径，可按模型自行覆盖）
    llm_price_input_per_1m: float = 2.0
    llm_price_output_per_1m: float = 8.0

    # ---------- SearXNG ----------
    searxng_url: str = "http://127.0.0.1:8888"
    searxng_language: str = "zh-CN"
    searxng_timeout: float = 15.0
    # 两次 SearXNG 请求的最小间隔（秒）：搜狗高频请求会 302 到验证码页，
    # 多个改写方向并发时排一下队，避免把上游打封。设 0 关闭节流。
    searxng_min_interval: float = 0.6
    # 召回快照目录（record & replay）：留空则关闭。设了之后同一个 query
    # 第二次直接读盘，不打上游——换排序算法做 A/B 时对比的是同一批候选。
    recall_cache_dir: str = ""

    # ---------- 检索参数 ----------
    candidates_per_query: int = 10
    rerank_candidates: int = 30
    result_top_n: int = 10
    cache_ttl: int = 600
    cache_max_size: int = 200
    # 图片搜索（百度 + 360 + Wikimedia 公开源，以及已配置的 Serper / Brave 图片通道）
    picture_enabled: bool = True
    picture_wikimedia_enabled: bool = True
    # 结果页最多展示几张图
    picture_count: int = 8
    # 可选：外部权威度域名配置 JSON 路径，支持热覆盖内置域名表
    authority_domains_file: str = ""
    # 可选：对含数字/日期/官方声称的高风险引用句做轻量 LLM 语义忠实度核验（默认关闭防增延迟）
    citation_verify_enabled: bool = False

    # ---------- 博查 Web Search（可选，填 key 即启用）----------
    # 境内可直连的正规搜索 API，作为 SearXNG 之外的第二路召回；
    # 免费引擎被反爬限流时它就是兼底的那一路。
    bocha_api_key: str = ""
    bocha_base_url: str = "https://api.bochaai.com/v1"
    bocha_timeout: float = 20.0
    # 默认只跑改写后的第一个方向（省配额）；做源间对比验证时打开，
    # 让每个方向都有付费召回，比较的才是「源」，不是「一路 vs 多路」。
    bocha_all_queries: bool = False
    # 重排后端，默认用我们自己的大模型重排：它在 prompt 里编码了「什么叫好结果」
    # （一手来源优先、内容农场限分），这是通用语义排序模型给不了的判断。
    # 切 bocha 只为做对照实验：实测快 4.7 倍，但 Strict 从 25% 掉到 4.2%。
    rerank_backend: str = "llm"
    bocha_rerank_model: str = "gte-rerank"

    # ---------- 扩展多搜索源（填 Key 即自动启用，留空自动跳过）----------
    tavily_api_key: str = ""
    tavily_base_url: str = ""
    tavily_timeout: float = 15.0
    zhipu_api_key: str = ""
    zhipu_base_url: str = ""
    zhipu_timeout: float = 15.0
    qianfan_api_key: str = ""
    qianfan_base_url: str = ""
    qianfan_timeout: float = 15.0
    serper_api_key: str = ""
    serper_base_url: str = ""
    serper_timeout: float = 15.0
    brave_api_key: str = ""
    brave_base_url: str = ""
    brave_timeout: float = 15.0
    github_enabled: bool = False
    github_token: str = ""
    github_base_url: str = ""
    github_timeout: float = 12.0

    # ---------- 网页正文深读（Deep Read）----------
    reader_enabled: bool = True
    reader_top_k: int = 2
    reader_timeout: float = 4.0
    reader_max_bytes: int = 1_048_576
    reader_max_chars: int = 900
    reader_fallback_base: str = ""

    # ---------- 多轮会话（Session）----------
    session_ttl: int = 1800
    session_max_size: int = 200
    session_max_turns: int = 6

    # ---------- Agent Loop ----------
    # RRF 融合的 k 值，越大则低名次权重越平
    rrf_k: int = 60
    # BM25 通道：RRF 只看名次，这一路补内容相关性（术语/报错码/版本号尤其明显）。
    # 只在本次召回集内算，不建索引，所以能改善排序但改善不了召回覆盖面。
    bm25_enabled: bool = True
    # 权重是扫参扫出来的：0.3 时 Loose MRR 最好（0.917），0.6 降到 0.896，
    # 1.0 不再提升。权重过高会让「标题碰巧含关键词」的结果压掉真正好读的二手总结。
    bm25_weight: float = 0.3
    # 自评不过时最多再检索几轮（需有 LLM，否则跳过）
    max_refine_rounds: int = 1
    # 单次搜索的时间预算（秒），超了就不再补救，直接出结果
    time_budget: float = 40.0
    # 低于这个分的结果在候选充足时丢弃
    min_keep_score: int = 40
    # 来源等级与时效是否参与最终排序：官方来源加分、内容农场减分
    authority_boost: bool = True
    # 转载合并：标题归一化后相同就当作同一篇（≥ 10 字才启用，避免通用标题误合并）
    title_dedupe: bool = True
    # 重排分批大小：一批塞太多模型会漏评
    rerank_batch_size: int = 12

    # ---------- 可观测性 ----------
    trace_capacity: int = 300

    # ---------- 旧项目能力（可选，留空即禁用）----------
    es_url: str = ""
    es_post_index: str = "post"
    es_user: str = ""
    es_password: str = ""
    mysql_dsn: str = ""

    @property
    def llm_ready(self) -> bool:
        key = self.llm_api_key.strip()
        return bool(key) and not key.startswith("sk-替换")

    @property
    def bocha_ready(self) -> bool:
        return bool(self.bocha_api_key.strip())

    @property
    def tavily_ready(self) -> bool:
        return bool(self.tavily_api_key.strip())

    @property
    def zhipu_ready(self) -> bool:
        return bool(self.zhipu_api_key.strip())

    @property
    def qianfan_ready(self) -> bool:
        return bool(self.qianfan_api_key.strip())

    @property
    def serper_ready(self) -> bool:
        return bool(self.serper_api_key.strip())

    @property
    def brave_ready(self) -> bool:
        return bool(self.brave_api_key.strip())

    @property
    def github_ready(self) -> bool:
        return bool(self.github_enabled or self.github_token.strip())

    @property
    def es_ready(self) -> bool:
        return bool(self.es_url.strip())

    @property
    def mysql_ready(self) -> bool:
        return bool(self.mysql_dsn.strip())

    @property
    def mysql_parts(self) -> Optional[dict]:
        """把 mysql://user:pass@host:port/db 拆成 pymysql 需要的参数。"""
        if not self.mysql_ready:
            return None
        parsed = urlparse(self.mysql_dsn)
        if not parsed.hostname:
            return None
        try:
            port = parsed.port or 3306
        except ValueError:
            port = 3306
        return {
            "host": parsed.hostname,
            "port": port,
            "user": unquote(parsed.username or "root"),
            "password": unquote(parsed.password or ""),
            "database": parsed.path.lstrip("/") or "my_db",
        }

    def enabled_sources(self) -> list[str]:
        sources = ["web"]
        if self.picture_enabled:
            sources.append("picture")
        if self.es_ready:
            sources.append("post")
        if self.mysql_ready:
            sources.append("user")
        return sources

    def feature_flags(self) -> dict:
        """前端据此决定哪些开关可点、哪些置灰。"""
        return {
            "stream": True,
            "self_check": self.llm_ready,
            "max_refine_rounds": self.max_refine_rounds if self.llm_ready else 0,
            "rrf_k": self.rrf_k,
            "bm25": self.bm25_enabled,
            "min_keep_score": self.min_keep_score,
            "authority_boost": self.authority_boost,
            "time_budget": self.time_budget,
            "picture_count": self.picture_count,
            "bocha": self.bocha_ready,
            "bocha_all_queries": self.bocha_all_queries,
            "bocha_rerank": self.bocha_ready and self.rerank_backend in ("auto", "bocha"),
            "rerank_backend": self.rerank_backend,
            "tavily": self.tavily_ready,
            "zhipu": self.zhipu_ready,
            "qianfan": self.qianfan_ready,
            "serper": self.serper_ready,
            "brave": self.brave_ready,
            "github": self.github_ready,
            "deep_read": self.reader_enabled,
            "multi_turn": True,
        }


@lru_cache
def get_settings() -> Settings:
    return Settings()