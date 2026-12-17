"""SearXNG 网页检索（JSON API）。

顺带做两层工程保护：

1. **全局节流**：sogou 对高频请求会直接 302 到验证码页，一旦被限流，
   整条链路的所有 query 都会拿到 0 条。与其让并发把上游打挂，
   不如在客户端排一下队——多花几百毫秒，换「一直能用」。
2. **召回快照（record & replay）**：设了 `RECALL_CACHE_DIR` 就把每次真实
   召回存成 fixture，下次同 query 直接读盘。这样换排序算法重跑测评时，
   对比的是同一天同一批数据，不再被「搜狗今天心情不好」左右结论。
"""

import asyncio
import hashlib
import json
import time
from pathlib import Path
from typing import List, Optional

import httpx

from ..core.config import Settings
from ..core.models import ResultItem
from .base import SourceError, domain_of

# 熔断：连续失败/空结果时主动停一会儿，而不是每次搜索都白打上游。
# 停了之后由编排层用博查兜底（step=failover），用户拿到的是降级结果而不是空页。
_COOLDOWN_UNTIL = 0.0
_COOLDOWN_SECONDS = 300.0
_ERROR_STREAK = 0
_ERROR_THRESHOLD = 2


def _in_cooldown() -> float:
    return max(0.0, _COOLDOWN_UNTIL - time.monotonic())


def _cool_down() -> None:
    global _COOLDOWN_UNTIL
    _COOLDOWN_UNTIL = time.monotonic() + _COOLDOWN_SECONDS


def _note(success: bool) -> None:
    global _ERROR_STREAK
    if success:
        _ERROR_STREAK = 0
        return
    _ERROR_STREAK += 1
    if _ERROR_STREAK >= _ERROR_THRESHOLD:
        _cool_down()


def state() -> dict:
    """给 /api/health 用的运行时状态：配置能连 ≠ 当下能用。"""
    left = _in_cooldown()
    return {
        "cooling_down": bool(left),
        "seconds_left": int(left),
        "error_streak": _ERROR_STREAK,
    }


VALID_TIME_RANGE = {"day", "week", "month", "year"}

_THROTTLE_LOCK = asyncio.Lock()
_LAST_CALL = 0.0


async def _throttle(min_interval: float) -> None:
    """保证两次 SearXNG 请求之间至少隔 min_interval 秒（全局，跨请求）。"""
    global _LAST_CALL
    if min_interval <= 0:
        return
    async with _THROTTLE_LOCK:
        wait = min_interval - (time.monotonic() - _LAST_CALL)
        if wait > 0:
            await asyncio.sleep(wait)
        _LAST_CALL = time.monotonic()


def _snapshot_path(settings: Settings, query: str, time_range: Optional[str]) -> Optional[Path]:
    """开了快照才返回路径；文件名用 query 摘要，避免中文/特殊字符问题。"""
    base = settings.recall_cache_dir.strip()
    if not base:
        return None
    key = hashlib.sha1(f"{query}|{time_range or ''}".encode("utf-8")).hexdigest()[:16]
    return Path(base) / f"{key}.json"


def _replay(path: Path) -> Optional[List[ResultItem]]:
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return [ResultItem(**item) for item in raw.get("items") or []]
    except (ValueError, TypeError, OSError):
        # 快照坏了就当没有：宁可打上游，不要直接报错
        return None


def _record(path: Path, query: str, time_range: Optional[str], items: List[ResultItem]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "query": query,
            "time_range": time_range or "",
            "items": [item.model_dump() for item in items],
        }
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


async def _search_once(
    client: httpx.AsyncClient,
    settings: Settings,
    query: str,
    page_size: Optional[int] = None,
    time_range: Optional[str] = None,
    site: Optional[str] = None,
) -> List[ResultItem]:
    limit = page_size or settings.candidates_per_query
    q = query.strip()
    if site:
        q = f"{q} site:{site}"

    params = {
        "q": q,
        "format": "json",
        "language": settings.searxng_language,
        "safesearch": 1,
        "pageno": 1,
    }
    if time_range in VALID_TIME_RANGE:
        params["time_range"] = time_range

    snapshot = _snapshot_path(settings, q, time_range)
    if snapshot is not None:
        replayed = _replay(snapshot)
        if replayed:
            return replayed[:limit]

    waiting = _in_cooldown()
    if waiting:
        raise SourceError(f"SearXNG 连续失败，已暂停 {int(waiting)} 秒（避免继续白打上游）")

    await _throttle(settings.searxng_min_interval)

    url = settings.searxng_url.rstrip("/") + "/search"
    try:
        resp = await client.get(url, params=params, timeout=settings.searxng_timeout)
    except httpx.TimeoutException as exc:
        raise SourceError(
            f"SearXNG 响应超时（{settings.searxng_timeout:.0f}s），请确认容器已启动"
        ) from exc
    except httpx.HTTPError as exc:
        raise SourceError(f"无法连接 SearXNG（{settings.searxng_url}）：{exc}") from exc

    if resp.status_code == 403:
        raise SourceError(
            "SearXNG 返回 403：请检查 searxng/settings.yml 中 limiter 为 false，"
            "且 search.formats 包含 json"
        )
    if resp.status_code >= 400:
        raise SourceError(f"SearXNG 返回 {resp.status_code}：{resp.text[:200]}")

    try:
        data = resp.json()
    except ValueError as exc:
        raise SourceError(
            "SearXNG 未返回 JSON：请在 searxng/settings.yml 的 search.formats 中加入 json，"
            "然后 docker compose restart"
        ) from exc

    items: List[ResultItem] = []
    for raw in (data.get("results") or [])[:limit]:
        link = (raw.get("url") or "").strip()
        if not link.startswith("http"):
            continue
        items.append(
            ResultItem(
                title=(raw.get("title") or link)[:200],
                url=link,
                snippet=(raw.get("content") or "").strip()[:400],
                source=domain_of(link),
                kind="web",
                extra={
                    "engine": raw.get("engine") or "",
                    "published": raw.get("publishedDate") or "",
                },
            )
        )

    if not items:
        unresponsive = data.get("unresponsive_engines") or []
        hint = f"（无响应引擎：{unresponsive}）" if unresponsive else ""
        raise SourceError(f"SearXNG 没有返回任何结果{hint}")

    # 只记成功的召回：空结果往往是反爬拦截，存下来会把脏数据带进以后的测评
    if snapshot is not None:
        _record(snapshot, q, time_range, items)
    return items


async def search(
    client: httpx.AsyncClient,
    settings: Settings,
    query: str,
    page_size: Optional[int] = None,
    time_range: Optional[str] = None,
    site: Optional[str] = None,
) -> List[ResultItem]:
    """对外的搜索入口：只多做一件事——按成功/失败维护熔断计数。"""
    try:
        items = await _search_once(
            client, settings, query, page_size, time_range, site
        )
    except SourceError:
        _note(False)
        raise
    except Exception:  # noqa: BLE001 - 计数后原样抛出，不影响调用方的错误处理
        _note(False)
        raise
    _note(True)
    return items