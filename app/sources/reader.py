"""网页正文深读（Deep Read）：三层轻量降级 + SSRF 防护 + 注入隔离。

分层策略：
- L1 直连抽取：httpx 带常见 UA、严格超时与 1MB 响应体上限，用 BeautifulSoup 去噪提取主体；
- L2 Reader 兜底：L1 被 403/429 拦截或 SPA 空壳正文过短时，可选走配置的托管 Reader 服务；
- L3 优雅回退：强反爬登录墙站点或抓取失败时无缝回退原始 snippet，绝不阻塞主链路。

安全护栏：
1. SSRF 校验：拒绝非 http/https、localhost、内网/保留/链路本地 IP；
2. 注入扫描：抓回的正文必须再过 guard.scan()，命中风险直接丢弃深读内容。
"""

import asyncio
import ipaddress
import re
from typing import List, Tuple
from urllib.parse import urlparse

from bs4 import BeautifulSoup
import httpx

from ..core.config import Settings
from ..core.models import ResultItem
from ..pipeline import bm25, guard

# 已知强登录墙/强反爬站点标识：直接走 L3 回退，不浪费时间预算
_BLOCKED_HOST_TOKENS = ("weixin", "zhihu", "xiaohongshu", "weibo")

_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

_MIN_USEFUL_CHARS = 120


def is_safe_url(url: str) -> Tuple[bool, str]:
    """SSRF 防护：仅允许公网 http/https 目标，拦截本机与内网网段。"""
    try:
        parsed = urlparse((url or "").strip())
    except ValueError:
        return False, "URL 解析失败"

    if parsed.scheme not in ("http", "https"):
        return False, "仅允许 http/https 协议"

    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "缺少主机名"
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        return False, "禁止访问本地域名"

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True, ""

    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
        return False, "禁止访问内网或保留 IP"
    return True, ""


def _is_blocked_domain(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    parts = host.split(".")
    return any(tok in parts for tok in _BLOCKED_HOST_TOKENS)


def extract_main_text(html: str) -> str:
    """从 HTML 中去噪并提取主体文本（优先 article/main）。"""
    if not html:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "nav", "header", "footer", "aside", "iframe"]):
        tag.decompose()
    root = soup.find("article") or soup.find("main") or soup.body or soup
    text = root.get_text(separator="\n")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    cleaned = "\n".join(line for line in lines if len(line) >= 2)
    return cleaned.strip()


def select_relevant_excerpt(text: str, query: str, max_chars: int = 900) -> str:
    """按 query 关键词密度从长正文中挑出最相关的连续片段，避免盲目截断头部。"""
    clean = re.sub(r"\n{2,}", "\n", (text or "").strip())
    if len(clean) <= max_chars:
        return clean

    terms = set(bm25.tokenize(query))
    if not terms:
        return clean[:max_chars]

    paragraphs = [p.strip() for p in clean.split("\n") if p.strip()]
    if not paragraphs:
        return clean[:max_chars]

    scored: List[Tuple[int, int, str]] = []
    for idx, para in enumerate(paragraphs):
        p_tokens = set(bm25.tokenize(para))
        hits = len(terms & p_tokens)
        scored.append((hits, idx, para))

    scored.sort(key=lambda row: (-row[0], row[1]))
    chosen_indices: List[int] = []
    budget = max_chars
    for hits, idx, para in scored:
        if hits == 0 and chosen_indices:
            break
        cost = min(len(para), budget) + 1
        if cost <= 1:
            break
        chosen_indices.append(idx)
        budget -= cost
        if budget <= 40:
            break

    if not chosen_indices:
        return clean[:max_chars]

    chosen_indices.sort()
    merged = "\n".join(paragraphs[i] for i in chosen_indices)
    return merged[:max_chars]


async def _fetch_direct(client: httpx.AsyncClient, url: str, settings: Settings) -> str:
    headers = {"User-Agent": _BROWSER_UA, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
    try:
        async with client.stream(
            "GET", url, headers=headers, timeout=settings.reader_timeout, follow_redirects=True
        ) as resp:
            if resp.status_code >= 400:
                return ""
            ctype = (resp.headers.get("content-type") or "").lower()
            if "text/" not in ctype and "html" not in ctype and "json" not in ctype:
                return ""
            chunks: List[bytes] = []
            size = 0
            async for chunk in resp.aiter_bytes():
                size += len(chunk)
                if size > settings.reader_max_bytes:
                    chunks.append(chunk[: max(0, settings.reader_max_bytes - (size - len(chunk)))])
                    break
                chunks.append(chunk)
            raw = b"".join(chunks).decode("utf-8", "replace")
            return extract_main_text(raw)
    except (httpx.HTTPError, ValueError):
        return ""


async def _fetch_reader_fallback(client: httpx.AsyncClient, url: str, settings: Settings) -> str:
    """L2 兜底：若配置了 READER_FALLBACK_BASE（如托管 Reader 前缀），则尝试拉取渲染正文。"""
    base = (settings.reader_fallback_base or "").strip()
    if not base:
        return ""
    reader_url = base.rstrip("/") + "/" + url
    headers = {"User-Agent": _BROWSER_UA, "Accept": "text/plain"}
    try:
        resp = await client.get(reader_url, headers=headers, timeout=settings.reader_timeout)
        if resp.status_code >= 400:
            return ""
        return (resp.text or "")[: settings.reader_max_bytes].strip()
    except httpx.HTTPError:
        return ""


async def read_url(
    client: httpx.AsyncClient, url: str, query: str, settings: Settings
) -> Tuple[str, str]:
    """读取单个 URL 的正文摘录，返回 (摘录文本, 来源层级: direct/reader/skipped/blocked_injection)。"""
    safe, _ = is_safe_url(url)
    if not safe or _is_blocked_domain(url):
        return "", "skipped"

    text = await _fetch_direct(client, url, settings)
    layer = "direct"
    if len(text) < _MIN_USEFUL_CHARS and settings.reader_fallback_base:
        fallback = await _fetch_reader_fallback(client, url, settings)
        if len(fallback) > len(text):
            text = fallback
            layer = "reader"

    if len(text) < _MIN_USEFUL_CHARS:
        return "", "skipped"

    excerpt = select_relevant_excerpt(text, query, settings.reader_max_chars)
    if guard.scan("", excerpt):
        return "", "blocked_injection"
    return excerpt, layer


async def enrich_top_results(
    client: httpx.AsyncClient,
    items: List[ResultItem],
    query: str,
    settings: Settings,
) -> int:
    """并发深读重排后 Top-K 网页，成功时写入 item.extra['deep_content']，返回成功条数。"""
    if not settings.reader_enabled or not items:
        return 0

    targets = [
        item for item in items if item.kind == "web" and item.url and not item.flagged
    ][: max(1, settings.reader_top_k)]
    if not targets:
        return 0

    async def one(item: ResultItem) -> bool:
        excerpt, layer = await read_url(client, item.url, query, settings)
        if excerpt:
            item.extra["deep_content"] = excerpt
            item.extra["deep_read_layer"] = layer
            return True
        return False

    outcomes = await asyncio.gather(*(one(item) for item in targets), return_exceptions=True)
    return sum(1 for ok in outcomes if ok is True)
