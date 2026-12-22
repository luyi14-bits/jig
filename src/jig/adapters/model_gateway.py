"""One provider binding and one diagnostic scope per SDK or dispatcher instance."""

from __future__ import annotations

from threading import Lock

from .cache_diagnostics import CacheDiagnosticPanel
from .cache_engine import CacheEngine
from .tool_session import ToolSessionError
from .context import ContextPartitioner
from .model_provider import BaseModelProvider, DeepSeekProvider, ModelRouter
from ..settings import settings


class ModelGateway:
    def __init__(self, provider: BaseModelProvider | None = None, *, router: ModelRouter | None = None,
                 offline: bool = False, cache_responses: bool = False):
        if provider is not None and router is not None:
            raise ValueError("Pass either a provider or a model router")
        self.router = router if router is not None else ModelRouter()
        if provider is not None:
            self.router.register("default", provider, set_default=True)
        if not offline and not self.router.available and settings.api_key_configured:
            self.router.register("deepseek", DeepSeekProvider(api_key=settings.deepseek_api_key))
        self.offline = offline or not self.router.available
        self.cache_responses = cache_responses
        self._engines: dict[str, CacheEngine] = {}
        self._panel = CacheDiagnosticPanel()
        self._lock = Lock()

    @property
    def backend(self):
        return None if self.offline else self.router.get()

    def chat(self, role: str, system: str, task: str, *, model: str, temperature: float, tool_session=None):
        if self.offline:
            raise RuntimeError("No provider configured")
        # Only the role preset is stable. User text and handoffs never enter the prefix.
        with self._lock:
            if role not in self._engines:
                self._engines[role] = CacheEngine()
            engine = self._engines[role]
            prefix = engine.assemble_prefix(base_prompt=system)
        messages = ContextPartitioner(session_id=role)
        messages.set_immutable(system_prompt=prefix.assembled, tools=[], memory="")
        messages.append_message({"role": "user", "content": task})
        hit = False
        try:
            history = messages.build_api_messages()
            options = {"temperature": temperature, "model": model}
            if tool_session is not None:
                options["tools"] = tool_session.schemas
            response = self.router.chat(history, use_cache=self.cache_responses, **options)
            hit = bool(getattr(response, "cache_hit", False))
            if tool_session is None or not getattr(response, "tool_calls", None):
                return response
            # Once an operation is requested, an interrupted continuation must never
            # trigger an automatic retry of the original model/tool exchange.
            try:
                used = 0
                for _ in range(4):
                    if response.finish_reason != "tool_calls":
                        raise ToolSessionError("Incomplete tool request")
                    usage = getattr(response, "usage", {}) or {}
                    used += int(usage.get("total_tokens") or 0)
                    message = {"role": "assistant", "content": response.content or "",
                               "tool_calls": response.tool_calls}
                    if getattr(response, "reasoning_content", None):
                        message["reasoning_content"] = response.reasoning_content
                    history.append(message)
                    history.extend(tool_session.run(response.tool_calls))
                    response = self.router.chat(history, use_cache=False, **options)
                    if not getattr(response, "tool_calls", None):
                        response.usage = dict(getattr(response, "usage", {}) or {})
                        response.usage["total_tokens"] = used + int(response.usage.get("total_tokens") or 0)
                        return response
                raise ToolSessionError("Tool round limit exceeded")
            except Exception:
                raise ToolSessionError("Model tool exchange stopped") from None
        finally:
            with self._lock:
                if hit:
                    engine.record_cache_hit()
                self._panel.record_engine(engine, session_id=role, immutable_frozen=messages.immutable_frozen)

    def cache_report(self) -> dict:
        with self._lock:
            report = self._panel.get_report()
        aggregate = report.get("aggregate", {})
        return {**report, "requests": aggregate.get("total_requests", 0),
                "response_hits": aggregate.get("cached_requests", 0),
                "cache_enabled": self.cache_responses}
