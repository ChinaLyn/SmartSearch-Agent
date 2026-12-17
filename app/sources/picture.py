"""图片检索：百度图片 + 360 图片（公开 JSON 接口，无需 key）。

为什么不走 SearXNG：它的 sogou images 引擎靠
`window.__INITIAL_STATE__` 正则取数，搜狗改版后这个变量里只剩路由信息、
不含搜索结果，只能拿到 0 条。直连两家的 JSON 接口更稳，也不用为了搜图
单独维护一份引擎配置。

字段取舍：
- 百度 `objURL` / `fromURL` 是加密串（形如 `ippr_z2C$...`），不是可访问的
  链接，必须校验 http 前缀，否则会变成相对路径打到本地后端；
- 原图用 `hoverURL` / `middleURL`；
- `url` 存**原图地址**（每张图唯一）：一篇文章里往往有好几张图，
  用来源页当前会互相当成重复项被 RRF 合并掉；来源页放 `extra.origin`，
  只用于展示与 tooltip。
"""

import asyncio
from typing import Any, Dict, List, Optional

import httpx

from ..core.models import ResultItem
from .base import SourceError, domain_of

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"
)

BAIDU_ENDPOINT = "https://image.baidu.com/search/acjson"
SO360_ENDPOINT = "https://image.so.com/j"


def _clean(text: Any) -> str:
    """百度标题里带 <strong> 高亮标签，直接塞给前端会变成字符串。"""
    return (
        str(text or "")
        .replace("<strong>", "")
        .replace("</strong>", "")
        .replace("&nbsp;", " ")
        .strip()
    )


def _http_url(text: Any) -> str:
    """只认绝对 http(s) 链接。

    百度会把来源页编码成 `ippr_z2C$qAzdH3F...` 这类串，直接当前端 href
    用会被浏览器解析成 `http://127.0.0.1:8102/ippr_...`，点开是后端 404。
    """
    value = _clean(text)
    return value if value.startswith(("http://", "https://")) else ""


async def _get_json(
    client: httpx.AsyncClient,
    url: str,
    params: Dict[str, Any],
    referer: str,
    timeout: float = 12.0,
) -> Dict[str, Any]:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Referer": referer,
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    try:
        resp = await client.get(url, params=params, headers=headers, timeout=timeout)
    except httpx.TimeoutException as exc:
        raise SourceError("图片接口超时") from exc
    except httpx.HTTPError as exc:
        raise SourceError(f"图片接口请求失败：{exc}") from exc

    if resp.status_code >= 400:
        raise SourceError(f"图片接口返回 {resp.status_code}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise SourceError("图片接口未返回 JSON（可能被反爬拦截）") from exc
    if not isinstance(data, dict):
        raise SourceError("图片接口返回结构异常")
    return data


def _baidu_item(raw: Dict[str, Any]) -> Optional[ResultItem]:
    thumb = _http_url(raw.get("thumbURL") or raw.get("middleURL"))
    original = _http_url(raw.get("hoverURL") or raw.get("middleURL")) or thumb
    if not thumb and not original:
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


async def search_baidu(
    client: httpx.AsyncClient, query: str, page_size: int = 12
) -> List[ResultItem]:
    data = await _get_json(
        client,
        BAIDU_ENDPOINT,
        {
            "tn": "resultjson_com",
            "ipn": "rj",
            "word": query,
            "pn": 0,
            "rn": page_size,
            "ie": "utf-8",
            "oe": "utf-8",
        },
        referer="https://image.baidu.com/",
    )
    items: List[ResultItem] = []
    # data 数组末尾常有一个空对象，过滤掉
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
    data = await _get_json(
        client,
        SO360_ENDPOINT,
        {"q": query, "src": "srp", "sn": 0, "pn": page_size},
        referer="https://image.so.com/",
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


async def search(
    client: httpx.AsyncClient, query: str, page_size: int = 12
) -> List[ResultItem]:
    """两源并发，任一可用即返回；都失败才报错。

    orchestrator 平时是分别调 search_baidu / search_360 的（这样 RRF 能看出
    「两张图被两个引擎同时命中」），这个函数留给只想拿一份结果的调用方。
    """
    results = await asyncio.gather(
        search_baidu(client, query, page_size),
        search_360(client, query, page_size),
        return_exceptions=True,
    )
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