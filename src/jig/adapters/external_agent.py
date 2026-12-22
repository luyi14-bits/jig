"""Explicit external-agent bindings. No local inference fallback or implicit CLI launch."""

from __future__ import annotations

from inspect import iscoroutinefunction
from typing import Any, Callable, Dict, Optional

from .a2a_protocol import A2AMessage, A2ARouter
from ..core.skill_registry import SkillRegistry


class AdapterUnavailableError(RuntimeError):
    """The requested external adapter is missing or stopped."""


class ExternalAgentAdapter:
    """Synchronous adapter lifecycle owned by MetaHarness."""

    def start(self, config: Dict[str, Any]) -> None:
        raise NotImplementedError

    def send(self, prompt: str) -> str:
        raise NotImplementedError

    def stop(self) -> None:
        raise NotImplementedError


class A2AHTTPAdapter(ExternalAgentAdapter):
    """Bind MetaHarness to a discovered A2A agent without a local fallback."""

    def __init__(self, base_url: str, skill: str | None = None, *,
                 token: str | None = None, timeout: float = 30.0):
        self._url = base_url
        self._skill = skill
        self._token = token
        self._timeout = timeout
        self._client = None

    def start(self, config: Dict[str, Any] | None = None) -> None:
        from .protocol_http import A2AHTTPClient
        if self._client is not None:
            return
        client = A2AHTTPClient(self._url, token=self._token, timeout=self._timeout)
        try:
            client.discover()
        except Exception:
            client.close()
            raise
        self._client = client

    def send(self, prompt: str) -> str:
        if self._client is None:
            raise AdapterUnavailableError("A2A adapter is not running")
        result = self._client.send_message(prompt, self._skill)
        message = result.get("message")
        if not isinstance(message, dict) or message.get("role") != "ROLE_AGENT":
            raise RuntimeError("Expected a direct A2A agent reply")
        parts = message.get("parts", [])
        text = "\n".join(p["text"] for p in parts if isinstance(p.get("text"), str))
        if not text.strip():
            raise RuntimeError("A2A agent returned no text")
        return text

    def stop(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None


class ClaudeCodeAdapter(ExternalAgentAdapter):
    """Compatibility adapter for an explicitly supplied synchronous sender."""

    def __init__(self, sender: Callable[[str], str] | None = None):
        self._sender = sender
        self._started = False

    def start(self, config: Dict[str, Any] | None = None) -> None:
        if self._sender is None:
            raise AdapterUnavailableError("External sender is not configured")
        if not callable(self._sender) or iscoroutinefunction(self._sender):
            raise TypeError("A synchronous sender is required")
        self._started = True

    def send(self, prompt: str) -> str:
        if not self._started or self._sender is None:
            raise AdapterUnavailableError("External adapter is not running")
        return self._sender(prompt)

    def stop(self) -> None:
        self._started = False


class MetaHarness:
    """Route messages to explicitly registered adapters.

    Tool execution inside another application remains that application's
    responsibility. Bind operations hosted by Jig through MCPClient.
    """

    def __init__(self, registry: Optional[SkillRegistry] = None) -> None:
        # Retain the original constructor for callers that also manage skills.
        self._registry = registry
        self._router = A2ARouter()
        self._adapters: Dict[str, ExternalAgentAdapter] = {}

    def register_adapter(self, name: str, adapter: ExternalAgentAdapter) -> None:
        """Start an adapter before exposing it to callers."""
        if not isinstance(name, str) or not name.strip() or name in self._adapters:
            raise ValueError("Expected a unique, non-empty adapter name")
        if any(not callable(getattr(adapter, method, None)) or iscoroutinefunction(getattr(adapter, method))
               for method in ("start", "send", "stop")):
            raise TypeError("Expected synchronous start, send and stop methods")
        adapter.start({})
        self._router.register(name, lambda msg: adapter.send(msg.payload["prompt"]))
        self._adapters[name] = adapter

    def route(self, source: str, prompt: str) -> str:
        """Send a prompt to the named adapter without substituting a local agent."""
        if source not in self._adapters:
            raise AdapterUnavailableError(f"External agent {source} is not configured")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("A non-empty prompt is required")
        result = self._router.dispatch(A2AMessage("jig", source, "send", {"prompt": prompt}))
        if not isinstance(result, str) or not result.strip():
            raise RuntimeError("External agent returned an empty or invalid response")
        return result

    def close(self) -> None:
        """Remove all routes and stop all registered adapters, even on failure."""
        from contextlib import ExitStack

        self._router = A2ARouter()
        with ExitStack() as stack:
            for adapter in self._adapters.values():
                stack.callback(adapter.stop)
            self._adapters.clear()
