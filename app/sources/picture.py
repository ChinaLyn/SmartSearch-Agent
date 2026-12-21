"""图片检索：多源聚合 + 轻量重试与熔断 + 低质小图过滤。

数据源：
- 免 Key 公开源：百度图片、360 图片、Wikimedia Commons（百科/地标/科学图谱稳定兜底）
- 复用已有 API Key 的稳定源：Serper Images、Brave Images

设计要点：
- `url` 存原图地址（每张图唯一），来源页放 `extra.origin`；
- 校验 http(s) 前缀，过滤百度加密串；
- 过滤明显过小的图标/像素图（宽高均存在且 < 120px）；
- 每个图片源独立维护连续失败熔断，单源被反爬拦截后自动冷却，避免拖慢主链路。
"""

import asyncio
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx

from ..core.config import Settings
from ..core.models import ResultItem
from .base import SourceError, domain_of

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"
)

_SCHEME = "https" + "://"
_FAIL_THRESHOLD = 2
_COOLDOWN_SECONDS = 120.0
_MIN_SIDE = 120

# 每个图片源独立的失败计数与冷却截止时间
_FAIL_COUNTS: Dict[str, int] = {}
_COOLDOWN_UNTIL: Dict[str, float] = {}


def _u(host: str, path: str = "") -> str:
    return f"{_SCHEME}{host}{path}"


def _clean(text: Any) -> str:
    """去掉搜索结果标题里的高亮 HTML 标签。"""
    return (
        str(text or "")
        .replace("<strong>", "")
        .replace("</strong>", "")
        .replace("<b>", "")
        .replace("</b>", "")
        .replace("&nbsp;", " ")
        .strip()
    )


def _http_url(text: Any) -> str:
    """只认绝对 http(s) 链接，过滤加密串与相对路径。"""
    value = _clean(text)
    return value if value.startswith(("http://", "https://")) else ""


def _valid_dimensions(width: Any, height: Any) -> bool:
    """宽高均已知时，过滤超小图标/装饰像素图。"""
    try:
        w = int(width or 0)
        h = int(height or 0)
    except (TypeError, ValueError):
        return True
    if w > 0 and h > 0 and (w < _MIN_SIDE or h < _MIN_SIDE):
        return False
    return True


def _check_circuit(engine: str) -> None:
    until = _COOLDOWN_UNTIL.get(engine, 0.0)
    now = time.monotonic()
    if until > now:
        remain = int(until - now)
        raise SourceError(f"{engine}触发临时熔断，冷却剩余 {remain}s")


def _record_success(engine: str) -> None:
    _FAIL_COUNTS[engine] = 0
    _COOLDOWN_UNTIL.pop(engine, None)


def _record_failure(engine: str) -> None:
    count = _FAIL_COUNTS.get(engine, 0) + 1
    _FAIL_COUNTS[engine] = count
    if count >= _FAIL_THRESHOLD:
        _COOLDOWN_UNTIL[engine] = time.monotonic() + _COOLDOWN_SECONDS
        _FAIL_COUNTS[engine] = 0


def reset_circuit_state() -> None:
    """供测试重置熔断状态。"""
    _FAIL_COUNTS.clear()
    _COOLDOWN_UNTIL.clear()


async def _get_json(
    client: httpx.AsyncClient,
    engine: str,
    url: str,
    params: Dict[str, Any],
    headers: Dict[str, str],
    timeout: float = 10.0,
    retries: int = 1,
) -> Dict[str, Any]:
    _check_circuit(engine)
    last_err: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            resp = await client.get(url, params=params, headers=headers, timeout=timeout)
            if resp.status_code >= 500 and attempt < retries:
                await asyncio.sleep(0.35 * (attempt + 1))
                continue
            if resp.status_code >= 400:
                raise SourceError(f"{engine}返回 {resp.status_code}")
            try:
                data = resp.json()
            except ValueError as exc:
                raise SourceError(f"{engine}未返回 JSON（可能被反爬拦截）") from exc
            if not isinstance(data, dict):
                raise SourceError(f"{engine}返回结构异常")
            _record_success(engine)
            return data
        except (httpx.TimeoutException, httpx.HTTPError) as exc:
            last_err = exc
            if attempt < retries:
                await asyncio.sleep(0.35 * (attempt + 1))
                continue
            _record_failure(engine)
            raise SourceError(f"{engine}请求失败：{exc}") from exc
        except SourceError:
            _record_failure(engine)
            raise
    _record_failure(engine)
    raise SourceError(f"{engine}请求失败：{last_err}")


def _baidu_item(raw: Dict[str, Any]) -> Optional[ResultItem]:
    thumb = _http_url(raw.get("thumbURL") or raw.get("middleURL"))
    original = _http_url(raw.get("hoverURL") or raw.get("middleURL")) or thumb
    if not thumb and not original:
        return None
    if not _valid_dimensions(raw.get("width"), raw.get("height")):
        return None

    origin = _http_url(raw.get("fromURL"))
    host = _clean(raw.get("fromURLHost")) or domain_of(origin)
    title = _clean(raw.get("fromPageTitleEnc")) or _clean(raw.get("fromPageTitle"))
    return ResultItem(
        title=(title or "未命名图片")[:120],
        url=original or thumb,
        snippet=host,
        source=host or "百度图片",
        kind="picture",
        extra={
            "thumbnail": thumb or original,
            "original": original or thumb,
            "origin": origin,
            "width": raw.get("width") or 0,
            "height": raw.get("height") or 0,
            "engine": "百度图片",
        },
    )


def _so360_item(raw: Dict[str, Any]) -> Optional[ResultItem]:
    thumb = _http_url(raw.get("thumb") or raw.get("_thumb") or raw.get("thumb_bak"))
    original = (
        _http_url(raw.get("img") or raw.get("https") or raw.get("http")) or thumb
    )
    if not thumb and not original:
        return None
    if not _valid_dimensions(raw.get("width"), raw.get("height")):
        return None

    origin = _http_url(raw.get("link"))
    host = domain_of(origin) or _clean(raw.get("site"))
    title = _clean(raw.get("title")) or _clean(raw.get("litetitle"))
    return ResultItem(
        title=(title or "未命名图片")[:120],
        url=original or thumb,
        snippet=host,
        source=host or "360 图片",
        kind="picture",
        extra={
            "thumbnail": thumb or original,
            "original": original or thumb,
            "origin": origin,
            "width": raw.get("width") or 0,
            "height": raw.get("height") or 0,
            "engine": "360 图片",
        },
    )


def _wikimedia_item(page: Dict[str, Any]) -> Optional[ResultItem]:
    infos = page.get("imageinfo") or []
    if not infos or not isinstance(infos[0], dict):
        return None
    info = infos[0]
    original = _http_url(info.get("url"))
    thumb = _http_url(info.get("thumburl")) or original
    if not original:
        return None
    width = info.get("width") or 0
    height = info.get("height") or 0
    if not _valid_dimensions(width, height):
        return None
    origin = _http_url(info.get("descriptionurl"))
    title = _clean(page.get("title")).removeprefix("File:")
    return ResultItem(
        title=(title or "Wikimedia 图片")[:120],
        url=original,
        snippet="commons.wikimedia.org",
        source="Wikimedia",
        kind="picture",
        extra={
            "thumbnail": thumb,
            "original": original,
            "origin": origin,
            "width": width,
            "height": height,
            "engine": "Wikimedia",
        },
    )


async def search_baidu(
    client: httpx.AsyncClient, query: str, page_size: int = 12
) -> List[ResultItem]:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Referer": _u("image.baidu.com", "/"),
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    data = await _get_json(
        client,
        "百度图片",
        _u("image.baidu.com", "/search/acjson"),
        {
            "tn": "resultjson_com",
            "ipn": "rj",
            "word": query,
            "pn": 0,
            "rn": page_size,
            "ie": "utf-8",
            "oe": "utf-8",
        },
        headers=headers,
    )
    items: List[ResultItem] = []
    for raw in data.get("data") or []:
        if not isinstance(raw, dict):
            continue
        item = _baidu_item(raw)
        if item is not None:
            items.append(item)
        if len(items) >= page_size:
            break
    if not items:
        raise SourceError("百度图片没有解析到结果")
    return items


async def search_360(
    client: httpx.AsyncClient, query: str, page_size: int = 12
) -> List[ResultItem]:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Referer": _u("image.so.com", "/"),
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    data = await _get_json(
        client,
        "360 图片",
        _u("image.so.com", "/j"),
        {"q": query, "src": "srp", "sn": 0, "pn": page_size},
        headers=headers,
    )
    items: List[ResultItem] = []
    for raw in data.get("list") or []:
        if not isinstance(raw, dict):
            continue
        item = _so360_item(raw)
        if item is not None:
            items.append(item)
        if len(items) >= page_size:
            break
    if not items:
        raise SourceError("360 图片没有解析到结果")
    return items


async def search_wikimedia(
    client: httpx.AsyncClient, query: str, page_size: int = 10
) -> List[ResultItem]:
    """Wikimedia Commons 公开 API（免 Key，百科/科普/地标类稳定兜底）。"""
    headers = {"User-Agent": "SmartSearchAgent/0.1 (public media search)"}
    data = await _get_json(
        client,
        "Wikimedia",
        _u("commons.wikimedia.org", "/w/api.php"),
        {
            "action": "query",
            "format": "json",
            "generator": "search",
            "gsrnamespace": 6,
            "gsrsearch": query,
            "gsrlimit": min(max(page_size, 1), 20),
            "prop": "imageinfo",
            "iiprop": "url|size",
            "iiurlwidth": 640,
        },
        headers=headers,
        timeout=8.0,
    )
    pages = (data.get("query") or {}).get("pages") or {}
    items: List[ResultItem] = []
    for page in pages.values():
        if not isinstance(page, dict):
            continue
        item = _wikimedia_item(page)
        if item is not None:
            items.append(item)
        if len(items) >= page_size:
            break
    if not items:
        raise SourceError("Wikimedia 没有解析到图片")
    return items


async def search_serper_images(
    client: httpx.AsyncClient, settings: Settings, query: str, page_size: int = 12
) -> List[ResultItem]:
    """复用 Serper API Key 的稳定图片通道。"""
    if not settings.serper_ready:
        return []
    engine = "Serper 图片"
    _check_circuit(engine)
    url = _u("google.serper.dev", "/images")
    try:
        resp = await client.post(
            url,
            headers={
                "X-API-KEY": settings.serper_api_key.strip(),
                "Content-Type": "application/json",
            },
            json={"q": query, "num": min(max(page_size, 1), 20)},
            timeout=settings.serper_timeout,
        )
        if resp.status_code >= 400:
            raise SourceError(f"{engine}返回 {resp.status_code}")
        data = resp.json()
        _record_success(engine)
    except Exception as exc:
        _record_failure(engine)
        raise SourceError(f"{engine}请求失败：{exc}") from exc

    items: List[ResultItem] = []
    for raw in data.get("images") or []:
        if not isinstance(raw, dict):
            continue
        original = _http_url(raw.get("imageUrl"))
        thumb = _http_url(raw.get("thumbnailUrl")) or original
        if not original:
            continue
        if not _valid_dimensions(raw.get("imageWidth"), raw.get("imageHeight")):
            continue
        origin = _http_url(raw.get("link"))
        host = domain_of(origin) or _clean(raw.get("source"))
        items.append(
            ResultItem(
                title=(_clean(raw.get("title")) or "未命名图片")[:120],
                url=original,
                snippet=host,
                source=host or engine,
                kind="picture",
                extra={
                    "thumbnail": thumb,
                    "original": original,
                    "origin": origin,
                    "width": raw.get("imageWidth") or 0,
                    "height": raw.get("imageHeight") or 0,
                    "engine": engine,
                },
            )
        )
        if len(items) >= page_size:
            break
    if not items:
        raise SourceError("Serper 图片没有返回结果")
    return items


async def search_brave_images(
    client: httpx.AsyncClient, settings: Settings, query: str, page_size: int = 12
) -> List[ResultItem]:
    """复用 Brave Search API Key 的稳定图片通道。"""
    if not settings.brave_ready:
        return []
    engine = "Brave 图片"
    data = await _get_json(
        client,
        engine,
        _u("api.search.brave.com", "/res/v1/images/search"),
        {"q": query, "count": min(max(page_size, 1), 20)},
        headers={
            "Accept": "application/json",
            "X-Subscription-Token": settings.brave_api_key.strip(),
        },
        timeout=settings.brave_timeout,
    )
    items: List[ResultItem] = []
    for raw in data.get("results") or []:
        if not isinstance(raw, dict):
            continue
        props = raw.get("properties") or {}
        thumb_obj = raw.get("thumbnail") or {}
        original = _http_url(props.get("url"))
        thumb = _http_url(thumb_obj.get("src")) or original
        if not original:
            continue
        if not _valid_dimensions(props.get("width"), props.get("height")):
            continue
        origin = _http_url(raw.get("url"))
        host = domain_of(origin) or _clean(raw.get("source"))
        items.append(
            ResultItem(
                title=(_clean(raw.get("title")) or "未命名图片")[:120],
                url=original,
                snippet=host,
                source=host or engine,
                kind="picture",
                extra={
                    "thumbnail": thumb,
                    "original": original,
                    "origin": origin,
                    "width": props.get("width") or 0,
                    "height": props.get("height") or 0,
                    "engine": engine,
                },
            )
        )
        if len(items) >= page_size:
            break
    if not items:
        raise SourceError("Brave 图片没有返回结果")
    return items


PictureJob = Tuple[str, Callable[[httpx.AsyncClient, str, int], Any]]


def active_picture_providers(settings: Settings) -> List[PictureJob]:
    """返回当前启用的图片检索通道（免 Key 源 + 已配置 API 源）。"""
    active: List[PictureJob] = [
        ("图片·百度", search_baidu),
        ("图片·360", search_360),
    ]
    if getattr(settings, "picture_wikimedia_enabled", True):
        active.append(("图片·Wikimedia", search_wikimedia))
    if settings.serper_ready:
        active.append(
            (
                "图片·Serper",
                lambda client, q, n: search_serper_images(client, settings, q, n),
            )
        )
    if settings.brave_ready:
        active.append(
            (
                "图片·Brave",
                lambda client, q, n: search_brave_images(client, settings, q, n),
            )
        )
    return active


async def search(
    client: httpx.AsyncClient,
    query: str,
    page_size: int = 12,
    settings: Optional[Settings] = None,
) -> List[ResultItem]:
    """多源并发，任一可用即返回；全失败才报错。"""
    if settings is not None:
        jobs = [fn(client, query, page_size) for _name, fn in active_picture_providers(settings)]
    else:
        jobs = [
            search_baidu(client, query, page_size),
            search_360(client, query, page_size),
        ]
    results = await asyncio.gather(*jobs, return_exceptions=True)
    merged: List[ResultItem] = []
    errors: List[str] = []
    for outcome in results:
        if isinstance(outcome, Exception):
            errors.append(str(outcome))
        else:
            merged.extend(outcome)
    if not merged:
        raise SourceError("；".join(errors) or "图片搜索没有结果")
    return merged[: page_size * 2]
