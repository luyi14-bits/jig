"""Exercise the actual ASGI routes with no external model or server."""
import json
import asyncio
import httpx
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")

from jig import __version__
from jig.adapters.model_provider import DeepSeekProvider
from jig.server.app import app
from jig.settings import settings


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(settings, "deepseek_api_key", "")
    monkeypatch.delenv("JIG_IMAGE_ROOT", raising=False)
    monkeypatch.delenv("JIG_APPROVAL_TOKEN", raising=False)
    class LocalClient:
        @staticmethod
        def _request(method, url, **kwargs):
            async def send():
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                             base_url="http://test") as caller:
                    return await caller.request(method, url, **kwargs)
            return asyncio.run(send())

        def get(self, url):
            return self._request("GET", url)

        def post(self, url, **kwargs):
            return self._request("POST", url, **kwargs)

    return LocalClient()


def test_execute_status_and_validation(client):
    assert client.get("/health").json()["version"] == __version__
    assert client.post("/execute", json={"prompt": "  "}).status_code == 422
    reply = client.post("/execute", json={"prompt": "demo"}).json()
    assert reply["status"] == "mock"
    assert "[Mock]" in reply["result"]["summary"]
    assert client.get("/status/" + reply["session_id"]).json() == reply
    assert client.get("/health").json()["sessions_active"] == 0
    assert client.get("/status/unknown").status_code == 404


@pytest.mark.parametrize("params", [{"params": {"prompt": "demo"}}, {"json": {"prompt": "demo"}}])
def test_stream_serializes_once_and_has_one_terminal_event(client, params):
    response = client.post("/stream", **params)
    assert response.headers["content-type"].startswith("text/event-stream")
    frames = response.text.strip().split("\n\n")
    assert [frame.splitlines()[0] for frame in frames] == ["event: node_done"] * 4 + ["event: done"]
    assert json.loads(frames[-1].split("data: ")[1])["mock"] is True
    assert client.post("/stream").status_code == 422


def test_api_reports_backend_failure_without_leaking_details(client, monkeypatch):
    monkeypatch.setattr(settings, "deepseek_api_key", "test-only")
    def fail(*args, **kwargs):
        raise RuntimeError("sensitive upstream response")
    monkeypatch.setattr(DeepSeekProvider, "chat", fail)
    reply = client.post("/execute", json={"prompt": "hello"})
    assert reply.json()["status"] == "failed"
    stream = client.post("/stream", json={"prompt": "hello"})
    assert "event: error" in stream.text and "event: done" not in stream.text
    assert "sensitive upstream" not in reply.text + stream.text


def test_mcp_dispatches_only_the_requested_skill(client, monkeypatch):
    monkeypatch.setattr(settings, "deepseek_api_key", "test-only")
    calls = []
    def chat(self, messages, **kwargs):
        calls.append(messages)
        return SimpleNamespace(content="reviewed")
    monkeypatch.setattr(DeepSeekProvider, "chat", chat)
    tools = client.get("/mcp/tools").json()["tools"]
    assert len(tools) == 11
    req = {"name": "Luyi14-code-review", "arguments": {"prompt": "review"}}
    response = client.post("/mcp/call", json=req)
    assert response.json()["result"] == "reviewed"
    assert len(calls) == 1
    assert client.post("/mcp/call", json={**req, "name": "missing"}).status_code == 404
    assert client.post("/mcp/call", json={"name": "image.read"}).status_code == 403


def test_remote_approval_requires_deployment_token(client, monkeypatch):
    from jig.core.skill_def import SOPNode
    from jig.orchestrator.sop_runner import SOPRunner
    runner = SOPRunner()
    plan = SOPNode(name="step", requires_approval=True, skill_ref="Luyi14-pm-mentor")
    runner.run(plan, {}, "pause")
    assert client.post("/approve?session_id=pause").status_code == 403
    monkeypatch.setenv("JIG_APPROVAL_TOKEN", "test-approval")
    assert client.post("/reject?session_id=pause").status_code == 403
    auth = {"Authorization": "Bearer test-approval"}
    assert client.post("/approve?session_id=pause", headers=auth).json()["node"] == "step"
    assert runner.hitl_status() == {}
    assert client.post("/reject?session_id=pause", headers=auth).status_code == 404

@pytest.mark.parametrize("path", ["/execute", "/stream"])
def test_context_counts_toward_input_limit(client, path):
    reply = client.post(path, json={"prompt": "ok", "context": {"extra": "a" * 102400}})
    assert reply.status_code == 422


def test_metrics_are_snapshots_and_include_http_requests(client):
    from jig.adapters.metrics import get_collector
    snapshot = get_collector().summary("execute")
    count = snapshot.count
    client.post("/execute", json={"prompt": "demo"})
    assert snapshot.count == count
    assert get_collector().summary("execute").count == count + 1
    assert "jig_execute_count" in client.get("/metrics").text
