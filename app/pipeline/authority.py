"""来源分级：判断一条结果是不是「一手资料」，并统计整批结果的成色。

为什么需要它
------------
大模型给的 0~100 分把两件事揉在了一起：内容相不相关、来源可不可信。
75 分既可能是「权威文档但写得简略」，也可能是「复读机但关键词全中」，用户看不出来，
我们也没法单独调。所以把「来源等级」拆成一个显式的、可统计、可调的量。

三档用途
--------
1. 给用户：这批结果里有没有一手来源（`summarize()` 的 `label`）；
2. 给排序：官方来源加分、内容农场减分（`bonus()`），系数可以单独调并测效果；
3. 给阈值：有官方来源时可以严，全是二手时必须松（`keep_floor()`）。

注意它不是「真假」判断
----------------------
域名权威不等于内容正确：`vuejs.org` 上也有过时的旧版页面。
它标的是来源等级，真假得靠引用校验和冲突检测。
"""

import re
from typing import Dict, Iterable, List, Tuple

# 档位从强到弱；unknown 单列，不参与任何加权（否则等于给自己刷分）
TIERS = ("official", "reference", "repo", "community", "farm", "unknown")

TIER_LABEL = {
    "official": "官方",
    "reference": "规范",
    "repo": "仓库",
    "community": "社区",
    "farm": "农场",
    "unknown": "未知",
}

# 参与排序的加权分：加分幅度刻意小于 LLM 的 20 分档位，
# 让「来源等级」当 tiebreak 和阈值依据，而不是盖过内容相关性。
TIER_BONUS = {
    "official": 8,
    "reference": 6,
    "repo": 4,
    "community": 0,
    "farm": -15,
    "unknown": 0,
}

# 后缀匹配：域名等于该项或以 ".<项>" 结尾
_DOMAINS: Dict[str, str] = {
    # ---------- 官方 ----------
    "python.org": "official",
    "vuejs.org": "official",
    "react.dev": "official",
    "reactjs.org": "official",
    "angular.dev": "official",
    "angular.io": "official",
    "svelte.dev": "official",
    "nextjs.org": "official",
    "nodejs.org": "official",
    "npmjs.com": "official",
    "typescriptlang.org": "official",
    "deno.land": "official",
    "bun.sh": "official",
    "vite.dev": "official",
    "vitejs.dev": "official",
    "webpack.js.org": "official",
    "rollupjs.org": "official",
    "babeljs.io": "official",
    "eslint.org": "official",
    "prettier.io": "official",
    "tailwindcss.com": "official",
    "getbootstrap.com": "official",
    "spring.io": "official",
    "openjdk.org": "official",
    "kotlinlang.org": "official",
    "scala-lang.org": "official",
    "golang.org": "official",
    "go.dev": "official",
    "rust-lang.org": "official",
    "swift.org": "official",
    "nodejs.dev": "official",
    "djangoproject.com": "official",
    "fastapi.tiangolo.com": "official",
    "palletsprojects.com": "official",
    "flask.palletsprojects.com": "official",
    "ruby-lang.org": "official",
    "php.net": "official",
    "laravel.com": "official",
    "kubernetes.io": "official",
    "docker.com": "official",
    "helm.sh": "official",
    "istio.io": "official",
    "prometheus.io": "official",
    "grafana.com": "official",
    "elastic.co": "official",
    "apache.org": "official",
    "nginx.org": "official",
    "nginx.com": "official",
    "redis.io": "official",
    "mongodb.com": "official",
    "postgresql.org": "official",
    "mysql.com": "official",
    "mariadb.org": "official",
    "sqlite.org": "official",
    "clickhouse.com": "official",
    "influxdata.com": "official",
    "rabbitmq.com": "official",
    "git-scm.com": "official",
    "hibernate.org": "official",
    "mybatis.org": "official",
    "knowledge.redis.io": "official",
    "learn.microsoft.com": "official",
    "docs.microsoft.com": "official",
    "developer.apple.com": "official",
    "developer.android.com": "official",
    "docs.aws.amazon.com": "official",
    "cloud.google.com": "official",
    "developers.google.com": "official",
    "developers.cloudflare.com": "official",
    # ---------- 规范 / 标准 / 学术 ----------
    "w3.org": "reference",
    "whatwg.org": "reference",
    "ietf.org": "reference",
    "rfc-editor.org": "reference",
    "ecma-international.org": "reference",
    "iso.org": "reference",
    "developer.mozilla.org": "reference",
    "caniuse.com": "reference",
    "arxiv.org": "reference",
    "acm.org": "reference",
    "ieee.org": "reference",
    "nvd.nist.gov": "reference",
    "cve.org": "reference",
    "owasp.org": "reference",
    "semver.org": "reference",
    # ---------- 代码仓库 ----------
    "github.com": "repo",
    "gitlab.com": "repo",
    "gitee.com": "repo",
    "bitbucket.org": "repo",
    "sourceforge.net": "repo",
    # ---------- 社区 ----------
    "stackoverflow.com": "community",
    "stackexchange.com": "community",
    "segmentfault.com": "community",
    "juejin.cn": "community",
    "cnblogs.com": "community",
    "51cto.com": "community",
    "v2ex.com": "community",
    "oschina.net": "community",
    "infoq.cn": "community",
    "ruanyifeng.com": "community",
    "zhihu.com": "community",
    "jianshu.com": "community",
    "csdn.net": "community",
    "reddit.com": "community",
    "medium.com": "community",
    "dev.to": "community",
    "hashnode.dev": "community",
    "freecodecamp.org": "community",
    "hackernoon.com": "community",
    # ---------- 内容农场：采集站、付费下载站 ----------
    "jb51.net": "farm",
    "download.csdn.net": "farm",
    "wenku.csdn.net": "farm",
    "docin.com": "farm",
    "doc88.com": "farm",
    "book118.com": "farm",
    "51wendang.com": "farm",
    "taodocs.com": "farm",
    "360doc.com": "farm",
    # ---------- 通用权威：国际组织 / 百科 / 医学 / 学术文献 ----------
    "imf.org": "reference",
    "worldbank.org": "reference",
    "bis.org": "reference",
    "oecd.org": "reference",
    "wikipedia.org": "reference",
    "britannica.com": "reference",
    "who.int": "reference",
    "cdc.gov": "reference",
    "nih.gov": "reference",
    "mayoclinic.org": "reference",
    "msdmanuals.cn": "reference",
    "msdmanuals.com": "reference",
    "nature.com": "reference",
    "science.org": "reference",
    "springer.com": "reference",
    "sciencedirect.com": "reference",
    "semanticscholar.org": "reference",
    "cnki.com.cn": "reference",
    "wanfangdata.com.cn": "reference",
    # ---------- 通用官方：主流 AI / 云厂商 / 科技支持站 ----------
    "openai.com": "official",
    "anthropic.com": "official",
    "pytorch.org": "official",
    "tensorflow.org": "official",
    "huggingface.co": "official",
    "support.apple.com": "official",
    "help.aliyun.com": "official",
    "cloud.tencent.com": "official",
}

# 法定披露渠道：不是政府域名，但披露是法律义务，可信度接近官方。
# 对「某公司财报到底多少」这类断言，它比公司官网的自述更硬。
_DISCLOSURE = (
    "cninfo.com.cn",  # 巨潮资讯：A 股指定披露
    "sse.com.cn",     # 上交所
    "szse.cn",        # 深交所
    "bse.cn",         # 北交所
    "hkexnews.hk",    # 港交所披露易
    "hkex.com.hk",
    "sec.gov",        # 美股 EDGAR
)

# 通讯社 / 官方媒体：新闻场景里它们就是通稿源头，转载它们的都不算一手。
_WIRE = (
    "xinhuanet.com",
    "news.cn",
    "people.com.cn",
    "cctv.com",
    "chinadaily.com.cn",
    "reuters.com",
    "apnews.com",
    "afp.com",
)

# 机构顶级域：注册时就要资质（政府/军方/教育），伪造不了。
# 这是成本最低、可靠性最高的一条规则。
_TLD_OFFICIAL = (
    ".gov", ".mil", ".int",
    ".gov.cn", ".edu.cn", ".mil.cn",
    ".gov.uk", ".gov.au", ".gov.hk", ".gov.sg", ".gov.in",
    ".edu", ".ac.uk", ".edu.au", ".ac.jp",
    ".go.jp", ".go.kr", ".gouv.fr", ".bund.de",
)

# 公司投资者关系页：公司域名列不完，但路径有规律。
# 只认 IR 类路径，不认公司主站——主站对「市场份额」这类断言不是官方。
_IR_HOST = re.compile(r"^(ir|investor|investors)\.")
_IR_PATH = re.compile(
    r"^/(investors?|ir)(/|$)|^/(financials|annual-?reports?|sec-filings|earnings)(/|$)",
    re.I,
)

# 人工清单命中的理由：让用户看到「社区」时知道它为什么不算一手
_LIST_REASON = {
    "official": "官方域名清单",
    "reference": "规范/标准/权威学术与百科",
    "repo": "代码仓库（原始出处）",
    "community": "社区与经验分享（二手总结）",
    "farm": "内容农场/采集站",
}


def load_extra_domains(path: str) -> int:
    """从外部 JSON 文件热加载/覆盖域名分级规则（格式：{"domain": "tier"}）。"""
    import json
    from pathlib import Path

    if not path:
        return 0
    file_path = Path(path)
    if not file_path.is_file():
        return 0
    try:
        raw = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    mapping = raw.get("domains") if isinstance(raw, dict) and isinstance(raw.get("domains"), dict) else raw
    if not isinstance(mapping, dict):
        return 0
    loaded = 0
    for domain, tier in mapping.items():
        if isinstance(domain, str) and tier in TIERS:
            _DOMAINS[domain.strip().lower().lstrip(".")] = tier
            loaded += 1
    return loaded


def domain_of(url: str) -> str:
    """取出可比较的域名（小写、去掉 www.）。避免依赖 sources 避免循环导入。"""
    if not url:
        return ""
    try:
        from urllib.parse import urlparse

        host = urlparse(url).netloc.lower()
    except ValueError:
        return ""
    if host.startswith("www."):
        host = host[4:]
    return host.split(":")[0]


def tier_of(url: str) -> str:
    """只要档位，给统计和排序用。"""
    return tier_detail(url)[0]


def _path_hit(url: str) -> str:
    """看路径能不能认出「这是公司投资者关系页」。"""
    from urllib.parse import urlparse

    try:
        parsed = urlparse(url)
    except ValueError:
        return ""
    host = (parsed.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if _IR_HOST.match(host.split(":")[0]):
        return "公司投资者关系子站（企业自述）"
    if _IR_PATH.match((parsed.path or "/").lower()):
        return "公司投资者关系/财报页（企业自述）"
    return ""


def tier_detail(url: str) -> Tuple[str, str]:
    """返回 (等级, 理由)。理由要能直接念给用户听：凭什么算官方。

    判定顺序就是可信度顺序：人工清单最精确，其次是法律义务和域名资质，
    最后才是路径规则（企业自己就能改，所以只当辅助信号）。
    """
    host = domain_of(url)
    if not host:
        return "unknown", ""

    # 1. 人工清单：最精确，也方便单独修某一条
    best = ""
    best_len = -1
    for suffix, tier in _DOMAINS.items():
        if host == suffix or host.endswith("." + suffix):
            if len(suffix) > best_len:
                best, best_len = tier, len(suffix)
    if best:
        return best, _LIST_REASON.get(best, "")

    # 2. 法定披露：披露是法律义务，比公司官网的自述硬
    for suffix in _DISCLOSURE:
        if host == suffix or host.endswith("." + suffix):
            return "reference", "交易所/监管法定披露"

    # 3. 通讯社与官方媒体：新闻场景里它们就是通稿源头
    for suffix in _WIRE:
        if host == suffix or host.endswith("." + suffix):
            return "official", "通讯社/官方媒体（通稿源头）"

    # 4. 机构顶级域：注册时就要资质。
    #    但它只证明「这是政府/高校的站」，不证明「这条就是它发的」——
    #    实测里郑州高新区政府站转发 LPR 新闻也会命中，所以理由里要写明未核验。
    for tld in _TLD_OFFICIAL:
        # domain_of() 已去掉 www.，裸域（如 gov.uk）不能只靠 endswith
        if host == tld.lstrip(".") or host.endswith(tld):
            return "official", f"机构域名（{tld}，未核验发布方）"

    # 5. 公司投资者关系页：覆盖域名表列不完的公司
    reason = _path_hit(url)
    if reason:
        return "official", reason

    return "unknown", ""


def bonus(tier: str) -> int:
    return TIER_BONUS.get(tier, 0)


def is_stale(published: str, months: int = 36) -> bool:
    """发布日期超过 N 个月视为陈旧。解析失败一律当「不陈旧」，宁可少判。"""
    if not published:
        return False
    from datetime import datetime, timedelta

    text = published.strip().replace("/", "-").replace("Z", "+00:00")
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d", "%Y-%m"):
        try:
            stamp = datetime.strptime(text[: len(text)], fmt)
        except ValueError:
            continue
        if stamp.tzinfo is not None:
            stamp = stamp.replace(tzinfo=None)
        return stamp < datetime.now() - timedelta(days=months * 30)
    return False


def summarize(items: Iterable) -> Dict[str, object]:
    """统计一批结果的来源构成，给出「这批结果能不能拍板」的一句话结论。

    只统计网页类结果（图片是另一个通道，混进来会把官方比例稀释成噪音）。
    """
    counts: Dict[str, int] = {tier: 0 for tier in TIERS}
    total = 0
    for item in items:
        if getattr(item, "kind", "web") != "web":
            continue
        total += 1
        counts[tier_of(getattr(item, "url", ""))] += 1

    if not total:
        return {"total": 0, "counts": counts, "primary": 0, "primary_ratio": 0.0,
                "label": "无网页结果", "mixed": False}

    # 一手来源 = 官方 + 规范 + 代码仓库：仓库里的 README/源码本身就是原始出处
    primary = counts["official"] + counts["reference"] + counts["repo"]
    ratio = round(primary / total, 4)
    mixed = counts["unknown"] > total / 2

    if primary == 0:
        label = "无一手来源，均为二手转述"
    elif ratio < 0.2:
        label = f"一手来源偏少（{primary}/{total}）"
    else:
        label = f"含一手来源（{primary}/{total}）"

    return {
        "total": total,
        "counts": counts,
        "primary": primary,
        "primary_ratio": ratio,
        "label": label,
        "mixed": mixed,
    }


def keep_floor(base: int, stats: Dict[str, object]) -> int:
    """按成色决定「多低算噪音」的分数线。

    有一手来源时，低于 base 的大概率是噪音，可以严；
    全是二手时，整批分数本来就偏低（实测最高才 75），用 base 会一刀砍掉一半相关结果。
    """
    if int(stats.get("primary") or 0) > 0:
        return base
    return max(20, base - 12)
