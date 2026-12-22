"""Deterministic directed acyclic workflows with conditional branches and joins."""

from __future__ import annotations
from collections import defaultdict
from graphlib import CycleError, TopologicalSorter
import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)


class EdgeType(Enum):
    """边类型。"""
    CONDITIONAL = "conditional"  # 条件路由
    DEFAULT = "default"          # 默认路由
    TIMEOUT = "timeout"          # 超时路由


@dataclass
class GraphNode:
    """图节点 — 一个 Agent 或子管道。"""
    name: str
    description: str = ""
    skill_ref: str = ""          # 关联的 skill（叶子节点，如 Luyi14-pm-mentor）
    config: Dict[str, Any] = field(default_factory=dict)


@dataclass
class GraphEdge:
    """图边 — 节点间的连接。"""
    source: str
    target: str
    edge_type: EdgeType = EdgeType.DEFAULT
    condition: Optional[Callable] = None  # 条件函数(上下文→bool)
    timeout_seconds: Optional[float] = None


class GraphRuntimeError(Exception):
    """图执行错误。"""
    pass


class GraphOrchestrator:
    """Execute each reachable node once, after all of its active predecessors."""

    def __init__(self, runner=None):
        self._nodes: Dict[str, GraphNode] = {}
        self._edges: List[GraphEdge] = []
        self._runner = runner

    def add_node(self, node: GraphNode) -> None:
        if (not node.name.strip() or node.name.startswith("_") or node.name in self._nodes
                or node.name in {"user_request", "related_skills", "repo_map"}):
            raise GraphRuntimeError(f"Invalid or duplicate node: {node.name!r}")
        self._nodes[node.name] = node

    def add_edge(self, edge: GraphEdge) -> None:
        if edge.source not in self._nodes or edge.target not in self._nodes:
            raise GraphRuntimeError("An edge references an unknown node")
        if edge.edge_type == EdgeType.TIMEOUT or edge.timeout_seconds is not None:
            raise GraphRuntimeError("Timeout edges are not implemented")
        if edge.edge_type not in {EdgeType.DEFAULT, EdgeType.CONDITIONAL}:
            raise GraphRuntimeError("Unknown edge type")
        if edge.edge_type == EdgeType.CONDITIONAL and not callable(edge.condition):
            raise GraphRuntimeError("Conditional edges require a predicate")
        self._edges.append(edge)

    def run(self, start_node: str, context: Optional[Dict] = None) -> Dict[str, Any]:
        if start_node not in self._nodes:
            raise GraphRuntimeError(f"起始节点不存在: {start_node}")
        outputs = dict(context or {})
        outbound = defaultdict(list)
        for edge in self._edges:
            outbound[edge.source].append(edge)
        # Validate the entire reachable topology before the first model call.
        sorter = TopologicalSorter()
        sorter.add(start_node)
        pending = [start_node]
        seen = set()
        while pending:
            name = pending.pop()
            if name in seen:
                continue
            seen.add(name)
            if self._nodes[name].skill_ref and self._runner is None:
                raise GraphRuntimeError(f"Node {name} requires a runner")
            if self._nodes[name].config:
                raise GraphRuntimeError("Custom graph node configuration is not supported")
            for edge in outbound[name]:
                sorter.add(edge.target, name)
                pending.append(edge.target)
        try:
            order = list(sorter.static_order())
        except CycleError as exc:
            raise GraphRuntimeError("A graph must be acyclic") from exc

        active = {start_node: []}
        for name in order:
            if name not in active:
                continue
            node = self._nodes[name]
            incoming = active[name]
            if node.skill_ref:
                from ..core.skill_def import SOPNode
                inputs = dict(context or {})
                if incoming:
                    inputs["_prev_summary"] = "\n\n".join(incoming)
                try:
                    result = self._runner.run(SOPNode(name=name, skill_ref=node.skill_ref), inputs)
                except Exception as exc:
                    raise GraphRuntimeError(f"节点 {name} 执行失败") from exc
                if "PIPELINE_COMPLETED" not in result.decisions:
                    raise GraphRuntimeError(f"节点 {name} 停止执行")
                outputs[name] = result.artifacts["output"]
                outputs["_prev_summary"] = outputs[name]
                if result.artifacts.get("mock"):
                    outputs["_mock"] = True
                incoming = [outputs[name]]
            edges = outbound[name]
            matched = next((edge for edge in edges if edge.edge_type == EdgeType.CONDITIONAL
                            and edge.condition(dict(outputs))), None)
            chosen = [matched] if matched else [edge for edge in edges if edge.edge_type == EdgeType.DEFAULT]
            for edge in chosen:
                active.setdefault(edge.target, []).extend(incoming)
        return outputs

    def get_graph_info(self) -> Dict:
        """获取图拓扑信息。"""
        return {
            "nodes": list(self._nodes.keys()),
            "edges": [{"from": e.source, "to": e.target, "type": e.edge_type.value} for e in self._edges],
        }
