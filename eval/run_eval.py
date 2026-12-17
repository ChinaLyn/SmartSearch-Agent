"""检索效果评测：把「感觉变准了」换成可比对的数字。

跑三组配置，把各环节的贡献拆开：

- baseline：原文单 query，不重排、不补检 —— 相当于普通搜索框；
- rewrite ：改写后的多个方向 + RRF 融合，仍不重排 —— 只看召回的增量；
- full    ：再加上自评补检 + AI 重排 —— 本项目的完整链路。

指标定义：

- Hit@k    前 k 条里是否出现任意一个期望域名（1/0）
- Recall@k 期望域名被召回的比例，一条结果命中多个域名时累加
- MRR      第一个命中位置的倒数，1.0 表示第一条就是对的
- 耗时     p50 / p95，用整轮 HTTP 往返时间

样本是 `eval/queries.jsonl`，一行一条：

    {"id": "q01", "query": "...", "category": "...",
     "expect_hosts": ["spring.io", "docs.spring.io"], "notes": "..."}

为什么用域名而不是完整 URL 做标注：换一篇 CSDN 文章也算命中的话，
标注成本会高到没人愿意维护，而域名级标注足以区分「找到官方文档」和
「只找到二手博客」。要更细时把 expect_hosts 换成 expect_urls 即可。

用法：

    python eval/run_eval.py --limit 5      # 先小样本试跑
    python eval/run_eval.py                # 全量
    python eval/run_eval.py --modes baseline,rewrite   # 只跑前两组
"""

import argparse
import asyncio
import json
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx

ROOT = Path(__file__).resolve().parent.parent
DATA_PATH = ROOT / "eval" / "queries.jsonl"
CACHE_PATH = ROOT / "eval" / ".plan-cache.json"
TOP_K = 10

# 评测脚本单独运行时，项目根目录不在 sys.path 里
sys.path.insert(0, str(ROOT))
from app.pipeline.authority import tier_of  # noqa: E402 - 必须先补 sys.path


def host_of(url: str) -> str:
    try:
        host = urlparse(url).netloc.lower()
    except ValueError:
        return ""
    if ":" in host:
        host = host.split(":")[0]
    return host[4:] if host.startswith("www.") else host


def host_matches(host: str, expected: List[str]) -> Optional[str]:
    """返回命中的那个期望域名（子域算命中），没命中返回 None。"""
    for want in expected:
        want = want.lower().strip()
        if not want:
            continue
        if host == want or host.endswith("." + want):
            return want
    return None


def score_case(
    expect_hosts: List[str],
    accept_hosts: List[str],
    results: List[Dict[str, Any]],
    k: int,
) -> Dict[str, Any]:
    """同时算两套口径。

    strict：命中一手文档（官方站 / 原始论文 / 作者博客）；
    loose：命中一手或「靠谱二手」（技术社区的高赞总结）。

    分开看的意义：中文引擎在境内往往只能拿到二手总结，strict 低不代表
    排序差，而是「一手内容没进索引」。两个数字一起看才知道该调哪一层。
    """
    strict_first = 0
    loose_first = 0
    strict_found = set()
    # 一手来源渗透率：和 Strict 不同——Strict 问「期望那个站出现没有」，
    # 这个问「这一批结果里有没有任何官方/规范站」，用来区分「排序没排上来」和「源没收录」
    primary = 0
    top = results[:k]
    for index, item in enumerate(top, start=1):
        host = host_of(str(item.get("url") or ""))
        if tier_of(str(item.get("url") or "")) in ("official", "reference", "repo"):
            primary += 1
        hit_strict = host_matches(host, expect_hosts)
        if hit_strict:
            strict_found.add(hit_strict)
            if not strict_first:
                strict_first = index
        if not loose_first and (hit_strict or host_matches(host, accept_hosts)):
            loose_first = index
    return {
        "hit": 1 if strict_first else 0,
        "first_rank": strict_first,
        "rr": round(1.0 / strict_first, 4) if strict_first else 0.0,
        "recall": round(len(strict_found) / len(expect_hosts), 4) if expect_hosts else 0.0,
        "loose_hit": 1 if loose_first else 0,
        "loose_first_rank": loose_first,
        "loose_rr": round(1.0 / loose_first, 4) if loose_first else 0.0,
        "primary": primary,
        "primary_ratio": round(primary / len(top), 4) if top else 0.0,
    }


def percentile(values: List[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    pos = min(len(ordered) - 1, int(round((len(ordered) - 1) * ratio)))
    return float(ordered[pos])


def summarize(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    ok = [row for row in rows if not row.get("error")]
    failed = len(rows) - len(ok)
    if not ok:
        return {"count": 0, "total": len(rows), "errors": failed}
    latencies = [row["ms"] for row in ok]
    return {
        "count": len(ok),
        "total": len(rows),
        "errors": failed,
        "hit": round(sum(row["hit"] for row in ok) / len(ok), 4),
        "recall": round(sum(row["recall"] for row in ok) / len(ok), 4),
        "mrr": round(sum(row["rr"] for row in ok) / len(ok), 4),
        "loose_hit": round(sum(row["loose_hit"] for row in ok) / len(ok), 4),
        "loose_mrr": round(sum(row["loose_rr"] for row in ok) / len(ok), 4),
        # 一手样本率：多少条 query 的前 k 里至少有一条官方/规范站
        "primary_rate": round(sum(1 for row in ok if row.get("primary")) / len(ok), 4),
        # 一手结果占比：平均每条 query 的前 k 里官方/规范站占几成
        "primary_ratio": round(
            sum(float(row.get("primary_ratio") or 0) for row in ok) / len(ok), 4
        ),
        "p50": int(statistics.median(latencies)),
        "p95": int(percentile(latencies, 0.95)),
    }


async def post_json(
    client: httpx.AsyncClient, base: str, path: str, payload: Dict[str, Any], timeout: float
) -> Dict[str, Any]:
    resp = await client.post(base.rstrip("/") + path, json=payload, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


class Runner:
    def __init__(self, base: str, top_k: int, timeout: float) -> None:
        self.base = base
        self.top_k = top_k
        self.timeout = timeout
        self.concurrency = asyncio.Semaphore(2)
        self.plan_cache: Dict[str, List[str]] = {}
        if CACHE_PATH.exists():
            try:
                self.plan_cache = json.loads(CACHE_PATH.read_text("utf-8"))
            except ValueError:
                self.plan_cache = {}

    def save_cache(self) -> None:
        CACHE_PATH.write_text(
            json.dumps(self.plan_cache, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    async def plan(self, client: httpx.AsyncClient, case: Dict[str, Any]) -> List[str]:
        key = case["id"]
        if key in self.plan_cache:
            return self.plan_cache[key]
        try:
            data = await post_json(
                client, self.base, "/api/plan", {"text": case["query"]}, self.timeout
            )
            queries = [str(opt.get("query") or "").strip() for opt in data.get("options") or []]
            queries = [q for q in queries if q][:3]
        except Exception:  # noqa: BLE001 - 规划失败就退回原文单 query，不让评测整体崩
            queries = []
        self.plan_cache[key] = queries
        return queries

    async def run_case(
        self, client: httpx.AsyncClient, case: Dict[str, Any], mode: str
    ) -> Dict[str, Any]:
        async with self.concurrency:
            payload: Dict[str, Any] = {
                "query": case["query"],
                "sources": ["web"],
                "summarize": False,
                "page_size": self.top_k,
                # 必须关缓存，否则三次重复跑会拿到上一次的结果与延迟
                "use_cache": False,
            }
            if mode == "baseline":
                # 普通搜索框：不改写、不重排、不补检
                payload.update(rerank=False, refine=False)
            else:
                queries = await self.plan(client, case)
                if queries:
                    payload["queries"] = queries
                # rewrite 只吃「改写 + RRF」的收益，full 再加上自评补检与重排
                payload.update(rerank=(mode == "full"), refine=(mode == "full"))

            started = time.perf_counter()
            try:
                data = await post_json(client, self.base, "/api/search", payload, self.timeout)
            except Exception as exc:  # noqa: BLE001
                return {
                    "id": case["id"],
                    "query": case["query"],
                    "category": case.get("category", ""),
                    "mode": mode,
                    "error": f"{type(exc).__name__}: {exc}"[:160],
                    "ms": int((time.perf_counter() - started) * 1000),
                }

            elapsed = int((time.perf_counter() - started) * 1000)
            results = [r for r in data.get("results") or [] if r.get("kind") != "picture"]
            if not results:
                # 空结果往往不是「没找到」，而是上游把请求拦了（比如搜狗 302 到验证码页），
                # 这种样本算 miss 会污染均値，单独标成失败更诚实。
                return {
                    "id": case["id"],
                    "query": case["query"],
                    "category": case.get("category", ""),
                    "mode": mode,
                    "error": "检索源返回 0 条（可能被上游限流）",
                    "ms": elapsed,
                }
            row = score_case(
                case.get("expect_hosts") or [],
                case.get("accept_hosts") or [],
                results,
                self.top_k,
            )
            row.update(
                {
                    "id": case["id"],
                    "query": case["query"],
                    "category": case.get("category", ""),
                    "notes": case.get("notes", ""),
                    "expect": case.get("expect_hosts") or [],
                    "mode": mode,
                    "ms": elapsed,
                    "refined": bool(data.get("refined")),
                    "candidates": data.get("candidates", 0),
                    "top_urls": [str(r.get("url") or "") for r in results[:3]],
                    "error": "",
                }
            )
            return row


def _delta(now: Optional[float], before: Optional[float], unit: str = "") -> str:
    """带方向的差值；任一侧缺数据就写「—」，不拿 0 冒充。"""
    if now is None or before is None:
        return "—"
    diff = now - before
    sign = "+" if diff >= 0 else "−"
    value = abs(diff)
    if unit == "pp":
        return f"{sign}{value * 100:.1f}pp"
    if unit == "ms":
        return f"{sign}{value:.0f}ms"
    return f"{sign}{value:.3f}"


def build_compare(
    baseline: Dict[str, Any],
    results: Dict[str, List[Dict[str, Any]]],
    top_k: int,
    last_mode: str,
) -> List[str]:
    """和上一次报告对比：整体 + 分类型，只比同 mode，避免拿 full 比 baseline。"""
    lines = ["## 与基线对比", ""]
    base_summary = baseline.get("summary") or {}
    modes = [mode for mode in results if mode in base_summary]
    if not modes:
        return lines + ["基线里没有可对比的配置（modes 不一致），已跳过。", ""]

    lines.append("| 配置 | Strict | Δ | Loose MRR | Δ | 一手样本率 | Δ | p50 | Δ |")
    lines.append("|---|---|---|---|---|---|---|---|---|")
    for mode in modes:
        now = summarize(results[mode])
        before = base_summary[mode] or {}
        if not now.get("count") or not before.get("count"):
            continue
        now_primary = now.get("primary_rate")
        before_primary = before.get("primary_rate")
        primary_cell = f"{now_primary:.1%}" if now_primary is not None else "—"
        lines.append(
            f"| {mode} | {now['hit']:.1%} | {_delta(now['hit'], before.get('hit'), 'pp')} | "
            f"{now['loose_mrr']:.3f} | {_delta(now['loose_mrr'], before.get('loose_mrr'))} | "
            f"{primary_cell} | {_delta(now_primary, before_primary, 'pp')} | "
            f"{now['p50']}ms | {_delta(now['p50'], before.get('p50'), 'ms')} |"
        )
    lines.append("")

    base_rows = (baseline.get("rows") or {}).get(last_mode) or []
    if base_rows and last_mode in results:
        lines.append(f"### 分类型 Δ（{last_mode}）")
        lines.append("")
        lines.append("| 类型 | 样本 | 基线 Strict | 现在 Strict | Δ | 基线 Loose MRR | 现在 Loose MRR | Δ |")
        lines.append("|---|---|---|---|---|---|---|---|")
        categories = sorted({row.get("category") or "other" for row in results[last_mode]})
        for category in categories:
            now_subset = [
                r for r in results[last_mode]
                if (r.get("category") or "other") == category and not r.get("error")
            ]
            base_subset = [
                r for r in base_rows
                if (r.get("category") or "other") == category and not r.get("error")
            ]
            if not now_subset or not base_subset:
                continue
            now_hit = sum(r["hit"] for r in now_subset) / len(now_subset)
            base_hit = sum(r["hit"] for r in base_subset) / len(base_subset)
            now_mrr = sum(r.get("loose_rr", 0) for r in now_subset) / len(now_subset)
            base_mrr = sum(r.get("loose_rr", 0) for r in base_subset) / len(base_subset)
            lines.append(
                f"| {category} | {len(now_subset)} | {base_hit:.0%} | {now_hit:.0%} | "
                f"{_delta(now_hit, base_hit, 'pp')} | {base_mrr:.3f} | {now_mrr:.3f} | "
                f"{_delta(now_mrr, base_mrr)} |"
            )
        lines.append("")
        lines.append("> 样本只有 24 条时，单条翻转 = 4.17pp，|Δ| 小于 8pp 基本是噪声。")
        lines.append("")
    return lines


def build_report(
    cases: List[Dict[str, Any]],
    results: Dict[str, List[Dict[str, Any]]],
    top_k: int,
    base: str,
    compare: Optional[Dict[str, Any]] = None,
) -> str:
    lines: List[str] = []
    lines.append("# 检索效果评测报告")
    lines.append("")
    lines.append(f"- 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}")
    lines.append(f"- 目标服务：{base}")
    lines.append(f"- 样本数：{len(cases)}　指标口径：Top-{top_k}，域名级命中")
    lines.append("")

    lines.append("## 总览")
    lines.append("")
    lines.append("| 配置 | 有效/总 | Strict Hit@{k} | Strict MRR | Loose Hit@{k} | Loose MRR | 一手样本率 | 一手占比 | p50 | p95 |".format(k=top_k))
    lines.append("|---|---|---|---|---|---|---|---|---|---|")
    for mode in results:
        stats = summarize(results[mode])
        if not stats.get("count"):
            lines.append(f"| {mode} | 0/{stats.get('total', 0)} | 无有效样本 | - | - | - | - | - | - | - |")
            continue
        lines.append(
            f"| {mode} | {stats['count']}/{stats['total']} | {stats['hit']:.2%} | {stats['mrr']:.3f} | "
            f"{stats['loose_hit']:.2%} | {stats['loose_mrr']:.3f} | "
            f"{stats.get('primary_rate', 0):.2%} | {stats.get('primary_ratio', 0):.2%} | "
            f"{stats['p50']}ms | {stats['p95']}ms |"
        )
    lines.append("")

    lines.append("> 一手样本率 = 前 k 条里至少有一条官方/规范站的 query 占比；一手占比 = 前 k 条里官方/规范站的平均比例。")
    lines.append("> 两个数极低而 Loose 高，说明不是排序问题，是检索源压根没收录一手内容。")
    lines.append("")

    bad = [(mode, summarize(results[mode])) for mode in results]
    bad = [(mode, s) for mode, s in bad if s.get("errors")]
    if bad:
        lines.append("> ✗ 本次有请求失败，指标只在有效样本上计算，不同配置的有效样本数不一致时**不可直接横向比较**。")
        for mode, stats in bad:
            lines.append(f"> - {mode}：{stats['errors']}/{stats['total']} 条失败")
        lines.append("> 常见原因是上游反爬封禁（接口不报错，只返回 0 条），先重跑或配 `BOCHA_API_KEY`。")
        lines.append("")
    lines.append("> Strict = 命中一手文档（官方站 / 原始论文 / 作者本人博客）；Loose = 一手或靠谱二手总结。")
    lines.append("> Strict 低而 Loose 高，说明排序没问题，是检索源本身没收录一手内容。")
    lines.append("")

    # 分组：troubleshoot 类通常更能体现多路召回的价值
    categories = sorted({row.get("category") or "other" for rows in results.values() for row in rows})
    if len(categories) > 1:
        lines.append("## 按问题类型 × 各维度")
        lines.append("")
        lines.append("| 类型 | 配置 | 样本 | Strict | Strict MRR | Loose | 一手样本率 | 一手占比 | p50 |")
        lines.append("|---|---|---|---|---|---|---|---|---|")
        for category in categories:
            for mode in results:
                subset = [r for r in results[mode] if (r.get("category") or "other") == category]
                stats = summarize(subset)
                if not stats.get("count"):
                    continue
                lines.append(
                    f"| {category} | {mode} | {stats['count']} | {stats['hit']:.0%} | "
                    f"{stats['mrr']:.2f} | {stats['loose_hit']:.0%} | "
                    f"{stats.get('primary_rate', 0):.0%} | {stats.get('primary_ratio', 0):.0%} | "
                    f"{stats['p50']}ms |"
                )
        lines.append("")

    if compare:
        lines.extend(build_compare(compare, results, top_k, list(results)[-1]))

    # 明细：只看最后一组配置，标出没命中的
    last_mode = list(results)[-1]
    lines.append(f"## 明细（{last_mode}）")
    lines.append("")
    lines.append("| id | query | Strict | Loose | 一手 | 耗时 | 补检 |")
    lines.append("|---|---|---|---|---|---|---|")
    for row in results[last_mode]:
        if row.get("error"):
            lines.append(f"| {row['id']} | {row['query'][:28]} | 失败 | - | - | {row['ms']}ms | - |")
            continue
        strict = f"#{row['first_rank']}" if row["first_rank"] else "未命中"
        loose = f"#{row['loose_first_rank']}" if row.get("loose_first_rank") else "未命中"
        primary = f"{row.get('primary', 0)}条" if row.get("primary") is not None else "—"
        lines.append(
            f"| {row['id']} | {row['query'][:28]} | {strict} | {loose} | {primary} | "
            f"{row['ms']}ms | {'是' if row.get('refined') else '否'} |"
        )
    lines.append("")

    missed = [r for r in results[last_mode] if not r.get("error") and not r["hit"]]
    if missed:
        lines.append("## Strict 未命中样本（值得人工看）")
        lines.append("")
        for row in missed:
            lines.append(f"- **{row['id']}** {row['query']}")
            lines.append(f"  - 期望一手站：{', '.join(row.get('expect') or []) or '—'}")
            tops = " | ".join(row.get("top_urls") or []) or "（无结果）"
            lines.append(f"  - 实际前三条：{tops[:200]}")
            if row.get("loose_first_rank"):
                lines.append(f"  - 但第 {row['loose_first_rank']} 条是靠谱二手资料")
        lines.append("")

    errors = [r for rows in results.values() for r in rows if r.get("error")]
    if errors:
        lines.append("## 失败请求")
        lines.append("")
        for row in errors[:10]:
            lines.append(f"- {row['id']}（{row['mode']}）：{row['error']}")
        lines.append("")

    return "\n".join(lines)


def load_cases(limit: int) -> List[Dict[str, Any]]:
    cases: List[Dict[str, Any]] = []
    for raw in DATA_PATH.read_text("utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("//"):
            continue
        cases.append(json.loads(line))
    return cases[:limit] if limit else cases


async def preflight(client: httpx.AsyncClient, base: str, timeout: float) -> Optional[str]:
    """先打一发真检索：拿不到结果就别跑了。

    免费引擎对同一出口 IP 很敏感，连跑 72 次基本必然被封。被封时接口
    不报错、只返回 0 条，于是评测会产出一份「看着有数字、其实全错」的
    报告 —— 比直接跑失败更糟。所以宁可在这里拦下。
    """
    payload = {
        "query": "Python asyncio 用法",
        "sources": ["web"],
        "rerank": False,
        "summarize": False,
        "use_cache": False,
    }
    try:
        data = await post_json(client, base, "/api/search", payload, timeout)
    except Exception as exc:  # noqa: BLE001 - 预检阶段任何异常都算不可用
        return f"后端不可达：{type(exc).__name__}: {exc}"
    results = [r for r in data.get("results") or [] if r.get("kind") != "picture"]
    if results:
        return None
    warnings = data.get("warnings") or []
    return str(warnings[0]) if warnings else "检索源返回 0 条"


async def main() -> int:
    parser = argparse.ArgumentParser(description="检索效果评测")
    parser.add_argument("--base", default="http://127.0.0.1:8102", help="后端地址")
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 条")
    parser.add_argument("--top-k", type=int, default=TOP_K)
    parser.add_argument("--timeout", type=float, default=180.0)
    parser.add_argument("--modes", default="baseline,rewrite,full", help="逗号分隔的配置列表")
    parser.add_argument("--no-full", action="store_true", help="只跑 baseline")
    parser.add_argument("--out", default="", help="报告输出路径，默认 eval/reports/report-<时间>.md")
    parser.add_argument(
        "--compare", default="", help="和上份报告的 .json 对比，输出改前/改后差值"
    )
    parser.add_argument(
        "--skip-preflight", action="store_true", help="跳过开跑前的检索源预检（不推荐）"
    )
    args = parser.parse_args()

    cases = load_cases(args.limit)
    if not cases:
        print("没读到样本：", DATA_PATH)
        return 1

    if not args.skip_preflight:
        async with httpx.AsyncClient() as probe:
            reason = await preflight(probe, args.base, args.timeout)
        if reason:
            print(f"\n[预检失败] {reason}")
            print("检索源现在拿不到结果，评测已中止。常见原因：")
            print("  · 搜狗 / 360 对本机出口 IP 临时封禁（302 到验证码页），等 10~30 分钟")
            print("  · SearXNG 容器没起来：docker compose ps")
            print("  · 想要稳定可复现的评测：在 .env 配 BOCHA_API_KEY，用付费源出候选")
            print("确实要强行跑（比如只验证代码不验证效果）加 --skip-preflight")
            return 2
        print("[预检通过] 检索源可用")

    modes = ["baseline"] if args.no_full else [m.strip() for m in args.modes.split(",") if m.strip()]
    runner = Runner(args.base, args.top_k, args.timeout)
    results: Dict[str, List[Dict[str, Any]]] = {}

    async with httpx.AsyncClient() as client:
        for mode in modes:
            print(f"\n=== {mode}：{len(cases)} 条 ===")
            rows: List[Dict[str, Any]] = []
            tasks = [runner.run_case(client, case, mode) for case in cases]
            for done, task in enumerate(asyncio.as_completed(tasks), start=1):
                row = await task
                rows.append(row)
                status = "ERR" if row.get("error") else (f"#{row['first_rank']}" if row["hit"] else "miss")
                print(f"  [{done}/{len(cases)}] {row['id']} {status} {row['ms']}ms")
            results[mode] = rows
            stats = summarize(rows)
            if stats.get("count"):
                extra = f" | 失败 {stats['errors']} 条" if stats.get("errors") else ""
                print(
                    f"  → Strict Hit@{args.top_k} {stats['hit']:.1%} | Loose Hit@"
                    f"{args.top_k} {stats['loose_hit']:.1%} | MRR {stats['mrr']:.3f} "
                    f"| p50 {stats['p50']}ms | p95 {stats['p95']}ms{extra}"
                )

    runner.save_cache()

    baseline = None
    if args.compare:
        baseline = json.loads(Path(args.compare).read_text("utf-8"))
    report = build_report(cases, results, args.top_k, args.base, baseline)
    out = (
        Path(args.out)
        if args.out
        else ROOT / "eval" / "reports" / f"report-{datetime.now():%Y%m%d-%H%M}.md"
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report, encoding="utf-8")
    json_out = out.with_suffix(".json")
    json_out.write_text(
        json.dumps({"top_k": args.top_k, "summary": {m: summarize(r) for m, r in results.items()},
                    "rows": results}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\n报告已写入：{out}")
    print(f"原始数据：{json_out}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))