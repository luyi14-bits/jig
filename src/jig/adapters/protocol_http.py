"""Synchronous MCP Streamable HTTP and A2A 1.0 JSON-RPC clients."""

from __future__ import annotations

from ipaddress import ip_address
import json
from uuid import uuid4

import httpx

from .. import __version__

MCP_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def checked_url(value: str) -> httpx.URL:
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL:
        raise ValueError("Invalid protocol URL") from None
    if url.scheme not in {"http", "https"} or not url.host or url.userinfo or url.fragment:
        raise ValueError("Expected an HTTP(S) endpoint without embedded credentials or fragment")
    return url


def _read_result(response: httpx.Response, request_id: str) -> dict:
    """A Streamable HTTP POST can reply with JSON or an SSE event stream."""
    media = response.headers.get("content-type", "").split(";")[0].strip()
    if media == "application/json":
        response.read()
        return response.json()
    if media != "text/event-stream":
        raise RuntimeError("Unexpected JSON-RPC response format")
    data = []
    for line in response.iter_lines():
        if line.startswith("data:"):
            data.append(line[5:].lstrip(" "))
        elif not line and data:
            event = json.loads("\n".join(data))
            data.clear()
            if isinstance(event, dict) and event.get("id") == request_id:
                return event
    raise RuntimeError("Stream ended before the RPC response")


class _HTTPClient:
    def __init__(self, endpoint: str, *, token: str | None = None, timeout: float = 30.0):
        self._endpoint = checked_url(endpoint)
        if timeout <= 0:
            raise ValueError("A positive timeout is required")
        headers = {"Accept": "application/json"}
        if token:
            if self._endpoint.scheme != "https" and not is_loopback(self._endpoint.host):
                raise ValueError("Bearer authentication requires HTTPS outside loopback")
            headers["Authorization"] = f"Bearer {token}"
        self._client = httpx.Client(headers=headers, timeout=timeout, follow_redirects=False, trust_env=False)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        self._client.close()

    def _post(self, method: str, params: dict, *, notification: bool = False) -> dict:
        request_id = uuid4().hex
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            payload["id"] = request_id
        try:
            with self._client.stream("POST", self._endpoint, json=payload) as response:
                if not response.is_success:
                    raise RuntimeError(f"{method} returned HTTP {response.status_code}")
                if notification:
                    if response.status_code != 202:
                        raise RuntimeError("MCP notification was not acknowledged")
                    return {}
                if method == "initialize" and "mcp-session-id" in response.headers:
                    self._client.headers["Mcp-Session-Id"] = response.headers["mcp-session-id"]
                data = _read_result(response, request_id)
        except (httpx.HTTPError, ValueError) as exc:
            raise RuntimeError(f"{method} transport failed ({type(exc).__name__})") from None
        if not isinstance(data, dict) or data.get("jsonrpc") != "2.0" or data.get("id") != request_id:
            raise RuntimeError("Invalid JSON-RPC response or mismatched request ID")
        if isinstance(data.get("error"), dict):
            raise RuntimeError(f"{method} JSON-RPC error {data['error'].get('code')}")
        if not isinstance(data.get("result"), dict):
            raise RuntimeError(f"Missing {method} result")
        return data["result"]


class MCPHTTPClient(_HTTPClient):
    """Tools client. The exact endpoint, usually ending in /mcp, is required."""

    def __init__(self, endpoint: str, *, token: str | None = None, timeout: float = 30.0):
        super().__init__(endpoint, token=token, timeout=timeout)
        self._client.headers["Accept"] = "application/json, text/event-stream"
        self._info = None

    def initialize(self) -> dict:
        if self._info is None:
            info = self._post("initialize", {
                "protocolVersion": MCP_VERSIONS[0], "capabilities": {},
                "clientInfo": {"name": "jig", "version": __version__},
            })
            if info.get("protocolVersion") not in MCP_VERSIONS:
                raise RuntimeError("Unsupported MCP protocol version")
            self._client.headers["MCP-Protocol-Version"] = info["protocolVersion"]
            self._post("notifications/initialized", {}, notification=True)
            self._info = info
        return self._info

    def list_tools(self) -> list[dict]:
        self.initialize()
        tools = []
        params = {}
        seen = set()
        while True:
            page = self._post("tools/list", params)
            if not isinstance(page.get("tools"), list):
                raise RuntimeError("Invalid MCP tools list")
            tools.extend(page["tools"])
            cursor = page.get("nextCursor")
            if cursor is None:
                return tools
            if not isinstance(cursor, str) or cursor in seen or len(seen) >= 1000:
                raise RuntimeError("Invalid MCP pagination")
            params = {"cursor": cursor}
            seen.add(cursor)

    def call_tool(self, name: str, arguments: dict) -> dict:
        self.initialize()
        result = self._post("tools/call", {"name": name, "arguments": arguments})
        if not isinstance(result.get("content"), list):
            raise RuntimeError("Invalid MCP tool result")
        return result

    def close(self):
        if not self._client.is_closed and "mcp-session-id" in self._client.headers:
            try:
                self._client.delete(self._endpoint)
            except httpx.HTTPError:
                # Session teardown is best effort, never replay a tool call.
                pass
        super().close()


class A2AHTTPClient(_HTTPClient):
    """Discover an agent card and send a text message to its same-origin endpoint."""

    def __init__(self, base_url: str, *, token: str | None = None, timeout: float = 30.0):
        super().__init__(base_url.rstrip("/"), token=token, timeout=timeout)
        self._client.headers["A2A-Version"] = "1.0"
        self._card = None

    def discover(self) -> dict:
        if self._card is not None:
            return self._card
        try:
            response = self._client.get(f"{self._endpoint}/.well-known/agent-card.json")
            response.raise_for_status()
            card = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise RuntimeError(f"A2A discovery failed ({type(exc).__name__})") from None
        interfaces = card.get("supportedInterfaces") if isinstance(card, dict) else None
        if isinstance(interfaces, list):
            for item in interfaces:
                if (not isinstance(item, dict) or item.get("protocolBinding") != "JSONRPC"
                        or item.get("protocolVersion") != "1.0" or not isinstance(item.get("url"), str)):
                    continue
                endpoint = checked_url(item["url"])
                origin = self._endpoint
                if (endpoint.scheme, endpoint.host, endpoint.port) != (origin.scheme, origin.host, origin.port):
                    continue
                self._endpoint = endpoint
                self._card = card
                return card
        raise RuntimeError("No same-origin A2A 1.0 JSONRPC interface advertised")

    def send_message(self, prompt: str, skill: str | None = None) -> dict:
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("A non-empty prompt is required")
        self.discover()
        params = {"message": {"messageId": uuid4().hex, "role": "ROLE_USER", "parts": [{"text": prompt}]}}
        if skill is not None:
            params["metadata"] = {"skill": skill}
        result = self._post("SendMessage", params)
        if not isinstance(result.get("message"), dict) and not isinstance(result.get("task"), dict):
            raise RuntimeError("Missing A2A message or task")
        return result
