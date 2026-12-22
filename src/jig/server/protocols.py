"""Stateless MCP tools and synchronous A2A text messages over JSON-RPC 2.0."""

from __future__ import annotations

import json
import os
import secrets
from typing import Callable
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool

from .. import __version__
from ..adapters.mcp_protocol import MCPServer
from ..adapters.protocol_http import MCP_VERSIONS, checked_url, is_loopback


class _RPCError(Exception):
    def __init__(self, code: int, message: str):
        self.code = code
        super().__init__(message)


def _authorize(request: Request, token: str, public_url: str) -> None:
    origin = request.headers.get("origin")
    host = request.url.hostname or ""
    expected = checked_url(public_url) if public_url else None
    if origin is not None:
        allowed = str(request.base_url).rstrip("/") if is_loopback(host) else ""
        if expected:
            allowed = str(expected.copy_with(path="/", query=None)).rstrip("/")
        if not allowed or origin != allowed:
            raise HTTPException(403, "Origin not allowed")
    if token:
        supplied = request.headers.get("authorization", "")
        if not secrets.compare_digest(supplied.encode(), f"Bearer {token}".encode()):
            raise HTTPException(401, "Bearer token required", headers={"WWW-Authenticate": "Bearer"})
    elif not request.client or not is_loopback(request.client.host) or not is_loopback(host):
        raise HTTPException(403, "Configure a protocol token for remote access")


async def _read_rpc(request: Request) -> dict:
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
        raise HTTPException(415, "Expected application/json")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 1024 * 1024:
            raise HTTPException(413, "Protocol message exceeds 1 MiB")
        body.extend(chunk)
    try:
        raw = json.loads(body)
    except (ValueError, RecursionError):
        raise _RPCError(-32700, "Parse error") from None
    if (not isinstance(raw, dict) or raw.get("jsonrpc") != "2.0"
            or not isinstance(raw.get("method"), str)
            or ("id" in raw and type(raw["id"]) not in (str, int))):
        raise _RPCError(-32600, "Invalid request")
    return raw


def _mcp(server_factory, method: str, params: dict) -> dict:
    if method == "initialize":
        requested = params.get("protocolVersion")
        if not isinstance(requested, str) or not isinstance(params.get("clientInfo"), dict):
            raise _RPCError(-32602, "Invalid initialization parameters")
        return {
            "protocolVersion": requested if requested in MCP_VERSIONS else MCP_VERSIONS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "jig-toolguard", "version": __version__},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        tools = server_factory().list_tools()
        return {"tools": [{k: t[k] for k in ("name", "description", "inputSchema")} for t in tools]}
    if method != "tools/call":
        raise _RPCError(-32601, "Method not found")
    name, arguments = params.get("name"), params.get("arguments", {})
    if not isinstance(name, str) or not name or not isinstance(arguments, dict):
        raise _RPCError(-32602, "Invalid tool name or arguments")
    reply = server_factory().invoke(name, arguments)
    if reply.get("status") in {"invalid", "not_found"}:
        raise _RPCError(-32602, reply["error"])
    text = reply.get("result") or reply.get("error") or json.dumps(reply, ensure_ascii=False)
    return {"content": [{"type": "text", "text": text}], "structuredContent": reply,
            "isError": reply.get("status") != "completed"}


def _card(server: MCPServer, base_url: str, auth: bool) -> dict:
    card = {
        "name": "Jig", "version": __version__, "description": "Execute one registered Jig skill",
        "supportedInterfaces": [{"url": f"{base_url}/a2a", "protocolBinding": "JSONRPC",
                                 "protocolVersion": "1.0"}],
        "defaultInputModes": ["text/plain"], "defaultOutputModes": ["text/plain"],
        "capabilities": {"streaming": False, "pushNotifications": False},
        "skills": [{"id": tool["name"], "name": tool["name"], "description": tool["description"],
                    "tags": ["jig"]} for tool in server.list_tools()],
    }
    if auth:
        card["securitySchemes"] = {"bearer": {"httpAuthSecurityScheme": {"scheme": "Bearer"}}}
        card["securityRequirements"] = [{"schemes": {"bearer": {}}}]
    return card


def _a2a(server_factory, method: str, params: dict) -> dict:
    if method != "SendMessage":
        raise _RPCError(-32601, "Method not found")
    message = params.get("message")
    if (not isinstance(message, dict) or message.get("role") != "ROLE_USER"
            or not isinstance(message.get("messageId"), str) or not message["messageId"]):
        raise _RPCError(-32602, "Expected a user message with a messageId")
    parts = message.get("parts")
    if not isinstance(parts, list) or not parts or not all(
        isinstance(p, dict) and isinstance(p.get("text"), str) for p in parts
    ):
        raise _RPCError(-32005, "Only text parts are supported")
    if message.get("taskId"):
        raise _RPCError(-32001, "Task not found")
    metadata = params.get("metadata", {})
    if not isinstance(metadata, dict):
        raise _RPCError(-32602, "Invalid metadata")
    skill = metadata.get("skill", "Luyi14-pm-mentor")
    if not isinstance(skill, str) or not skill:
        raise _RPCError(-32602, "Invalid skill")
    prompt = "\n".join(part["text"] for part in parts)
    reply = server_factory().invoke(skill, {"prompt": prompt})
    if reply.get("status") in {"invalid", "not_found"}:
        raise _RPCError(-32602, reply["error"])
    if reply.get("status") != "completed":
        raise _RPCError(-32006, "No completed skill result")
    return {"message": {
        "messageId": uuid4().hex, "role": "ROLE_AGENT",
        "contextId": message.get("contextId") or uuid4().hex,
        "parts": [{"text": reply["result"]}], "metadata": {"skill": skill},
    }}


def mount_protocols(app: FastAPI, server_factory: Callable[[], MCPServer], *,
                    public_url: str | None = None, token: str | None = None) -> None:
    """Mount the protocol routes without replacing Jig's legacy REST endpoints."""
    bearer = token if token is not None else os.getenv("JIG_PROTOCOL_TOKEN", "")
    base = (public_url or os.getenv("JIG_PUBLIC_URL", "")).rstrip("/")
    if base:
        checked_url(base)

    async def handle(request: Request, protocol: str):
        _authorize(request, bearer, base)
        request_id = None
        try:
            raw = await _read_rpc(request)
            request_id = raw.get("id")
            if protocol == "mcp":
                version = request.headers.get("mcp-protocol-version")
                if version is not None and version not in MCP_VERSIONS:
                    raise HTTPException(400, "Unsupported MCP protocol version")
                if request_id is None:
                    return Response(status_code=202)
                fn = _mcp
            else:
                if request_id is None:
                    raise _RPCError(-32600, "Request ID is required")
                version = request.headers.get("a2a-version") or request.query_params.get("A2A-Version")
                if version != "1.0":
                    raise _RPCError(-32009, "Expected A2A-Version 1.0")
                fn = _a2a
            params = raw.get("params", {})
            if not isinstance(params, dict):
                raise _RPCError(-32602, "Invalid params")
            result = await run_in_threadpool(fn, server_factory, raw["method"], params)
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        except _RPCError as exc:
            error = {"code": exc.code, "message": str(exc)}
        except HTTPException:
            raise
        except Exception:
            # Never reflect credentials, prompts or raw provider errors.
            error = {"code": -32603, "message": "Internal error"}
        return {"jsonrpc": "2.0", "id": request_id, "error": error}

    @app.post("/mcp")
    async def mcp_post(request: Request):
        return await handle(request, "mcp")

    @app.get("/mcp")
    def mcp_get(request: Request):
        _authorize(request, bearer, base)
        return Response(status_code=405, headers={"Allow": "POST"})

    @app.get("/.well-known/agent-card.json")
    def agent_card(request: Request):
        _authorize(request, bearer, base)
        return _card(server_factory(), base or str(request.base_url).rstrip("/"), bool(bearer))

    @app.post("/a2a")
    async def send_message(request: Request):
        return await handle(request, "a2a")
