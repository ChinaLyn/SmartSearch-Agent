"""引用体检：编号合法只是第一层，证据是否成立是第二层。

实测里最典型的两种「看起来可核查」：

1. 一句话挂着 [4][7][8] 三个角标，点开发现是同一篇文章被转到三个站，
   看似三方印证，其实只有一份证据；
2. 句子写「官方推荐」，引用却全是二手博客在转述「官方推荐」，
   真正的一手依据（官方文档）压根不在候选里。

这两件事 `check_citations` 都发现不了 —— 它只管编号存不存在。
所以这里用纯规则把证据链摊开：

- 用摘要的字符片段重合度识别转载/翻译，把同源引用合并计数；
- 用词表识别「声称官方」的句子，看它引的到底是不是官方；
- 逐句统计引用等级，给整段速览一个 weak / mixed / solid。

不增加一次模型调用，也不会因为模型「觉得自己引对了」而漏判。
"""

import re
from typing import Any, Dict, List, Set, Tuple

from ..core.models import ResultItem
from .authority import domain_of

CITE_RE = re.compile(r"\[(\d{1,2})\]")
# 按句号/分号/换行切句，句读符号留在句尾，展示时不用再补
_SENTENCE_RE = re.compile(r"[^。！？；\n]+[。！？；\n]?")

# 出现这些词，说明这句话在下「权威结论」，得拿一手来源兜住
_OFFICIAL_WORDS = ("官方", "权威", "规范", "RFC", "W3C", "IEEE", "ISO")
# 「非官方」「不是官方」是反向表述，不能算「声称官方」
_NEGATIONS = ("非官方", "不是官方", "并非官方", "官方并未", "官方没有")

# 机构名 → 官方发布域名。
# 用于核对「这句话说的事，是不是引用方自己的」：句子写「央行公布 LPR」，
# 引用却是地方站转载的新闻稿——域名分级看不出问题，这一层能。
_ENTITY_RULES: List[Tuple[Tuple[str, ...], Tuple[str, ...]]] = (
    (("中国人民银行", "央行", "PBoC"), ("pbc.gov.cn",)),
    (("国家统计局", "统计局"), ("stats.gov.cn",)),
    (("中国证监会", "证监会"), ("csrc.gov.cn",)),
    (("金融监管总局",), ("nfra.gov.cn",)),
    (("国家外汇管理局", "外汇局"), ("safe.gov.cn",)),
    (("财政部",), ("mof.gov.cn",)),
    (("美国财政部", "U.S. Treasury"), ("treasury.gov",)),
    (("国家发展改革委", "发改委"), ("ndrc.gov.cn",)),
    (("工业和信息化部", "工信部"), ("miit.gov.cn",)),
    (("上海证券交易所", "上交所"), ("sse.com.cn",)),
    (("深圳证券交易所", "深交所"), ("szse.cn",)),
    (("北京证券交易所", "北交所"), ("bse.cn",)),
    (("香港交易所", "港交所"), ("hkex.com.hk", "hkexnews.hk")),
    (("巨潮资讯", "巨潮"), ("cninfo.com.cn",)),
    (("美联储", "Federal Reserve"), ("federalreserve.gov",)),
    (("欧洲央行",), ("ecb.europa.eu",)),
    (("美国证监会", "SEC"), ("sec.gov",)),
    (("国际货币基金组织", "IMF"), ("imf.org",)),
    (("世界银行",), ("worldbank.org",)),
    (("世卫组织", "世界卫生组织", "WHO"), ("who.int",)),
    (("联合国",), ("un.org",)),
    (("W3C",), ("w3.org",)),
    (("IETF",), ("ietf.org",)),
    (("电气电子工程师学会", "IEEE"), ("ieee.org",)),
    (("国家卫健委", "国家卫生健康委员会"), ("nhc.gov.cn",)),
    (("国家药监局", "国家药品监督管理局"), ("nmpa.gov.cn",)),
    (("教育部",), ("moe.gov.cn",)),
    (("最高人民法院",), ("court.gov.cn",)),
    (("OpenAI",), ("openai.com",)),
    (("Anthropic",), ("anthropic.com",)),
    (("PyTorch",), ("pytorch.org",)),
    (("Hugging Face", "HuggingFace"), ("huggingface.co",)),
    (("阿里云",), ("aliyun.com",)),
    (("腾讯云",), ("cloud.tencent.com",)),
)

# 一手来源：官方站 / 规范文档 / 代码仓库
PRIMARY_TIERS = ("official", "reference", "repo")

_SHINGLE = 10
# 两段摘要的字符片段重合超过这个比例，就当同一份证据（转载/翻译）
_OVERLAP = 0.45
# 改写洗稿补充判定：字符 2-gram 重合度（用于捕获换词微调的同源改写）
_BIGRAM_OVERLAP = 0.62
# 摘要太短时重合度没有意义，双方都得有足够多的片段才比较
_MIN_SHINGLES = 15
_MIN_BIGRAMS = 20


def _norm(text: str) -> str:
    return re.sub(r"[^\u4e00-\u9fff a-z0-9]+", "", (text or "").lower())


def _shingles(text: str) -> Set[str]:
    clean = _norm(text)
    if len(clean) < _SHINGLE:
        return {clean} if clean else set()
    return {clean[i : i + _SHINGLE] for i in range(len(clean) - _SHINGLE + 1)}


def _bigrams(text: str) -> Set[str]:
    clean = re.sub(r"\s+", "", _norm(text))
    if len(clean) < 2:
        return set()
    return {clean[i : i + 2] for i in range(len(clean) - 1)}


def _overlap(left: Set[str], right: Set[str], min_size: int = _MIN_SHINGLES) -> float:
    """用较短一方做分母：转载常常只截取原文一段，用并集会低估重合度。"""
    if len(left) < min_size or len(right) < min_size:
        return 0.0
    return len(left & right) / min(len(left), len(right))


def _sentences(text: str) -> List[str]:
    return [piece.strip() for piece in _SENTENCE_RE.findall(text or "") if piece.strip()]


def _reprint_pairs(refs: Dict[int, ResultItem]) -> List[Tuple[int, int]]:
    """找出内容互为转载或轻度改写的引用编号对。"""
    prints = {
        number: _shingles(item.snippet or item.title or "")
        for number, item in refs.items()
    }
    bigrams = {
        number: _bigrams(item.snippet or item.title or "")
        for number, item in refs.items()
    }
    pairs: List[Tuple[int, int]] = []
    numbers = sorted(refs)
    for offset, left in enumerate(numbers):
        for right in numbers[offset + 1 :]:
            if (
                _overlap(prints[left], prints[right]) >= _OVERLAP
                or _overlap(bigrams[left], bigrams[right], min_size=_MIN_BIGRAMS) >= _BIGRAM_OVERLAP
            ):
                pairs.append((left, right))
    return pairs


def _source_groups(
    refs: Dict[int, ResultItem], used: Set[int]
) -> List[Set[int]]:
    """把互为转载的引用并成一组，每组算一个独立来源。

    不能用「引用数 - 转载对数」算来源：7 条互转会产生 C(7,2)=21 对，
    减出负数。实测里就出现过「6 处引用指向 0 个独立来源」的荒唐结论。
    """
    parent = {n: n for n in used}

    def find(n: int) -> int:
        while parent[n] != n:
            parent[n] = parent[parent[n]]
            n = parent[n]
        return n

    for left, right in _reprint_pairs({n: refs[n] for n in used}):
        root_left, root_right = find(left), find(right)
        if root_left != root_right:
            parent[root_left] = root_right

    groups: Dict[int, Set[int]] = {}
    for n in used:
        groups.setdefault(find(n), set()).add(n)
    return list(groups.values())


_ASCII_ALIAS = re.compile(r"^[A-Za-z][A-Za-z .&]*$")


def _mentions(sentence: str, alias: str) -> bool:
    """英文缩写按词边界匹配，否则「SEC」会把「SECTION」也算成证监会。"""
    if not _ASCII_ALIAS.match(alias):
        return alias in sentence
    return (
        re.search(rf"(?<![A-Za-z]){re.escape(alias)}(?![A-Za-z])", sentence) is not None
    )


def _entity_mismatch(
    sentence: str, refs: Dict[int, ResultItem]
) -> List[Tuple[str, str]]:
    """句子提到的机构，和引用里的域名对不上时返回 [(机构名, 应引的域名)]。

    只在这句话有引用时调用：没引用的问题已经由「没有有效引用」统一说明，
    不必再逐句报一遍。一句话可能同时提到多个机构，所以返回列表。
    """
    hosts = [domain_of(item.url) for item in refs.values()]
    # 长名优先并扣掉已匹配的部分，避免「美国财政部」被「财政部」二次命中
    rules = sorted(_ENTITY_RULES, key=lambda rule: -max(len(a) for a in rule[0]))
    rest = sentence
    missing: List[Tuple[str, str]] = []
    for aliases, wanted in rules:
        name = next(
            (a for a in sorted(aliases, key=len, reverse=True) if _mentions(rest, a)), ""
        )
        if not name:
            continue
        rest = re.sub(re.escape(name), ", " if name.isascii() else "", rest)
        if any(h == w or h.endswith("." + w) for h in hosts for w in wanted):
            continue
        missing.append((name, wanted[0]))
    return missing


def audit(
    summary: str, items: List[ResultItem], valid: Set[int]
) -> Dict[str, Any]:
    """对速览做一次证据体检。返回给前端展示的结构化结果。"""
    refs: Dict[int, ResultItem] = {}
    for item in items:
        number = int(getattr(item, "ref", 0) or 0)
        if number and number in valid:
            refs[number] = item

    empty = {
        "refs_used": 0,
        "refs_primary": 0,
        "sources": 0,
        "reprints": 0,
        "official_claims": [],
        "entity_claims": [],
        "level": "none",
        "note": "",
    }
    if not summary or not refs:
        return empty

    used: Set[int] = set()
    official_claims: List[str] = []
    entity_claims: List[Dict[str, str]] = []
    for sentence in _sentences(summary):
        numbers = [int(n) for n in CITE_RE.findall(sentence) if int(n) in refs]
        if not numbers:
            continue
        used.update(numbers)
        # 这句话在下权威结论，却没有任何一个引用落在官方/规范/仓库
        if any(word in sentence for word in _OFFICIAL_WORDS) and not any(
            word in sentence for word in _NEGATIONS
        ):
            tiers = {refs[n].tier for n in numbers}
            if not tiers & set(PRIMARY_TIERS):
                official_claims.append(sentence[:70])
        # 断言主体核对：说的是「央行/统计局」，引用里就得有它们自己的站
        for name, expect in _entity_mismatch(
            sentence, {n: refs[n] for n in numbers}
        ):
            entity_claims.append(
                {"sentence": sentence[:70], "entity": name, "expect": expect}
            )

    if not used:
        return dict(empty, note="速览没有有效引用，结论请以结果页为准", level="none")

    primary = [n for n in used if refs[n].tier in PRIMARY_TIERS]
    # 互为转载的引用算同一份证据，组数才是「独立来源」数
    sources = len(_source_groups(refs, used))
    dup = len(used) - sources

    if not primary or official_claims or entity_claims:
        level = "weak"
    elif len(primary) * 2 >= len(used):
        level = "solid"
    else:
        level = "mixed"

    parts = [f"{len(used)} 处引用指向 {sources} 个独立来源"]
    parts.append(f"其中 {len(primary)} 处为一手" if primary else "没有一手来源")
    if dup:
        parts.append(f"{dup} 处是转载/翻译，不构成独立印证")
    if official_claims:
        parts.append(f"{len(official_claims)} 句声称官方但未引用官方来源")
    if entity_claims:
        names = "、".join(sorted({c["entity"] for c in entity_claims}))
        count = len({c["sentence"] for c in entity_claims})
        parts.append(f"{count} 句提到{names}但未引用其官方发布")

    return {
        "refs_used": len(used),
        "refs_primary": len(primary),
        "sources": sources,
        "reprints": dup,
        "official_claims": official_claims,
        "entity_claims": entity_claims,
        "semantic_warnings": [],
        "level": level,
        "note": "；".join(parts),
    }


_RISK_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:%|％|亿|万|倍|ms|s|秒|年|月|日|元|美元|GB|MB)")


def extract_high_risk_sentences(
    summary: str, valid: Set[int], max_items: int = 3
) -> List[Tuple[str, List[int]]]:
    """筛选含数字/百分比/日期/官方声称且带有效引用的高风险断言句。"""
    picked: List[Tuple[str, List[int]]] = []
    for sentence in _sentences(summary):
        nums = [int(n) for n in CITE_RE.findall(sentence) if int(n) in valid]
        if not nums:
            continue
        is_risky = bool(_RISK_NUMBER_RE.search(sentence)) or any(
            w in sentence for w in _OFFICIAL_WORDS
        )
        if is_risky:
            picked.append((sentence, sorted(set(nums))))
        if len(picked) >= max_items:
            break
    return picked


async def verify_claims_llm(
    llm,
    summary: str,
    items: List[ResultItem],
    valid: Set[int],
    audit_report: Dict[str, Any],
) -> Dict[str, Any]:
    """可选的轻量语义忠实度核验：仅抽检高风险断言句是否被对应引文真实支持。"""
    if not llm or not getattr(llm, "ready", False) or not summary:
        return audit_report
    risky = extract_high_risk_sentences(summary, valid)
    if not risky:
        return audit_report

    refs = {
        int(getattr(item, "ref", 0) or 0): item
        for item in items
        if int(getattr(item, "ref", 0) or 0) in valid
    }
    blocks: List[str] = []
    for idx, (sentence, nums) in enumerate(risky, start=1):
        evidences = []
        for n in nums:
            item = refs.get(n)
            if not item:
                continue
            body = str(item.extra.get("full_text") or item.snippet or item.title or "")[:360]
            evidences.append(f"[{n}] {item.title[:60]}: {body}")
        blocks.append(f"#{idx} 断言：{sentence}\n引文：\n" + "\n".join(evidences))

    system = (
        "你是严谨的事实核查员。判断每条断言是否被其标注的引文内容支持。"
        "只输出 JSON：{\"issues\":[{\"index\":1,\"reason\":\"与引文矛盾或引文未提及\"}]}；"
        "全部支持则输出 {\"issues\":[]}。"
    )
    try:
        data = await llm.chat_json(system, "\n\n".join(blocks), max_tokens=260)
    except Exception:  # noqa: BLE001 - 核验失败只降级跳过，不影响主链路
        return audit_report

    issues = data.get("issues") if isinstance(data, dict) else None
    if not isinstance(issues, list) or not issues:
        return audit_report

    warnings: List[Dict[str, str]] = []
    for entry in issues:
        if not isinstance(entry, dict):
            continue
        idx = int(entry.get("index") or 0)
        reason = str(entry.get("reason") or "").strip()[:80]
        if 1 <= idx <= len(risky) and reason:
            warnings.append({"sentence": risky[idx - 1][0][:70], "reason": reason})
    if not warnings:
        return audit_report

    updated = dict(audit_report)
    updated["semantic_warnings"] = warnings
    updated["level"] = "weak"
    note = str(updated.get("note") or "")
    extra = f"{len(warnings)} 句与所引原文存在语义偏差或未获支持"
    updated["note"] = f"{note}；{extra}" if note else extra
    return updated
