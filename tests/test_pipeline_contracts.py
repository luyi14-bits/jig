"""Offline regression tests for the SDK, dispatcher and durable SOP contract."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from jig import Jig
from jig.core.skill_def import SOPNode
from jig.orchestrator.dispatcher import Dispatcher
from jig.orchestrator.sop_runner import SOPRunner
from jig.settings import settings


class Provider:
    def __init__(self, fail_at=None):
        self.calls = []
        self.fail_at = fail_at

    def chat(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        if self.fail_at is not None and len(self.calls) >= self.fail_at:
            raise RuntimeError("private backend error")
        return SimpleNamespace(content=f"result-{len(self.calls)}", usage={"total_tokens": 6})


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("JIG_SKILLS_DIR", raising=False)
    monkeypatch.setattr(settings, "deepseek_api_key", "")


def pipeline(approval=False):
    return SOPNode(name="demo", sub_steps=[
        SOPNode(name=f"step-{i}", skill_ref="Luyi14-pm-mentor", requires_approval=approval and i == 1)
        for i in range(4)
    ])


def test_installed_skills_are_isolated_and_configurable(tmp_path, monkeypatch):
    bundled = Jig()
    assert bundled.skill_count == 11
    monkeypatch.setenv("JIG_SKILLS_DIR", str(tmp_path))
    assert Jig().skill_count == 0
    assert bundled.skill_count == 11
    assert "失败" in Jig(skills_dir=tmp_path).run("hello")


@pytest.mark.parametrize("mode", ["sync", "async", "stream"])
def test_approval_and_handover_survive_restart(mode):
    provider = Provider()
    sop = pipeline(approval=True)

    def run():
        runner = SOPRunner(provider=provider)
        if mode == "async":
            return asyncio.run(runner.arun(sop, {}, "demo")).decisions[0]
        if mode == "stream":
            events = list(runner.run_stream(sop, {}, "demo"))
            return events[-1].splitlines()[0].split(": ")[1]
        return runner.run(sop, {}, "demo").decisions[0]

    assert run().lower() == "hitl_pending"
    assert len(provider.calls) == 1
    assert SOPRunner().hitl_status() == {"demo": "step-1"}
    assert SOPRunner().approve("demo") == "step-1"
    assert SOPRunner().approve("demo") is None
    assert run().lower() in ("pipeline_completed", "done")
    assert len(provider.calls) == 4
    for i, (messages, _) in enumerate(provider.calls[1:], 1):
        assert f"result-{i}" in messages[1]["content"]
    assert SOPRunner().hitl_status() == {}
    assert SOPRunner().resume("demo", sop, {}) is None


def test_reject_does_not_call_dependent_steps():
    provider = Provider()
    runner = SOPRunner(provider=provider)
    sop = pipeline(approval=True)
    runner.run(sop, {}, "id")
    assert SOPRunner().reject("id") == "step-1"
    assert runner.resume("id", sop, {}).decisions == ["HITL_REJECTED"]
    assert len(provider.calls) == 1


def test_approval_does_not_transfer_to_a_changed_plan():
    sop = pipeline(approval=True)
    runner = SOPRunner(provider=Provider())
    runner.run(sop, {}, "id")
    runner.approve("id")
    sop.sub_steps[1].skill_ref = "Luyi14-coding-ethics"
    with pytest.raises(ValueError, match="SOP"):
        runner.resume("id", sop, {})


@pytest.mark.parametrize("prompt", ["hello", "complex, with punctuation"])
def test_dispatcher_propagates_injected_provider_model_and_answer(prompt):
    provider = Provider()
    result = Dispatcher(provider=provider, default_model="my-model").handle(prompt)
    assert len(provider.calls) == 4
    assert "result-4" in result
    assert {options["model"] for _, options in provider.calls} == {"my-model"}
    systems = {msgs[0]["content"] for msgs, _ in provider.calls}
    assert len(systems) == 4


@pytest.mark.parametrize("prompt", ["hello", "complex, with punctuation"])
def test_backend_error_never_turns_into_mock_success(prompt):
    provider = Provider(fail_at=1)
    result = Dispatcher(provider=provider).handle(prompt)
    assert "失败" in result and "完成" not in result
    assert "private backend error" not in result
    assert len(provider.calls) == 4


def test_stream_stops_at_first_failure_and_can_resume():
    provider = Provider(fail_at=2)
    runner = SOPRunner(provider=provider, max_retries=0)
    events = list(runner.run_stream(pipeline(), {"user_request": "original"}, "flow"))
    assert [e.splitlines()[0] for e in events] == ["event: node_done", "event: error"]
    assert json.loads(events[-1].split("data: ")[1])["failed_at"] == "step-1"
    provider.fail_at = None
    result = runner.resume("flow", pipeline(), {})
    assert result.artifacts["completed_steps"] == [f"step-{i}" for i in range(4)]
    assert "original" in provider.calls[2][0][1]["content"]
    assert "result-1" in provider.calls[2][0][1]["content"]


def test_offline_demo_never_calls_a_model(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("offline mode must stay offline")
    monkeypatch.setattr("jig.adapters.model_provider.DeepSeekProvider.chat", unexpected)
    assert "[Mock]" in Jig().run("hello")


def test_group_and_leaf_approval_are_distinct():
    provider = Provider()
    runner = SOPRunner(provider=provider)
    sop = SOPNode(name="group", requires_approval=True, sub_steps=[
        SOPNode(name="role", skill_ref="Luyi14-pm-mentor", requires_approval=True)
    ])
    assert runner.run(sop, {}, "grouped").artifacts["pending_node"] == "group"
    assert runner.approve("grouped") == "group"
    assert runner.resume("grouped", sop, {}).artifacts["pending_node"] == "role"
    assert not provider.calls
    assert runner.approve("grouped") == "role"
    result = runner.resume("grouped", sop, {})
    assert result.artifacts["completed_steps"] == ["role"]
    assert len(provider.calls) == 1


def test_live_stream_cannot_be_resumed_twice():
    provider = Provider()
    runner = SOPRunner(provider=provider)
    stream = runner.run_stream(pipeline(), {}, "in-progress")
    assert "node_done" in next(stream)
    with pytest.raises(RuntimeError, match="already running"):
        SOPRunner(provider=provider).resume("in-progress", pipeline(), {})
    assert len(provider.calls) == 1
    stream.close()
    assert runner.resume("in-progress", pipeline(), {}).decisions == ["PIPELINE_COMPLETED"]
    assert len(provider.calls) == 4


@pytest.mark.parametrize("reason", ["length", "content_filter", "tool_calls"])
def test_incomplete_responses_do_not_advance(reason):
    class Incomplete:
        def chat(self, *args, **kwargs):
            return SimpleNamespace(content="partial", usage={"total_tokens": 7}, finish_reason=reason)

    runner = SOPRunner(provider=Incomplete())
    result = runner.run(pipeline(), {})
    assert result.artifacts["failed_at"] == "step-0"
    assert runner._cost_router.stats["remaining_session_tokens"] == 99993
