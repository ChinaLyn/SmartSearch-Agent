"""OpenAI 兼容协议的极简客户端（httpx），不绑定任何厂商 SDK。"""

import json
import re
from typing import Any, AsyncIterator, Optional

import httpx

from .config import Settings


class LlmError(RuntimeError):
    """大模型调用失败，message 直接面向用户展示。"""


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
            return data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, ValueError) as exc:
            raise LlmError(f"大模型返回结构异常：{exc}") from exc

    async def chat_json(self, system: str, user: str, temperature: float = 0.0) -> Any:
        """需要复现的环节（打分 / 自评）默认 0 温度：
        同一批候选两次跑出两种排序，评测就没法比，用户也会觉得“时好时坏”。"""
        return extract_json(await self.chat(system, user, True, temperature))

    async def stream(
        self, system: str, user: str, temperature: Optional[float] = None
    ) -> AsyncIterator[str]:
        """流式输出纯文本（用于「AI 速览」逐字显示）。

        只处理 SSE 的 data: 行，遇到 [DONE] 结束；解析失败的分片直接跳过，
        宁可少几个字也不要因为一个脏分片把整段摘要丢掉。
        """
        if not self.ready:
            raise LlmError("未配置 LLM_API_KEY，无法调用大模型")

        payload = {
            "model": self.settings.llm_model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": self.settings.llm_temperature if temperature is None else temperature,
            "stream": True,
        }
        headers = {
            "Authorization": f"Bearer {self.settings.llm_api_key}",
            "Content-Type": "application/json",
        }

        try:
            async with self._client.stream(
                "POST",
                self.url,
                json=payload,
                headers=headers,
                timeout=self.settings.llm_timeout,
            ) as resp:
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
                        piece = data["choices"][0]["delta"].get("content") or ""
                    except (json.JSONDecodeError, KeyError, IndexError, TypeError):
                        continue
                    if piece:
                        yield piece
        except httpx.TimeoutException as exc:
            raise LlmError(
                f"连接大模型超时（{self.settings.llm_timeout:.0f}s），请检查 LLM_BASE_URL 与网络"
            ) from exc
        except httpx.HTTPError as exc:
            raise LlmError(f"连接大模型失败：{exc}") from exc

    async def _post(self, payload: dict, headers: dict) -> httpx.Response:
        try:
            return await self._client.post(
                self.url, json=payload, headers=headers, timeout=self.settings.llm_timeout
            )
        except httpx.TimeoutException as exc:
            raise LlmError(
                f"连接大模型超时（{self.settings.llm_timeout:.0f}s），请检查 LLM_BASE_URL 与网络"
            ) from exc
        except httpx.HTTPError as exc:
            raise LlmError(f"连接大模型失败：{exc}") from exc