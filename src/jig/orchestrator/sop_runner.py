"""顺序执行计划，校验交接结果并保存检查点。

配置模型时由角色运行时统一重试。离线演示明确标记为 mock。
失败后可从检查点恢复，声明审批的节点会等待人工决定。
"""

from __future__ import annotations
import json
import logging
import asyncio
import hashlib
import re
from contextlib import closing
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Generator, List, Optional
from filelock import FileLock, Timeout

from ..adapters.streaming import StreamEvent

from .checkpoint_store import SQLiteCheckpointStore
from ..core.skill_def import HandoverPackage, SOPNode
from ..core.agent_factory import AgentFactory, AgentExecutionError
from ..adapters.model_provider import BaseModelProvider, DeepSeekProvider, OpenAIProvider
from ..core.skill_registry import SkillRegistry
from .circuit_breaker import CircuitBreaker, DriftDetector
from .memory import MemoryManager
from ..adapters.model_gateway import ModelGateway
from ..core.agent_runtime import AgentRuntime
from ..core.config_manager import ConfigManager
from ..adapters.cost_aware_router import CostAwareRouter, TokenBudget
from ..adapters.mcp_client import ToolGuard
from ..settings import settings
from ..skill_paths import resolve_skills_dir
from .loop_engine import QualityValidator

logger = logging.getLogger(__name__)


@dataclass
class SOPCheckpoint:
    """SOP 执行检查点 — 记录管道执行进度。"""
    session_id: str
    current_node_idx: int
    completed_nodes: List[str] = field(default_factory=list)
    context: Dict[str, Any] = field(default_factory=dict)
    retry_count: int = 0
    escalate_level: int = 0
    timestamp: float = 0.0


class SOPRunner:
    """SOP 管道执行器，支持检查点、重试和显式审批。
    
    用法:
        runner = SOPRunner(provider=model_provider)
        result = runner.run(sop_tree, {"user_request": "..."})
    """

    def __init__(self, provider: Optional[BaseModelProvider] = None,
                 max_retries: int = 3, checkpoint_dir: str = "", *,
                 registry: Optional[SkillRegistry] = None, agent_factory=AgentFactory,
                 skill_dir: str | None = None, default_model: str | None = None,
                 config: ConfigManager | None = None, gateway: ModelGateway | None = None,
                 breaker: CircuitBreaker | None = None, memory: MemoryManager | None = None,
                 validators=None):
        if max_retries < 0:
            raise ValueError("max_retries must be non-negative")
        self._settings = settings
        if gateway is not None and provider is not None:
            raise ValueError("Pass either a gateway or a provider")
        self._gateway = gateway if gateway is not None else ModelGateway(provider)
        self._provider = self._gateway.backend
        self._config = config
        self._drift = DriftDetector()
        self._default_model = default_model
        self._max_retries = max_retries
        self._checkpoint_dir = Path(checkpoint_dir or ".sop_checkpoints").resolve()
        self._checkpoint_dir.mkdir(parents=True, exist_ok=True)
        # Keep the original default SQLite location for existing async sessions.
        self._db_path = (Path(".sop_checkpoints.db").resolve()
                         if self._checkpoint_dir == Path(".sop_checkpoints").resolve()
                         else self._checkpoint_dir / "checkpoints.db")
        self._breaker = breaker or CircuitBreaker(failure_threshold=10, recovery_timeout=5)
        self.memory = memory or MemoryManager()
        self._cost_router = CostAwareRouter(
            budget=TokenBudget(session_budget=100_000, monthly_budget=10_000_000),
        )
        self._quality_validator = QualityValidator(validators)
        self._agent_factory = agent_factory
        if registry is None:
            registry = SkillRegistry()
            registry.register_skill_dir(resolve_skills_dir(skill_dir))
            registry.load_all()
        self._skill_registry = registry

    def run(self, sop: SOPNode, context: Dict[str, Any], session_id: Optional[str] = None) -> HandoverPackage:
        """Run the same state machine as arun and run_stream."""
        for item in self._pipeline(sop, context, session_id):
            if isinstance(item, HandoverPackage):
                return item
        raise RuntimeError("SOP ended without a terminal result")

    async def arun(self, sop: SOPNode, context: Dict[str, Any], session_id: Optional[str] = None) -> HandoverPackage:
        """Advance one step at a time, so cancellation cannot schedule later nodes."""
        flow = self._pipeline(sop, context, session_id)
        while True:
            item = await asyncio.to_thread(next, flow, None)
            if isinstance(item, HandoverPackage):
                return item
            if item is None:
                raise RuntimeError("SOP ended without a terminal result")

    def run_stream(self, sop: SOPNode, ctx: Dict, session_id: Optional[str] = None) -> Generator[str, None, None]:
        """Emit node results and exactly one terminal SSE event."""
        for item in self._pipeline(sop, ctx, session_id):
            if isinstance(item, StreamEvent):
                yield str(item)
                continue
            event = {"PIPELINE_COMPLETED": "done", "HITL_PENDING": "hitl_pending",
                     "HITL_REJECTED": "hitl_rejected"}.get(item.decisions[0], "error")
            data = {k: v for k, v in item.artifacts.items() if k != "context"}
            yield str(StreamEvent(event, data))

    def _pipeline(self, sop: SOPNode, context: Dict[str, Any], session_id: str | None,
                  *, resume_only: bool = False):
        sid = session_id or uuid.uuid4().hex
        # A stream can change worker thread between yields. Hold one process-wide
        # session lock until the last checkpoint update, not during the final yield.
        name = hashlib.sha256(sid.encode()).hexdigest()
        lock = FileLock(self._checkpoint_dir / f"{name}.lock", thread_local=False)
        try:
            lock.acquire(timeout=0)
        except Timeout as exc:
            raise RuntimeError("SOP session already running") from exc
        try:
            cp = self._load_checkpoint(sid)
            if resume_only and cp is None:
                return
            for item in self._steps(sop, context, sid, cp):
                if isinstance(item, HandoverPackage):
                    break
                yield item
        finally:
            lock.release()
        yield item

    @staticmethod
    def _ordered_nodes(node: SOPNode):
        # A group gate has its own index, separate from any gated first child.
        if node.mode != "sequential":
            raise ValueError(f"SOPRunner requires sequential nodes, got {node.mode!r}")
        if node.sub_steps:
            if node.requires_approval:
                yield node
            for child in node.sub_steps:
                yield from SOPRunner._ordered_nodes(child)
        elif node.skill_ref:
            yield node
        else:
            raise ValueError(f"SOP node {node.name!r} has no skill or children")

    def _steps(self, sop: SOPNode, context: Dict[str, Any], sid: str, cp: SOPCheckpoint | None):
        steps = list(self._ordered_nodes(sop))
        if len({step.name for step in steps}) != len(steps):
            raise ValueError("SOP step names must be unique")
        plan = sop.model_dump_json()
        start = cp.current_node_idx if cp else 0
        completed = list(cp.completed_nodes) if cp else []
        if cp:
            saved = cp.context
            if (saved.get("_plan", plan) != plan or not 0 <= start <= len(steps)
                    or completed != [node.name for node in steps[:start] if not node.sub_steps]):
                raise ValueError("Checkpoint does not match this SOP")
            context.clear()
            context.update(saved)
            context.pop("_plan", None)
        else:
            # Approval and plan metadata only come from our checkpoint store.
            context.pop("_approval", None)
            context.pop("_plan", None)
            context.pop("_mock", None)
        context["_session_id"] = sid
        previous = None

        def checkpoint(index: int):
            state = {k: v for k, v in context.items()
                     if not k.startswith("_") or k in {"_prev_summary", "_approval", "_mock"}
                     or k.startswith("_node_output_")}
            state["_plan"] = plan
            self._save_checkpoint(SOPCheckpoint(sid, index, list(completed), state, timestamp=time.time()))

        def terminal(decision, summary, confidence=0.0, **details):
            return HandoverPackage(
                source_agent="SOPRunner", target_agent="", summary=summary,
                decisions=[decision], confidence=confidence,
                artifacts={"session_id": sid, "completed_steps": list(completed),
                           "mock": context.get("_mock", False), **details},
            )

        for idx in range(start, len(steps)):
            node = steps[idx]
            if node.requires_approval:
                approval = context.pop("_approval", {})
                if approval.get("node") != node.name or approval.get("state") == "pending":
                    if not approval:
                        context["_approval"] = {"node": node.name, "state": "pending"}
                        checkpoint(idx)
                    yield terminal("HITL_PENDING", f"HITL 暂停: {node.name}",
                                   pending_node=node.name, hitl=True)
                    return
                if approval.get("state") == "rejected":
                    self._cleanup_checkpoint(sid)
                    yield terminal("HITL_REJECTED", f"HITL 拒绝: {node.name}", rejected_node=node.name)
                    return
                if approval.get("state") != "approved" or not self._consume_approval(sid, node.name, idx):
                    raise ValueError("SOP approval is missing or already consumed")

            if node.sub_steps:
                checkpoint(idx + 1)
                continue
            result = self._execute_with_retry(node, context, previous, sid, idx)
            if result is None:
                checkpoint(idx)
                yield terminal("ESCALATED", f"管道在节点 {node.name} 失败", failed_at=node.name)
                return

            verdict = self._drift.check_handover(result.model_dump())
            passed, _, _ = self._quality_validator.validate(
                result.summary, {"node": node.name, "session": sid}
            )
            if not passed or (not result.artifacts.get("mock") and not verdict["passed"]):
                checkpoint(idx)
                yield terminal("VALIDATION_FAILED", f"节点 {node.name} 未通过交接校验", failed_at=node.name)
                return
            previous = result
            completed.append(node.name)
            context[f"_node_output_{node.name}"] = result.summary
            context["_prev_summary"] = result.summary
            if result.artifacts.get("mock"):
                context["_mock"] = True
            checkpoint(idx + 1)
            try:
                self.memory.record_step(sid, result.source_agent, node.name, result.summary)
            except Exception:
                logger.warning("Execution log unavailable for session %s", sid)
            yield StreamEvent("node_done", {"node": node.name, "idx": idx, "total": len(steps),
                                            "summary": result.summary[:200], "session_id": sid})

        self._cleanup_checkpoint(sid)
        total = sum(not step.sub_steps for step in steps)
        yield terminal("PIPELINE_COMPLETED", f"SOP 管道完成: {len(completed)}/{total} 个节点",
                       0.4 if context.get("_mock") else 0.9, context=context,
                       output=context.get("_prev_summary", ""))

    def _execute_with_retry(self, node: SOPNode, context: Dict,
                            prev_handover: Optional[HandoverPackage],
                            session_id: str, node_idx: int) -> Optional[HandoverPackage]:
        skill_def = self._skill_registry.get(node.skill_ref or "")
        if not skill_def:
            logger.error("Skill 未找到: %s", node.skill_ref)
            return None
        kwargs = {"config": self._config} if self._config is not None else {}
        agent = self._agent_factory.create_agent(skill_def, **kwargs)
        if prev_handover:
            agent.receive_handover(prev_handover)
        task = self._build_task(node, context, prev_handover)
        retries = max(0, min(self._max_retries, node.max_retries))
        runtime = getattr(agent, "runtime", None) or AgentRuntime(name=agent.skill_name)

        def execute(state):
            try:
                return self._call_agent(agent, task, int(state.get("model") == "pro"))
            except AgentExecutionError:
                raise
            except Exception as exc:
                # Runtime lessons and checkpoints must never capture raw provider messages.
                raise RuntimeError(type(exc).__name__) from None

        outcome = runtime.run(execute, {"session_id": session_id, "node_index": node_idx},
                              max_retries=retries, terminal_errors=(AgentExecutionError,))
        if not outcome.success:
            logger.warning("节点 %s 执行失败，尝试次数 %d", node.name, outcome.retries)
            return None
        return outcome.output

    def _build_task(self, node: SOPNode, context: Dict,
                    prev_handover: Optional[HandoverPackage]) -> str:
        """构造 Agent 的输入任务。"""
        task = context.get("user_request", "")

        # 前置节点输出（优先内部 handover，其次图模式 context 传递）
        if prev_handover:
            task += f"\n\n前置节点输出:\n{prev_handover.summary}"
        elif context.get("_prev_summary"):
            task += f"\n\n前置节点输出:\n{context['_prev_summary']}"

        # 注入相关 skill 提示（语义检索结果）
        related = context.get("related_skills")
        if related:
            names = [r if isinstance(r, str) else str(r) for r in related]
            task += f"\n\n[相关能力参考]: {', '.join(names)}"

        # 注入 Repo Map 上下文
        repo_map = context.get("repo_map")
        if repo_map:
            task += f"\n\n[代码库上下文]:\n{repo_map}"

        return task

    def _check_toolguard(self, agent) -> None:
        """ToolGuard 静态校验 — 黑名单硬阻断 + 白名单告警。

        黑名单（危险核心词）命中 → raise（硬阻断）；
        白名单外工具 → logger.warning（告警，不阻断，因 skill 声明与白名单粒度可能不一致）。
        """
        agent_tools = getattr(agent.config, 'tools', []) if hasattr(agent, 'config') else []
        role = ToolGuard.ROLE_ALIASES.get(agent.skill_name, agent.skill_name)
        allowed_names = {a.split("(")[0] for a in ToolGuard.WHITELIST.get(role, [])}
        for tool in agent_tools:
            tool_name = getattr(tool, 'name', str(tool))
            permits = getattr(agent.config, "permits_tool", None)
            if permits is not None and not permits(tool_name):
                raise AgentExecutionError(f"ToolGuard 拦截: {agent.skill_name} 的本地权限禁止该工具")
            # 黑名单：危险核心词（硬阻断，安全底线）
            name_lower = tool_name.lower()
            if any(d.lower() in name_lower for d in ToolGuard.DENYLIST):
                raise AgentExecutionError(
                    f"ToolGuard 拦截: {agent.skill_name} 声明了危险工具 {tool_name}"
                )
            # 白名单：工具名类别（告警，不阻断）
            if allowed_names and tool_name not in allowed_names:
                logger.warning(
                    "ToolGuard 告警: %s 声明了白名单外工具 %s（白名单: %s）",
                    agent.skill_name, tool_name, sorted(allowed_names),
                )

    def _call_agent(self, agent, task: str, escalate_level: int) -> HandoverPackage:
        """The offline demo is explicit. Configured provider failures are never simulated."""
        self._check_toolguard(agent)
        if self._provider is None:
            return agent.prepare_handover(
                target=agent.skill_name, summary=f"[Mock] {agent.skill_name} 离线演示（未配置 API Key）",
                artifacts={"mock": True}, decisions=["OFFLINE_DEMO"], confidence=0.4,
            )
        if not self._breaker.can_call():
            raise AgentExecutionError("熔断器 OPEN，拒绝调用")
        selected = self._default_model or getattr(agent.config, "model_override", None)
        forced = selected or ("pro" if escalate_level else "")
        grade = self._cost_router.route(task, forced_model=forced)
        if not grade:
            raise AgentExecutionError("Token 预算超限，拒绝调用")
        model_name = self._settings.pro_model if grade == "pro" else self._settings.flash_model
        if selected and selected not in {"flash", "pro"}:
            model_name = selected
        elif isinstance(self._provider, OpenAIProvider):
            # Built-in Pro/Flash tiers are DeepSeek presets, never OpenAI model IDs.
            model_name = self._provider.model_name
        elif not selected and not isinstance(self._provider, DeepSeekProvider):
            model_name = getattr(self._provider, "model_name", None) or model_name
        temperature = self._settings.pro_temperature if grade == "pro" else self._settings.flash_temperature
        try:
            response = self._gateway.chat(agent.skill_name, agent.config.role_preset, task,
                                          temperature=temperature, model=model_name)
            if response is None:
                raise ValueError("Empty model response")
        except Exception:
            self._breaker.record_failure()
            raise
        usage = getattr(response, "usage", None)
        if isinstance(usage, dict):
            def token_count(key):
                count = usage.get(key)
                return count if isinstance(count, int) and count > 0 else 0

            tokens = token_count("total_tokens") or token_count("prompt_tokens") + token_count("completion_tokens")
            self._cost_router.record_usage(tokens, grade, getattr(response, "cache_hit", False))
        if (getattr(response, "finish_reason", "stop") != "stop" or getattr(response, "tool_calls", None)
                or not isinstance(response.content, str) or not response.content.strip()):
            self._breaker.record_failure()
            raise AgentExecutionError("模型未返回完整的文本结果")
        self._breaker.record_success()
        return agent.prepare_handover(
            target=agent.skill_name, summary=response.content,
            artifacts={"raw_response": response.content},
            decisions=[f"EXECUTED_BY_{agent.skill_name}"], confidence=0.85,
        )

    def _store(self):
        # A stream may resume on another worker. Connections never cross threads.
        return closing(SQLiteCheckpointStore(str(self._db_path)))

    def _save_checkpoint(self, cp: SOPCheckpoint) -> None:
        with self._store() as store:
            store.save(cp.session_id, vars(cp))

    def _load_checkpoint(self, session_id: str) -> Optional[SOPCheckpoint]:
        with self._store() as store:
            data = store.load(session_id)
        if data:
            return SOPCheckpoint(**{k: v for k, v in data.items() if k in SOPCheckpoint.__dataclass_fields__})
        # Import legacy file checkpoints once. Never derive a path from arbitrary input.
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", session_id):
            return None
        path = self._checkpoint_dir / f"{session_id}.json"
        if path.is_file() and not path.is_symlink():
            cp = SOPCheckpoint(**json.loads(path.read_text(encoding="utf-8")))
            if cp.session_id != session_id:
                raise ValueError("Mismatched SOP session")
            self._save_checkpoint(cp)
            path.unlink()
            return cp
        return None

    def _cleanup_checkpoint(self, session_id: str) -> None:
        with self._store() as store:
            store.delete(session_id)

    def resume(self, session_id: str, sop: SOPNode, context: Dict) -> Optional[HandoverPackage]:
        """Resume a persisted pipeline, including an approved node."""
        for item in self._pipeline(sop, context, session_id, resume_only=True):
            if isinstance(item, HandoverPackage):
                return item
        return None

    def _consume_approval(self, session_id: str, node: str, index: int) -> bool:
        with self._store() as store:
            return store.consume_approval(session_id, node, index)

    def approve(self, session_id: str) -> Optional[str]:
        """Approve exactly one pending node for the next resume."""
        with self._store() as store:
            return store.decide(session_id, "approved")

    def reject(self, session_id: str) -> Optional[str]:
        """Reject the node and stop its dependent steps on resume."""
        with self._store() as store:
            return store.decide(session_id, "rejected")

    def hitl_status(self) -> Dict[str, str]:
        with self._store() as store:
            return store.pending_approvals()
