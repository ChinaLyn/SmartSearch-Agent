"""博查（Bocha）Web Search API：境内可直连的正规搜索接口。

为什么需要它：SearXNG 只能吃免费引擎（sogou / 360search），这些引擎
对高频请求会直接 302 到验证码页，一被限流整条链路就全空。博查是给 AI
应用做的搜索 API，境内直连、不需要代理，响应格式兼容 Bing Search API，
填一个 key 就能当第二路召回，SearXNG 挂了也不至于没有结果。

注册拿 key：https://open.bochaai.com   （有免费额度）

请求：
    POST https://api.bochaai.com/v1/web-search
    Authorization: Bearer <key>
    {"query": "...", "count": 10, "summary": true, "freshness": "noLimit"}

响应（Bing 兼容形态）：
    {"webPages": {"value": [{"name", "url", "snippet", "summary",
                             "siteName", "datePublished", ...}]}}
"""

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

from ..core.config import Settings
from ..core.models import ResultItem
from .base import SourceError, domain_of

FRESHNESS = {
    "day": "oneDay",
    "week": "oneWeek",
    "month": "oneMonth",
    "year": "oneYear",
}

# 鉴权/配额类错误重试无意义：记下冷却时间，这之后 10 分钟不再打网络，
# 否则每次搜索都要白等一发 403，还把日志刷满。
_COOLDOWN_UNTIL = 0.0
_COOLDOWN_SECONDS = 600.0


def _snapshot_path(
    settings: Settings, query: str, time_range: Optional[str]
) -> Optional[Path]:
    """博查也要能「录一次、反复重放」：否则免费引擎固定、付费源每跑一次换一批，
    改前改后的差异就分不清是代码还是上游抖动。文件名带 bocha- 前缀，
    避免和 searxng 的快照互相覆盖。"""
    base = (settings.recall_cache_dir or "").strip()
    if not base:
        return None
    key = hashlib.sha1(f"{query}|{time_range or ''}".encode("utf-8")).hexdigest()[:16]
    return Path(base) / f"bocha-{key}.json"


def _replay(path: Path) -> Optional[List[ResultItem]]:
    if not path.exists():
        return None
    try:
        rows = json.loads(path.read_text("utf-8"))
        items = [ResultItem(**row) for row in rows]
    except (OSError, ValueError, TypeError):
        return None
    return items or None


def _record(path: Path, items: List[ResultItem]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps([item.model_dump() for item in items], ensure_ascii=False), "utf-8"
        )
    except OSError:
        pass


def _in_cooldown() -> float:
    return max(0.0, _COOLDOWN_UNTIL - time.monotonic())


def _cool_down() -> None:
    global _COOLDOWN_UNTIL
    _COOLDOWN_UNTIL = time.monotonic() + _COOLDOWN_SECONDS


def _error_detail(resp: httpx.Response) -> str:
    """博查的错误体是 {"code","message"}，把 message 带出来比状态码有用。"""
    try:
        body = resp.json()
    except ValueError:
        return resp.text[:80]
    if isinstance(body, dict):
        return str(body.get("message") or body.get("code") or "")[:120]
    return ""


def _raise_for_status(resp: httpx.Response, action: str) -> None:
    """把「不是代码问题」的错误翻成人话，并对鉴权/额度类故障熔断。"""
    if resp.status_code == 401:
        _cool_down()
        raise SourceError(f"博查{action}返回 401：API Key 无效，检查 BOCHA_API_KEY 是否复制完整")
    if resp.status_code == 403:
        # 最常见的是「key 对但没额度」：得让报错直接指向去哪解决
        _cool_down()
        detail = _error_detail(resp)
        raise SourceError(
            f"博查{action}返回 403：账户额度不足或未开通套餐（{detail}）；"
            "去 https://open.bochaai.com 查看余额/领取试用额度"
        )
    if resp.status_code == 429:
        # 限流只是临时的，不熔断，下一轮还能用
        raise SourceError(f"博查{action}返回 429：请求频率超限")
    if resp.status_code >= 400:
        raise SourceError(f"博查{action}返回 {resp.status_code}：{resp.text[:160]}")


def _unwrap(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """兼容两种返回形态：顶层 webPages，或包一层 data。"""
    for node in (data, data.get("data") or {}):
        if not isinstance(node, dict):
            continue
        pages = node.get("webPages")
        if isinstance(pages, dict):
            value = pages.get("value")
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return []


async def search(
    client: httpx.AsyncClient,
    settings: Settings,
    query: str,
    page_size: Optional[int] = None,
    time_range: Optional[str] = None,
) -> List[ResultItem]:
    limit = page_size or settings.candidates_per_query

    cooling = _in_cooldown()
    if cooling > 0:
        raise SourceError(f"博查已暂停（鉴权/额度问题），{cooling:.0f} 秒后再试")

    snapshot = _snapshot_path(settings, query, time_range)
    if snapshot is not None:
        replayed = _replay(snapshot)
        if replayed:
            return replayed[:limit]

    payload = {
        "query": query,
        "count": min(limit, 50),
        "summary": True,
        "freshness": FRESHNESS.get(time_range or "", "noLimit"),
    }
    headers = {
        "Authorization": f"Bearer {settings.bocha_api_key.strip()}",
        "Content-Type": "application/json",
    }
    url = settings.bocha_base_url.rstrip("/") + "/web-search"

    try:
        resp = await client.post(
            url, json=payload, headers=headers, timeout=settings.bocha_timeout
        )
    except httpx.TimeoutException as exc:
        raise SourceError(f"博查搜索超时（{settings.bocha_timeout:.0f}s）") from exc
    except httpx.HTTPError as exc:
        raise SourceError(f"博查搜索请求失败：{exc}") from exc

    _raise_for_status(resp, "搜索")

    try:
        data = resp.json()
    except ValueError as exc:
        raise SourceError("博查未返回 JSON") from exc
    if not isinstance(data, dict):
        raise SourceError("博查返回结构异常")

    items: List[ResultItem] = []
    for raw in _unwrap(data)[:limit]:
        link = str(raw.get("url") or "").strip()
        if not link.startswith("http"):
            continue
        # summary 是模型整理过的长摘要，snippet 更短；优先给长的那份。
        # summary 带很多换行（分句排版），折成一行：既省 prompt token，也让前端不串行。
        text = str(raw.get("summary") or raw.get("snippet") or "").strip()
        text = re.sub(r"\s+", " ", text)
        items.append(
            ResultItem(
                title=(str(raw.get("name") or link))[:200],
                url=link,
                snippet=text[:400],
                source=str(raw.get("siteName") or "") or domain_of(link),
                kind="web",
                extra={
                    "engine": "bocha",
                    "published": str(raw.get("datePublished") or ""),
                },
            )
        )

    if not items:
        raise SourceError("博查没有返回结果")
    if snapshot is not None:
        _record(snapshot, items)
    return items


async def rerank(
    client: httpx.AsyncClient,
    settings: Settings,
    query: str,
    documents: List[str],
    model: str = "",
) -> List[Tuple[int, float]]:
    """用博查语义排序模型打分：返回 [(文档原索引, 0~1 相关性)]，按分降序。

    比「把 30 条塞进一个 prompt 让大模型打分」快一个数量级（实测 265ms vs 4000ms），
    而且分数来自专门训过的排序模型，不同查询之间可比。单次上限 50 条。

    模型名坑：文档里叫 bocha-semantic-reranker，但接口只认 `gte-rerank`，
    填别的会 404 Invalid rerank model。
    """
    if not settings.bocha_ready or not documents:
        return []

    cooling = _in_cooldown()
    if cooling > 0:
        raise SourceError(f"博查已暂停（鉴权/额度问题），{cooling:.0f} 秒后再试")

    docs = [str(text or "")[:1200] for text in documents[:50]]
    payload = {
        "model": model or settings.bocha_rerank_model,
        "query": query,
        "documents": docs,
        "top_n": len(docs),
        "return_documents": False,
    }
    headers = {
        "Authorization": f"Bearer {settings.bocha_api_key.strip()}",
        "Content-Type": "application/json",
    }
    url = settings.bocha_base_url.rstrip("/") + "/rerank"

    try:
        resp = await client.post(
            url, json=payload, headers=headers, timeout=settings.bocha_timeout
        )
    except httpx.TimeoutException as exc:
        raise SourceError(f"博查排序超时（{settings.bocha_timeout:.0f}s）") from exc
    except httpx.HTTPError as exc:
        raise SourceError(f"博查排序请求失败：{exc}") from exc

    _raise_for_status(resp, "排序")

    try:
        body = resp.json()
    except ValueError as exc:
        raise SourceError("博查排序未返回 JSON") from exc

    # 响应形如 {"data":{"results":[{"index":0,"relevance_score":0.91}]}}
    results = body.get("data", {}).get("results") if isinstance(body, dict) else None
    graded: List[Tuple[int, float]] = []
    for row in results or []:
        if not isinstance(row, dict):
            continue
        try:
            index = int(row.get("index"))
            score = float(row.get("relevance_score"))
        except (TypeError, ValueError):
            continue
        if 0 <= index < len(docs):
            graded.append((index, max(0.0, min(1.0, score))))
    return sorted(graded, key=lambda pair: -pair[1])