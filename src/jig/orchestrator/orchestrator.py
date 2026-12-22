"""编排调度器 — SOP 树执行引擎。

Task 8: 支持顺序/层级/并行三种调度模式。
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from inspect import iscoroutine, iscoroutinefunction, isfunction
from threading import Lock

from ..core.skill_def import HandoverPackage, SOPNode


logger = logging.getLogger(__name__)


class OrchestratorBase(ABC):
    """编排调度器基类。"""

    def __init__(self, max_depth: int = 5) -> None:
        self._log_lock = Lock()
        self._max_depth = max_depth
        self._execution_log: List[Dict[str, Any]] = []

    @abstractmethod
    def execute(self, sop_node: SOPNode, context: Dict[str, Any]) -> HandoverPackage:
        """执行 SOP 树节点。"""

    def _log_step(self, node_name: str, status: str, detail: str = "") -> None:
        """记录执行步骤。"""
        entry = {"node": node_name, "status": status, "detail": detail}
        with self._log_lock:
            self._execution_log.append(entry)
        logger.info("[SOP] %s: %s — %s", node_name, status, detail)

    @property
    def execution_log(self) -> List[Dict[str, Any]]:
        with self._log_lock:
            return [dict(entry) for entry in self._execution_log]


class SequentialOrchestrator(OrchestratorBase):
    """Run leaf callbacks in order and pass each actual handover to the next step.

    A resolver returns a synchronous callable(node, context) -> HandoverPackage.
    For Agent objects, supply executor(agent, node, context) with the same result.
    Parallel callbacks run on worker threads. Open thread-bound resources there.
    Use SOPRunner for persisted approvals, model retries and checkpoint recovery.
    """

    _collect_children = False
    _parallel_root = False
    _max_concurrency = 3
    _stops = {"FAILED", "ERROR", "ESCALATED", "VALIDATION_FAILED", "HITL_PENDING",
              "HITL_REJECTED", "BLOCKED", "CANCELLED", "OFFLINE_DEMO", "TIMEOUT", "ABORTED"}

    def __init__(self, agent_resolver, max_depth: int = 5, *, executor=None) -> None:
        super().__init__(max_depth)
        self._agent_resolver = agent_resolver
        self._executor = executor

    def _stop(self, node: SOPNode, reason: str, *, pending: bool = False) -> HandoverPackage:
        self._log_step(node.name, "等待审批" if pending else "失败", reason)
        return HandoverPackage(
            source_agent=node.name, target_agent="", confidence=0.0, summary=reason,
            decisions=["HITL_PENDING" if pending else "FAILED"],
            artifacts={"pending_node" if pending else "failed_at": node.name},
        )

    def execute(self, sop_node: SOPNode, context: Dict[str, Any]) -> HandoverPackage:
        """Validate the complete plan and resolve agents before starting any work."""
        agents = {}
        names = set()
        owners = set()

        def prepare(node, depth):
            if depth > self._max_depth and node.sub_steps:
                return self._stop(node, "Maximum SOP depth exceeded")
            if not node.name or node.name in names:
                return self._stop(node, "Expected a unique, non-empty node name")
            names.add(node.name)
            if node.requires_approval:
                return self._stop(node, "Approval required. Run with SOPRunner.", pending=True)
            if node.mode not in {"sequential", "parallel"}:
                return self._stop(node, "Unsupported SOP mode")
            if node.sub_steps:
                for step in node.sub_steps:
                    stopped = prepare(step, depth + 1)
                    if stopped is not None:
                        return stopped
                return None
            if not node.skill_ref or not callable(self._agent_resolver):
                return self._stop(node, "Missing skill or agent resolver")
            try:
                agent = self._agent_resolver(node.skill_ref)
            except Exception as exc:
                return self._stop(node, f"Agent resolution failed ({type(exc).__name__})")
            action = self._executor if self._executor is not None else agent
            if agent is None or not callable(action) or iscoroutinefunction(action):
                return self._stop(node, "Missing agent or synchronous executor")
            # Resolvers run serially. Never share mutable agent instances across leaves.
            owner = getattr(agent, "__self__", agent)
            if not isfunction(owner):
                if id(owner) in owners:
                    return self._stop(node, "Resolver must supply independent agent instances")
                owners.add(id(owner))
            agents[node.name] = agent
            return None

        stopped = prepare(sop_node, 1)
        if stopped is not None:
            return stopped
        return self._run(sop_node, deepcopy(context), agents, root=True)

    def _leaf(self, node, context, agent):
        try:
            previous = context.get("last_handover")
            if previous is not None and hasattr(agent, "receive_handover"):
                agent.receive_handover(previous)
            if self._executor is not None:
                result = self._executor(agent, node, context)
            else:
                result = agent(node, context)
        except Exception as exc:
            return self._stop(node, f"Agent execution failed ({type(exc).__name__})")
        if iscoroutine(result):
            result.close()
        if not isinstance(result, HandoverPackage) or not result.summary.strip():
            return self._stop(node, "Expected a non-empty HandoverPackage")
        if result.artifacts.get("mock") or result.artifacts.get("error"):
            return self._stop(node, "Agent returned a simulated or unsuccessful result")
        if self._stops.intersection(result.decisions):
            self._log_step(node.name, "停止")
            return result
        if result.confidence <= 0:
            return self._stop(node, "Agent returned a failed handover")
        self._log_step(node.name, "完成")
        return result

    def _run(self, node, context, agents, *, root=False, in_worker=False):
        self._log_step(node.name, "开始")
        if not node.sub_steps:
            return self._leaf(node, context, agents[node.name])

        parallel = node.mode == "parallel" or (root and self._parallel_root)
        if parallel:
            results = self._branches(node.sub_steps, context, agents, in_worker)
        else:
            results = {}
            for child in node.sub_steps:
                result = self._run(child, deepcopy(context), agents, in_worker=in_worker)
                if self._stops.intersection(result.decisions):
                    return result
                results[child.name] = result
                context.update(last_handover=result, artifacts=result.artifacts,
                               _prev_summary=result.summary)

        if parallel:
            for result in results.values():
                if self._stops.intersection(result.decisions):
                    return result.model_copy(update={
                        "artifacts": {**result.artifacts, "branch_results": results},
                    })
        self._log_step(node.name, "完成")
        if not parallel and not self._collect_children:
            return results[node.sub_steps[-1].name]
        return HandoverPackage(
            source_agent=node.name, target_agent="", artifacts=results,
            summary="\n".join(f"{name}: {item.summary}" for name, item in results.items()),
            decisions=["PIPELINE_COMPLETED"],
            confidence=min(item.confidence for item in results.values()),
        )

    def _branches(self, steps, context, agents, in_worker):
        def branch(step):
            return self._run(step, deepcopy(context), agents, in_worker=True)

        results = {}
        # Nested pools can deadlock or multiply the concurrency bound. A worker
        # processes its own inner branches serially, with independent contexts.
        if in_worker:
            for step in steps:
                result = branch(step)
                results[step.name] = result
                if self._stops.intersection(result.decisions):
                    break
            return results

        with ThreadPoolExecutor(max_workers=self._max_concurrency) as pool:
            for start in range(0, len(steps), self._max_concurrency):
                batch = steps[start:start + self._max_concurrency]
                for step, result in zip(batch, pool.map(branch, batch)):
                    results[step.name] = result
                if any(self._stops.intersection(results[step.name].decisions) for step in batch):
                    break
        return results


class HierarchicalOrchestrator(SequentialOrchestrator):
    """Keep child handovers, including nested results, under their node names."""

    _collect_children = True


class ParallelOrchestrator(SequentialOrchestrator):
    """Execute independent root branches concurrently, preserving plan order."""

    _parallel_root = True

    def __init__(self, agent_resolver, max_concurrency: int = 3, max_depth: int = 5, *,
                 executor=None) -> None:
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be positive")
        super().__init__(agent_resolver, max_depth, executor=executor)
        self._max_concurrency = max_concurrency


class CheckpointManager:
    """检查点管理器 — 持久化 Agent 执行状态。

    CHECKPOINT-001: 支持保存/恢复，JSON 格式持久化。
    """

    def __init__(self, checkpoint_dir: str = "") -> None:
        import os
        self._checkpoint_dir = checkpoint_dir or os.path.join(os.path.expanduser("~"), ".tree-sop", "checkpoints")
        os.makedirs(self._checkpoint_dir, exist_ok=True)

    def save(self, session_id: str, state: Dict[str, Any]) -> str:
        import json, os
        path = os.path.join(self._checkpoint_dir, f"{session_id}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        logger.info("检查点已保存: session=%s, path=%s", session_id, path)
        return path

    def load(self, session_id: str) -> Optional[Dict[str, Any]]:
        import json, os
        path = os.path.join(self._checkpoint_dir, f"{session_id}.json")
        if not os.path.exists(path):
            return None
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)

    def resume(self, session_id: str) -> Optional[Dict[str, Any]]:
        state = self.load(session_id)
        if state:
            logger.info("从检查点恢复: session=%s", session_id)
        return state

    def list_checkpoints(self) -> List[str]:
        import os
        return [f.replace(".json", "") for f in os.listdir(self._checkpoint_dir) if f.endswith(".json")]


# 预定义开发工作流模板
def create_dev_workflow(*, include_test_stage: bool = True) -> SOPNode:
    """Build the bundled five-role workflow or the four-role default pipeline."""
    stages = [
        ("brainstorm", "pm-analysis", "需求调研", "pm-mentor"),
        ("plan", "spec-breakdown", "编写 Spec 与任务拆分", "spec-pipeline"),
        ("code", "coding", "编码实现", "coding-ethics"),
        ("test", "test", "测试与自测", "test-driven-development"),
        ("review", "acceptance", "验收与审查", "acceptance-testing"),
    ]
    return SOPNode(
        name="dev-workflow" if include_test_stage else "minimal-closed-loop",
        description="完整开发工作流" if include_test_stage else "需求、规格、编码、验收",
        sub_steps=[
            SOPNode(name=full if include_test_stage else short, description=description,
                    skill_ref=f"Luyi14-{role}")
            for full, short, description, role in stages if include_test_stage or full != "test"
        ],
    )
