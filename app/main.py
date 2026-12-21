"""FastAPI 入口。

    POST /api/plan            提示词优化 + 路由
    POST /api/search          一次拿全结果（含 steps / trace_id）
    POST /api/search/stream   SSE 事件流：边召回边出结果，速览逐字返回
    GET  /api/trace/{run_id}  单次 run 的因果链
    GET  /api/metrics         跨请求指标（p50 / p95 / 命中率）
"""

from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .agent.orchestrator import SearchOrchestrator
from .agent.tools import ToolAgent
from .core.config import get_settings
from .core.events import to_sse
from .core.llm import LlmClient, LlmError
from .core.models import (
    HealthResponse,
    PlanRequest,
    PlanResponse,
    SearchRequest,
    SearchResponse,
)
from .observability.metrics import MetricsStore
from .sources import searxng

BASE_DIR = Path(__file__).resolve().parent.parent
WEB_DIR = BASE_DIR / "web"

SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    # 反代（nginx）默认会缓冲，关掉才能真流式
    "X-Accel-Buffering": "no",
}


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    client = httpx.AsyncClient(timeout=30.0, follow_redirects=True)
    llm = LlmClient(settings, client)
    metrics = MetricsStore(settings.trace_capacity)

    app.state.settings = settings
    app.state.client = client
    app.state.llm = llm
    app.state.metrics = metrics
    orchestrator = SearchOrchestrator(settings, llm, client, metrics)
    app.state.orchestrator = orchestrator
    app.state.tool_agent = ToolAgent(settings, llm, client, orchestrator)
    yield
    await client.aclose()


app = FastAPI(title="Smart Search Agent", version="0.2.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")


@app.exception_handler(RequestValidationError)
async def on_validation_error(request: Request, exc: RequestValidationError):
    messages = [
        f"{'.'.join(str(p) for p in err.get('loc', [])[1:])}: {err.get('msg')}"
        for err in exc.errors()
    ]
    return JSONResponse(
        status_code=400, content={"detail": "；".join(messages) or "参数不合法"}
    )


def _orchestrator(request: Request) -> SearchOrchestrator:
    return request.app.state.orchestrator


@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(WEB_DIR / "index.html")


@app.get("/api/health", response_model=HealthResponse)
async def health(request: Request):
    settings = request.app.state.settings
    client: httpx.AsyncClient = request.app.state.client

    searxng_ready = False
    notes = []
    try:
        resp = await client.get(
            settings.searxng_url.rstrip("/") + "/search",
            params={"q": "ping", "format": "json", "pageno": 1},
            timeout=6,
        )
        content_type = resp.headers.get("content-type", "")
        if resp.status_code == 403:
            notes.append("SearXNG 返回 403：请把 searxng/settings.yml 的 limiter 设为 false")
        elif "json" in content_type:
            searxng_ready = True
        elif resp.status_code < 400:
            notes.append("SearXNG 可访问但未开启 JSON：请在 search.formats 中加入 json 并重启容器")
    except httpx.HTTPError as exc:
        notes.append(f"SearXNG 不可达（{settings.searxng_url}）：{exc}")

    if not settings.llm_ready:
        notes.append("未配置 LLM_API_KEY：当前只能使用本地规则拆分关键词，且无重排、自评与速览")
    if not settings.bocha_ready:
        notes.append(
            "未配置 BOCHA_API_KEY：只有 SearXNG 免费引擎（sogou/360search），"
            "高频检索可能被反爬限流导致结果为空"
        )
    if not settings.picture_enabled:
        notes.append("图片搜索已关闭（PICTURE_ENABLED=false）")
    if not settings.es_ready:
        notes.append("未配置 ES_URL：站内文章搜索已禁用")
    if not settings.mysql_ready:
        notes.append("未配置 MYSQL_DSN：站内用户搜索已禁用")

    return HealthResponse(
        llm_ready=settings.llm_ready,
        llm_model=settings.llm_model,
        searxng_ready=searxng_ready,
        searxng_state=searxng.state(),
        sources=settings.enabled_sources(),
        notes=notes,
        features=settings.feature_flags(),
    )


@app.post("/api/plan", response_model=PlanResponse)
async def plan(payload: PlanRequest, request: Request):
    try:
        return await _orchestrator(request).plan(
            payload.text, payload.language, payload.session_id
        )
    except LlmError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/search", response_model=SearchResponse)
async def search(payload: SearchRequest, request: Request):
    try:
        return await _orchestrator(request).search(payload)
    except LlmError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/search/stream")
async def search_stream(payload: SearchRequest, request: Request):
    """SSE 版检索。用 POST + fetch 读流，而不是 EventSource：

    EventSource 只能 GET、带不了 JSON body，而且没法主动 abort；
    这里前端用 AbortController 断流，服务端的生成器会被真正取消，
    不会出现「按钮藏了但后台还在烧 token」。
    """
    orchestrator = _orchestrator(request)

    async def event_source():
        try:
            async for event in orchestrator.stream(payload):
                yield to_sse(event["event"], event["data"])
        except LlmError as exc:
            yield to_sse("run.failed", {"error": str(exc)})

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


@app.get("/api/trace/{run_id}")
async def get_trace(run_id: str, request: Request):
    metrics: MetricsStore = request.app.state.metrics
    trace = metrics.get_trace(run_id)
    if trace is None:
        raise HTTPException(status_code=404, detail="未找到该 run（可能已被淘汰或服务重启）")
    return trace


@app.get("/api/metrics")
async def get_metrics(request: Request):
    metrics: MetricsStore = request.app.state.metrics
    return metrics.snapshot()


@app.get("/api/session/{session_id}")
async def get_session(session_id: str, request: Request):
    sess = _orchestrator(request).sessions.get(session_id)
    if sess is None:
        raise HTTPException(status_code=404, detail="未找到该会话（可能已过期或被清空）")
    return sess.to_dict()


@app.delete("/api/session/{session_id}")
async def delete_session(session_id: str, request: Request):
    deleted = _orchestrator(request).sessions.delete(session_id)
    return {"session_id": session_id, "deleted": deleted}


@app.post("/api/agent/run")
async def run_tool_agent(payload: PlanRequest, request: Request):
    """原生 Function Calling 动态工具调用入口。"""
    try:
        return await request.app.state.tool_agent.run(
            payload.text, session_id=payload.session_id
        )
    except LlmError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc