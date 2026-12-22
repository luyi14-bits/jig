"""A2A 协议探索 — Agent-to-Agent 跨框架通信。

IDEA-045: 允许 Jig 与其他框架的 Agent 跨框架协作。
"""

from __future__ import annotations
import json
from contextvars import ContextVar
from inspect import iscoroutinefunction
from typing import Any, Callable, Dict


class A2AMessage:
    """A2A 消息格式。"""

    def __init__(self, source: str, target: str, action: str, payload: Dict[str, Any]) -> None:
        self.source = source
        self.target = target
        self.action = action
        self.payload = payload

    def to_json(self) -> str:
        return json.dumps({"source": self.source, "target": self.target,
                          "action": self.action, "payload": self.payload})

    @classmethod
    def from_json(cls, raw: str) -> "A2AMessage":
        d = json.loads(raw)
        return cls(d["source"], d["target"], d["action"], d.get("payload", {}))


class A2ARouter:
    """In-process synchronous message routing with per-call cycle detection."""

    def __init__(self) -> None:
        self._routes: Dict[str, Callable[[A2AMessage], Any]] = {}
        self._active: ContextVar[tuple[str, ...]] = ContextVar("a2a_targets", default=())

    def register(self, agent_id: str, handler: Callable[[A2AMessage], Any]) -> None:
        if not isinstance(agent_id, str) or not agent_id.strip():
            raise ValueError("An agent ID is required")
        if not callable(handler) or iscoroutinefunction(handler):
            raise TypeError("A synchronous message handler is required")
        self._routes[agent_id] = handler

    def dispatch(self, msg: A2AMessage) -> Any:
        """Deliver one message and propagate its native result or exception."""
        handler = self._routes.get(msg.target)
        if handler is None:
            raise LookupError(f"Unknown agent: {msg.target}")
        active = self._active.get()
        if msg.target in active:
            raise RuntimeError(f"A2A routing cycle at {msg.target}")
        token = self._active.set((*active, msg.target))
        try:
            return handler(msg)
        finally:
            self._active.reset(token)

    def route(self, msg: A2AMessage) -> Any:
        """Keep the original JSON error for callers using the legacy entry point."""
        if msg.target not in self._routes:
            return json.dumps({"error": f"未知 Agent: {msg.target}"})
        return self.dispatch(msg)
