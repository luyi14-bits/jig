"""Run the actual dispatcher, checkpoints, role routing, policy gates and continuations."""
import json
from types import SimpleNamespace

import pytest

from jig import Jig
from jig.adapters.model_provider import ModelResponse
from jig.cli.main import main
from jig.orchestrator.dispatcher import Dispatcher
from jig.orchestrator.memory import MemoryManager
from jig.settings import settings

PM = "Luyi14-pm-mentor"
MENTOR = "Luyi14-trinity-mentors"


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(settings, "deepseek_api_key", "")
    for key in ("JIG_SKILLS_DIR", "JIG_APPROVAL_STEPS", "JIG_RECOVERY", "JIG_MEMORY_SCOPE",
                "JIG_MEMORY_RECALL", "JIG_AUTO_SUMMARY", "JIG_SEMANTIC_THRESHOLD", "JIG_EMBEDDING_DIR"):
        monkeypatch.delenv(key, raising=False)


class Backend:
    def __init__(self, failures=()):
        self.failures = set(failures)
        self.calls = []

    def chat(self, messages, **kwargs):
        self.calls.append((list(messages), kwargs))
        index = len(self.calls)
        if index in self.failures:
            raise ConnectionError("private connection details")
        return SimpleNamespace(content=f"answer-{index}")


def test_model_then_actual_role_replacement_then_remaining_work():
    backend = Backend(range(1, 5))
    app = Jig(provider=backend, recovery=True)
    result = app.run_result("check")
    assert result.status == "completed" and result.reassignments == {"pm-analysis": MENTOR}
    assert result.output == "answer-8" and len(backend.calls) == 8
    assert backend.calls[1][1]["model"] == settings.pro_model
    assert backend.calls[0][0][0] != backend.calls[4][0][0]
    assert PM in backend.calls[4][0][-1]["content"]
    assert "answer-5" in backend.calls[5][0][-1]["content"]
    assert app.memory.recent(MENTOR)[0]["content"]["session_id"] == result.session_id


def test_exhausted_fallback_persists_human_answer_and_does_not_repeat_steps():
    backend = Backend(range(2, 7))
    app = Jig(provider=backend, recovery=True)
    result = app.run_result("review")
    assert result.status == "pending" and result.takeover and len(backend.calls) == 6
    assert result.completed_steps == ("pm-analysis",)
    sid = result.session_id
    assert app.pending() == {sid: "spec-breakdown"}
    with pytest.raises(ValueError):
        Jig(api_key="").decide(sid, approve=True)
    with pytest.raises(ValueError):
        app.decide(sid, approve=True, answer="   ")
    restarted = Jig(provider=backend, recovery=True)
    end = restarted.decide(sid, approve=True, answer="human specification")
    assert end.session_id == sid and end.status == "completed"
    assert len(backend.calls) == 8 and end.reassignments == {"spec-breakdown": "human"}
    assert "human specification" in backend.calls[6][0][-1]["content"]
    assert not restarted.pending()
    with pytest.raises(KeyError):
        restarted.decide(sid, approve=True)


def test_pause_cannot_be_claimed_across_scopes_or_bypass_approval():
    backend = Backend()
    a = Jig(provider=backend, memory=MemoryManager(scope="a"), approval_steps=["coding"])
    b = Jig(provider=backend, memory=MemoryManager(scope="b"))
    result = a.run_result("check")
    sid = result.session_id
    assert a.pending() == {sid: "coding"} and b.pending() == {}
    assert b.create_runner().approve(sid) is None
    with pytest.raises(KeyError):
        b.decide(sid, approve=True)
    with pytest.raises(ValueError):
        a.decide(sid, approve=True, answer="bypass the gate")
    assert a.decide(sid, approve=False).status == "rejected"
    assert not a.pending() and len(backend.calls) == 2


@pytest.mark.asyncio
async def test_http_recovery_and_decision_token(monkeypatch):
    import httpx
    from jig.server.app import app
    backend = Backend(range(1, 6))
    monkeypatch.setattr(app.state, "dispatcher", Dispatcher(provider=backend, recovery=True), raising=False)
    monkeypatch.setenv("JIG_APPROVAL_TOKEN", "test-only")
    headers = {"Authorization": "Bearer test-only"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        data = (await client.post("/execute", json={"prompt": "review"})).json()
        assert data["status"] == "pending" and data["result"]["takeover"]
        sid = data["session_id"]
        body = {"session_id": sid, "approve": True, "answer": "the scope"}
        assert (await client.get("/pending")).status_code == 403
        assert (await client.post("/decision", json=body)).status_code == 403
        assert (await client.get("/pending", headers=headers)).json() == {sid: "pm-analysis"}
        result = (await client.post("/decision", json=body, headers=headers)).json()
        assert result["status"] == "completed" and len(backend.calls) == 8
        assert (await client.get("/status/" + sid)).json() == result
        assert (await client.post("/decision", json=body, headers=headers)).status_code == 404


def test_cli_pending_approve_resume_and_reject(monkeypatch, capsys):
    monkeypatch.setenv("JIG_APPROVAL_STEPS", "coding")
    assert main(["--run", "demo"]) == 1
    sid = next(iter(Jig().pending()))
    assert sid in capsys.readouterr().err
    assert main(["--approve", sid]) == 0
    assert "[Mock]" in capsys.readouterr().out
    assert main(["--run", "demo"]) == 1
    assert main(["--reject", next(iter(Jig().pending()))]) == 0
    assert Jig().pending() == {}


CALL = {"id": "op1", "type": "function",
        "function": {"name": "web_search", "arguments": '{"query":"demo"}'}}
SCHEMA = {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"],
          "additionalProperties": False}


class ToolsBackend(Backend):
    def __init__(self, calls, interrupt=False):
        super().__init__()
        self.requests = calls
        self.interrupt = interrupt

    def chat(self, messages, **kwargs):
        result = super().chat(messages, **kwargs)
        if len(self.calls) == 1:
            return ModelResponse("", "test", {"total_tokens": 5}, finish_reason="tool_calls",
                                 tool_calls=self.requests, reasoning_content="reason")
        if self.interrupt:
            raise TimeoutError("do not retry")
        return result


def test_model_handler_followup_and_role_isolation():
    provider = ToolsBackend([CALL])
    calls = []
    app = Jig(provider=provider, cache_responses=True)
    app.bind_tool(PM, "web_search", lambda query: calls.append(query) or {"value": 42}, parameters=SCHEMA)
    result = app.run_result("review")
    assert result.status == "completed" and len(provider.calls) == 5 and calls == ["demo"]
    messages = provider.calls[1][0]
    assert messages[-2]["reasoning_content"] == "reason"
    assert messages[-1]["tool_call_id"] == "op1" and json.loads(messages[-1]["content"]) == {"value": 42}
    assert all("tools" not in kwargs for _, kwargs in provider.calls[2:])


@pytest.mark.parametrize("requests,interrupt,executed", [
    ([CALL, CALL], False, []),
    ([CALL, {**CALL, "id": "op2", "function": {"name": "Write", "arguments": "{}"}}], False, []),
    ([{**CALL, "function": {"name": "web_search", "arguments": "{}"}}], False, []),
    ([CALL], True, ["demo"]),
])
def test_invalid_batch_and_unknown_tool_effects_never_replayed(requests, interrupt, executed):
    calls = []
    provider = ToolsBackend(requests, interrupt)
    app = Jig(provider=provider, recovery=True)
    app.bind_tool(PM, "web_search", lambda query: calls.append(query), parameters=SCHEMA)
    result = app.run_result("check")
    assert calls == executed and result.completed_steps == ()
    assert len(provider.calls) == 1 + int(interrupt)
    if interrupt:
        assert result.status == "pending" and result.takeover
        with pytest.raises(ValueError):
            app.decide(result.session_id, approve=True)
        assert app.decide(result.session_id, approve=False).status == "rejected"
        assert calls == executed and len(provider.calls) == 2
    else:
        assert result.status == "failed"
    assert app.pending() == {}


def test_terminal_policy_error_cannot_be_reassigned(tmp_path):
    from jig import ConfigManager
    config = ConfigManager(str(tmp_path / "config.json"))
    config.set_agent_permissions(PM, deny_tools=["Read"])
    backend = Backend()
    app = Jig(provider=backend, recovery=True, config=config)
    assert app.run_result("check").status == "failed"
    assert not backend.calls and not app.pending()
    with pytest.raises(PermissionError):
        app.bind_tool(PM, "Write", lambda: 42, parameters=SCHEMA)


def test_concurrent_first_open_does_not_race_journal_creation(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    from threading import Barrier
    from jig.orchestrator.checkpoint_store import SQLiteCheckpointStore

    start = Barrier(4, timeout=10)

    def open_store(path):
        start.wait()
        with closing(SQLiteCheckpointStore(str(path))) as store:
            return store.load("missing")

    with ThreadPoolExecutor(max_workers=4) as pool:
        for index in range(20):
            assert list(pool.map(open_store, [tmp_path / f"cold-{index}.db"] * 4)) == [None] * 4


@pytest.mark.asyncio
async def test_scoped_deployment_requires_identity_on_both_hosts(monkeypatch):
    import httpx
    from jig.server.app import app
    from jig.server.async_app import app as compact

    monkeypatch.setenv("JIG_MEMORY_SCOPE", "account:alpha")
    monkeypatch.setenv("JIG_MEMORY_RECALL", "1")
    monkeypatch.setenv("JIG_PROTOCOL_TOKEN", "test-service")
    for server in (app, compact):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url="http://test") as client:
            request = {"prompt": "review"}
            assert (await client.post("/execute", json=request)).status_code == 403
            headers = {"Authorization": "Bearer test-service"}
            assert (await client.post("/execute", json=request, headers=headers)).status_code == 200
            if server is app:
                assert (await client.get("/sessions")).status_code == 403
                assert (await client.post("/stream", json=request)).status_code == 403
                assert (await client.post("/mcp", json={})).status_code == 403
                assert (await client.get("/pending", headers=headers)).status_code == 403


def test_in_doubt_peer_must_be_reconciled_before_restart():
    from jig.adapters.external_agent import ClaudeCodeAdapter
    from jig.core.skill_def import SOPNode
    backend = Backend()
    calls = []

    def send(text):
        calls.append(text)
        raise TimeoutError("remote accepted the operation")

    app = Jig(provider=backend, recovery=True)
    app.register_adapter("peer", ClaudeCodeAdapter(send))
    app.bind_peer(PM, "peer")
    runner = app.create_runner()
    plan = SOPNode(name="review", skill_ref=PM)
    first = runner.run(plan, {"user_request": "review"}, "interrupted")
    assert first.artifacts["external_uncertain"]
    assert runner.resume("interrupted", plan, {}).decisions == ["HITL_PENDING"]
    assert len(calls) == 1 and not backend.calls
    final = Jig(provider=backend).decide("interrupted", approve=True, answer="confirmed externally")
    assert final.status == "completed" and final.output == "confirmed externally"
    assert len(calls) == 1 and not backend.calls
    app.close()
