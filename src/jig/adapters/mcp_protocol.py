"""Shared skill discovery and invocation for local, REST and protocol callers."""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List

logger = logging.getLogger(__name__)


class MCPServer:
    """MCP Server — 让 Jig 的 Agent 作为工具被外部调用。"""

    def __init__(self, registry, provider=None, *, runner_factory=None) -> None:
        """初始化 MCP Server。

        Args:
            registry: SkillRegistry 实例，用于查询可用 Agent
        """
        self._registry = registry
        self._provider = provider
        self._runner_factory = runner_factory

    def list_tools(self) -> List[Dict[str, Any]]:
        """Describe only the skills in this registry."""
        schema = {"type": "object", "properties": {"prompt": {"type": "string"}},
                  "required": ["prompt"]}
        return [
            {"name": skill.name, "description": skill.description[:120],
             "inputSchema": schema, "input_schema": json.dumps(schema)}
            for skill in self._registry.list_all()
        ]

    def invoke(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Call the requested skill through the same guard and runner as a SOP."""
        from ..core.skill_def import SOPNode
        from ..orchestrator.sop_runner import SOPRunner

        skill = self._registry.get(name)
        if skill is None:
            return {"error": "Unknown skill", "status": "not_found"}
        prompt = arguments.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 102400:
            return {"error": "A non-empty prompt of at most 102400 characters is required", "status": "invalid"}
        runner = (self._runner_factory() if self._runner_factory is not None
                  else SOPRunner(provider=self._provider, registry=self._registry))
        plan = skill.sop_definition or SOPNode(name=name, skill_ref=name)
        try:
            result = runner.run(plan, {"user_request": prompt})
        except ValueError:
            return {"error": "Invalid skill plan", "status": "invalid"}
        if "HITL_PENDING" in result.decisions:
            return {"status": "pending", "session_id": result.artifacts["session_id"],
                    "pending_node": result.artifacts["pending_node"]}
        if "PIPELINE_COMPLETED" not in result.decisions:
            return {"error": "Skill execution failed", "status": "failed"}
        return {"result": result.artifacts["output"],
                "status": "mock" if result.artifacts["mock"] else "completed"}

    def call_tool(self, name: str, arguments: Dict[str, Any]) -> str:
        """Keep the original JSON string interface for existing Python callers."""
        return json.dumps(self.invoke(name, arguments), ensure_ascii=False)
