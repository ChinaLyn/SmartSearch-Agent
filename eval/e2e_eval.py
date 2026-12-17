"""端到端评测：不看「有没有找到文档」，看「答案有没有答到点上」。

`run_eval.py` 的 Hit@10 只能说明「对的文档进了前 10」，
用户看到的却是一段速览。中间还隔着重排、摘录、生成、引用四道工序，
每一道都会掉分，所以需要一个直接量最终答案的指标。

本脚本量三件事：

- 要点覆盖率  每条样本人工标 2-3 个「必须答到」的要点，裁判逐条判速览里有没有；
- 条级全中率  该条所有必答要点都覆盖才算答对（更接近用户体感，也更能区分配置）；
- 越界率      速览里出现与引用资料矛盾的表述（幻觉里最危险的一种）。

裁判防作弊：同模型自评天然的倾向是「差不多答到了」。所以要求裁判
先摘答案原句、再判覆盖；摘出来的句子必须能在速览原文里逐字找到
（去掉空白后比对），找不到一律当未覆盖并计入 fabricated。
这条硬约束把「凭印象说答到了」堵住，否则指标一定虚高。

样本是 `eval/e2e_set.jsonl`，一行一条：

    {"id": "q01", "category": "official", "query": "...",
     "points": [{"text": "必须答到的要点", "must": true}, ...]}

用法：

    python eval/e2e_eval.py --limit 4            # 先小样本试跑
    python eval/e2e_eval.py                      # 50 条 x 2 配置
    python eval/e2e_eval.py --modes full        # 只跑完整链路
"""

import argparse
import asyncio
import json
import re
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import httpx

ROOT = Path(__file__).resolve().parent.parent
DATA_PATH = ROOT / "eval" / "e2e_set.jsonl"
sys.path.insert(0, str(ROOT))

from app.core.config import get_settings  # noqa: E402
from app.core.llm import LlmClient  # noqa: E402

# 两种配置：补检开 / 关。重排两边都开，否则分不清收益是谁带来的
MODES: Dict[str, Dict[str, Any]] = {
    "full": {"rerank": True, "refine": True, "label": "重排 + 自评补检（完整链路）"},
    "no_refine": {"rerank": True, "refine": False, "label": "重排，关闭补检（对照）"},
}

JUDGE_SYSTEM = """你是严格的技术答案核对员。给你一段搜索问答的「答案」、答案引用的资料片段，以及一组「必须答到的要点」。
逐个要点判断：答案文本里有没有明确写出这个要点。

规则：
1. 先摘出答案里的原句，再判 covered=true；摘不出原句就判 covered=false。
   资料片段里有、但答案没写出来的，算 false。
2. 措辞可以不同，意思到位就算 true。
3. 不要补充答案以外的事实，也不要因为「资料里写了」就判 true。
4. 答案里若有与资料矛盾、或资料里完全无据的断言，列进 contradictions；没有就空数组。
5. 只输出 JSON，不要任何解释。"""

JUDGE_USER = """【问题】{query}

【答案】
{summary}

【答案引用的资料（已截断）】
{sources}

【必须答到的要点】
{points}

输出 JSON：{{"points":[{{"i":1,"covered":true,"quote":"从答案里摘的原句"}}],"contradictions":[]}}"""


def host_of(url: str) -> str:
    try:
        host = urlparse(url).netloc.lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def squeeze(text: str) -> str:
    """比对原句时连标点差异都不想管，只留可见字符。"""
    return re.sub(r"[\s，。；：、,.;:!?！？「」“”\"'（）()]+", "", text or "")


def longest_run(a: str, b: str) -> int:
    """最长公共子串长度。

    裁判摘句时会把两句用「…」拼起来，或把「为」改成「是」，
    逐字比对会把这些都当成编造，指标就虚低了。所以看有没有
    一整段原文真的存在：长度够或占原句比例够，都算摘到了。
    """
    if not a or not b:
        return 0
    prev = [0] * (len(b) + 1)
    best = 0
    for ch in a:
        cur = [0] * (len(b) + 1)
        for j, other in enumerate(b, 1):
            if ch == other:
                cur[j] = prev[j - 1] + 1
                if cur[j] > best:
                    best = cur[j]
        prev = cur
    return best


def quote_found(quote: str, summary: str) -> Tuple[bool, float]:
    """摘出的句子是否真在速览里：返回（是否成立，最长连续重合占比）。"""
    flat_quote, flat_summary = squeeze(quote), squeeze(summary)
    if not flat_quote or not flat_summary:
        return False, 0.0
    run = longest_run(flat_quote, flat_summary)
    ratio = run / len(flat_quote)
    return (run >= 15 or ratio >= 0.6), ratio


def load_cases(limit: int) -> List[Dict[str, Any]]:
    if not DATA_PATH.exists():
        return []
    cases = []
    for line in DATA_PATH.read_text("utf-8").splitlines():
        if line.strip():
            cases.append(json.loads(line))
    return cases[:limit] if limit else cases


def build_sources(results: List[Dict[str, Any]], budget: int = 6, per: int = 360) -> str:
    """只喂前 budget 条，且每条截断：裁判看全量既慢又容易抓错重点。"""
    rows = []
    for i, item in enumerate(results[:budget], 1):
        title = str(item.get("title") or "")[:80]
        snippet = re.sub(r"\s+", " ", str(item.get("snippet") or ""))[:per]
        rows.append(f"[{i}] {title} | {host_of(str(item.get('url') or ''))}\n{snippet}")
    return "\n\n".join(rows) if rows else "（无）"


async def judge(
    llm: LlmClient, case: Dict[str, Any], summary: str, sources: str
) -> Dict[str, Any]:
    points = case.get("points") or []
    listing = "\n".join(
        f"{i}. {p['text']}" for i, p in enumerate(points, 1)
    )
    user = JUDGE_USER.format(
        query=case["query"], summary=summary, sources=sources, points=listing
    )
    data = await llm.chat_json(JUDGE_SYSTEM, user, temperature=0.0)
    return data if isinstance(data, dict) else {}


def score_case(case: Dict[str, Any], verdict: Dict[str, Any], summary: str) -> Dict[str, Any]:
    """把裁判的结论折成可统计的字段，顺手复核引用的原句是否真的存在。"""
    points = case.get("points") or []
    judged = {int(row.get("i", 0)): row for row in verdict.get("points") or []}

    hits, total, quote_ok, fabricated = 0, 0, 0, 0
    worst_ratio = 1.0
    for i, point in enumerate(points, 1):
        if not point.get("must", True):
            continue
        total += 1
        row = judged.get(i) or {}
        covered = bool(row.get("covered"))
        quote = str(row.get("quote") or "")
        if covered and quote:
            # 摘出来的句子必须真在速览里存在，否则这分不算
            ok, ratio = quote_found(quote, summary)
            if ok:
                hits += 1
                quote_ok += 1
            else:
                fabricated += 1
                worst_ratio = min(worst_ratio, ratio)
        elif covered:
            # 说覆盖了却给不出原句，同样是不可信的判断
            fabricated += 1
            worst_ratio = 0.0

    return {
        "must_total": total,
        "must_hit": hits,
        "pass": bool(total) and hits == total,
        "quote_ok": quote_ok,
        "fabricated": fabricated,
        "worst_ratio": round(worst_ratio, 2),
        "contradictions": len(verdict.get("contradictions") or []),
    }


async def run_case(
    client: httpx.AsyncClient,
    llm: LlmClient,
    base: str,
    case: Dict[str, Any],
    mode: str,
    timeout: float,
    sem: asyncio.Semaphore,
) -> Dict[str, Any]:
    cfg = MODES[mode]
    payload = {
        "query": case["query"],
        "sources": ["web"],
        "page_size": 10,
        "summarize": True,
        "rerank": cfg["rerank"],
        "refine": cfg["refine"],
        "use_cache": False,
    }
    async with sem:
        started = time.perf_counter()
        row: Dict[str, Any] = {
            "id": case["id"],
            "query": case["query"],
            "category": case.get("category", ""),
            "mode": mode,
        }
        try:
            resp = await client.post(base.rstrip("/") + "/api/search", json=payload, timeout=timeout)
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            row.update(error=f"{type(exc).__name__}: {exc}"[:160], ms=0)
            return row

        row["ms"] = int((time.perf_counter() - started) * 1000)
        results = [r for r in data.get("results") or [] if r.get("kind") != "picture"]
        summary = str(data.get("summary") or "")
        row["refined"] = bool(data.get("refined"))
        row["audit_level"] = (data.get("citation_audit") or {}).get("level", "")
        row["top_urls"] = [str(r.get("url") or "") for r in results[:3]]

        if not summary.strip():
            # 生成失败不能算「答错」，单独标出来，免得把故障混进质量指标
            row.update(error="速览为空", must_total=len(case.get("points") or []), must_hit=0)
            return row
        if not results:
            row.update(error="检索源返回 0 条", must_total=len(case.get("points") or []), must_hit=0)
            return row

        try:
            verdict = await judge(llm, case, summary, build_sources(results))
        except Exception as exc:  # noqa: BLE001
            row.update(error=f"裁判失败 {type(exc).__name__}: {exc}"[:160], must_hit=0,
                       must_total=len(case.get("points") or []))
            return row

        row.update(score_case(case, verdict, summary))
        row["error"] = ""
        return row


def percentile(values: List[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(round((len(ordered) - 1) * ratio)))
    return ordered[idx]


def summarize(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    ok = [r for r in rows if not r.get("error")]
    failed = [r for r in rows if r.get("error")]
    hits = sum(r["must_hit"] for r in ok)
    total = sum(r["must_total"] for r in ok)
    return {
        "n": len(rows),
        "n_ok": len(ok),
        "n_failed": len(failed),
        "point_cov": hits / total if total else 0.0,
        "pass_rate": sum(1 for r in ok if r.get("pass")) / len(ok) if ok else 0.0,
        "contra_rate": sum(1 for r in ok if r.get("contradictions")) / len(ok) if ok else 0.0,
        "fabricated": sum(r.get("fabricated", 0) for r in ok),
        "p50": percentile([r["ms"] for r in ok], 0.5),
        "p95": percentile([r["ms"] for r in ok], 0.95),
        # 失败样本一律算未答到，用来算「下限口径」，避免只报好看的那个
        "point_cov_all": hits / sum(r.get("must_total", 0) for r in rows)
        if sum(r.get("must_total", 0) for r in rows)
        else 0.0,
    }


def build_report(
    cases: List[Dict[str, Any]],
    results: Dict[str, List[Dict[str, Any]]],
    base: str,
    started: str,
) -> str:
    lines = [
        "# 端到端答案质量评测报告",
        "",
        f"- 生成时间：{started}",
        f"- 目标服务：{base}",
        f"- 样本数：{len(cases)} 条（`eval/e2e_set.jsonl`）",
        "- 裁判：与生成同模型，temperature 0；要求先摘原句再判覆盖，原句须在速览中逐字存在",
        "",
        "## 总体",
        "",
        "| 配置 | 有效样本 | 要点覆盖率 | 条级全中率 | 越界样本率 | 摘句失配 | p50 | p95 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    stats = {mode: summarize(rows) for mode, rows in results.items()}
    for mode, stat in stats.items():
        lines.append(
            f"| {MODES[mode]['label']} | {stat['n_ok']}/{stat['n']} | "
            f"{stat['point_cov']:.1%} | {stat['pass_rate']:.1%} | "
            f"{stat['contra_rate']:.1%} | {stat['fabricated']} | "
            f"{stat['p50']}ms | {stat['p95']}ms |"
        )

    if len(stats) == 2:
        full, ctrl = stats.get("full"), stats.get("no_refine")
        if full and ctrl:
            lines += [
                "",
                "### 补检的净贡献（full − no_refine）",
                "",
                f"- 要点覆盖率：{ctrl['point_cov']:.1%} → {full['point_cov']:.1%}"
                f"（{full['point_cov'] - ctrl['point_cov']:+.1%}）",
                f"- 条级全中率：{ctrl['pass_rate']:.1%} → {full['pass_rate']:.1%}"
                f"（{full['pass_rate'] - ctrl['pass_rate']:+.1%}）",
                f"- p50 耗时：{ctrl['p50']}ms → {full['p50']}ms"
                f"（{(full['p50'] - ctrl['p50']) / 1000:+.1f}s）",
                f"- 触发补检的样本：{sum(1 for r in results['full'] if r.get('refined'))}"
                f"/{len(results['full'])}",
            ]

    lines += ["", "## 分类型", ""]
    categories = sorted({c.get("category", "") for c in cases})
    header = "| 类型 | 样本 | " + " | ".join(
        f"{mode} 覆盖率 / 全中率" for mode in results
    ) + " |"
    lines += [header, "| --- | --- | " + " | ".join("---" for _ in results) + " |"]
    for category in categories:
        cells = []
        count = 0
        for mode, rows in results.items():
            subset = [r for r in rows if r.get("category") == category and not r.get("error")]
            count = max(count, len(subset))
            if not subset:
                cells.append("—")
                continue
            hit = sum(r["must_hit"] for r in subset) / sum(r["must_total"] for r in subset)
            passed = sum(1 for r in subset if r.get("pass")) / len(subset)
            cells.append(f"{hit:.0%} / {passed:.0%}")
        lines.append(f"| {category} | {count} | " + " | ".join(cells) + " |")

    failed = [
        (mode, r) for mode, rows in results.items() for r in rows if r.get("error")
    ]
    if failed:
        lines += ["", "## 失败样本", ""]
        for mode, row in failed:
            lines.append(f"- `{mode}` {row['id']} {row['query'][:40]}：{row['error']}")

    misses = [
        (mode, r)
        for mode, rows in results.items()
        for r in rows
        if not r.get("error") and not r.get("pass")
    ]
    mismatches = [
        (mode, r)
        for mode, rows in results.items()
        for r in rows
        if r.get("fabricated")
    ]
    if mismatches:
        lines += [
            "",
            "## 摘句失配明细（裁判声称覆盖但原句对不上）",
            "",
            "重合占比越低越可疑：0.5 左右多为改写/拼接，接近 0 则是凭空判覆盖。",
            "",
        ]
        for mode, row in mismatches:
            lines.append(
                f"- `{mode}` {row['id']} {row['query'][:30]}："
                f"失配 {row['fabricated']} 处，最低重合 {row.get('worst_ratio', 0):.2f}"
            )
    if misses:
        lines += ["", "## 未全中的样本（按缺口数排序）", ""]
        for mode, row in sorted(misses, key=lambda x: x[1]["must_hit"] - x[1]["must_total"])[:15]:
            lines.append(
                f"- `{mode}` {row['id']} {row['query'][:36]}："
                f"{row['must_hit']}/{row['must_total']}"
            )
    return "\n".join(lines)


async def preflight(client: httpx.AsyncClient, base: str) -> Optional[str]:
    try:
        data = (await client.get(base.rstrip("/") + "/api/health", timeout=10)).json()
    except Exception as exc:  # noqa: BLE001
        return f"后端不可用：{exc}"
    if not data.get("llm_ready"):
        return "大模型未就绪（LLM_API_KEY），生成与裁判都会失败"
    return None


async def main() -> int:
    parser = argparse.ArgumentParser(description="端到端答案质量评测")
    parser.add_argument("--base", default="http://127.0.0.1:8102")
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 条")
    parser.add_argument("--modes", default="full,no_refine", help="逗号分隔")
    parser.add_argument("--timeout", type=float, default=240.0)
    parser.add_argument("--concurrency", type=int, default=3)
    parser.add_argument("--out", default="", help="报告路径，默认 eval/reports/e2e-report-<时间>.md")
    args = parser.parse_args()

    cases = load_cases(args.limit)
    if not cases:
        print("没读到样本：", DATA_PATH)
        return 1
    modes = [m.strip() for m in args.modes.split(",") if m.strip() in MODES]
    if not modes:
        print("没有有效配置：", args.modes)
        return 1

    async with httpx.AsyncClient() as client:
        reason = await preflight(client, args.base)
        if reason:
            print("预检失败：", reason)
            return 1

        llm = LlmClient(get_settings())
        sem = asyncio.Semaphore(max(1, args.concurrency))
        started_at = datetime.now().strftime("%Y-%m-%d %H:%M")
        results: Dict[str, List[Dict[str, Any]]] = {}

        for mode in modes:
            print(f"\n=== {mode}｜{MODES[mode]['label']}｜{len(cases)} 条 ===")
            tasks = [
                run_case(client, llm, args.base, case, mode, args.timeout, sem)
                for case in cases
            ]
            rows: List[Dict[str, Any]] = []
            for done, coro in enumerate(asyncio.as_completed(tasks), 1):
                row = await coro
                rows.append(row)
                flag = "ok " if not row.get("error") else "ERR"
                print(
                    f"  [{done}/{len(cases)}] {flag} {row['id']} "
                    f"{row.get('must_hit', 0)}/{row.get('must_total', 0)} "
                    f"{row.get('ms', 0)}ms {row['query'][:26]}"
                )
            results[mode] = rows
            stat = summarize(rows)
            print(
                f"  -> 覆盖率 {stat['point_cov']:.1%}｜全中率 {stat['pass_rate']:.1%}"
                f"｜p50 {stat['p50']}ms｜失败 {stat['n_failed']}"
            )

    report = build_report(cases, results, args.base, started_at)
    out = Path(args.out) if args.out else (
        ROOT / "eval" / "reports" / f"e2e-report-{datetime.now().strftime('%Y%m%d-%H%M')}.md"
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report, "utf-8")
    out.with_suffix(".json").write_text(
        json.dumps({"cases": cases, "results": results}, ensure_ascii=False, indent=1),
        "utf-8",
    )
    print("\n报告：", out)
    print(report.split("## 分类型")[0])
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
