"""Local FastAPI service. Install with pip install "jig-toolguard[server]"."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import secrets
from threading import Lock
import time
from typing import Any
import uuid

from .. import __version__
from ..adapters.mcp_protocol import MCPServer
from ..adapters.metrics import get_collector
from ..adapters.streaming import StreamEvent
from ..orchestrator.dispatcher import Dispatcher
from ..runtime import protect_scoped_service, runtime_options

logger = logging.getLogger(__name__)

try:
    from fastapi import FastAPI, Header, HTTPException, Query
    from fastapi.responses import PlainTextResponse, StreamingResponse
except ImportError:
    app = None
else:
    from pydantic import BaseModel, ConfigDict, Field, model_validator
    import json
    from .protocols import mount_protocols

    app = FastAPI(title="Jig Agent Firewall API", version=__version__)
    protect_scoped_service(app)

    def _dispatcher() -> Dispatcher:
        configured = getattr(app.state, "dispatcher", None)
        return configured if configured is not None else Dispatcher(**runtime_options())

    class ExecuteRequest(BaseModel):
        model_config = ConfigDict(extra="forbid")
        prompt: str = Field(min_length=1, max_length=102400, pattern=r"\S")
        context: dict[str, Any] = Field(default_factory=dict)

        @model_validator(mode="after")
        def validate_combined_size(self):
            if self.context:
                combined = self.prompt + "\n\n[请求上下文]\n" + json.dumps(self.context, ensure_ascii=False)
                if len(combined) > 102400:
                    raise ValueError("Prompt and context exceed the combined limit")
            return self

    class StatusResponse(BaseModel):
        session_id: str
        status: str
        result: dict[str, Any] | None = None

    class MCPCallRequest(BaseModel):
        name: str
        arguments: dict[str, Any] = Field(default_factory=dict)

    # Only retain recent summaries. Never retain the original prompt or raw exceptions.
    _sessions: dict[str, StatusResponse] = {}
    _lock = Lock()
    _history_limit = 256

    @app.post("/execute")
    def execute(request: ExecuteRequest) -> StatusResponse:
        """Run blocking model work in FastAPI's worker pool."""
        sid = f"sess_{uuid.uuid4().hex}"
        with _lock:
            _sessions[sid] = StatusResponse(session_id=sid, status="running")
        start = time.monotonic()
        try:
            dispatch = _dispatcher().dispatch(request.prompt, include_repo=False, context=request.context, session_id=sid)
            result = StatusResponse(session_id=sid, status=dispatch.status,
                                    result={"summary": dispatch.summary, "session": sid,
                                            "completed_steps": dispatch.completed_steps,
                                            "reassignments": dispatch.reassignments, "takeover": dispatch.takeover})
        except Exception as exc:
            logger.error("Execution failed (%s): %s", sid, type(exc).__name__)
            result = StatusResponse(session_id=sid, status="failed", result={"error": "Execution failed"})
        with _lock:
            _sessions[sid] = result
            while len(_sessions) > _history_limit:
                oldest = next((k for k, v in _sessions.items() if v.status != "running"), None)
                if oldest is None:
                    break
                del _sessions[oldest]
        get_collector().record("execute", (time.monotonic() - start) * 1000, result.status == "failed")
        return result

    @app.post("/stream")
    def stream_endpoint(request: ExecuteRequest | None = None,
                        prompt: str | None = Query(None, min_length=1, max_length=102400, pattern=r"\S")):
        """Use the original query argument or a JSON request body, never both."""
        if (request is None) == (prompt is None):
            raise HTTPException(422, "Supply a prompt in either the JSON body or the query")
        request = request or ExecuteRequest(prompt=prompt)

        def events():
            try:
                yield from _dispatcher().handle_stream(request.prompt, context=request.context)
            except Exception as exc:
                logger.error("Stream failed: %s", type(exc).__name__)
                yield str(StreamEvent("error", {"error": "Execution failed"}))

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    def _mcp_server():
        dispatcher = _dispatcher()
        return MCPServer(dispatcher.registry, runner_factory=dispatcher.create_runner)

    mount_protocols(app, server_factory=_mcp_server)

    @app.get("/mcp/tools")
    def list_mcp_tools():
        tools = _mcp_server().list_tools()
        if os.getenv("JIG_IMAGE_ROOT"):
            tools.append({"name": "vision.describe_image", "description": "Describe a local image"})
            if getattr(app.state, "vision_provider", None) is not None:
                tools.append({"name": "image.read", "description": "Send a permitted image to the configured provider"})
        return {"tools": tools}

    def _image_path(value: str) -> Path:
        root = os.getenv("JIG_IMAGE_ROOT")
        if not root:
            raise HTTPException(403, "Local image tools are disabled")
        if not isinstance(value, str) or not value or Path(value).anchor:
            raise HTTPException(422, "Expected a relative image path")
        base = Path(root).resolve()
        path = (base / value).resolve()
        if not path.is_relative_to(base) or path.suffix.lower() not in {".jpeg", ".jpg", ".png", ".webp"}:
            raise HTTPException(403, "Image outside permitted scope")
        if not path.is_file():
            raise HTTPException(404, "Image not found")
        if path.stat().st_size > 10 * 1024 * 1024:
            raise HTTPException(413, "Image exceeds 10 MiB")
        return path

    @app.post("/mcp/call")
    def mcp_call_tool(req: MCPCallRequest):
        if req.name in {"vision.describe_image", "image.read"}:
            path = _image_path(req.arguments.get("path"))
            if req.name == "image.read":
                provider = getattr(app.state, "vision_provider", None)
                if provider is None:
                    raise HTTPException(503, "External vision provider not configured")
                from ..adapters.model_provider import ModelRouter
                from ..contrib.image_reader import ImageReader
                router = ModelRouter()
                router.register("vision", provider)
                prompt = req.arguments.get("prompt", "请详细描述这张图片的内容")
                if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 102400:
                    raise HTTPException(422, "Invalid prompt")
                try:
                    answer = ImageReader(router=router, provider="vision").describe_file(path, prompt)
                except ValueError as exc:
                    raise HTTPException(422, "Invalid image") from exc
                except Exception as exc:
                    raise HTTPException(502, "Vision request failed") from exc
                return {"result": answer}
            from ..contrib.vision_tool import VisionTool
            return {"result": VisionTool().analyze(str(path))}
        reply = _mcp_server().invoke(req.name, req.arguments)
        if "error" in reply:
            code = {"not_found": 404, "invalid": 422}.get(reply["status"], 502)
            raise HTTPException(code, reply["error"])
        return reply

    @app.get("/status/{session_id}")
    def get_status(session_id: str) -> StatusResponse:
        with _lock:
            session = _sessions.get(session_id)
        if session is None:
            raise HTTPException(404, "Session not found")
        return session

    @app.get("/health")
    def health():
        with _lock:
            active = sum(item.status == "running" for item in _sessions.values())
        return {"status": "ok", "version": app.version, "sessions_active": active}

    @app.get("/metrics")
    def metrics():
        return PlainTextResponse(get_collector().metrics_text())

    def _authorize_decision(authorization: str | None):
        token = os.getenv("JIG_APPROVAL_TOKEN")
        if not token or not secrets.compare_digest((authorization or "").encode(), f"Bearer {token}".encode()):
            raise HTTPException(403, "Approval access denied")

    class DecisionRequest(BaseModel):
        model_config = ConfigDict(extra="forbid")
        session_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
        approve: bool = Field(strict=True)
        answer: str | None = Field(default=None, max_length=102400)

    @app.get("/pending")
    def pending(authorization: str | None = Header(None)):
        _authorize_decision(authorization)
        return _dispatcher().create_runner().hitl_status()

    @app.post("/decision")
    def decision(request: DecisionRequest, authorization: str | None = Header(None)) -> StatusResponse:
        _authorize_decision(authorization)
        try:
            response = _dispatcher().decide(request.session_id, approve=request.approve, answer=request.answer)
        except KeyError:
            raise HTTPException(404, "No pending decision") from None
        except (ValueError, RuntimeError):
            raise HTTPException(409, "Decision or session configuration does not match") from None
        result = StatusResponse(session_id=response.session_id, status=response.status,
                                result={"summary": response.summary, "session": response.session_id,
                                        "completed_steps": response.completed_steps,
                                        "reassignments": response.reassignments, "takeover": response.takeover})
        with _lock:
            _sessions[response.session_id] = result
        return result

    def _decide(session_id: str, authorization: str | None, approved: bool):
        _authorize_decision(authorization)
        runner = _dispatcher().create_runner()
        node = runner.approve(session_id) if approved else runner.reject(session_id)
        if node is None:
            raise HTTPException(404, "No pending HITL session")
        return {"status": "approved" if approved else "rejected", "node": node}

    @app.post("/approve")
    def approve(session_id: str, authorization: str | None = Header(None)):
        return _decide(session_id, authorization, True)

    @app.post("/reject")
    def reject(session_id: str, authorization: str | None = Header(None)):
        return _decide(session_id, authorization, False)

    @app.get("/sessions")
    def list_sessions():
        with _lock:
            return {"sessions": [{"id": k, "status": v.status} for k, v in _sessions.items()]}


def run_server(host: str = "127.0.0.1", port: int = 8000) -> None:
    if app is None:
        raise ImportError("Install jig-toolguard[server] to run the HTTP service")
    import uvicorn
    uvicorn.run(app, host=host, port=port)
