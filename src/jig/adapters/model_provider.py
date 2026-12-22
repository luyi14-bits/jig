"""Model Provider 抽象层 — 多模型支持。

IDEA-058: 让 Jig 支持 DeepSeek / OpenAI / Anthropic / Ollama 等多种模型。
"""

from __future__ import annotations
import abc
import hashlib
import json
import logging
from dataclasses import dataclass
from typing import Any, AsyncIterator, Dict, List, Optional

logger = logging.getLogger(__name__)


@dataclass
class ModelResponse:
    """统一模型响应格式。"""
    content: str
    model: str
    usage: Dict[str, int]  # prompt_tokens, completion_tokens
    finish_reason: str = "stop"
    cache_hit: bool = False
    tool_calls: Optional[List[Dict]] = None
    reasoning_content: Optional[str] = None


@dataclass
class StreamChunk:
    """流式输出块。"""
    content: str
    done: bool = False
    finish_reason: str = ""
    tool_calls: Optional[List[Dict]] = None  # Raw, incremental tool-call deltas.


class BaseModelProvider(abc.ABC):
    """模型提供者抽象基类。"""

    @abc.abstractmethod
    def chat(self, messages: List[Dict], **kwargs) -> ModelResponse:
        """同步对话。"""
        ...

    @abc.abstractmethod
    def chat_stream(self, messages: List[Dict], **kwargs) -> AsyncIterator[StreamChunk]:
        """流式对话。"""
        ...

    @abc.abstractmethod
    def count_tokens(self, text: str) -> int:
        """估算 token 数。"""
        ...

    @property
    @abc.abstractmethod
    def model_name(self) -> str:
        """模型名称。"""
        ...


class _ChatCompletionsProvider(BaseModelProvider):
    """Shared transport and response contract for Chat Completions endpoints."""

    def __init__(self, api_key: str, model: str, base_url: str, *, timeout: float = 60):
        import math
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Model timeout must be finite and positive")
        self._timeout = timeout
        self._api_key = api_key
        self._model = model
        self._base_url = base_url.rstrip("/")

    @property
    def model_name(self) -> str:
        return self._model

    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def _payload(self, messages: List[Dict], options: Dict[str, Any]) -> Dict[str, Any]:
        payload = {
            "model": options.get("model", self._model),
            "messages": messages,
            "temperature": options.get("temperature", 0.3),
        }
        if "max_completion_tokens" in options:
            payload["max_completion_tokens"] = options["max_completion_tokens"]
        else:
            payload["max_tokens"] = options.get("max_tokens", 4096)
        for key in ("tools", "tool_choice", "reasoning_effort", "top_p", "stop", "response_format"):
            if key in options:
                payload[key] = options[key]
        return payload

    @staticmethod
    def _choice(data: Any, *, streaming: bool = False) -> Optional[Dict]:
        if not isinstance(data, dict) or data.get("error"):
            raise RuntimeError("Chat Completions API returned an error")
        choices = data.get("choices")
        if streaming and choices == [] and "usage" in data:
            return None
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise RuntimeError("Invalid Chat Completions response: missing choice")
        return choices[0]

    @staticmethod
    def _content(message: Dict) -> str:
        content = message.get("content")
        if content is None:
            return ""
        if not isinstance(content, str):
            raise RuntimeError("Invalid Chat Completions message content")
        return content

    def chat(self, messages: List[Dict], **kwargs) -> ModelResponse:
        import httpx

        payload = self._payload(messages, kwargs)
        with httpx.Client(timeout=self._timeout) as client:
            resp = client.post(f"{self._base_url}/chat/completions", json=payload, headers=self._headers())
        if resp.status_code != 200:
            raise RuntimeError(f"Chat Completions API error: HTTP {resp.status_code}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise RuntimeError("Invalid Chat Completions JSON") from exc
        choice = self._choice(data)
        if choice is None or not isinstance(choice.get("message"), dict):
            raise RuntimeError("Invalid Chat Completions response: missing message")
        message = choice["message"]
        return ModelResponse(
            content=self._content(message),
            model=data.get("model") or payload["model"],
            usage=data.get("usage") or {},
            finish_reason=choice.get("finish_reason") or "incomplete",
            tool_calls=message.get("tool_calls"),
            reasoning_content=message.get("reasoning_content"),
        )

    async def chat_stream(self, messages: List[Dict], **kwargs) -> AsyncIterator[StreamChunk]:
        import httpx

        payload = self._payload(messages, kwargs)
        payload["stream"] = True
        async with httpx.AsyncClient(timeout=120) as client:
            async with client.stream(
                "POST", f"{self._base_url}/chat/completions", json=payload, headers=self._headers()
            ) as resp:
                if resp.status_code != 200:
                    raise RuntimeError(f"Chat Completions API error: HTTP {resp.status_code}")
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    event = line[5:].strip()
                    if not event:
                        continue
                    if event == "[DONE]":
                        yield StreamChunk(content="", done=True, finish_reason="stop")
                        return
                    try:
                        choice = self._choice(json.loads(event), streaming=True)
                    except json.JSONDecodeError as exc:
                        raise RuntimeError("Invalid Chat Completions stream JSON") from exc
                    if choice is None:
                        continue
                    delta = choice.get("delta") or {}
                    if not isinstance(delta, dict):
                        raise RuntimeError("Invalid Chat Completions stream delta")
                    content = self._content(delta)
                    calls = delta.get("tool_calls")
                    finish = choice.get("finish_reason") or ""
                    if content or calls or finish:
                        yield StreamChunk(content, bool(finish), finish, calls)
                    if finish:
                        return
        raise RuntimeError("Chat Completions stream ended without a finish marker")

    def count_tokens(self, text: str) -> int:
        return int(len(text) * 1.3)


class DeepSeekProvider(_ChatCompletionsProvider):
    """DeepSeek 模型提供者（默认）。"""

    API_BASE = "https://api.deepseek.com/v1"

    def __init__(self, api_key: str = "", model: str = "deepseek-flash", base_url: Optional[str] = None):
        from ..settings import settings
        super().__init__(api_key, model, base_url or settings.deepseek_base_url or self.API_BASE)

    def _payload(self, messages: List[Dict], options: Dict[str, Any]) -> Dict[str, Any]:
        from .deepseek_adapter import _configure_tool_choice

        payload = super()._payload(messages, options)
        if "thinking" in options:
            payload["thinking"] = options["thinking"]
        _configure_tool_choice(payload, options.get("tool_choice"))
        return payload


class OpenAIProvider(_ChatCompletionsProvider):
    """OpenAI 兼容 API 提供者（可对接任何 OpenAI 兼容服务）。"""

    def __init__(self, api_key: str = "", model: str = "gpt-4o", base_url: str = "https://api.openai.com/v1",
                 *, timeout: float = 60):
        super().__init__(api_key, model, base_url, timeout=timeout)


class ModelRouter:
    """模型路由器 — 管理 Provider 注册 + Pro/Flash session 路由。"""

    def __init__(self):
        self._providers: Dict[str, BaseModelProvider] = {}
        self._default_provider: str = ""
        self._versions: Dict[str, int] = {}
        # Pro/Flash session 管理（从 model_router 合并）
        self._sessions: Dict[str, str] = {}
        self._prefix_snapshots: Dict[str, str] = {}
        # 响应缓存（接线 ResponseCache）
        from .response_cache import ResponseCache
        self._cache = ResponseCache(ttl_seconds=300)

    def register(self, name: str, provider: BaseModelProvider, set_default: bool = False) -> None:
        self._providers[name] = provider
        self._versions[name] = self._versions.get(name, 0) + 1
        if set_default or not self._default_provider:
            self._default_provider = name
        logger.info("Model provider registered: %s (%s)", name, getattr(provider, "model_name", name))

    def get(self, name: str = "") -> BaseModelProvider:
        if not name:
            name = self._default_provider
        provider = self._providers.get(name)
        if not provider:
            raise KeyError(f"No provider registered: {name}. Available: {list(self._providers.keys())}")
        return provider

    def chat(self, messages: List[Dict], provider: str = "", *, use_cache: bool = True, **kwargs) -> ModelResponse:
        name = provider or self._default_provider
        backend = self.get(name)
        if not use_cache or kwargs.get("tools") or not hasattr(backend, "model_name"):
            return backend.chat(messages, **kwargs)

        # Include the whole request, but never store prompts or credentials in keys.
        try:
            request = json.dumps(
                [name, self._versions[name], backend.model_name, messages, kwargs],
                sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            )
        except (TypeError, ValueError):
            # Custom providers may accept non-JSON options.
            return backend.chat(messages, **kwargs)
        key = hashlib.sha256(request.encode()).hexdigest()
        cached = self._cache.get(key)
        if cached is not None:
            content, model = json.loads(cached)
            return ModelResponse(
                content=content,
                model=model,
                usage={"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                cache_hit=True,
            )
        response = backend.chat(messages, **kwargs)
        if (
            response.content
            and getattr(response, "finish_reason", "stop") == "stop"
            and not getattr(response, "tool_calls", None)
        ):
            model = getattr(response, "model", backend.model_name)
            self._cache.set(key, json.dumps([response.content, model], ensure_ascii=False))
        return response

    async def chat_stream(self, messages: List[Dict], provider: str = "", **kwargs) -> AsyncIterator[StreamChunk]:
        async for chunk in self.get(provider).chat_stream(messages, **kwargs):
            yield chunk

    def route(self, model_grade: str) -> Dict[str, Any]:
        """路由到指定模型等级的 session（Pro/Flash 兼容）。"""
        is_pro = model_grade == "pro"
        from ..settings import settings
        model_name = settings.pro_model if is_pro else settings.flash_model
        temperature = settings.pro_temperature if is_pro else settings.flash_temperature
        if model_grade not in self._sessions:
            import uuid
            session_id = f"session_{model_grade}_{uuid.uuid4().hex[:8]}"
            self._sessions[model_grade] = session_id
        return {"model_name": model_name, "model_grade": model_grade, "temperature": temperature,
                "session_id": self._sessions[model_grade]}

    def reset_session(self, model_grade: str) -> None:
        old_id = self._sessions.pop(model_grade, None)
        if old_id:
            logger.info("session 已重置: %s (model=%s)", old_id, model_grade)

    def get_session_id(self, model_grade: str) -> Optional[str]:
        return self._sessions.get(model_grade)

    def all_session_ids(self) -> Dict[str, str]:
        """返回所有活跃 session: {model_grade: session_id}。"""
        return dict(self._sessions)

    @property
    def available(self) -> List[str]:
        return list(self._providers.keys())
