"""OpenAI 兼容协议的极简客户端（httpx），不绑定任何厂商 SDK。

内置三项生产级基础能力：
1. 请求级 Token 与成本追踪（contextvars 隔离，并发 gather 也不会跨请求串台）；
2. 429 / 5xx / 网络抖动指数退避重试；
3. 并发信号量限流，避免分批重排瞬间打满上游速率限制。
"""

import asyncio
import contextvars
import json
import re
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator, Dict, Iterator, Optional

import httpx

from .config import Settings

RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class LlmError(RuntimeError):
    """大模型调用失败，message 直接面向用户展示。"""


@dataclass
class UsageTracker:
    """单次请求的 LLM 用量账本，由 contextvars 绑定到当前协程上下文。"""

    price_input_per_1m: float = 2.0
    price_output_per_1m: float = 8.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    calls: int = 0

    def add(self, usage: Optional[Dict[str, Any]]) -> None:
        self.calls += 1
        if not isinstance(usage, dict):
            return
        prompt = int(usage.get("prompt_tokens") or 0)
        completion = int(usage.get("completion_tokens") or 0)
        total = int(usage.get("total_tokens") or (prompt + completion))
        self.prompt_tokens += max(0, prompt)
        self.completion_tokens += max(0, completion)
        self.total_tokens += max(0, total)

    @property
    def estimated_cost(self) -> float:
        cost = (
            self.prompt_tokens * self.price_input_per_1m
            + self.completion_tokens * self.price_output_per_1m
        ) / 1_000_000.0
        return round(cost, 6)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "calls": self.calls,
            "estimated_cost": self.estimated_cost,
        }


_current_usage: contextvars.ContextVar[Optional[UsageTracker]] = contextvars.ContextVar(
    "smart_search_llm_usage", default=None
)


@contextmanager
def track_usage(
    price_input_per_1m: float = 2.0, price_output_per_1m: float = 8.0
) -> Iterator[UsageTracker]:
    """为当前请求开启独立的 Token 账本，asyncio.gather 子任务自动继承。"""
    tracker = UsageTracker(
        price_input_per_1m=price_input_per_1m,
        price_output_per_1m=price_output_per_1m,
    )
    token = _current_usage.set(tracker)
    try:
        yield tracker
    finally:
        _current_usage.reset(token)


def record_usage(usage: Optional[Dict[str, Any]]) -> None:
    tracker = _current_usage.get()
    if tracker is not None:
        tracker.add(usage)


def extract_json(text: str) -> Any:
    """从模型输出里抠出 JSON：兼容 ```json 围栏、前后寒暄、截断。"""
    if not text:
        raise LlmError("模型返回为空")
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json|JSON)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass

    starts = [i for i in (cleaned.find("{"), cleaned.find("[")) if i >= 0]
    if not starts:
        raise LlmError("模型没有返回 JSON")
    start = min(starts)
    for end in (cleaned.rfind("}"), cleaned.rfind("]")):
        if end > start:
            try:
                return json.loads(cleaned[start : end + 1])
            except json.JSONDecodeError:
                continue
    raise LlmError("模型返回的 JSON 无法解析")


class LlmClient:
    def __init__(self, settings: Settings, client: Optional[httpx.AsyncClient] = None):
        self.settings = settings
        self._client = client or httpx.AsyncClient(timeout=settings.llm_timeout)
        self._semaphore = asyncio.Semaphore(max(1, settings.llm_max_concurrency))

    @property
    def ready(self) -> bool:
        return self.settings.llm_ready

    @property
    def url(self) -> str:
        return self.settings.llm_base_url.rstrip("/") + "/chat/completions"

    async def chat(
        self, system: str, user: str, json_mode: bool = True, temperature: Optional[float] = None
    ) -> str:
        if not self.ready:
            raise LlmError("未配置 LLM_API_KEY，无法调用大模型")

        payload: dict = {
            "model": self.settings.llm_model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": (
                self.settings.llm_temperature if temperature is None else temperature
            ),
            "stream": False,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        headers = {
            "Authorization": f"Bearer {self.settings.llm_api_key}",
            "Content-Type": "application/json",
        }

        resp = await self._post(payload, headers)
        # 部分兼容实现不支持 response_format，降级重试一次
        if resp.status_code == 400 and json_mode:
            payload.pop("response_format", None)
            resp = await self._post(payload, headers)

        if resp.status_code >= 400:
            raise LlmError(f"大模型接口返回 {resp.status_code}：{resp.text[:300]}")

        try:
            data = resp.json()
            record_usage(data.get("usage"))
            return data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, ValueError) as exc:
            raise LlmError(f"大模型返回结构异常：{exc}") from exc

    async def chat_json(self, system: str, user: str, temperature: float = 0.0) -> Any:
        """需要复现的环节（打分 / 自评）默认 0 温度：
        同一批候选两次跑出两种排序，评测就没法比，用户也会觉得“时好时坏”。"""
        return extract_json(await self.chat(system, user, True, temperature))

    async def chat_with_tools(
        self,
        messages: list,
        tools: list,
        tool_choice: str = "auto",
        temperature: Optional[float] = None,
    ) -> Dict[str, Any]:
        """原生 OpenAI Function Calling 接口，返回 assistant message（含 content / tool_calls）。"""
        if not self.ready:
            raise LlmError("未配置 LLM_API_KEY，无法调用大模型")

        payload: dict = {
            "model": self.settings.llm_model,
            "messages": messages,
            "tools": tools,
            "tool_choice": tool_choice,
            "temperature": (
                self.settings.llm_temperature if temperature is None else temperature
            ),
            "stream": False,
        }
        headers = {
            "Authorization": f"Bearer {self.settings.llm_api_key}",
            "Content-Type": "application/json",
        }
        resp = await self._post(payload, headers)
        if resp.status_code >= 400:
            raise LlmError(f"大模型工具调用接口返回 {resp.status_code}：{resp.text[:300]}")
        try:
            data = resp.json()
            record_usage(data.get("usage"))
            return data["choices"][0]["message"]
        except (KeyError, IndexError, ValueError) as exc:
            raise LlmError(f"大模型工具调用返回结构异常：{exc}") from exc

    async def stream(
        self, system: str, user: str, temperature: Optional[float] = None
    ) -> AsyncIterator[str]:
        """流式输出纯文本（用于「AI 速览」逐字显示）。

        默认携带 stream_options={"include_usage": True} 采集真实 Token；
        若兼容接口返回 400 不支持该参数，自动去掉并重试一次。
        """
        if not self.ready:
            raise LlmError("未配置 LLM_API_KEY，无法调用大模型")

        payload: dict = {
            "model": self.settings.llm_model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": self.settings.llm_temperature if temperature is None else temperature,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        headers = {
            "Authorization": f"Bearer {self.settings.llm_api_key}",
            "Content-Type": "application/json",
        }

        usage_recorded = False
        async with self._semaphore:
            for attempt in range(2):
                try:
                    async with self._client.stream(
                        "POST",
                        self.url,
                        json=payload,
                        headers=headers,
                        timeout=self.settings.llm_timeout,
                    ) as resp:
                        if resp.status_code == 400 and "stream_options" in payload and attempt == 0:
                            await resp.aread()
                            payload.pop("stream_options", None)
                            continue
                        if resp.status_code >= 400:
                            body = (await resp.aread()).decode("utf-8", "replace")[:300]
                            raise LlmError(f"大模型接口返回 {resp.status_code}：{body}")
                        async for line in resp.aiter_lines():
                            if not line or not line.startswith("data:"):
                                continue
                            chunk = line[5:].strip()
                            if chunk == "[DONE]":
                                break
                            try:
                                data = json.loads(chunk)
                            except json.JSONDecodeError:
                                continue
                            if isinstance(data.get("usage"), dict) and not usage_recorded:
                                record_usage(data["usage"])
                                usage_recorded = True
                            try:
                                piece = (data.get("choices") or [{}])[0].get("delta", {}).get("content") or ""
                            except (IndexError, AttributeError, TypeError):
                                piece = ""
                            if piece:
                                yield piece
                        if not usage_recorded:
                            record_usage(None)
                        return
                except httpx.TimeoutException as exc:
                    raise LlmError(
                        f"连接大模型超时（{self.settings.llm_timeout:.0f}s），请检查 LLM_BASE_URL 与网络"
                    ) from exc
                except httpx.HTTPError as exc:
                    raise LlmError(f"连接大模型失败：{exc}") from exc

    async def _post(self, payload: dict, headers: dict) -> httpx.Response:
        max_retries = max(0, self.settings.llm_max_retries)
        base_delay = max(0.0, self.settings.llm_retry_base_delay)

        async with self._semaphore:
            for attempt in range(max_retries + 1):
                try:
                    resp = await self._client.post(
                        self.url, json=payload, headers=headers, timeout=self.settings.llm_timeout
                    )
                except httpx.TimeoutException as exc:
                    if attempt < max_retries:
                        await asyncio.sleep(base_delay * (2**attempt))
                        continue
                    raise LlmError(
                        f"连接大模型超时（{self.settings.llm_timeout:.0f}s），请检查 LLM_BASE_URL 与网络"
                    ) from exc
                except httpx.HTTPError as exc:
                    if attempt < max_retries:
                        await asyncio.sleep(base_delay * (2**attempt))
                        continue
                    raise LlmError(f"连接大模型失败：{exc}") from exc

                if resp.status_code in RETRYABLE_STATUS and attempt < max_retries:
                    await asyncio.sleep(base_delay * (2**attempt))
                    continue
                return resp

        raise LlmError("大模型请求重试耗尽")
