"""③ 融合：把已累积的多路通道和 BM25 通道交给 RRF 融合。

- 融合本身是 pipeline/fusion.py 里的纯函数，这里只负责组装输入与记 trace span；
- BM25 是额外一路通道，只对网页生效（图片有独立通道），也不写回 channels，
  避免补检时重复计分。
"""

from typing import Any, Dict, List

from ...core.config import Settings
from ...core.models import ResultItem
from ...observability.trace import Trace
from ...pipeline import bm25
from ...pipeline.fusion import Channel, fuse


def fuse_round(
    settings: Settings, query: str, channels: List[Channel], trace: Trace
) -> List[ResultItem]:
    """在全部已累积通道上做 RRF（含 BM25 通道），返回按融合分排序的候选。"""
    # BM25 作为额外一路通道再进融合：RRF 只管名次，这一路补内容相关性。
    # 只对网页生效（图片有独立通道），也不写回 channels，避免补检时重复计分。
    fuse_input = list(channels)
    if settings.bm25_enabled:
        web_items = [item for channel in channels for item in channel.items]
        graded = bm25.rank(query, web_items)
        if graded:
            fuse_input.append(
                Channel(name="BM25", items=graded, weight=settings.bm25_weight)
            )

    with trace.span("fuse", kind="fusion") as span:
        fused = fuse(fuse_input, settings.rrf_k, settings.title_dedupe)
        span.meta.update(channels=len(fuse_input), items=len(fused))
    return fused


def partial_payload(items: List[ResultItem], counts: Dict[str, int]) -> Dict[str, Any]:
    """召回阶段的预览：只给标题和融合分，不含 AI 评分。"""
    head = [item for item in items[:12]]
    return {
        "counts": counts,
        "candidates": len(items),
        "results": [item.model_dump(exclude={"reason"}) for item in head],
    }
