"""可扩展多搜索源适配器注册表（配置即插拔，填 Key 即自动启用）。

已内置 6 类主流检索源：
1. Tavily        —— 面向 AI Agent 的英文/一手技术文档搜索
2. 智谱 WebSearch —— 境内直连中文搜索（BigModel）
3. 百度千帆搜索    —— 境内直连中文 AI 搜索
4. Serper        —— Google 索引 API
5. Brave Search  —— 独立索引 Web Search API
6. GitHub Search —— 免费开源仓库与文档检索（填 token 提速）
"""

import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import httpx

from ..core.config import Settings
from ..core.models import ResultItem
from .base import SourceError, domain_of


def _endpoint(override: str, host: str, path: str) -> str:
    if (override or "").strip():
        return override.strip()
    return "https" + "://" + host + path


def _clean(text: Any, limit: int = 400) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit]


# ---------------- 1. Tavily ----------------
async def search_tavily(
    client: httpx.AsyncClient,
    settings: Settings,
    query: str,
    page_size: Optional[int] = None,
    time_range: Optional[str] = None,
) -> List[ResultItem]:
    limit = min(page_size or settings.candidates_per_query, 20)
    url = _endpoint(settings.tavily_base_url, "api.tavily.com", "/search")
    payload: Dict[str, Any] = {
        "api_key": settings.tavily_api_key.strip(),
        "query": query,
        "max_results": limit,
        "search_depth": "basic",
    }
    if time_range in ("day", "week", "month", "year"):
        payload["time_range"] = time_range

    try:
        resp = await client.post(url, json=payload, timeout=settings.tavily_timeout)
    except httpx.HTTPError as exc:
        raise SourceError(f"Tavily 请求失败：{exc}") from exc
    if resp.status_code >= 400:
        raise SourceError(f"Tavily 返回 {resp.status_code}：{resp.text[:160]}")

    data = resp.json() if resp.content else {}
    items: List[ResultItem] = []
    for raw in (data.get("results") or [])[:limit]:
        link = str(raw.get("url") or "").strip()
        if not link.startswith("http"):
            continue
        items.append(
            ResultItem(
                title=_clean(raw.get("title") or link, 200),
                url=link,
                snippet=_clean(raw.get("content"), 400),
                source=domain_of(link),
                kind="web",
                extra={
                    "engine": "tavily",
                    "published": str(raw.get("published_date") or ""),
                },
            )
        )
    if not items:
        raise SourceError("Tavily 没有返回结果")
    return items


# ---------------- 2. 智谱 Web Search ----------------
async def search_zhipu(
    client: httpx.AsyncClient,
    settings: Settings,
    query: str,
    page_size: Optional[int] = None,
    time_range: Optional[str] = None,
) -> List[ResultItem]:
    limit = min(page_size or settings.candidates_per_query, 20)
    url = _endpoint(settings.zhipu_base_url, "open.bigmodel.cn", "/api/paas/v4/web_search")
    headers = {
        "Authorization": f"Bearer {settings.zhipu_api_key.strip()}",
        "Content-Type": "application/json",
    }
    recency = {"day": "oneDay", "week": "oneWeek", "month": "oneMonth", "year": "oneYear"}.get(
        time_range or "", "noLimit"
    )
    payload = {
        "search_query": query,
        "search_engine": "search_std",
        "count": limit,
        "search_recency_filter": recency,
    }
    try:
        resp = await client.post(url, json=payload, headers=headers, timeout=settings.zhipu_timeout)
    except httpx.HTTPError as exc:
        raise SourceError(f"智谱搜索请求失败：{exc}") from exc
    if resp.status_code >= 400:
        raise SourceError(f"智谱搜索返回 {resp.status_code}：{resp.text[:160]}")

    data = resp.json() if resp.content else {}
    items: List[ResultItem] = []
    for raw in (data.get("search_result") or [])[:limit]:
        link = str(raw.get("link") or raw.get("url") or "").strip()
        if not link.startswith("http"):
            continue
        items.append(
            ResultItem(
                title=_clean(raw.get("title") or link, 200),
                url=link,
                snippet=_clean(raw.get("content"), 400),
                source=str(raw.get("media") or "") or domain_of(link),
                kind="web",
                extra={
                    "engine": "zhipu",
                    "published": str(raw.get("publish_date") or ""),
                },
            )
        )
    if not items:
        raise SourceError("智谱搜索没有返回结果")
    return items


# ---------------- 3. 百度千帆 Web Search ----------------
async def search_qianfan(
    client: httpx.AsyncClient,
    settings: Settings,
    query: str,
    page_size: Optional[int] = None,
    time_range: Optional[str] = None,
) -> List[ResultItem]:
    limit = min(page_size or settings.candidates_per_query, 20)
    url = _endpoint(settings.qianfan_base_url, "qianfan.baidubce.com", "/v2/ai_search/web_search")
    headers = {
        "Authorization": f"Bearer {settings.qianfan_api_key.strip()}",
        "Content-Type": "application/json",
    }
    payload: Dict[str, Any] = {
        "messages": [{"role": "user", "content": query}],
        "search_source": "baidu_search_v2",
        "resource_type_filter": [{"type": "web", "top_k": limit}],
    }
    if time_range in ("week", "month", "year"):
        payload["search_recency_filter"] = time_range

    try:
        resp = await client.post(url, json=payload, headers=headers, timeout=settings.qianfan_timeout)
    except httpx.HTTPError as exc:
        raise SourceError(f"千帆搜索请求失败：{exc}") from exc
    if resp.status_code >= 400:
        raise SourceError(f"千帆搜索返回 {resp.status_code}：{resp.text[:160]}")

    data = resp.json() if resp.content else {}
    rows = data.get("references") or (data.get("data") or {}).get("references") or []
    items: List[ResultItem] = []
    for raw in rows[:limit]:
        link = str(raw.get("url") or "").strip()
        if not link.startswith("http"):
            continue
        items.append(
            ResultItem(
                title=_clean(raw.get("title") or link, 200),
                url=link,
                snippet=_clean(raw.get("content") or raw.get("snippet"), 400),
                source=str(raw.get("website") or "") or domain_of(link),
                kind="web",
                extra={
                    "engine": "qianfan",
                    "published": str(raw.get("date") or ""),
                },
            )
        )
    if not items:
        raise SourceError("千帆搜索没有返回结果")
    return items


# ---------------- 4. Serper (Google) ----------------
async def search_serper(
    client: httpx.AsyncClient,
    settings: Settings,
    query: str,
    page_size: Optional[int] = None,
    time_range: Optional[str] = None,
) -> List[ResultItem]:
    limit = min(page_size or settings.candidates_per_query, 20)
    url = _endpoint(settings.serper_base_url, "google.serper.dev", "/search")
    headers = {
        "X-API-KEY": settings.serper_api_key.strip(),
        "Content-Type": "application/json",
    }
    payload: Dict[str, Any] = {"q": query, "num": limit, "hl": "zh-cn"}
    tbs = {"day": "qdr:d", "week": "qdr:w", "month": "qdr:m", "year": "qdr:y"}.get(time_range or "")
    if tbs:
        payload["tbs"] = tbs

    try:
        resp = await client.post(url, json=payload, headers=headers, timeout=settings.serper_timeout)
    except httpx.HTTPError as exc:
        raise SourceError(f"Serper 请求失败：{exc}") from exc
    if resp.status_code >= 400:
        raise SourceError(f"Serper 返回 {resp.status_code}：{resp.text[:160]}")

    data = resp.json() if resp.content else {}
    items: List[ResultItem] = []
    for raw in (data.get("organic") or [])[:limit]:
        link = str(raw.get("link") or "").strip()
        if not link.startswith("http"):
            continue
        items.append(
            ResultItem(
                title=_clean(raw.get("title") or link, 200),
                url=link,
                snippet=_clean(raw.get("snippet"), 400),
                source=domain_of(link),
                kind="web",
                extra={
                    "engine": "serper",
                    "published": str(raw.get("date") or ""),
                },
            )
        )
    if not items:
        raise SourceError("Serper 没有返回结果")
    return items


# ---------------- 5. Brave Search ----------------
async def search_brave(
    client: httpx.AsyncClient,
    settings: Settings,
    query: str,
    page_size: Optional[int] = None,
    time_range: Optional[str] = None,
) -> List[ResultItem]:
    limit = min(page_size or settings.candidates_per_query, 20)
    url = _endpoint(settings.brave_base_url, "api.search.brave.com", "/res/v1/web/search")
    headers = {
        "X-Subscription-Token": settings.brave_api_key.strip(),
        "Accept": "application/json",
    }
    params: Dict[str, Any] = {"q": query, "count": limit}
    freshness = {"day": "pd", "week": "pw", "month": "pm", "year": "py"}.get(time_range or "")
    if freshness:
        params["freshness"] = freshness

    try:
        resp = await client.get(url, params=params, headers=headers, timeout=settings.brave_timeout)
    except httpx.HTTPError as exc:
        raise SourceError(f"Brave Search 请求失败：{exc}") from exc
    if resp.status_code >= 400:
        raise SourceError(f"Brave Search 返回 {resp.status_code}：{resp.text[:160]}")

    data = resp.json() if resp.content else {}
    rows = (data.get("web") or {}).get("results") or []
    items: List[ResultItem] = []
    for raw in rows[:limit]:
        link = str(raw.get("url") or "").strip()
        if not link.startswith("http"):
            continue
        items.append(
            ResultItem(
                title=_clean(raw.get("title") or link, 200),
                url=link,
                snippet=_clean(raw.get("description"), 400),
                source=domain_of(link),
                kind="web",
                extra={
                    "engine": "brave",
                    "published": str(raw.get("age") or ""),
                },
            )
        )
    if not items:
        raise SourceError("Brave Search 没有返回结果")
    return items


# ---------------- 6. GitHub Search ----------------
async def search_github(
    client: httpx.AsyncClient,
    settings: Settings,
    query: str,
    page_size: Optional[int] = None,
    time_range: Optional[str] = None,
) -> List[ResultItem]:
    limit = min(page_size or settings.candidates_per_query, 10)
    url = _endpoint(settings.github_base_url, "api.github.com", "/search/repositories")
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "smart-search-agent",
    }
    if settings.github_token.strip():
        headers["Authorization"] = f"Bearer {settings.github_token.strip()}"

    try:
        resp = await client.get(
            url,
            params={"q": query, "sort": "stars", "order": "desc", "per_page": limit},
            headers=headers,
            timeout=settings.github_timeout,
        )
    except httpx.HTTPError as exc:
        raise SourceError(f"GitHub 搜索请求失败：{exc}") from exc
    if resp.status_code >= 400:
        raise SourceError(f"GitHub 搜索返回 {resp.status_code}：{resp.text[:160]}")

    data = resp.json() if resp.content else {}
    items: List[ResultItem] = []
    for raw in (data.get("items") or [])[:limit]:
        link = str(raw.get("html_url") or "").strip()
        if not link.startswith("http"):
            continue
        full_name = str(raw.get("full_name") or link)
        stars = raw.get("stargazers_count") or 0
        lang = raw.get("language") or ""
        desc = _clean(raw.get("description") or "", 300)
        snippet = f"★{stars} | {lang} | {desc}".strip(" |")
        items.append(
            ResultItem(
                title=full_name[:200],
                url=link,
                snippet=snippet[:400],
                source="github.com",
                kind="web",
                extra={
                    "engine": "github",
                    "published": str(raw.get("updated_at") or ""),
                    "stars": stars,
                },
            )
        )
    if not items:
        raise SourceError("GitHub 没有匹配仓库")
    return items


ProviderFn = Callable[
    [httpx.AsyncClient, Settings, str, Optional[int], Optional[str]],
    Awaitable[List[ResultItem]],
]


def active_web_providers(settings: Settings) -> List[Tuple[str, str, ProviderFn]]:
    """返回当前已配置启用的扩展网页搜索源列表：(标识, 展示通道名, 检索函数)。"""
    providers: List[Tuple[str, str, ProviderFn]] = []
    if settings.tavily_ready:
        providers.append(("tavily", "网页·Tavily", search_tavily))
    if settings.zhipu_ready:
        providers.append(("zhipu", "网页·智谱", search_zhipu))
    if settings.qianfan_ready:
        providers.append(("qianfan", "网页·千帆", search_qianfan))
    if settings.serper_ready:
        providers.append(("serper", "网页·Serper", search_serper))
    if settings.brave_ready:
        providers.append(("brave", "网页·Brave", search_brave))
    if settings.github_ready:
        providers.append(("github", "开源·GitHub", search_github))
    return providers
