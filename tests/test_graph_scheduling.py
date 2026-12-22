"""DAG scheduling contracts. Synchronization primitives avoid timing guesses."""
from threading import Barrier, Event, Lock
from types import SimpleNamespace

import pytest

from jig import Jig
from jig.orchestrator.graph_engine import EdgeType, GraphEdge, GraphNode, GraphOrchestrator, GraphRuntimeError


def completed(text):
    return SimpleNamespace(decisions=["PIPELINE_COMPLETED"], artifacts={"output": text})


def add(graph, *names):
    for name in names:
        graph.add_node(GraphNode(name, skill_ref=name))


def test_parallel_diamond_joins_once_in_plan_order_with_independent_inputs():
    gate = Barrier(2, timeout=4)
    right_done = Event()
    calls = []

    class Runner:
        def run(self, node, inputs):
            calls.append(node.name)
            assert inputs["private"]["trace"] == []
            inputs["private"]["trace"].append(node.name)
            if node.name in {"left", "right"}:
                assert inputs["_prev_summary"] == "root!"
                gate.wait()
                if node.name == "left":
                    assert right_done.wait(4)
                else:
                    right_done.set()
            if node.name == "join":
                assert inputs["_prev_summary"] == "left!\n\nright!"
            return completed(node.name + "!")

    graph = GraphOrchestrator(runner_factory=Runner, max_concurrency=2)
    add(graph, "root", "left", "right", "join")
    for edge in [("root", "left"), ("root", "right"), ("left", "join"), ("right", "join")]:
        graph.add_edge(GraphEdge(*edge))
    context = {"private": {"trace": []}}
    result = graph.run("root", context)
    assert result["join"] == "join!"
    assert sorted(calls) == ["join", "left", "right", "root"]
    assert context == {"private": {"trace": []}}


def test_parallelism_is_bounded_and_failure_does_not_activate_join():
    gate = Barrier(2, timeout=4)
    lock = Lock()
    calls = []
    active = peak = 0

    class Runner:
        def run(self, node, inputs):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                calls.append(node.name)
            gate.wait()
            with lock:
                active -= 1
            if node.name == "bad":
                raise ValueError("private failure")
            return completed(node.name)

    graph = GraphOrchestrator(runner_factory=Runner, max_concurrency=2)
    graph.add_node(GraphNode("start"))
    add(graph, "one", "two", "three", "bad", "join")
    for name in ("one", "two", "three", "bad"):
        graph.add_edge(GraphEdge("start", name))
        graph.add_edge(GraphEdge(name, "join"))
    with pytest.raises(GraphRuntimeError, match="bad"):
        graph.run("start")
    assert peak == 2
    assert sorted(calls) == ["bad", "one", "three", "two"]


def test_timeout_takes_only_its_explicit_edge_and_discards_late_output():
    release = Event()
    done = Event()
    calls = []

    class Runner:
        def __init__(self, **options):
            self.options = options

        def run(self, node, inputs):
            calls.append((node.name, node.max_retries, self.options))
            if node.name == "slow":
                try:
                    assert release.wait(3)
                    return completed("late output")
                finally:
                    done.set()
            assert not done.is_set()
            assert "late output" not in str(inputs)
            return completed("needs review")

    graph = GraphOrchestrator(runner_factory=Runner, enable_timeouts=True)
    add(graph, "slow", "fallback", "usual")
    graph.add_edge(GraphEdge("slow", "usual"))
    graph.add_edge(GraphEdge("slow", "fallback", EdgeType.TIMEOUT, timeout_seconds=0.1))
    try:
        result = graph.run("slow")
        assert not done.is_set()
    finally:
        release.set()
    assert done.wait(3)
    assert result["_timed_out"] == ["slow"]
    assert result["fallback"] == "needs review"
    assert "slow" not in result and "usual" not in result
    assert [item[0] for item in calls] == ["slow", "fallback"]
    assert calls[0][1] == 0 and calls[0][2]["recovery"] is False


def test_fast_node_avoids_timeout_branch_and_inactive_join_input():
    calls = []

    class Runner:
        def __init__(self, **options):
            pass

        def run(self, node, inputs):
            calls.append(node.name)
            return completed(node.name)

    graph = GraphOrchestrator(runner_factory=Runner, max_concurrency=2, enable_timeouts=True)
    add(graph, "fast", "fallback", "normal", "join")
    graph.add_edge(GraphEdge("fast", "normal"))
    graph.add_edge(GraphEdge("fast", "fallback", EdgeType.TIMEOUT, timeout_seconds=3))
    graph.add_edge(GraphEdge("normal", "join"))
    graph.add_edge(GraphEdge("fallback", "join"))
    assert graph.run("fast")["join"] == "join"
    assert calls == ["fast", "normal", "join"]


@pytest.mark.parametrize("timeout", [None, 0, -1, float("nan"), float("inf"), True])
def test_timeout_needs_positive_finite_duration(timeout):
    graph = GraphOrchestrator(runner_factory=lambda: None, enable_timeouts=True)
    add(graph, "a", "b")
    with pytest.raises(GraphRuntimeError):
        graph.add_edge(GraphEdge("a", "b", EdgeType.TIMEOUT, timeout_seconds=timeout))


def test_opt_in_and_cycle_validation_precede_execution():
    graph = GraphOrchestrator()
    add(graph, "a", "b")
    with pytest.raises(GraphRuntimeError):
        graph.add_edge(GraphEdge("a", "b", EdgeType.TIMEOUT, timeout_seconds=1))
    calls = []
    graph = GraphOrchestrator(runner_factory=lambda **kw: calls.append(kw), enable_timeouts=True)
    add(graph, "a", "b")
    graph.add_edge(GraphEdge("a", "b", EdgeType.TIMEOUT, timeout_seconds=1))
    graph.add_edge(GraphEdge("b", "a"))
    with pytest.raises(GraphRuntimeError, match="acyclic"):
        graph.run("a")
    assert not calls


def test_sdk_parallel_graph_uses_real_runner_factory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    gate = Barrier(2, timeout=5)

    class Provider:
        model_name = "local"

        def chat(self, messages, **kwargs):
            gate.wait()
            return SimpleNamespace(content="completed in parallel")

    graph = Jig(provider=Provider()).graph(max_concurrency=2, enable_timeouts=True)
    graph.add_node(GraphNode("root"))
    for name in ("one", "two"):
        graph.add_node(GraphNode(name, skill_ref="Luyi14-pm-mentor"))
        graph.add_edge(GraphEdge("root", name))
    outputs = graph.run("root", {"user_request": "offline"})
    assert outputs["one"] == outputs["two"] == "completed in parallel"


def test_approval_and_failure_are_not_treated_as_timeouts():
    calls = []

    class Runner:
        def __init__(self, **options):
            pass

        def run(self, node, inputs):
            calls.append(node.name)
            return SimpleNamespace(decisions=["HITL_PENDING"], artifacts={"pending_node": node.name})

    graph = GraphOrchestrator(runner_factory=Runner, enable_timeouts=True)
    add(graph, "gate", "next", "fallback")
    graph.add_edge(GraphEdge("gate", "next"))
    graph.add_edge(GraphEdge("gate", "fallback", EdgeType.TIMEOUT, timeout_seconds=2))
    with pytest.raises(GraphRuntimeError, match="gate"):
        graph.run("gate")
    assert calls == ["gate"]


def test_parallel_runner_sharing_and_ambiguous_timeout_edges_are_rejected():
    with pytest.raises(ValueError, match="runner_factory"):
        GraphOrchestrator(runner=object(), max_concurrency=2)
    with pytest.raises(ValueError, match="max_concurrency"):
        GraphOrchestrator(max_concurrency=0)
    graph = GraphOrchestrator(runner_factory=lambda: None, enable_timeouts=True)
    add(graph, "source", "first", "other")
    graph.add_edge(GraphEdge("source", "first", EdgeType.TIMEOUT, timeout_seconds=3))
    assert graph.get_graph_info()["edges"][0]["timeout_seconds"] == 3
    with pytest.raises(GraphRuntimeError, match="one timeout"):
        graph.add_edge(GraphEdge("source", "other", EdgeType.TIMEOUT, timeout_seconds=2))


def test_timed_node_policy_failure_cannot_trigger_fallback():
    events = []

    class Runner:
        def __init__(self, **options):
            assert options == {"recovery": False}

        def validate_timed_node(self, skill):
            events.append(("validate", skill))
            raise PermissionError("This role dispatches an external operation")

        def run(self, node, inputs):
            events.append(("called", node.name))
            return completed("unexpected")

    graph = GraphOrchestrator(runner_factory=Runner, enable_timeouts=True)
    add(graph, "bound", "fallback")
    graph.add_edge(GraphEdge("bound", "fallback", EdgeType.TIMEOUT, timeout_seconds=1))
    with pytest.raises(GraphRuntimeError, match="not eligible"):
        graph.run("bound")
    assert events == [("validate", "bound")]


@pytest.mark.parametrize("binding", ["tool", "peer"])
def test_sdk_blocks_timed_roles_with_external_operations(binding, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("JIG_SKILLS_DIR", raising=False)
    from jig.adapters.external_agent import ClaudeCodeAdapter

    sdk = Jig(api_key="")
    skill = "Luyi14-pm-mentor"
    calls = []
    if binding == "tool":
        sdk.bind_tool(skill, "web_search", lambda **kw: calls.append(kw), parameters={"type": "object"})
    else:
        sdk.register_adapter("local", ClaudeCodeAdapter(sender=lambda prompt: calls.append(prompt)))
        sdk.bind_peer(skill, "local")
    graph = sdk.graph(enable_timeouts=True)
    graph.add_node(GraphNode("work", skill_ref=skill))
    graph.add_node(GraphNode("fallback"))
    graph.add_edge(GraphEdge("work", "fallback", EdgeType.TIMEOUT, timeout_seconds=1))
    try:
        with pytest.raises(GraphRuntimeError, match="not eligible"):
            graph.run("work", {"user_request": "local test"})
    finally:
        sdk.close()
    assert calls == []
