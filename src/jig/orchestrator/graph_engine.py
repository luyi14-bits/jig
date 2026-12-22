"""Deterministic directed acyclic workflows with conditional branches and joins."""

from __future__ import annotations
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextlib import nullcontext
from copy import deepcopy
from graphlib import CycleError, TopologicalSorter
from math import isfinite
from threading import BoundedSemaphore
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, List, Optional

_TIMED_OUT = object()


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

    def __init__(self, runner=None, *, runner_factory=None, max_concurrency: int = 1,
                 enable_timeouts: bool = False):
        if type(max_concurrency) is not int or max_concurrency < 1:
            raise ValueError("max_concurrency must be a positive integer")
        if runner_factory is not None and (runner is not None or not callable(runner_factory)):
            raise ValueError("Specify either a runner or a callable runner_factory")
        if runner is not None and (max_concurrency > 1 or enable_timeouts):
            raise ValueError("Parallel and timed work requires an isolated runner_factory")
        self._runner_factory = runner_factory
        self._max_concurrency = max_concurrency
        self._enable_timeouts = enable_timeouts
        self._timed_slots = BoundedSemaphore(max_concurrency)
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
        if edge.edge_type == EdgeType.TIMEOUT:
            if not self._enable_timeouts:
                raise GraphRuntimeError("Timeout edges require enable_timeouts=True")
            duration = edge.timeout_seconds
            if type(duration) not in (int, float) or not isfinite(duration) or duration <= 0:
                raise GraphRuntimeError("Timeout edges require a positive finite duration")
            if edge.condition is not None or not self._nodes[edge.source].skill_ref:
                raise GraphRuntimeError("Timeout edges need a skill source and no predicate")
            if any(e.source == edge.source and e.edge_type == EdgeType.TIMEOUT for e in self._edges):
                raise GraphRuntimeError("Only one timeout edge is allowed per source")
        elif edge.timeout_seconds is not None:
            raise GraphRuntimeError("Only timeout edges accept timeout_seconds")
        elif edge.edge_type == EdgeType.CONDITIONAL:
            if not callable(edge.condition):
                raise GraphRuntimeError("Conditional edges require a predicate")
        elif edge.edge_type != EdgeType.DEFAULT:
            raise GraphRuntimeError("Unknown edge type")
        if any((e.source, e.target, e.edge_type) == (edge.source, edge.target, edge.edge_type)
               for e in self._edges):
            raise GraphRuntimeError("Duplicate graph edge")
        self._edges.append(edge)

    def _topology(self, start_node, outbound):
        """Check all potentially reachable paths, including dormant fallbacks."""
        sorter = TopologicalSorter()
        sorter.add(start_node)
        pending = [start_node]
        seen = set()
        while pending:
            name = pending.pop()
            if name in seen:
                continue
            seen.add(name)
            if self._nodes[name].skill_ref and self._runner is None and self._runner_factory is None:
                raise GraphRuntimeError(f"Node {name} requires a runner")
            if self._nodes[name].config:
                raise GraphRuntimeError("Custom graph node configuration is not supported")
            for edge in outbound[name]:
                sorter.add(edge.target, name)
                pending.append(edge.target)
        try:
            sorter.prepare()
        except CycleError as exc:
            raise GraphRuntimeError("A graph must be acyclic") from exc
        return sorter

    def _invoke(self, node, inputs, timed_runner=None):
        from ..core.skill_def import SOPNode
        try:
            runner = self._runner
            step = SOPNode(name=node.name, skill_ref=node.skill_ref, description=node.description)
            if timed_runner is not None:
                step.max_retries = 0
                runner = timed_runner
            elif self._runner_factory is not None:
                runner = self._runner_factory()
            result = runner.run(step, inputs)
            if "PIPELINE_COMPLETED" not in result.decisions:
                raise GraphRuntimeError(f"节点 {node.name} 停止执行")
            return result.artifacts["output"], bool(result.artifacts.get("mock"))
        except GraphRuntimeError:
            raise
        except Exception as exc:
            raise GraphRuntimeError(f"节点 {node.name} 执行失败") from exc

    def _execute(self, node, inputs, timeout):
        if not node.skill_ref:
            return None
        if timeout is None:
            return self._invoke(node, inputs)
        # Complete policy checks before starting the deadline. A denied or
        # unconfigured operation must never activate a timeout fallback.
        try:
            runner = self._runner_factory(recovery=False)
            if not callable(getattr(runner, "run", None)):
                raise TypeError("Missing timed runner")
            validate = getattr(runner, "validate_timed_node", None)
            if validate is not None:
                validate(node.skill_ref)
        except Exception as exc:
            raise GraphRuntimeError(f"Node {node.name} is not eligible for a timeout") from exc
        # A timed-out thread may still be inside a provider. Never resubmit it or
        # enqueue additional timed work behind an unresolved call indefinitely.
        if not self._timed_slots.acquire(blocking=False):
            raise GraphRuntimeError("A previous timed call is still running")

        def invoke():
            try:
                return self._invoke(node, inputs, runner)
            finally:
                self._timed_slots.release()

        worker = ThreadPoolExecutor(max_workers=1)
        try:
            try:
                future = worker.submit(invoke)
            except BaseException:
                self._timed_slots.release()
                raise
            try:
                return future.result(timeout=timeout.timeout_seconds)
            except FutureTimeout:
                if future.cancel():
                    self._timed_slots.release()
                return _TIMED_OUT
        finally:
            worker.shutdown(wait=False, cancel_futures=True)

    def run(self, start_node: str, context: Optional[Dict] = None) -> Dict[str, Any]:
        if start_node not in self._nodes:
            raise GraphRuntimeError(f"起始节点不存在: {start_node}")
        outbound = defaultdict(list)
        deadlines = {}
        for edge in self._edges:
            outbound[edge.source].append(edge)
            if edge.edge_type == EdgeType.TIMEOUT:
                deadlines[edge.source] = edge
        sorter = self._topology(start_node, outbound)
        outputs = deepcopy(context or {})
        active = {start_node: []}
        order = {name: idx for idx, name in enumerate(self._nodes)}

        def execute(name):
            inputs = deepcopy(context or {})
            if active[name]:
                inputs["_prev_summary"] = "\n\n".join(active[name])
            return self._execute(self._nodes[name], inputs, deadlines.get(name))

        workers = self._max_concurrency
        with (ThreadPoolExecutor(max_workers=workers) if workers > 1 else nullcontext()) as pool:
            while sorter.is_active():
                wave = sorter.get_ready()
                ready = sorted((n for n in wave if n in active), key=order.get)
                for start in range(0, len(ready), workers):
                    batch = ready[start:start + workers]
                    results = list(pool.map(execute, batch)) if pool else [execute(batch[0])]
                    # Merge in plan order even when the last branch finishes first.
                    for name, result in zip(batch, results):
                        incoming = active[name]
                        if result is _TIMED_OUT:
                            outputs.setdefault("_timed_out", []).append(name)
                            active.setdefault(deadlines[name].target, []).extend(incoming)
                            continue
                        if result is not None:
                            text, mock = result
                            outputs[name] = outputs["_prev_summary"] = text
                            if mock:
                                outputs["_mock"] = True
                            incoming = [text]
                        edges = outbound[name]
                        matched = next((edge for edge in edges if edge.edge_type == EdgeType.CONDITIONAL
                                        and edge.condition(deepcopy(outputs))), None)
                        chosen = [matched] if matched else [e for e in edges if e.edge_type == EdgeType.DEFAULT]
                        for edge in chosen:
                            active.setdefault(edge.target, []).extend(incoming)
                sorter.done(*wave)
        return outputs

    def get_graph_info(self) -> Dict:
        """获取图拓扑信息。"""
        return {
            "nodes": list(self._nodes.keys()),
            "edges": [{"from": e.source, "to": e.target, "type": e.edge_type.value,
                       **({"timeout_seconds": e.timeout_seconds} if e.timeout_seconds is not None else {})}
                      for e in self._edges],
        }
