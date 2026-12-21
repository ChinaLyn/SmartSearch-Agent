"""Phase 2 & Phase 3 单元测试：多搜索源、Deep Read、多轮会话、原生 Tool Calling。"""

import json
import unittest

import httpx

from app.agent.orchestrator import SearchOrchestrator
from app.agent.tools import ToolAgent
from app.core.config import Settings
from app.core.llm import LlmClient
from app.core.session import SessionStore
from app.sources import providers, reader


def _u(host: str, path: str = "/", scheme: str = "https") -> str:
    return scheme + "://" + host + path


class TestSessionStore(unittest.TestCase):
    def test_session_history_and_lru_eviction(self):
        store = SessionStore(max_size=2, ttl=600, max_turns=2)
        store.append_turn("s1", "FastAPI 怎么用 SSE", summary="使用 StreamingResponse")
        store.append_turn("s1", "那它怎么取消", rewritten_query="FastAPI SSE 如何取消连接", summary="配合 AbortController")
        store.append_turn("s2", "Redis 持久化", summary="RDB 与 AOF")
        sess1 = store.get("s1")
        self.assertIsNotNone(sess1)
        self.assertIn("FastAPI SSE 如何取消连接", sess1.history_text())
        store.append_turn("s3", "Go 并发", summary="goroutine")
        self.assertIsNotNone(store.get("s1"))
        self.assertIsNone(store.get("s2"))
        self.assertIsNotNone(store.get("s3"))


class TestDeepReader(unittest.TestCase):
    def test_ssrf_protection(self):
        self.assertFalse(reader.is_safe_url(_u("127.0.0.1:8080", "/admin", "http"))[0])
        self.assertFalse(reader.is_safe_url(_u("10.0.0.1", "/internal", "http"))[0])
        self.assertFalse(reader.is_safe_url(_u("169.254.169.254", "/latest", "http"))[0])
        self.assertFalse(reader.is_safe_url(_u("localhost:8102", "/", "http"))[0])
        self.assertFalse(reader.is_safe_url(_u("", "/etc/passwd", "file"))[0])
        self.assertTrue(reader.is_safe_url(_u("docs.test", "/3/"))[0])

    def test_extract_main_text_and_relevant_excerpt(self):
        html = (
            "<html><body><nav>导航栏菜单</nav>"
            "<article><p>第一段无关闲聊内容。</p>"
            "<p>Spring REQUIRES_NEW 传播行为会挂起当前事务并开启独立新事务，适用于审计日志落库。</p>"
            "</article><footer>页脚版权</footer></body></html>"
        )
        text = reader.extract_main_text(html)
        self.assertNotIn("导航栏菜单", text)
        self.assertNotIn("页脚版权", text)
        excerpt = reader.select_relevant_excerpt(text, "REQUIRES_NEW 事务", max_chars=60)
        self.assertIn("REQUIRES_NEW", excerpt)


class TestProvidersAndToolAgent(unittest.IsolatedAsyncioTestCase):
    async def test_active_web_providers_registry(self):
        settings = Settings(
            tavily_api_key="tvly-test",
            zhipu_api_key="zp-test",
            qianfan_api_key="qf-test",
            serper_api_key="sp-test",
            brave_api_key="br-test",
            github_enabled=True,
        )
        names = [name for name, _, _ in providers.active_web_providers(settings)]
        self.assertEqual(names, ["tavily", "zhipu", "qianfan", "serper", "brave", "github"])

    async def test_tavily_and_github_parsing(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if "tavily" in str(request.url):
                return httpx.Response(
                    200,
                    json={
                        "results": [
                            {"title": "FastAPI Docs", "url": _u("fastapi.test", "/docs"), "content": "FastAPI async guide"}
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "full_name": "tiangolo/fastapi",
                            "html_url": _u("github.test", "/tiangolo/fastapi"),
                            "stargazers_count": 80000,
                            "language": "Python",
                            "description": "FastAPI framework",
                        }
                    ]
                },
            )

        settings = Settings(tavily_api_key="tvly-test", github_enabled=True)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            tv = await providers.search_tavily(client, settings, "FastAPI")
            gh = await providers.search_github(client, settings, "FastAPI")
        self.assertEqual(tv[0].extra["engine"], "tavily")
        self.assertEqual(gh[0].extra["engine"], "github")
        self.assertIn("80000", gh[0].snippet)

    async def test_tool_agent_clarification_loop(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "ask_clarification",
                                            "arguments": json.dumps(
                                                {"question": "请问您用的是哪个框架版本？", "options": ["Spring Boot 2.x", "Spring Boot 3.x"]},
                                                ensure_ascii=False,
                                            ),
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 25, "total_tokens": 125},
                },
            )

        settings = Settings(llm_api_key="sk-test-key")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            llm = LlmClient(settings, client)
            orch = SearchOrchestrator(settings, llm, client)
            agent = ToolAgent(settings, llm, client, orch)
            result = await agent.run("报错了怎么办")

        self.assertTrue(result["need_clarification"])
        self.assertEqual(len(result["clarify_questions"]), 2)
        self.assertEqual(result["usage"]["total_tokens"], 125)


if __name__ == "__main__":
    unittest.main()
