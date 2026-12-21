"""Phase 3：轻量 MCP Server 入口（基于官方 mcp FastMCP）。

将 SmartSearch Agent 的核心能力以标准 Model Context Protocol 暴露出去，
可直接接入 Cursor、Claude Desktop 或任何支持 MCP 的客户端：
- smart_search  多源聚合检索 + RRF/BM25 融合 + 重排 + 可信引用速览
- plan_query    查询改写、策略分解、数据源路由与模糊澄清
- read_webpage  带 SSRF 防护与注入隔离的网页正文深读

启动方式（需先安装可选依赖 `uv add mcp`）：
    uv run python -m app.mcp_server
"""

import json

import httpx

from .agent.orchestrator import SearchOrchestrator
from .core.config import get_settings
from .core.llm import LlmClient
from .core.models import SearchRequest
from .sources import reader


def create_mcp_server():
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as exc:
        raise RuntimeError(
            "未安装 mcp SDK。请先执行 `uv add mcp` 后再启动 MCP Server。"
        ) from exc

    mcp = FastMCP("smart-search-agent")
    settings = get_settings()

    @mcp.tool()
    async def smart_search(
        query: str,
        deep_read: bool = False,
        rerank: bool = True,
        summarize: bool = True,
    ) -> str:
        """执行多源聚合搜索并返回带引用编号的速览与权威结果列表。"""
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
            orch = SearchOrchestrator(settings, LlmClient(settings, client), client)
            resp = await orch.search(
                SearchRequest(
                    query=query,
                    sources=["web"],
                    rerank=rerank,
                    summarize=summarize,
                    deep_read=deep_read,
                )
            )
        return json.dumps(
            {
                "query": resp.query,
                "summary": resp.summary,
                "citation_audit": resp.citation_audit,
                "usage": resp.usage,
                "results": [
                    {"ref": r.ref, "title": r.title, "url": r.url, "tier": r.tier, "score": r.score}
                    for r in resp.results[:8]
                ],
            },
            ensure_ascii=False,
        )

    @mcp.tool()
    async def plan_query(text: str, language: str = "zh") -> str:
        """把口语化需求改写为 3~5 个搜索方向并给出路由与澄清建议。"""
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
            orch = SearchOrchestrator(settings, LlmClient(settings, client), client)
            resp = await orch.plan(text, language)
        return resp.model_dump_json()

    @mcp.tool()
    async def read_webpage(url: str, query: str = "") -> str:
        """安全抓取单个网页正文并按关键词摘录（内置 SSRF 与 Prompt 注入防护）。"""
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            excerpt, layer = await reader.read_url(client, url, query, settings)
        return json.dumps({"url": url, "layer": layer, "excerpt": excerpt}, ensure_ascii=False)

    return mcp


def main() -> None:
    server = create_mcp_server()
    server.run()


if __name__ == "__main__":
    main()
