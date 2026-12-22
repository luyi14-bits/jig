"""Offline regression tests for runtime reuse and the public SDK."""

import asyncio
import threading
from unittest.mock import patch

import pytest

from jig.core.agent_runtime import AgentRuntime, AgentState
from jig.settings import settings
from jig import Jig


def test_exhausting_retries_does_not_skip_the_next_task():
    runtime = AgentRuntime("worker", max_retries=1)

    def fail(ctx):
        raise RuntimeError("first task failed")

    first = runtime.run(fail)
    assert not first.success and first.upgrade_path
    second = runtime.run(lambda ctx: "finished")
    assert second.success and second.output == "finished"
    assert second.retries == 0 and second.upgrade_path == []
    assert runtime.state is AgentState.DONE
    assert len(runtime.get_lessons()) == 2


@pytest.mark.parametrize("initial, upgraded", [
    ("flash", "pro"),
    (settings.flash_model, settings.pro_model),
])
def test_upgrade_changes_the_model_passed_to_the_retry(initial, upgraded):
    runtime = AgentRuntime("worker", max_retries=1)
    seen = []

    def task(ctx):
        seen.append(ctx["model"])
        if len(seen) == 1:
            raise RuntimeError("please retry")
        return "finished"

    assert runtime.run(task, {"model": initial}).success
    assert seen == [initial, upgraded]


def test_checkpoint_round_trip_isolates_nested_mutations():
    runtime = AgentRuntime("worker")

    def step(ctx):
        ctx["plan"]["tasks"].append("next")

    runtime.run(step, {"plan": {"tasks": ["first"]}})
    start = runtime.checkpoints[0]
    assert start.context["plan"]["tasks"] == ["first"]
    start.context["plan"]["tasks"].append("outside")
    assert runtime.restore_checkpoint(start.id)
    runtime.run(step)
    assert runtime.context["plan"]["tasks"] == ["first", "next"]
    assert runtime.restore_checkpoint(start.id)
    assert runtime.context["plan"]["tasks"] == ["first"]


def test_negative_retry_limit_is_rejected():
    with pytest.raises(ValueError, match="max_retries"):
        AgentRuntime("worker", max_retries=-1)


def test_uncopyable_context_does_not_cause_duplicate_execution(caplog):
    runtime = AgentRuntime("worker")
    calls = []

    def append_once(ctx):
        calls.append("side effect")
        ctx["lock"] = threading.Lock()
        return "ok"

    assert runtime.run(append_once).success
    assert calls == ["side effect"]
    assert "skipped checkpoint completed" in caplog.text


def test_sdk_forwards_explicit_skill_directory_and_model(tmp_path):
    with patch("jig.api.Dispatcher") as dispatcher:
        Jig(skills_dir=str(tmp_path), default_model="pro")
        assert dispatcher.call_args.kwargs["skill_dir"] == str(tmp_path)
        assert dispatcher.call_args.kwargs["default_model"] == "pro"


def test_sdk_arun_uses_the_same_dispatcher_off_the_event_loop(tmp_path):
    main_thread = threading.get_ident()
    received = []

    def handle(prompt):
        received.append((prompt, threading.get_ident()))
        return "finished"

    with patch("jig.api.Dispatcher") as dispatcher:
        dispatcher.return_value.handle.side_effect = handle
        app = Jig(skills_dir=str(tmp_path))
        assert app.run("sync") == "finished"
        assert asyncio.run(app.arun("async")) == "finished"
    assert received[0] == ("sync", main_thread)
    assert received[1][0] == "async"
    assert received[1][1] != main_thread
