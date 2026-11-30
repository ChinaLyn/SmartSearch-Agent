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
    # 图片搜索（百度 + 360 双源，直连公开 JSON 接口，不需要 key）
    picture_enabled: bool = True
    # 结果页最多展示几张图
    picture_count: int = 8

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

    # ---------- Agent Loop（讲义 4.4）----------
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

    # ---------- 可观测性（讲义 7.2）----------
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
        }


@lru_cache
def get_settings() -> Settings:
    return Settings()