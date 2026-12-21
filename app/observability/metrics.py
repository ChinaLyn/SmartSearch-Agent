"""跨请求指标与 run 归档（p50 / p95 等聚合指标）。

生产上先看 p50 / p95 而不是平均值：1s、1s、1s、1s、20s 平均 4.8s，
但实际上用户每次都可能撞上那 20 秒。

这里的实现刻意做到「够用就好」：进程内环形缓冲，不引 Prometheus。
要接监控时把 snapshot() 的内容暴露成 gauge/histogram 即可。
"""

import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional


def _percentile(values: List[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(ratio * (len(ordered) - 1)))))
    return round(ordered[index], 1)


class MetricsStore:
    def __init__(self, capacity: int = 300):
        self.capacity = capacity
        self.runs: Deque[Dict[str, Any]] = deque(maxlen=capacity)
        self.traces: Dict[str, Dict[str, Any]] = {}

    # ---------- 写入 ----------
    def record(self, trace_dict: Dict[str, Any], **fields: Any) -> None:
        run_id = trace_dict.get("run_id", "")
        record = {
            "run_id": run_id,
            "at": int(time.time()),
            "total_ms": trace_dict.get("total_ms", 0),
            **fields,
        }
        self.runs.append(record)
        if run_id:
            self.traces[run_id] = trace_dict
            if len(self.traces) > self.capacity:
                # 按创建时间淘汰最旧的一批
                overflow = len(self.traces) - self.capacity
                for key in list(self.traces)[:overflow]:
                    self.traces.pop(key, None)

    def get_trace(self, run_id: str) -> Optional[Dict[str, Any]]:
        return self.traces.get(run_id)

    # ---------- 读取 ----------
    def snapshot(self) -> Dict[str, Any]:
        runs = list(self.runs)
        total = len(runs)
        if not total:
            return {"runs_total": 0, "window": self.capacity}

        took = [float(item.get("total_ms", 0)) for item in runs]
        retrieve = [float(item.get("retrieve_ms", 0)) for item in runs if item.get("retrieve_ms") is not None]
        rerank = [float(item.get("rerank_ms", 0)) for item in runs if item.get("rerank_ms") is not None]
        summary = [float(item.get("summary_ms", 0)) for item in runs if item.get("summary_ms") is not None]
        errors = sum(1 for item in runs if item.get("status") != "ok")
        cached = sum(1 for item in runs if item.get("cached"))
        refined = sum(1 for item in runs if item.get("refined"))
        empty = sum(1 for item in runs if not item.get("results"))

        prompt_tokens = sum(int((item.get("usage") or {}).get("prompt_tokens", 0)) for item in runs)
        completion_tokens = sum(int((item.get("usage") or {}).get("completion_tokens", 0)) for item in runs)
        total_tokens = sum(int((item.get("usage") or {}).get("total_tokens", 0)) for item in runs)
        estimated_cost = round(
            sum(float((item.get("usage") or {}).get("estimated_cost", 0.0)) for item in runs), 6
        )

        def avg(values: List[float]) -> float:
            return round(sum(values) / len(values), 1) if values else 0.0

        return {
            "runs_total": total,
            "window": self.capacity,
            "status_ok_rate": round((total - errors) / total, 4),
            "cache_hit_rate": round(cached / total, 4),
            "refine_rate": round(refined / total, 4),
            "empty_result_rate": round(empty / total, 4),
            "latency_ms": {
                "avg": avg(took),
                "p50": _percentile(took, 0.5),
                "p95": _percentile(took, 0.95),
                "max": round(max(took), 1),
            },
            "retrieve_ms": {"avg": avg(retrieve), "p95": _percentile(retrieve, 0.95)},
            "rerank_ms": {"avg": avg(rerank), "p95": _percentile(rerank, 0.95)},
            "summary_ms": {"avg": avg(summary), "p95": _percentile(summary, 0.95)},
            "tokens": {
                "prompt_total": prompt_tokens,
                "completion_total": completion_tokens,
                "total": total_tokens,
                "avg_per_run": round(total_tokens / total, 1),
                "estimated_cost_total": estimated_cost,
            },
            "candidates_avg": avg([float(item.get("candidates", 0)) for item in runs]),
            "results_avg": avg([float(item.get("results", 0)) for item in runs]),
            "recent": runs[-10:],
        }