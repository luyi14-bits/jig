"""Prepare the same plan and context for SDK, CLI, desktop and HTTP requests."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path

from ..adapters.embedding_index import EmbeddingIndex
from ..adapters.external_agent import MetaHarness
from ..adapters.model_gateway import ModelGateway
from ..adapters.tool_session import ToolBindings
from ..adapters.repo_map import RepoMapBuilder
from ..adapters.streaming import StreamEvent
from ..core.agent_factory import AgentFactory
from ..core.config_manager import ConfigManager
from ..core.skill_registry import SkillRegistry
from ..skill_paths import resolve_skills_dir
from .circuit_breaker import CircuitBreaker, DriftDetector
from .intent_router import classify_query, decomp_intent, hyde_rewrite
from .memory import MemoryManager
from .orchestrator import create_dev_workflow
from .sop_runner import SOPRunner


@dataclass(frozen=True)
class DispatchResult:
    status: str
    summary: str
    session_id: str = ""
    output: str = ""
    completed_steps: tuple[str, ...] = ()
    reassignments: dict[str, str] = field(default_factory=dict)
    takeover: bool = False


class Dispatcher:
    """Share a registry, model binding and breaker. Isolate individual runs."""

    def __init__(self, registry=None, agent_factory=None, model_router=None, provider=None,
                 skill_dir: str | None = None, default_model: str | None = None, *,
                 config: ConfigManager | None = None, cache_responses: bool = False,
                 offline: bool = False, recovery=False, approval_steps=(),
                 memory: MemoryManager | None = None, drift: DriftDetector | None = None):
        self._skill_dir = resolve_skills_dir(skill_dir)
        if registry is None:
            registry = SkillRegistry()
            registry.register_skill_dir(self._skill_dir)
            registry.load_all()
        self.registry = registry
        self._agent_factory = agent_factory or AgentFactory
        self._default_model = default_model
        self._config = config
        self.gateway = ModelGateway(provider, router=model_router, offline=offline,
                                    cache_responses=cache_responses)
        self.external = MetaHarness(registry=registry)
        self.memory = memory if memory is not None else MemoryManager()
        self.tools = ToolBindings()
        self.peer_routes = {}
        self._runner_options = {"recovery": recovery, "drift": drift, "tools": self.tools,
                                "peer_routes": self.peer_routes}
        self._approval_steps = frozenset(approval_steps)
        valid = {s.name for s in create_dev_workflow(include_test_stage=False).sub_steps}
        if self._approval_steps - valid:
            raise ValueError("Unknown approval step. Expected one of " + ", ".join(sorted(valid)))
        self._breaker = CircuitBreaker(failure_threshold=10, recovery_timeout=5)
        self._embedding = EmbeddingIndex()
        if hasattr(registry, "list_all"):
            self._embedding.add_skills(registry.list_all())

    def create_runner(self, **options) -> SOPRunner:
        """Keep provider selection, role configuration and permissions on every path."""
        return SOPRunner(registry=self.registry, agent_factory=self._agent_factory,
                         gateway=self.gateway, default_model=self._default_model,
                         breaker=self._breaker, config=self._config, memory=self.memory,
                         **{**self._runner_options, **options})

    def _prepare(self, prompt: str, context: dict | None, include_repo: bool):
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("输入为空")
        if context:
            prompt += "\n\n[请求上下文]\n" + json.dumps(context, ensure_ascii=False)
        if len(prompt) > 102400:
            raise ValueError("输入超过最大长度（102400 字符）")
        # Retrieval hints never replace the actual request or feed invented tasks to the model.
        parts = decomp_intent(prompt) if classify_query(prompt) == "complex" else [prompt]
        related = {}
        for part in parts:
            for hit in self._embedding.search(hyde_rewrite(part), top_k=3):
                related[hit["name"]] = max(related.get(hit["name"], 0), hit["score"])
        inputs = {"user_request": prompt}
        if related:
            inputs["related_skills"] = sorted(related, key=related.get, reverse=True)[:3]
        code_words = ("代码", "实现", "重构", "函数", "bug", "修复", "优化", "refactor", "implement")
        if include_repo and not self.gateway.offline and any(k in prompt.lower() for k in code_words):
            repo_map = RepoMapBuilder().build(Path.cwd(), token_budget=1024)
            if repo_map and not repo_map.startswith("[Repo Map]"):
                inputs["repo_map"] = repo_map[:1500]
        plan = create_dev_workflow(include_test_stage=False)
        for node in plan.sub_steps:
            if node.name in self._approval_steps:
                node.requires_approval = True
        return plan, inputs

    def handle(self, user_message: str) -> str:
        return self.dispatch(user_message).summary

    def dispatch(self, user_message: str, *, include_repo: bool = True,
                 context: dict | None = None, session_id: str | None = None) -> DispatchResult:
        try:
            plan, inputs = self._prepare(user_message, context, include_repo)
        except ValueError as exc:
            return DispatchResult("failed", f"错误: {exc}")
        package = self.create_runner().run(plan, inputs, session_id=session_id)
        return self.result(package)

    @staticmethod
    def result(package) -> DispatchResult:
        data = package.artifacts
        sid = data["session_id"]
        steps = tuple(data["completed_steps"])
        changes = data.get("reassignments", {})
        if "PIPELINE_COMPLETED" not in package.decisions:
            status = {"HITL_PENDING": "pending", "HITL_REJECTED": "rejected"}.get(
                package.decisions[0], "failed")
            summary = f"❌ SOP 执行失败: {package.summary}" if status == "failed" else package.summary
            return DispatchResult(status, summary, sid, completed_steps=steps,
                                  reassignments=changes, takeover=bool(data.get("takeover")))
        if data.get("mock"):
            return DispatchResult("mock", data["output"], sid, data["output"], steps, changes)
        return DispatchResult("completed", f"✅ {package.summary}\n\n{data['output']}",
                              sid, data["output"], steps, changes)

    def decide(self, session_id: str, *, approve: bool, answer: str | None = None) -> DispatchResult:
        runner = self.create_runner()
        plan = runner.saved_plan(session_id)
        if not isinstance(approve, bool) or (not approve and answer is not None):
            raise ValueError("Invalid approval decision")
        node = runner.approve(session_id, answer=answer) if approve else runner.reject(session_id)
        if not node:
            raise KeyError("No pending decision")
        resumed = runner.resume(session_id, plan, {})
        if resumed is None:
            raise RuntimeError("Session no longer available")
        return self.result(resumed)

    def handle_stream(self, user_message: str, *, context: dict | None = None,
                      include_repo: bool = False):
        try:
            plan, inputs = self._prepare(user_message, context, include_repo)
        except ValueError as exc:
            yield str(StreamEvent("error", {"error": str(exc)}))
            return
        yield from self.create_runner().run_stream(plan, inputs)
