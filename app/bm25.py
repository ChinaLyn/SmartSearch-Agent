"""BM25：给 RRF 补一路「内容相关性」通道（对应讲义 3.3 / 博查架构的 BM25 格）。

RRF 只看名次，不看内容：搜狗把一条讲别的框架的文章排在前面，融合分照样高。
BM25 用词频与逆文档频率重新算一遍相关性，作为独立通道再进 RRF，于是
「标题里真出现了 REQUIRES_NEW」的结果会多拿一份分。

为什么自己写而不引 rank_bm25 / jieba：

- 依赖越少越好部署，BM25 本身就是二十行公式；
- 中文不分词也能用：按 **bigram** 切（「响应式」→ 响应/应式），
  对术语、报错码、版本号这类查询的召回反而更稳，也不需要维护词典。

只在**本次召回的结果集**内算（几十条），不建索引、不落盘，
所以它改善的是排序，不是召回 —— 真正的召回覆盖还得靠检索源本身。
"""

import math
import re
from collections import Counter
from typing import List, Sequence

from .models import ResultItem

K1 = 1.5  # 词频饱和系数
B = 0.75  # 文档长度归一化强度

_LATIN = re.compile(r"[a-z0-9_]+")
_CJK = re.compile(r"[\u4e00-\u9fff]+")


def tokenize(text: str) -> List[str]:
    """英文按词、中文按 bigram 切，不做停用词表（idf 会自动压低虚词权重）。"""
    lowered = (text or "").lower()
    tokens = _LATIN.findall(lowered)
    for run in _CJK.findall(lowered):
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i : i + 2] for i in range(len(run) - 1))
    return tokens


def scores(query: str, docs: Sequence[Sequence[str]]) -> List[float]:
    total = len(docs)
    if total == 0:
        return []
    avg_len = sum(len(doc) for doc in docs) / total or 1.0

    freq_of: dict = Counter()
    for doc in docs:
        for term in set(doc):
            freq_of[term] += 1

    # 加 1 再取对数，保证 idf 恒为正：否则高频词会给出负分，把结果往后推
    idf = {
        term: math.log(1 + (total - df + 0.5) / (df + 0.5))
        for term, df in freq_of.items()
    }

    terms = set(tokenize(query))
    out: List[float] = []
    for doc in docs:
        tf = Counter(doc)
        length = len(doc) or 1
        score = 0.0
        for term in terms:
            count = tf.get(term)
            if not count:
                continue
            norm = count + K1 * (1 - B + B * length / avg_len)
            score += idf.get(term, 0.0) * count * (K1 + 1) / norm
        out.append(round(score, 6))
    return out


def rank(query: str, items: List[ResultItem], limit: int = 0) -> List[ResultItem]:
    """按 BM25 降序返回候选；分数全为 0 时返回空列表，避免污染融合。"""
    pool = [item for item in items if item.kind != "picture"]
    if len(pool) < 2 or not query.strip():
        return []

    docs = [tokenize(f"{item.title} {item.snippet or ''}") for item in pool]
    graded = scores(query, docs)

    ranked = [item for value, item in sorted(zip(graded, pool), key=lambda p: -p[0]) if value > 0]
    if limit:
        return ranked[:limit]
    return ranked