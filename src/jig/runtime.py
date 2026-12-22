"""Bind trusted deployment settings. A request cannot choose a scope or a server."""
from __future__ import annotations

from functools import lru_cache
import os
import secrets

from .adapters.model_gateway import ModelGateway
from .orchestrator.circuit_breaker import DriftDetector
from .orchestrator.memory import MemoryManager
from .orchestrator.semantic import OnnxEmbedder


@lru_cache(maxsize=2)
def _encoder(directory: str):
    return OnnxEmbedder(directory)


def protect_scoped_service(app) -> None:
    """One trusted principal per deployment. HTTP payloads cannot select a scope."""
    from fastapi.responses import JSONResponse

    @app.middleware("http")
    async def require_scope_token(request, call_next):
        configured = getattr(app.state, "dispatcher", None)
        scope = (getattr(getattr(configured, "memory", None), "scope", None)
                 if configured is not None else os.getenv("JIG_MEMORY_SCOPE"))
        # Operator routes already require a separate approval credential.
        if scope and request.url.path not in {"/approve", "/reject", "/pending", "/decision"}:
            token = os.getenv("JIG_PROTOCOL_TOKEN", "")
            auth = request.headers.get("authorization", "")
            if not token or not secrets.compare_digest(auth.encode(), f"Bearer {token}".encode()):
                return JSONResponse({"detail": "Scoped service requires a deployment token"}, status_code=403)
        return await call_next(request)


def runtime_options() -> dict:
    """Options shared by the CLI and the HTTP hosts. SDK callers can inject instances."""
    directory = os.getenv("JIG_EMBEDDING_DIR")
    encoder = _encoder(directory) if directory else None
    threshold = os.getenv("JIG_SEMANTIC_THRESHOLD")
    summarize = os.getenv("JIG_AUTO_SUMMARY") == "1"
    gateway = ModelGateway() if summarize else None
    if gateway is not None and gateway.offline:
        raise ValueError("JIG_AUTO_SUMMARY requires an explicitly configured model")
    scope = os.getenv("JIG_MEMORY_SCOPE") or None
    return {
        "approval_steps": tuple(name.strip() for name in os.getenv("JIG_APPROVAL_STEPS", "").split(",")
                                if name.strip()),
        "recovery": os.getenv("JIG_RECOVERY") == "1",
        "memory": MemoryManager(scope=scope, recall=os.getenv("JIG_MEMORY_RECALL") == "1",
                                auto_summary=summarize, summary_gateway=gateway, embedder=encoder),
        "drift": DriftDetector(semantic_threshold=float(threshold) if threshold else None, embedder=encoder),
    }
