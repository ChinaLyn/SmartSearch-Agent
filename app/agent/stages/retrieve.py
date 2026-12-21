"""② 召回：把本轮方向组装成并发任务，跑完所有数据源并做兜底。

一次召回：
- 每个方向一条网页通道（SearXNG）；可选每个方向一条博查通道；
- 第一轮额外带上图片（百度 / 360）、站内文章、站内用户，只跑最贴近原意的 head query；
- 所有任务并发执行（Semaphore 限流），谁先返回谁先上报 tool.completed；
- 免费引擎全空时，用博查把剩余方向补齐（failover）；
- 结果入队前统一预处理：注入扫描、引擎标记、来源等级。
"""

import asyncio
import time
from typing import AsyncIterator, Awaitable, Dict, List, Tuple

import httpx

from ...core.config import Settings
from ...core.events import emit
from ...core.models import ResultItem, SearchRequest
from ...observability.trace import Trace
from ...pipeline import authority
from ...pipeline.fusion import Channel
from ...pipeline.guard import scan
from ...sources import bocha, picture, posts, providers, searxng, users
from .state import SearchState

SOURCE_LABELS = {
    "web": "网页",
    "picture": "图片",
    "post": "站内文章",
    "user": "站内用户",
}

MAX_QUERIES = 5
CONCURRENCY = 4


def collect_queries(req: SearchRequest) -> List[str]:
    """原文放最前，去空、去重、截断，最多 MAX_QUERIES 条。"""
    raw = [req.query] + list(req.queries or [])
    queries: List[str] = []
    seen = set()
    for item in raw:
        text = (item or "").strip()
        if not text or text.lower() in seen:
            continue
        seen.add(text.lower())
        queries.append(text[:200])
        if len(queries) >= MAX_QUERIES:
            break
    return queries or [req.query.strip()]


def format_source_errors(errors: List[Tuple[str, str, str]]) -> str:
    """同一条源失败 N 次只报一句。

    实测里 SearXNG 熔断后一次搜索能刷出 5 条几乎一样的红字（而且第 1 轮的
    「没有返回结果」和第 2 轮的「熔断跳过」其实是同一件事的两个阶段），
    用户既看不清也懒得看，反而盖住了「本次结果只有一路源」这个关键信息。
    """
    grouped: Dict[str, List[str]] = {}
    for label, _query, error in errors:
        grouped.setdefault(label, []).append(error)
    parts: List[str] = []
    for label, rows in grouped.items():
        # 「已暂停 298 秒 / 299 秒」只差个位数，取第一条足够
        first = rows[0]
        if len(rows) > 1:
            # 说「次」不说「方向」：补检轮会新增方向，跟用户勾的个数对不上
            parts.append(f"{label}共 {len(rows)} 次检索失败：{first}")
        else:
            parts.append(f"{label}检索失败：{first}")
    return "；".join(parts)


class Round:
    """一轮召回的结果汇总（并入全局 state 之前的暂存）。"""

    def __init__(self) -> None:
        self.channels: List[Channel] = []
        self.counts: Dict[str, int] = {}
        self.warnings: List[str] = []
        self.total = 0
        # 免费引擎单独计数：博查 head 还在的话整体不为空，但方向覆盖已经缺了
        self.searxng_total = 0
        # 本轮计时起点：在 step.started 被消费之后才打点，与拆分前口径一致
        self.started_at = 0.0


class Retriever:
    """② 召回阶段：每个方向、每个数据源各算一条独立通道。"""

    def __init__(self, settings: Settings, client: httpx.AsyncClient):
        self.settings = settings
        self.client = client

    def _prepare(self, items: List[ResultItem]) -> List[ResultItem]:
        """召回后的统一处理：标注入风险、记引擎、标来源等级。"""
        for item in items:
            # 不可信内容先标记，重排时会被剔出候选
            item.flagged = scan(item.title, item.snippet)
            item.engine = str(item.extra.get("engine") or "")
            item.tier, item.tier_reason = authority.tier_detail(item.url)
        return items

    async def run_round(
        self, state: SearchState, result: Round, trace: Trace
    ) -> AsyncIterator[Dict]:
        """跑一轮召回：并发执行 → 兜底 → 并入 state，边跑边产出事件。

        本轮汇总写进调用方传入的 result，供编排器拼 retrieve#N 步骤与融合。
        """
        state.round_no += 1
        round_no = state.round_no
        pending = state.pending
        req = state.req
        yield emit(
            "step.started",
            {"step": "retrieve", "round": round_no, "queries": pending},
        )
        # yield 会挂起直到消费者拉下一个事件；计时必须放在其后，否则会把消费停顿算进召回耗时
        result.started_at = time.perf_counter()

        async for outcome in self._gather(self._build_jobs(pending, req, round_no), trace):
            label = outcome["key"]
            display = SOURCE_LABELS.get(label, label)
            if outcome["error"]:
                state.source_errors.append((display, outcome["query"], outcome["error"]))
                yield emit(
                    "tool.completed",
                    {
                        "tool": label,
                        "query": outcome["query"],
                        "count": 0,
                        "latency_ms": outcome["latency_ms"],
                        "error": outcome["error"],
                    },
                )
                continue

            found: List[ResultItem] = self._prepare(outcome["items"])
            if outcome["channel"].startswith("Q"):
                result.searxng_total += len(found)
            result.channels.append(Channel(name=outcome["channel"], items=found))
            result.counts[label] = result.counts.get(label, 0) + len(found)
            result.total += len(found)
            yield emit(
                "tool.completed",
                {
                    "tool": label,
                    "query": outcome["query"],
                    "count": len(found),
                    "latency_ms": outcome["latency_ms"],
                },
            )

        # SearXNG 全挂时免费引擎会一条不出（限流/封禁），此时把博查从「只跑 head」
        # 升级成「跑满所有方向」，否则整次搜索只能靠一条残腿走路。
        if (
            round_no == 1
            and not result.searxng_total
            and self.settings.bocha_ready
            and not self.settings.bocha_all_queries
            and len(pending) > 1
        ):
            yield emit("step.started", {"step": "failover", "queries": pending[1:]})
            rescued = 0
            for query, items, error in await self._failover(pending[1:], req, trace):
                if error:
                    result.warnings.append(f"博查兜底失败（{query[:20]}）：{error}")
                    continue
                if not items:
                    continue
                rescued += len(items)
                result.channels.append(
                    Channel(name="博查·兜底", items=self._prepare(items))
                )
            result.counts["web"] = result.counts.get("web", 0) + rescued
            result.total += rescued
            yield emit(
                "step.completed", {"step": "failover", "count": rescued, "latency_ms": 0}
            )
            if rescued:
                result.warnings.append(
                    f"免费引擎未返回结果，已自动改走博查补齐 {rescued} 条"
                )

        # 单 query 时没有第二个方向可补，博查 head 已经在跑了；
        # 能做的不是假装兜底，而是把「只有一路源」这个事实说清楚
        if (
            round_no == 1
            and not result.searxng_total
            and result.total
            and len(pending) == 1
        ):
            result.warnings.append(
                "免费引擎不可用，本次仅博查一路源，候选偏少属正常"
            )

        state.channels.extend(result.channels)
        state.warnings.extend(result.warnings)
        for key, value in result.counts.items():
            state.counts[key] = state.counts.get(key, 0) + value

    async def _failover(
        self, pending: List[str], req: SearchRequest, trace: Trace
    ) -> List[Tuple[str, List[ResultItem], str]]:
        """SearXNG 一条都没返回时，用博查把每个方向补一遍。"""

        async def one(query: str) -> Tuple[str, List[ResultItem], str]:
            try:
                items = await bocha.search(
                    self.client, self.settings, query, time_range=req.time_range
                )
                return query, list(items), ""
            except Exception as exc:  # noqa: BLE001 - 兜底失败只降级，不能拖垮主链路
                return query, [], str(exc)[:160]

        outcomes = await asyncio.gather(*(one(query) for query in pending))
        trace.add_span("retrieve:bocha-failover", kind="retrieval", queries=len(pending))
        return list(outcomes)

    def _build_jobs(
        self, pending: List[str], req: SearchRequest, round_no: int
    ) -> List[Tuple[str, str, str, Awaitable]]:
        """组装本轮要跑的任务：(通道标签, 展示名, query, 协程)。"""
        semaphore = asyncio.Semaphore(CONCURRENCY)
        jobs: List[Tuple[str, str, str, Awaitable]] = []
        for offset, query in enumerate(pending, start=1):
            index = offset if round_no == 1 else round_no * 10 + offset
            jobs.append(
                (
                    "web",
                    f"Q{index}",
                    query,
                    self._web(query, req, semaphore),
                )
            )
            # 默认博查只跑 head 省配额（下面那段）；做源间对比时把它打开，
            # 让每个方向都有同等质量的付费召回，否则比较的不是「源」而是「一路 vs 多路」。
            if self.settings.bocha_ready and self.settings.bocha_all_queries:
                jobs.append(
                    (
                        "web",
                        f"博查Q{index}",
                        query,
                        bocha.search(
                            self.client, self.settings, query, time_range=req.time_range
                        ),
                    )
                )

        # 其他数据源只跑第一轮，且只用第一个（最贴近原意）的 query
        if round_no == 1 and pending:
            head = pending[0]
            # 博查是第二路网页召回；默认只跑 head 省配额，免费引擎被限流时靠它兼底
            if self.settings.bocha_ready and not self.settings.bocha_all_queries:
                jobs.append(
                    (
                        "web",
                        "网页·博查",
                        head,
                        bocha.search(
                            self.client, self.settings, head, time_range=req.time_range
                        ),
                    )
                )
            if "web" in req.sources:
                for _key, ch_name, fn in providers.active_web_providers(self.settings):
                    jobs.append(
                        (
                            "web",
                            ch_name,
                            head,
                            fn(self.client, self.settings, head, None, req.time_range),
                        )
                    )
            if "picture" in req.sources and self.settings.picture_enabled:
                # 多源图片通道（百度 + 360 + Wikimedia + 已配置的 Serper/Brave），按原图 URL 做 RRF 融合
                size = self.settings.picture_count * 2
                for ch_name, pic_fn in picture.active_picture_providers(self.settings):
                    jobs.append(("picture", ch_name, head, pic_fn(self.client, head, size)))
            if "post" in req.sources and self.settings.es_ready:
                jobs.append(("post", "站内文章", head, posts.search(self.client, self.settings, head)))
            if "user" in req.sources and self.settings.mysql_ready:
                jobs.append(("user", "站内用户", head, users.search(self.settings, head)))
        return jobs

    async def _gather(
        self, jobs: List[Tuple[str, str, str, Awaitable]], trace: Trace
    ) -> AsyncIterator[Dict]:
        """并发执行，谁先返回谁先上报——时间线才有意义。"""

        async def run(label: str, channel: str, query: str, coro: Awaitable) -> Dict:
            span = trace.add_span(f"retrieve:{channel}", kind="retrieval", query=query[:60])
            started = time.perf_counter()
            try:
                items = await coro
                span.meta["result_size"] = len(items)
                return {
                    "key": label,
                    "channel": channel,
                    "query": query,
                    "items": list(items),
                    "error": "",
                    "latency_ms": int((time.perf_counter() - started) * 1000),
                }
            except asyncio.CancelledError:
                trace.finish(span, status="cancelled")
                raise
            except Exception as exc:  # noqa: BLE001 - 单路失败不能拖垮整次搜索
                trace.finish(span, status="error", error=str(exc))
                return {
                    "key": label,
                    "channel": channel,
                    "query": query,
                    "items": [],
                    "error": str(exc)[:200],
                    "latency_ms": int((time.perf_counter() - started) * 1000),
                }
            finally:
                if span.end is None:
                    trace.finish(span)

        tasks = {asyncio.create_task(run(*job)) for job in jobs}
        try:
            while tasks:
                done, tasks = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    yield task.result()
        finally:
            for task in tasks:
                task.cancel()

    async def _web(
        self,
        query: str,
        req: SearchRequest,
        semaphore: asyncio.Semaphore,
    ) -> List[ResultItem]:
        async with semaphore:
            return await searxng.search(
                self.client,
                self.settings,
                query,
                time_range=req.time_range,
                site=req.site,
            )
