"""核心基础设施单元测试：JSON 提取、Token 并发隔离、LLM 重试、LRU 缓存、Metrics 聚合。"""

import asyncio
import time
import unittest

import httpx

from app.agent.orchestrator import SearchOrchestrator
from app.core.config import Settings
from app.core.llm import LlmClient, LlmError, extract_json, record_usage, track_usage
from app.core.models import SearchResponse
from app.observability.metrics import MetricsStore


class TestExtractJson(unittest.TestCase):
    def test_extracts_fenced_and_wrapped_json(self):
        self.assertEqual(extract_json('```json\n{"ok": true}\n```'), {"ok": True})
        self.assertEqual(extract_json('好的，结果如下：{"items": [1, 2]} 以上。'), {"items": [1, 2]})

    def test_raises_on_invalid_json(self):
        with self.assertRaises(LlmError):
            extract_json("这里没有任何 JSON")


class TestUsageTrackingAndRetry(unittest.IsolatedAsyncioTestCase):
    async def test_usage_tracker_concurrent_isolation(self):
        async def worker(prompt_tok: int, comp_tok: int):
            with track_usage(price_input_per_1m=2.0, price_output_per_1m=8.0) as usage:
                await asyncio.sleep(0.01)
                record_usage({"prompt_tokens": prompt_tok, "completion_tokens": comp_tok})
                await asyncio.sleep(0.01)
                record_usage({"prompt_tokens": prompt_tok, "completion_tokens": comp_tok})
                return usage.to_dict()

        r1, r2 = await asyncio.gather(worker(100, 50), worker(1000, 500))
        self.assertEqual(r1["prompt_tokens"], 200)
        self.assertEqual(r1["completion_tokens"], 100)
        self.assertEqual(r1["calls"], 2)
        self.assertEqual(r2["prompt_tokens"], 2000)
        self.assertEqual(r2["completion_tokens"], 1000)
        self.assertGreater(r2["estimated_cost"], r1["estimated_cost"])

    async def test_llm_retries_on_429_and_records_usage(self):
        calls = {"count": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["count"] += 1
            if calls["count"] == 1:
                return httpx.Response(429, text="rate limited")
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": '{"status": "ok"}'}}],
                    "usage": {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150},
                },
            )

        transport = httpx.MockTransport(handler)
        settings = Settings(
            llm_api_key="sk-test-key",
            llm_max_retries=2,
            llm_retry_base_delay=0.01,
        )
        async with httpx.AsyncClient(transport=transport) as client:
            llm = LlmClient(settings, client)
            with track_usage() as usage:
                result = await llm.chat_json("sys", "user")

        self.assertEqual(result, {"status": "ok"})
        self.assertEqual(calls["count"], 2)
        self.assertEqual(usage.total_tokens, 150)
        self.assertEqual(usage.calls, 1)


class TestOrchestratorLRUCacheAndMetrics(unittest.TestCase):
    def test_lru_cache_eviction_and_ttl(self):
        settings = Settings(cache_max_size=2, cache_ttl=60)
        orch = SearchOrchestrator(settings, LlmClient(settings), httpx.AsyncClient())
        r1 = SearchResponse(query="q1")
        r2 = SearchResponse(query="q2")
        r3 = SearchResponse(query="q3")

        orch._cache_put("k1", r1)
        orch._cache_put("k2", r2)
        # 访问 k1 使其成为最近使用
        self.assertIsNotNone(orch._cache_get("k1"))
        # 写入 k3 应淘汰最久未用的 k2，而非清空全部
        orch._cache_put("k3", r3)
        self.assertIsNotNone(orch._cache_get("k1"))
        self.assertIsNone(orch._cache_get("k2"))
        self.assertIsNotNone(orch._cache_get("k3"))

        # 模拟 TTL 过期
        orch._cache["k1"] = (time.time() - 1, r1)
        self.assertIsNone(orch._cache_get("k1"))

    def test_metrics_aggregates_tokens(self):
        store = MetricsStore(capacity=10)
        store.record(
            {"run_id": "r1", "total_ms": 1000},
            status="ok",
            results=5,
            candidates=10,
            usage={"prompt_tokens": 500, "completion_tokens": 100, "total_tokens": 600, "estimated_cost": 0.0018},
        )
        store.record(
            {"run_id": "r2", "total_ms": 2000},
            status="ok",
            results=8,
            candidates=12,
            usage={"prompt_tokens": 700, "completion_tokens": 200, "total_tokens": 900, "estimated_cost": 0.0030},
        )
        snap = store.snapshot()
        self.assertEqual(snap["tokens"]["total"], 1500)
        self.assertEqual(snap["tokens"]["avg_per_run"], 750.0)
        self.assertAlmostEqual(snap["tokens"]["estimated_cost_total"], 0.0048, places=6)


if __name__ == "__main__":
    unittest.main()
