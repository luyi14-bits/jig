"""Actual execution and stop conditions for Jig's callback-based orchestrators."""
from threading import Barrier

import pytest

from jig.core.agent_factory import AgentFactory
from jig.core.skill_def import HandoverPackage, SkillDef, SOPNode
from jig.orchestrator import HierarchicalOrchestrator, ParallelOrchestrator, SequentialOrchestrator


def leaf(name, **kwargs):
    return SOPNode(name=name, skill_ref=name, **kwargs)


def package(name, summary, **kwargs):
    return HandoverPackage(source_agent=name, target_agent="", summary=summary, **kwargs)


def test_sequential_executes_agents_across_subtree_and_preserves_handover():
    def resolve(name):
        return AgentFactory.create_agent(SkillDef(name=name, description=name))

    def execute(agent, node, ctx):
        previous = ctx.get("last_handover")
        assert agent.get_context("previous_summary") == (previous.summary if previous else None)
        path = ctx["artifacts"]["path"] + [node.name]
        return agent.prepare_handover("", "/".join(path), artifacts={"path": path})

    plan = SOPNode(name="root", sub_steps=[
        leaf("first"), SOPNode(name="group", sub_steps=[leaf("second")]), leaf("third"),
    ])
    original = {"artifacts": {"path": ["seed"]}}
    result = SequentialOrchestrator(resolve, executor=execute).execute(plan, original)
    assert result.summary == "seed/first/second/third"
    assert result.source_agent == "third"
    assert original == {"artifacts": {"path": ["seed"]}}


def test_hierarchy_keeps_nested_outputs_and_rejects_depth_overflow():
    plan = SOPNode(name="root", sub_steps=[
        SOPNode(name="group", sub_steps=[leaf("child")]), leaf("sibling"),
    ])
    calls = []

    def resolve(name):
        def call(node, ctx):
            calls.append(name)
            return package(name, name.upper())
        return call

    result = HierarchicalOrchestrator(resolve).execute(plan, {})
    assert result.artifacts["group"].artifacts["child"].summary == "CHILD"
    assert result.artifacts["sibling"].summary == "SIBLING"
    calls.clear()
    result = HierarchicalOrchestrator(resolve, max_depth=1).execute(plan, {})
    assert result.decisions == ["FAILED"]
    assert not calls


@pytest.mark.parametrize("cls", [SequentialOrchestrator, HierarchicalOrchestrator, ParallelOrchestrator])
@pytest.mark.parametrize("missing", [None, object()])
def test_missing_agent_or_executor_is_a_failure(cls, missing):
    result = cls(lambda _: missing).execute(SOPNode(name="root", sub_steps=[leaf("work")]), {})
    assert result.decisions == ["FAILED"]
    assert result.artifacts["failed_at"] == "work"
    assert not result.confidence


@pytest.mark.parametrize("cls", [SequentialOrchestrator, HierarchicalOrchestrator, ParallelOrchestrator])
def test_approval_inside_group_blocks_execution_before_launch(cls):
    plan = SOPNode(name="root", sub_steps=[
        leaf("first"), SOPNode(name="gate", requires_approval=True, sub_steps=[leaf("second")]),
    ])
    calls = []
    result = cls(lambda name: lambda node, ctx: calls.append(name)).execute(plan, {})
    assert result.decisions == ["HITL_PENDING"]
    assert result.artifacts["pending_node"] == "gate"
    assert not calls


@pytest.mark.parametrize("outcome", ["FAILED", "HITL_PENDING", "VALIDATION_FAILED", "raise", "empty", "mock"])
def test_non_success_does_not_reach_dependent_nodes(outcome):
    calls = []

    def execute(node, ctx):
        calls.append(node.name)
        if outcome == "raise":
            raise RuntimeError("private detail")
        if outcome == "empty":
            return None
        if outcome == "mock":
            return package(node.name, "demo", decisions=["PIPELINE_COMPLETED"], artifacts={"mock": True})
        return package(node.name, "stopped", decisions=[outcome])

    plan = SOPNode(name="root", sub_steps=[leaf("first"), leaf("second")])
    result = SequentialOrchestrator(lambda _: execute).execute(plan, {})
    assert calls == ["first"]
    assert "PIPELINE_COMPLETED" not in result.decisions
    assert "private detail" not in result.summary


def test_nested_parallel_branches_do_not_share_history_or_leak_into_caller():
    gate = Barrier(2, timeout=5)

    def execute(node, ctx):
        ctx["path"].append(node.name)
        if node.name in {"left", "right"}:
            gate.wait()
        return package(node.name, "/".join(ctx["path"]))

    plan = SOPNode(name="root", sub_steps=[
        SOPNode(name="group", mode="parallel", sub_steps=[leaf("left"), leaf("right")]),
    ])
    context = {"path": ["seed"]}
    result = SequentialOrchestrator(lambda _: execute).execute(plan, context)
    assert result.artifacts["left"].summary == "seed/left"
    assert result.artifacts["right"].summary == "seed/right"
    assert context == {"path": ["seed"]}


def test_parallel_failure_does_not_advance_the_parent_sequence():
    calls = []

    def execute(node, ctx):
        calls.append(node.name)
        if node.name == "failure":
            raise ValueError("private detail")
        return package(node.name, "result")

    plan = SOPNode(name="root", sub_steps=[
        SOPNode(name="group", mode="parallel", sub_steps=[leaf("success"), leaf("failure")]),
        leaf("dependent"),
    ])
    result = SequentialOrchestrator(lambda _: execute).execute(plan, {})
    assert result.decisions == ["FAILED"]
    assert result.artifacts["failed_at"] == "failure"
    assert result.artifacts["branch_results"]["success"].summary == "result"
    assert "dependent" not in calls


def test_parallel_does_not_share_an_agent_instance_or_launch_more_work_after_failure():
    shared = AgentFactory.create_agent(SkillDef(name="shared", description="shared"))
    plan = SOPNode(name="root", sub_steps=[leaf("one"), leaf("two")])
    calls = []
    result = ParallelOrchestrator(
        lambda _: shared, executor=lambda agent, node, ctx: calls.append(node.name)
    ).execute(plan, {})
    assert result.decisions == ["FAILED"] and calls == []

    def blocked(node, ctx):
        calls.append(node.name)
        return package(node.name, "approval required", decisions=["HITL_PENDING"])

    result = ParallelOrchestrator(lambda _: blocked, max_concurrency=1).execute(plan, {})
    assert result.decisions == ["HITL_PENDING"]
    assert calls == ["one"]


def test_single_layer_can_execute_with_depth_limit_one():
    plan = SOPNode(name="root", sub_steps=[leaf("only")])
    result = HierarchicalOrchestrator(
        lambda name: lambda node, ctx: package(name, "verified"), max_depth=1
    ).execute(plan, {})
    assert result.artifacts["only"].summary == "verified"
