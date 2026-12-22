"""Exercise the public entry points; no real network or user configuration."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from jig import Jig
from jig.core.skill_def import SOPNode
from jig.orchestrator.orchestrator import create_dev_workflow
from jig.settings import settings


class Provider:
    model_name = "test-model"

    def __init__(self, failures=0):
        self.calls = []
        self.failures = failures

    def chat(self, messages, **options):
        self.calls.append((messages, options))
        if self.failures:
            self.failures -= 1
            raise RuntimeError("secret-provider-detail")
        # Stable reply allows the entire second run to hit the cache.
        return SimpleNamespace(content="answer", model=options["model"], usage={"total_tokens": 7})


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("JIG_SKILLS_DIR", raising=False)
    monkeypatch.setattr(settings, "deepseek_api_key", "")


def test_default_and_stream_share_plan_handoffs_and_terminal_result():
    provider = Provider()
    app = Jig(provider=provider)
    prompt = "Review the plan, then write tests."
    result = app.run_result(prompt)
    stream = [json.loads(item.split("data: ")[1]) for item in app.run_stream(prompt)]
    assert result.status == "completed" and result.output == "answer"
    assert result.completed_steps == tuple(frame["node"] for frame in stream[:-1])
    assert len(result.completed_steps) == 4
    assert provider.calls[:4] == provider.calls[4:]
    assert stream[-1]["output"] == result.output
    assert provider.calls[0][0][1]["content"].startswith(prompt)


def test_cache_diagnostics_are_live_and_local_to_the_sdk():
    provider = Provider()
    app = Jig(provider=provider, cache_responses=True)
    assert app.cache_report()["status"] == "no_data"
    app.run("review")
    app.run("review")
    assert len(provider.calls) == 4
    report = app.cache_report()
    assert report["requests"] == 8 and report["response_hits"] == 4
    assert "review" not in json.dumps(report)
    assert Jig(provider=provider).cache_report()["status"] == "no_data"


def test_runtime_retries_once_and_keeps_private_failures_private(caplog):
    from jig.core.agent_runtime import AgentRuntime
    from unittest.mock import patch

    provider = Provider(failures=1)
    app = Jig(provider=provider)
    original = AgentRuntime.run
    executions = []

    def track(runtime, *args, **kwargs):
        result = original(runtime, *args, **kwargs)
        executions.append((runtime.name, result.retries))
        return result

    with patch.object(AgentRuntime, "run", track):
        result = app.run_result("review")
    assert result.status == "completed" and len(executions) == 4
    assert executions[0] == ("Luyi14-pm-mentor", 1)
    assert len(provider.calls) == 5
    assert "secret-provider-detail" not in caplog.text + repr(provider.calls)


def test_prebuilt_five_role_workflow_executes_all_roles():
    provider = Provider()
    runner = Jig(provider=provider).create_runner()
    result = runner.run(create_dev_workflow(), {"user_request": "review"})
    assert result.decisions == ["PIPELINE_COMPLETED"]
    assert result.artifacts["completed_steps"] == ["brainstorm", "plan", "code", "test", "review"]
    assert len(provider.calls) == 5


def test_registry_runtime_overrides_and_explicit_model_precedence(tmp_path):
    from jig import ConfigManager
    config = ConfigManager(str(tmp_path / "config.json"))
    config.set_agent_model("Luyi14-pm-mentor", "flash")
    config.set_agent_display_name("Luyi14-pm-mentor", "Lead")
    provider = Provider()
    app = Jig(config=config, provider=provider)
    lead = next(role for role in app.list_agents() if role["name"] == "Luyi14-pm-mentor")
    assert lead["display_name"] == "Lead" and lead["model"] == "flash"
    app.run("review")
    assert provider.calls[0][1]["model"] == settings.flash_model
    Jig(config=config, provider=provider, default_model="fixed").run("review")
    assert provider.calls[4][1]["model"] == "fixed"
    config.set_agent_permissions("Luyi14-pm-mentor", deny_tools=["Read"])
    assert app.run_result("review").status == "failed"
    assert len(provider.calls) == 8


def test_no_skills_and_explicit_offline_never_call_backend(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "deepseek_api_key", "fake-must-not-be-used")
    def fail(*args, **kwargs):
        pytest.fail("offline mode tried to call the network")
    monkeypatch.setattr("jig.adapters.model_provider.DeepSeekProvider.chat", fail)
    assert Jig(api_key="").run_result("demo").status == "mock"
    assert Jig(skills_dir=tmp_path).run_result("demo").status == "failed"


def test_approved_skill_plan_is_executed_and_rejection_is_honored(tmp_path):
    (tmp_path / "SKILL.md").write_text(
        "---\nname: local\ndescription: test\nsop:\n  name: root\n  sub_steps:\n"
        "    - name: gated\n      skill_ref: local\n      requires_approval: true\n---\nRole.",
        encoding="utf8",
    )
    provider = Provider()
    app = Jig(skills_dir=tmp_path, provider=provider)
    result = app.run_skill("local", "test")
    assert result.decisions == ["HITL_PENDING"]
    sid = result.artifacts["session_id"]
    assert app.create_runner().reject(sid) == "gated"
    assert app.run_skill("local", "test", session_id=sid).decisions == ["HITL_REJECTED"]
    assert not provider.calls


def test_missing_nodes_and_unsupported_modes_never_report_completion():
    runner = Jig(api_key="").create_runner()
    for plan in [SOPNode(name="empty"), SOPNode(name="unknown", mode="parallel",
                 sub_steps=[SOPNode(name="a", skill_ref="Luyi14-pm-mentor")])]:
        with pytest.raises(ValueError):
            runner.run(plan, {})


def test_package_exports_are_valid():
    import jig.orchestrator as exports
    assert not [name for name in exports.__all__ if not hasattr(exports, name)]


def test_diagnostics_track_immediately_preceding_prefix():
    from jig.adapters.cache_engine import CacheEngine
    cache = CacheEngine()
    first = cache.assemble_prefix("A")
    cache.assemble_prefix("B")
    assert cache.diagnostic.prefix_changed and cache.diagnostic.previous_prefix_hash == first.hash
    cache.assemble_prefix("B")
    assert not cache.diagnostic.prefix_changed and not cache.diagnostic.change_reasons


def test_graph_diamond_joins_once_and_keeps_siblings_isolated():
    from jig.orchestrator.graph_engine import GraphNode, GraphEdge

    class Trace(Provider):
        def chat(self, messages, **kwargs):
            super().chat(messages, **kwargs)
            return SimpleNamespace(content=f"answer-{len(self.calls)}")

    backend = Trace()
    graph = Jig(provider=backend).graph()
    for name in ("a", "b", "c", "d"):
        graph.add_node(GraphNode(name, skill_ref="Luyi14-pm-mentor"))
    for x, y in (("a", "b"), ("a", "c"), ("b", "d"), ("c", "d")):
        graph.add_edge(GraphEdge(x, y))
    result = graph.run("a", {"user_request": "test"})
    assert result["d"] == "answer-4" and len(backend.calls) == 4
    prompts = [m[1]["content"] for m, _ in backend.calls]
    assert prompts[1] == prompts[2] and "answer-1" in prompts[1]
    assert "answer-2" in prompts[-1] and "answer-3" in prompts[-1]


def test_graph_rejects_cycle_before_calling_provider():
    from jig.orchestrator.graph_engine import GraphNode, GraphEdge, GraphRuntimeError
    backend = Provider()
    graph = Jig(provider=backend).graph()
    graph.add_node(GraphNode("a", skill_ref="Luyi14-pm-mentor"))
    graph.add_edge(GraphEdge("a", "a"))
    with pytest.raises(GraphRuntimeError, match="acyclic"):
        graph.run("a")
    assert not backend.calls


def test_actual_conditional_graph_and_no_runner():
    from jig.orchestrator.graph_engine import GraphNode, GraphEdge, GraphRuntimeError, GraphOrchestrator, EdgeType
    graph = Jig(provider=Provider()).graph()
    graph.add_node(GraphNode("start"))
    for name in ["yes", "no"]:
        graph.add_node(GraphNode(name, skill_ref="Luyi14-pm-mentor"))
    graph.add_edge(GraphEdge("start", "yes", EdgeType.CONDITIONAL, lambda ctx: ctx["route"]))
    graph.add_edge(GraphEdge("start", "no"))
    selected = graph.run("start", {"route": True})
    assert selected["yes"] == "answer" and "no" not in selected
    fallback = graph.run("start", {"route": False})
    assert fallback["no"] == "answer" and "yes" not in fallback
    graph = GraphOrchestrator()
    graph.add_node(GraphNode("x", skill_ref="missing"))
    with pytest.raises(GraphRuntimeError, match="runner"):
        graph.run("x")


def test_real_tool_policy_and_explicit_adapter_lifecycle():
    from jig.adapters.external_agent import ClaudeCodeAdapter
    app = Jig(api_key="")
    calls = []
    handler = lambda value: calls.append(value) or "result"
    assert app.call_tool("Luyi14-pm-mentor", "Read", {"Read": handler}, value="allowed") == "result"
    with pytest.raises(PermissionError):
        app.call_tool("Luyi14-pm-mentor", "Write", {"Write": handler}, value="blocked")
    assert calls == ["allowed"]
    app.register_adapter("local", ClaudeCodeAdapter(handler))
    assert app.run_external("local", "example") == "result"
    app.close()
    with pytest.raises(RuntimeError):
        app.run_external("local", "should not send")
    assert calls == ["allowed", "example"]


def test_vision_requires_an_explicit_provider_and_a_valid_local_file(tmp_path):
    import base64
    image = tmp_path / "one.png"
    image.write_bytes(base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="))
    calls = []
    def chat(messages, **kwargs):
        calls.append(messages[0]["content"][1]["image_url"]["url"])
        return SimpleNamespace(content="described")
    vision = SimpleNamespace(model_name="vision", chat=chat)
    app = Jig(api_key="")
    assert app.read_image(image, provider=vision) == "described"
    assert calls == ["data:image/png;base64," + base64.b64encode(image.read_bytes()).decode()]
    image.write_text("not an image")
    with pytest.raises(ValueError):
        app.read_image(image, provider=vision)
    assert len(calls) == 1


def test_validation_failure_stops_execution_and_keeps_partial_state():
    from jig.orchestrator.loop_engine import LoopEngine, LoopConfig, LoopStatus
    provider = Provider()
    reject = lambda *args: (False, 1.0, "explicit reject")
    runner = Jig(provider=provider).create_runner(validators=[reject])
    result = runner.run(create_dev_workflow(), {})
    assert result.decisions == ["VALIDATION_FAILED"] and len(provider.calls) == 1
    assert result.artifacts["completed_steps"] == []
    loop = LoopEngine(LoopConfig(max_iterations=4), validators=[reject])
    loop.run(lambda ctx: "value", {})
    assert loop.status == LoopStatus.MAX_ITERATIONS
    with pytest.raises(RuntimeError):
        loop.run(lambda ctx: "should not run", {})


def test_episodic_memory_matches_execution_and_does_not_leak_to_next_prompt():
    provider = Provider()
    app = Jig(provider=provider)
    result = app.run_result("first")
    event = app.memory.session(result.session_id)
    assert event["node"] == "acceptance" and event["content"] == result.output
    events = app.memory.recent("Luyi14-pm-mentor")
    assert events[0]["content"]["session_id"] == result.session_id
    app.run("second")
    assert "answer" not in provider.calls[4][0][1]["content"]


def test_openai_provider_keeps_its_own_model(monkeypatch):
    from jig import OpenAIProvider
    backend = OpenAIProvider(model="custom-vision")
    trace = Provider()
    monkeypatch.setattr(backend, "chat", trace.chat)
    Jig(provider=backend).run("test")
    assert [opts["model"] for _, opts in trace.calls] == ["custom-vision"] * 4


def test_eval_cannot_pass_ignored_rules_or_empty_expectations():
    from jig.core.eval_runner import EvalRunner, EvalExample
    samples = [EvalExample("a", "ok", ["contain 'also'"]),
               EvalExample("b", "ok", ["unknown rule"]), EvalExample("c", ""),
               EvalExample("d", "ok", ["CONTAIN 'OK'", "not contain 'failed'"])]
    report = EvalRunner().run("example", samples, lambda s: "ok")
    assert [row.passed for row in report.results] == [False, False, False, True]


def test_cli_model_eval_rejects_missing_key_and_uses_pipeline_when_selected(tmp_path, monkeypatch, capsys):
    from jig.cli.main import main
    from jig import DeepSeekProvider
    path = tmp_path / "cases.json"
    path.write_text('[{"input":"question","expected":"answer"}]')
    args = ["eval", str(path), "--eval-pipeline"]
    assert main(args) == 1
    assert not (tmp_path / "cases-report.md").exists()
    trace = Provider()
    monkeypatch.setattr(settings, "deepseek_api_key", "test")
    monkeypatch.setattr(DeepSeekProvider, "chat", trace.chat)
    assert main(args) == 0
    assert len(trace.calls) == 4
    assert "Passed: 1" in (tmp_path / "cases-report.md").read_text(encoding="utf8")
    assert main(["--run", "test", "--cache-report"]) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["requests"] == 4


def test_module_audit_distinguishes_exports_from_execution():
    from scripts.audit_modules import analyze, sources
    report = analyze(sources())
    assert report["unreferenced"] == report["export_only"] == report["broken_exports"] == []
    fake = {"src/jig/__init__.py": "from .public import util\n__all__ = ['util', 'missing']",
            "src/jig/api.py": "from .unused import f", "src/jig/unused.py": "def f(): pass",
            "src/jig/public.py": "def util(): pass"}
    result = analyze(fake)
    assert result["unreferenced"] == ["jig.unused"]
    assert result["export_only"] == ["jig.public"]
    assert result["broken_exports"] == ["jig.missing"]


def test_stream_subscriptions_wake_on_publish_and_release_on_close():
    from jig.adapters.streaming import StreamManager
    manager = StreamManager()
    first, second = manager.subscribe(), manager.subscribe()
    reader, other = manager.generate(first), manager.generate(second)
    manager.publish("node_done", {"idx": 1})
    assert next(reader) == next(other) == 'event: node_done\ndata: {"idx": 1}\n\n'
    reader.close()
    manager.publish("done", {})
    assert not first and next(other).startswith("event: done")
    other.close()
    assert not manager._subscribers


def test_idle_stream_waits_and_unsubscribe_wakes_reader(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from jig.adapters.streaming import StreamManager
    manager = StreamManager()
    waiting = Event()
    original = manager._changed.wait

    def wait(timeout=None):
        waiting.set()
        return original(timeout)

    monkeypatch.setattr(manager._changed, "wait", wait)
    queue = manager.subscribe()
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(next, manager.generate(queue), None)
        try:
            assert waiting.wait(2)
            assert not pending.done()
        finally:
            manager.unsubscribe(queue)
        assert pending.result(timeout=2) is None
