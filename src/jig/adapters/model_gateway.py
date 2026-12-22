"""One provider binding and one diagnostic scope per SDK or dispatcher instance."""

from __future__ import annotations

from threading import Lock

from .cache_diagnostics import CacheDiagnosticPanel
from .cache_engine import CacheEngine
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

    def chat(self, role: str, system: str, task: str, *, model: str, temperature: float):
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
            response = self.router.chat(messages.build_api_messages(), use_cache=self.cache_responses,
                                        temperature=temperature, model=model)
            hit = bool(getattr(response, "cache_hit", False))
            return response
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
