"""RRF 多路融合（RRF / RAG-Fusion）。

    RRF(d) = Σ_i  w_i / (k + rank_i(d))

和「按 URL 去重、保留最先出现的那条」的区别：
一条结果被越多通道召回、且每条通道里排得越靠前，融合分越高。
k 默认 60（经验值，防止低名次权重过高）。

这里的「通道」既可以是每个改写后的 query，也可以是每个独立数据源
（站内文章 / 用户 / 图片），甚至可以给不同通道不同权重。
"""

from dataclasses import dataclass, field
import re
from typing import Dict, List, Sequence, Tuple

from ..core.models import ResultItem
from ..sources import dedupe_key

DEFAULT_K = 60

# 标题归一化后短于这个长度就不当指纹用：
# 「Spring Boot 教程」这类通用标题会把不同文章误合并。
_TITLE_MIN_LEN = 10
_TIER_RANK = {"official": 5, "reference": 4, "repo": 3, "community": 2, "farm": 1, "unknown": 0}
_SITE_SUFFIX = re.compile(
    r"[-_|｜—–]\s*(csdn|简书|知乎|博客园|51cto|掘金|思否|segmentfault|腾讯云|阿里云).*$",
    re.IGNORECASE,
)


@dataclass
class Channel:
    """一路召回结果。name 会显示在前端（如 "Q2"/"站内文章"）。"""

    name: str
    items: Sequence[ResultItem]
    weight: float = 1.0


@dataclass
class _Slot:
    item: ResultItem
    seq: int
    score: float = 0.0
    best_rank: int = 10_000
    hits: List[str] = field(default_factory=list)


def _title_key(item: ResultItem) -> str:
    """转载识别：同一篇文章常被搬到不同域名、带不同的站点后缀。

    只归一化标题（去站点后缀、去括号补充、去标点）不够稳，
    所以要求归一化后至少 10 个字才启用；否则仍按 URL 去重，宁可漏合并也不误合并。
    """
    if item.kind != "web" or not item.title:
        return ""
    text = item.title.lower()
    text = _SITE_SUFFIX.sub("", text)
    text = re.sub(r"[（(【\[].*?[)）】\]]", "", text)
    text = re.sub(r"[^\u4e00-\u9fff a-z0-9]+", "", text).strip()
    return f"t:{text}" if len(text) >= _TITLE_MIN_LEN else ""


def _key(item: ResultItem, use_title: bool = True) -> str:
    if use_title:
        title_key = _title_key(item)
        if title_key:
            return title_key
    return dedupe_key(item.url) if item.url else f"{item.kind}:{item.title}"


def fuse(
    channels: List[Channel], k: int = DEFAULT_K, use_title_dedupe: bool = True
) -> List[ResultItem]:
    """按 RRF 融合，返回按融合分降序的结果（原地写入 fused / hits 字段）。"""
    slots: Dict[str, _Slot] = {}

    for channel in channels:
        if channel.weight <= 0 or not channel.items:
            continue
        for rank, item in enumerate(channel.items, start=1):
            key = _key(item, use_title_dedupe)
            slot = slots.get(key)
            if slot is None:
                slot = _Slot(item=item, seq=len(slots))
                slots[key] = slot
            elif _TIER_RANK.get(item.tier, 0) > _TIER_RANK.get(slot.item.tier, 0):
                # 同一篇被转载到多个站时，代表条以来源等级更高的那份为准，
                # 否则官方文档会输给先出现的 CSDN 转载；同时把旧代表条自身及其已累计的转载数迁移过来
                prev = slot.item
                carried = int(prev.extra.get("reprints", 0))
                if prev.url and prev.url != item.url:
                    carried += 1
                slot.item = item
                if carried:
                    slot.item.extra["reprints"] = int(slot.item.extra.get("reprints", 0)) + carried
            slot.score += channel.weight / (k + rank)
            slot.best_rank = min(slot.best_rank, rank)
            if channel.name not in slot.hits:
                slot.hits.append(channel.name)
            # 同一篇被转载到别的域名时记一笔，前端能显示「另有 N 处转载」
            if item.url and item.url != slot.item.url:
                slot.item.extra["reprints"] = int(slot.item.extra.get("reprints", 0)) + 1

    ordered = sorted(
        slots.values(), key=lambda s: (-round(s.score, 6), s.best_rank, s.seq)
    )
    for slot in ordered:
        slot.item.fused = round(slot.score, 6)
        slot.item.hits = slot.hits
    return [slot.item for slot in ordered]


def relative_scores(items: List[ResultItem]) -> List[float]:
    """把融合分压到 0~1，仅用于前端进度条；排序仍以原始融合分为准。"""
    top = max((item.fused for item in items), default=0.0)
    if top <= 0:
        return [0.0 for _ in items]
    return [round(item.fused / top, 4) for item in items]


def channel_stats(channels: List[Channel]) -> List[Tuple[str, int]]:
    """每路召回的原始条数，用于 trace 与前端展示「谁贡献了什么」。"""
    return [(channel.name, len(channel.items)) for channel in channels]