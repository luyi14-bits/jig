"""TASK-002 测试：并行编排 + 检查点 + 工作流模板 + cache-guard。"""

import os
import tempfile
from threading import Barrier, Lock

import pytest

from jig.orchestrator import (
    ParallelOrchestrator,
    CheckpointManager,
    create_dev_workflow,
)
from jig.core.skill_def import HandoverPackage, SOPNode


class TestParallelOrchestrator:
    """测试并行编排调度器。"""

    def test_parallel_execution(self):
        """并行执行多个子 Agent。"""
        sop = SOPNode(
            name="parallel-root",
            description="并行测试",
            mode="parallel",
            sub_steps=[
                SOPNode(name="task-a", description="任务A", skill_ref="agent-a"),
                SOPNode(name="task-b", description="任务B", skill_ref="agent-b"),
                SOPNode(name="task-c", description="任务C", skill_ref="agent-c"),
            ],
        )

        def resolver(name):
            return lambda node, ctx: HandoverPackage(
                source_agent=name, target_agent="", summary=f"{name}/{node.description}"
            )

        orch = ParallelOrchestrator(agent_resolver=resolver, max_concurrency=3)
        result = orch.execute(sop, {})
        assert result.decisions == ["PIPELINE_COMPLETED"]
        assert result.artifacts["task-b"].summary == "agent-b/任务B"
        assert len(orch.execution_log) > 2  # 开始 + 每个子任务 + 完成

    def test_max_concurrency(self):
        """max_concurrency 限制生效。"""
        sop = SOPNode(
            name="limited",
            description="并行度限制",
            mode="parallel",
            sub_steps=[SOPNode(name=f"task-{i}", description=f"T{i}", skill_ref="agent") for i in range(5)],
        )

        lock = Lock()
        gate = Barrier(2, timeout=5)
        active = peak = 0

        def execute(node, context):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(active, peak)
            if node.name != "task-4":
                gate.wait()
            with lock:
                active -= 1
            return HandoverPackage(source_agent="agent", target_agent="", summary=node.name)

        orch = ParallelOrchestrator(agent_resolver=lambda n: execute, max_concurrency=2)
        result = orch.execute(sop, {})
        assert result.decisions == ["PIPELINE_COMPLETED"]
        assert peak == 2
        assert list(result.artifacts) == [step.name for step in sop.sub_steps]

    def test_empty_sub_steps(self):
        """空计划不能被计为完成。"""
        sop = SOPNode(name="empty", description="空", mode="parallel")
        orch = ParallelOrchestrator(agent_resolver=lambda n: None)
        result = orch.execute(sop, {})
        assert result.decisions == ["FAILED"]
        assert result.confidence == 0


class TestCheckpointManager:
    """测试检查点管理器。"""

    def test_save_and_load(self):
        """保存并加载检查点。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = CheckpointManager(checkpoint_dir=tmpdir)
            state = {"step": 2, "context": {"key": "value"}, "results": {"a": "ok"}}

            path = mgr.save("test-session", state)
            assert os.path.exists(path)

            loaded = mgr.load("test-session")
            assert loaded is not None
            assert loaded["step"] == 2
            assert loaded["context"]["key"] == "value"

    def test_resume(self):
        """从检查点恢复。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = CheckpointManager(checkpoint_dir=tmpdir)
            mgr.save("resume-test", {"step": 3, "data": "in-progress"})

            state = mgr.resume("resume-test")
            assert state is not None
            assert state["step"] == 3

    def test_load_nonexistent(self):
        """不存在的检查点返回 None。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = CheckpointManager(checkpoint_dir=tmpdir)
            assert mgr.load("not-exists") is None

    def test_list_checkpoints(self):
        """列出所有检查点。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = CheckpointManager(checkpoint_dir=tmpdir)
            mgr.save("cp-1", {"a": 1})
            mgr.save("cp-2", {"b": 2})
            checkpoints = mgr.list_checkpoints()
            assert "cp-1" in checkpoints
            assert "cp-2" in checkpoints


class TestDevWorkflow:
    """测试开发工作流模板。"""

    def test_workflow_structure(self):
        """工作流模板结构正确。"""
        wf = create_dev_workflow()
        assert wf.name == "dev-workflow"
        assert wf.mode == "sequential"
        assert len(wf.sub_steps) == 5

        step_names = [s.name for s in wf.sub_steps]
        assert step_names == ["brainstorm", "plan", "code", "test", "review"]

    def test_each_step_has_skill_ref(self):
        """每一步都有 skill_ref。"""
        wf = create_dev_workflow()
        for step in wf.sub_steps:
            assert step.skill_ref is not None, f"{step.name} 缺少 skill_ref"


class TestCacheGuard:
    """测试 cache-guard CI 工程纪律。"""

    @pytest.mark.parametrize("prompts, expected_calls", [
        (["same"] * 10, 1),
        (["alpha", "beta", "alpha", "gamma", "beta"], 3),
        (["one", "two", "three"], 3),
    ])
    def test_release_cache_hit_guard(self, prompts, expected_calls):
        """Check real ModelRouter lookups against calls to an offline provider."""
        from types import SimpleNamespace
        from jig.adapters.model_provider import ModelResponse, ModelRouter

        calls = []

        def chat(messages):
            prompt = messages[-1]["content"]
            calls.append(prompt)
            return ModelResponse(f"answer:{prompt}", "local", {})

        router = ModelRouter()
        router.register("local", SimpleNamespace(model_name="local", chat=chat))
        results = [router.chat([{"role": "user", "content": p}]) for p in prompts]
        assert [result.content for result in results] == [f"answer:{p}" for p in prompts]
        assert calls == list(dict.fromkeys(prompts))
        assert len(calls) == expected_calls
        assert sum(result.cache_hit for result in results) == len(prompts) - expected_calls
