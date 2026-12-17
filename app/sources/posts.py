"""站内文章检索（可选）：直接走 Elasticsearch REST，不引 SDK。

对应旧项目 PostDataSource + PostService.searchFromEs，索引结构与
sql/post_es_mapping.json 一致（title / content / tags / isDelete）。
"""

from typing import List

import httpx

from ..core.config import Settings
from ..core.models import ResultItem
from .base import SourceError


async def search(
    client: httpx.AsyncClient, settings: Settings, query: str, size: int = 6
) -> List[ResultItem]:
    if not settings.es_ready:
        raise SourceError("未配置 ES_URL")

    body = {
        "size": size,
        "query": {
            "bool": {
                "must": [
                    {
                        "multi_match": {
                            "query": query,
                            "fields": ["title^3", "content", "tags"],
                        }
                    }
                ],
                # 旧项目 mapping 里 isDelete 是 keyword，用字符串匹配
                "filter": [{"term": {"isDelete": "0"}}],
            }
        },
    }
    url = f"{settings.es_url.rstrip('/')}/{settings.es_post_index}/_search"
    auth = (settings.es_user, settings.es_password) if settings.es_user else None

    try:
        resp = await client.post(url, json=body, auth=auth, timeout=10)
    except httpx.HTTPError as exc:
        raise SourceError(f"连接 Elasticsearch 失败：{exc}") from exc

    if resp.status_code == 401:
        raise SourceError("Elasticsearch 认证失败，请检查 ES_USER / ES_PASSWORD")
    if resp.status_code >= 400:
        raise SourceError(f"Elasticsearch 返回 {resp.status_code}：{resp.text[:200]}")

    hits = ((resp.json().get("hits") or {}).get("hits")) or []
    items: List[ResultItem] = []
    for hit in hits:
        source = hit.get("_source") or {}
        title = (source.get("title") or "").strip()
        content = (source.get("content") or "").strip()
        if not title and not content:
            continue
        tags = source.get("tags")
        if isinstance(tags, list):
            tags = "、".join(str(tag) for tag in tags[:3])
        items.append(
            ResultItem(
                title=title or content[:40],
                url="",
                snippet=content[:200],
                source="站内文章",
                kind="post",
                extra={"id": hit.get("_id"), "tags": tags or ""},
            )
        )
    return items