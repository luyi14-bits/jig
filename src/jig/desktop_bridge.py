# SPDX-License-Identifier: LicenseRef-MITNC-1.0
"""One UTF-8 JSON request, optional progress records and one terminal JSON record."""

from __future__ import annotations

import contextlib
import io
import json
import sys
from collections.abc import Callable
from urllib.parse import urlsplit

from .api import Jig
from .core.config_manager import ConfigManager, MCPEndpoint
from .settings import settings

_MAX_REQUEST = 1024 * 1024
_MAX_RESPONSE = 2 * 1024 * 1024


class BridgeError(Exception):
    """Only fixed, user-safe messages can cross the native boundary."""


def _text(request: dict, field: str, limit: int) -> str:
    value = request.get(field)
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\0" in value:
        raise BridgeError("输入为空、格式不正确或超过长度限制。")
    return value


def _origin(url: str) -> str:
    """Display only the origin of legacy URLs. Never echo arguments or URL tokens."""
    try:
        parsed = urlsplit(url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment
                or any(c.isspace() or c == "\\" for c in url)):
            return ""
        _ = parsed.port  # Reject malformed ports.
        return f"{parsed.scheme}://{parsed.netloc}"
    except (TypeError, ValueError):
        return ""


def _public_config(config: ConfigManager) -> dict:
    return {
        "has_saved_key": bool(config.api_key),
        "mcp_servers": [
            {"name": server.name, "origin": _origin(server.url)}
            for server in config.mcp_servers
        ],
    }


def _credential(request: dict, config: ConfigManager) -> str:
    mode = request.get("mode", "offline")
    if mode == "offline":
        return ""  # Explicitly disable SDK environment fallback.
    if mode == "saved":
        key = config.api_key
    elif mode == "session":
        key = _text(request, "key", 4096)
    else:
        raise BridgeError("无法识别密钥使用方式。")
    if not key or len(key) > 4096 or any(not 33 <= ord(c) <= 126 for c in key):
        raise BridgeError("密钥不可用，请重新输入或切换到离线模式。")
    if settings.deepseek_base_url.rstrip("/") != "https://api.deepseek.com/v1":
        raise BridgeError("桌面密钥仅可用于 DeepSeek 官方接口，请检查服务地址。")
    return key


def _mcp(request: dict, config: ConfigManager) -> dict:
    from .adapters.protocol_http import MCPHTTPClient, is_loopback

    name = _text(request, "name", 100)
    entries = [entry for entry in config.mcp_servers if entry.name == name]
    if len(entries) != 1 or entries[0].type != "http":
        raise BridgeError("请选择一个已保存的 HTTP MCP 服务。")
    url = entries[0].url
    origin = _origin(url)
    if not origin or request.get("origin") != origin:
        raise BridgeError("服务地址已更改，请刷新后重新选择。")
    token = request.get("token") or None
    if token:
        token = _text(request, "token", 4096)
        if any(not 33 <= ord(c) <= 126 for c in token):
            raise BridgeError("MCP 凭据格式无效。")
    parsed = urlsplit(url)
    if not is_loopback(parsed.hostname or "") and (parsed.scheme != "https" or not token):
        raise BridgeError("非本机 MCP 服务需使用 HTTPS 及独立访问令牌。")
    try:
        with MCPHTTPClient(url, token=token, timeout=20.0) as client:
            if request.get("tool") is None:
                info = client.initialize()
                tools = client.list_tools()
                return {"protocol": info["protocolVersion"], "tools": [
                    {"name": item["name"], "description": str(item.get("description", ""))[:500],
                     "inputSchema": item.get("inputSchema", {})} for item in tools
                ]}
            tool = _text(request, "tool", 256)
            arguments = request.get("arguments")
            if not isinstance(arguments, dict):
                raise BridgeError("工具参数必须是 JSON 对象。")
            result = client.call_tool(tool, arguments)
            structured = result.get("structuredContent") or {}
            status = structured.get("status") if isinstance(structured, dict) else None
            if result.get("isError"):
                status = "failed"
            content = "\n".join(str(item.get("text", "")) for item in result["content"]
                                if isinstance(item, dict) and item.get("type") == "text")
            if not content:
                content = json.dumps(structured or result["content"], ensure_ascii=False)
            if token:
                content = content.replace(token, "[已隐藏]")
            return {"status": status or "received", "content": content[:65536]}
    except (RuntimeError, ValueError, KeyError, TypeError, OSError) as exc:
        raise BridgeError("MCP 请求失败，请检查地址、凭据及协议版本。") from exc


def _stream(app: Jig, prompt: str, emit: Callable[[dict], None]) -> dict:
    for frame in app.run_stream(prompt, include_repo=False):
        fields = dict(line.split(": ", 1) for line in frame.splitlines() if ": " in line)
        event, data = fields["event"], json.loads(fields["data"])
        if event == "node_done":
            emit({key: data[key] for key in ("node", "idx", "total", "session_id")})
            continue
        if event == "done":
            status = "mock" if data.get("mock") else "completed"
        else:
            status = {"hitl_pending": "pending", "hitl_rejected": "rejected",
                      "error": "failed"}.get(event)
        if not status:
            raise BridgeError("引擎返回未知执行状态。")
        return _outcome(status, data.get("output", ""), data.get("session_id", ""),
                        data.get("completed_steps", []), bool(data.get("takeover")))
    raise BridgeError("进度流提前中断，未取得最终结果。")


def _outcome(status, summary, session_id, completed_steps, takeover=False):
    if status not in {"mock", "failed", "pending", "rejected", "completed"}:
        raise BridgeError("引擎返回未知执行状态。")
    if status == "failed":
        summary = "管道未完成，请检查技能目录、模型配置和网络。"
    elif status == "pending":
        summary = "节点执行失败，需要人工接管。" if takeover else "管道已暂停，正在等待人工审批。"
    elif status == "rejected":
        summary = "已拒绝并停止后续步骤。"
    if not isinstance(summary, str) or not summary.strip():
        raise BridgeError("引擎未返回有效内容。")
    return {"status": status, "summary": summary, "session_id": session_id,
            "completed_steps": list(completed_steps), "takeover": takeover}


def handle(request: dict, config: ConfigManager, emit: Callable[[dict], None] | None = None) -> dict:
    """Route only explicit desktop actions. No shell commands or arbitrary module paths."""
    if not isinstance(request, dict):
        raise BridgeError("桌面请求格式不正确。")
    action = request.get("action")
    if action == "list_skills":
        app = Jig(api_key="", config=config)
        return {**_public_config(config), "agents": app.list_agents(), "pending": app.pending()}
    if action == "mcp_request":
        return _mcp(request, config)
    if action in {"run_pipeline", "decide_pending"}:
        key = _credential(request, config)
        if action == "decide_pending":
            app = Jig(api_key=key, config=config, recovery=True)
            sid = _text(request, "session_id", 128)
            approve = request.get("approve")
            if not isinstance(approve, bool) or sid not in app.pending():
                raise BridgeError("审批项已更新，请刷新后再操作。")
            answer = _text(request, "answer", 65536) if request.get("answer") is not None else None
            result = app.decide(sid, approve=approve, answer=answer)
        else:
            prompt = _text(request, "prompt", 102400)
            if request.get("stream") is True and emit is not None:
                gates = request.get("approval_steps", [])
                if not isinstance(gates, list) or not all(isinstance(g, str) for g in gates):
                    raise BridgeError("审批节点格式不正确。")
                app = Jig(api_key=key, config=config, recovery=True, approval_steps=tuple(gates))
                return {**_stream(app, prompt, emit), "pending": app.pending()}
            # Preserve the single-response JSON interface for existing callers.
            app = Jig(api_key=key, config=config)
            result = app.run_result(prompt, include_repo=False)
        data = _outcome(result.status, result.summary, result.session_id,
                        result.completed_steps, result.takeover)
        if action == "decide_pending":
            data["pending"] = app.pending()
        return data
    if action == "clear_saved_key":
        config.clear_api_key()
    elif action == "add_mcp_server":
        name = _text(request, "name", 100).strip()
        url = _text(request, "url", 2048).strip()
        if not _origin(url):
            raise BridgeError("请输入不含凭据、查询参数和片段的 HTTP(S) 地址。")
        if any(server.name.casefold() == name.casefold() for server in config.mcp_servers):
            raise BridgeError("该名称已存在，请使用不同名称。")
        # An address book entry is not a connected server. Do not make a request.
        config.add_mcp_server(MCPEndpoint(name=name, type="http", url=url))
    elif action == "remove_mcp_server":
        name = _text(request, "name", 100)
        if not any(server.name == name for server in config.mcp_servers):
            raise BridgeError("地址簿中不存在此名称。")
        config.remove_mcp_server(name)
    else:
        raise BridgeError("不支持的桌面操作。")
    return _public_config(config)


def main() -> int:
    try:
        raw = sys.stdin.buffer.read(_MAX_REQUEST + 1)
        if len(raw) > _MAX_REQUEST:
            raise BridgeError("桌面请求过大。")
        try:
            request = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            raise BridgeError("请发送有效的 UTF-8 JSON 请求。") from None
        protocol = sys.stdout.buffer

        def emit(progress):
            protocol.write(json.dumps({"progress": progress}).encode("utf-8") + b"\n")
            protocol.flush()

        with contextlib.redirect_stdout(io.StringIO()):
            data = handle(request, ConfigManager(), emit)
        encoded = json.dumps({"ok": True, "data": data}, ensure_ascii=False).encode("utf-8")
        if len(encoded) > _MAX_RESPONSE:
            raise BridgeError("引擎响应过大。")
    except Exception as exc:
        message = str(exc) if isinstance(exc, BridgeError) else "桌面引擎执行失败，请检查本地配置和安装。"
        sys.stdout.buffer.write(json.dumps({"ok": False, "error": message}).encode("utf-8"))
        return 1
    sys.stdout.buffer.write(encoded)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
