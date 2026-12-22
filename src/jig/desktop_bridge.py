# SPDX-License-Identifier: LicenseRef-MITNC-1.0
"""One UTF-8 JSON request on stdin, one JSON response on stdout for the Tauri client."""

from __future__ import annotations

import contextlib
import io
import json
import sys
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


def handle(request: dict, config: ConfigManager) -> dict:
    """Route only explicit desktop actions. No shell commands or arbitrary module paths."""
    if not isinstance(request, dict):
        raise BridgeError("桌面请求格式不正确。")
    action = request.get("action")
    if action == "list_skills":
        agents = Jig(api_key="", config=config).list_agents()
        return {**_public_config(config), "agents": agents}
    if action == "run_pipeline":
        prompt = _text(request, "prompt", 102400)
        key = _credential(request, config)
        result = Jig(api_key=key, config=config).run_result(prompt, include_repo=False)
        if result.status not in {"mock", "failed", "pending", "completed"}:
            raise BridgeError("引擎返回未知执行状态。")
        summary = result.summary
        if result.status == "failed":
            # Provider exception text may contain sensitive headers or URLs.
            summary = "管道未完成，请检查技能目录、模型配置和网络。"
        elif result.status == "pending":
            summary = "管道已暂停，正在等待人工审批。"
        if not isinstance(summary, str) or not summary.strip():
            raise BridgeError("引擎未返回有效内容。")
        return {"status": result.status, "summary": summary, "session_id": result.session_id,
                "completed_steps": list(result.completed_steps)}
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
        with contextlib.redirect_stdout(io.StringIO()):
            data = handle(request, ConfigManager())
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
