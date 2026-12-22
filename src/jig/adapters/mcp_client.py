"""Synchronous, explicitly configured MCP tool handlers and pre-execution policy."""

from __future__ import annotations

from functools import partial
from inspect import iscoroutinefunction
import json
import logging
import re
from typing import Any, Callable, Dict, List, Mapping

logger = logging.getLogger(__name__)


class MCPClient:
    """Invoke local handlers or caller-supplied MCP transport wrappers.

    Network tools are unavailable until the host binds a handler. No search
    service, credential discovery or HTTP transport is implicit.
    """

    def __init__(self, tools: Mapping[str, Callable[..., Any]] | None = None, *,
                 agent_role: str = "pm") -> None:
        self._role = ToolGuard.ROLE_ALIASES.get(agent_role, agent_role)
        if self._role not in ToolGuard.WHITELIST:
            raise ValueError(f"Unknown tool role: {agent_role}")
        self._tools = dict(tools or {})
        for name, handler in self._tools.items():
            if not isinstance(name, str) or not name.strip():
                raise ValueError("A tool name is required")
            if not callable(handler) or iscoroutinefunction(handler):
                raise TypeError(f"Expected a synchronous handler for {name}")

    def get_tool(self, name: str) -> Callable[..., Any] | None:
        """Return a guarded entry point, never the raw handler."""
        return partial(self.call, name) if name in self._tools else None

    def list_tools(self) -> List[str]:
        """List configured handlers. Invocation also requires role permission."""
        return list(self._tools)

    def call(self, tool_name: str, **kwargs) -> Any:
        """Check policy before calling the handler once and preserve its result."""
        tool = self._tools.get(tool_name)
        if tool is None:
            if tool_name in {"web_search", "fetch_page"}:
                raise RuntimeError(f"MCP tool {tool_name} is not configured")
            raise ValueError(f"Unknown MCP tool: {tool_name}")
        arguments = json.dumps(kwargs, ensure_ascii=False) if kwargs else ""
        if not ToolGuard.check(self._role, tool_name, arguments):
            raise PermissionError(f"Tool {tool_name} is not permitted for {self._role}")
        return tool(**kwargs)


class ToolGuard:
    """工具调用硬约束 — whitelist / denylist / PreToolUse hook。

    确保 Agent 只能调用其角色允许的工具，不能越权。
    """

    # 各 Agent 角色的工具白名单
    WHITELIST: Dict[str, List[str]] = {
        "pm": ["web_search", "fetch_page", "Read", "Grep"],
        "spec": ["Read", "Write", "Grep", "Glob"],
        "coding": ["Read", "Write", "Edit", "Bash", "Glob", "Grep"],
        "code-review": ["Read", "Grep", "Glob", "Bash(pytest)"],
        "tdd": ["Read", "Bash(pytest)", "Grep", "Glob"],
        "acceptance": ["Read", "Grep", "Glob", "Bash(pytest)", "Bash(build)"],
        "security": ["Read", "Grep", "Glob", "web_search", "fetch_page"],
        "devops": ["Bash", "Git(push/pull/tag)", "Read", "Write", "Glob"],
        "secretary": ["Read", "Write", "Glob", "Git", "Bash"],
        "mentor": ["Read", "Grep", "Glob"],
    }

    # 全局黑名单（所有 Agent 禁止）
    DENYLIST: List[str] = [
        "rm -rf", "drop table", "shutdown", "/etc/", "~/.ssh/", "push --force",
    ]

    # Skill 全名 → 角色短名归一化（WHITELIST 的 key 用短名）
    ROLE_ALIASES: Dict[str, str] = {
        "Luyi14-pm-mentor": "pm",
        "Luyi14-spec-pipeline": "spec",
        "Luyi14-coding-ethics": "coding",
        "Luyi14-code-review": "code-review",
        "Luyi14-test-driven-development": "tdd",
        "Luyi14-acceptance-testing": "acceptance",
        "Luyi14-security-academy": "security",
        "Luyi14-devops": "devops",
        "Luyi14-project-secretary": "secretary",
        "Luyi14-trinity-mentors": "mentor",
    }

    @classmethod
    def check(cls, agent_role: str, tool_name: str, tool_args: str = "") -> bool:
        """PreToolUse 检查。

        Returns:
            True = 允许调用, False = 拦截

        检查顺序：
        1. 黑名单匹配 → 拦截
        2. 白名单有定义且不匹配 → 拦截
        3. 白名单无定义（宽松模式）→ 放行
        """
        # 0. 角色名归一化：Luyi14-pm-mentor → pm
        agent_role = cls.ROLE_ALIASES.get(agent_role, agent_role)

        # 1. 黑名单 — 危险核心词包含匹配（空白折叠后，保守拒绝，拦变体）
        combined = re.sub(r'\s+', ' ', f"{tool_name} {tool_args}").lower()
        for denied in cls.DENYLIST:
            if denied.lower() in combined:
                logger.warning(
                    "ToolGuard 拦截: %s 尝试调用黑名单工具 %s",
                    agent_role, tool_name,
                )
                return False

        # 2. 白名单 — 精确匹配 tool_name 或 tool_name(tool_args)
        allowed = cls.WHITELIST.get(agent_role)
        if allowed is not None:
            full = f"{tool_name}({tool_args})" if tool_args else tool_name
            for allowed_tool in allowed:
                if "(" in allowed_tool:
                    # 带参数条目：要求 tool_name(tool_args) 完整匹配
                    if full == allowed_tool:
                        return True
                else:
                    # 纯工具名：tool_name 精确匹配
                    if tool_name == allowed_tool:
                        return True
            logger.warning(
                "ToolGuard 拦截: %s 尝试调用未授权工具 %s（白名单: %s）",
                agent_role, tool_name, allowed,
            )
            return False

        # 3. 未配置白名单 → 放行
        return True
