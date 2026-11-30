"""Agent 事件（讲义 6.3：聊天框不够，前端必须知道 Agent 在做什么）。

事件命名对齐 AG-UI 的最小集合，让前端可以直接拿去做轨迹时间线：

    run.started        一次搜索开始
    step.started       某个阶段开始（plan / retrieve / fuse / judge / rerank / summarize）
    tool.started       某个具体通道开始（searxng / post / user / picture）
    tool.completed     通道返回，带条数与耗时
    results.partial    召回+融合完成，先给一版结果（让首屏不用等大模型）
    summary.delta      速览逐字产出
    run.completed      最终结果（含 steps / trace_id，和 /api/search 的响应体一致）
    run.failed         失败
"""

import json
from typing import Any, Dict


def emit(event: str, data: Dict[str, Any]) -> Dict[str, Any]:
    """事件在进程内的表示，编排器直接 yield 它。"""
    return {"event": event, "data": data}


def to_sse(event: str, data: Dict[str, Any]) -> str:
    """转成 text/event-stream 的一帧。

    data 里如果带换行（比如模型输出的速览），json.dumps 会转义成 \\n，
    所以这里不会破坏 SSE 的「一行一个 data:」格式。
    """
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event}\ndata: {payload}\n\n"


def delta_piece(text: str) -> Dict[str, Any]:
    """把流式的一段文本包成 summary.delta 的数据。"""
    return {"text": text}