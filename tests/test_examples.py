"""Run the published examples in a fresh directory with HTTP disabled."""

import asyncio
import runpy
from pathlib import Path

import httpx
import pytest

from jig.core.agent_runtime import AgentRuntime
from jig.settings import settings

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


@pytest.fixture
def executions(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("JIG_SKILLS_DIR", raising=False)
    monkeypatch.setattr(settings, "deepseek_api_key", "test-only-never-use")
    calls = []
    original = AgentRuntime.run

    def record(runtime, *args, **kwargs):
        calls.append(runtime.name)
        return original(runtime, *args, **kwargs)

    def reject_request(*args, **kwargs):
        pytest.fail("An offline example attempted an external request")

    monkeypatch.setattr(AgentRuntime, "run", record)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", reject_request)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", reject_request)
    return calls


@pytest.mark.parametrize("example", ["code-review", "data-processing", "web-tool"])
def test_example_script_from_outside_checkout(example, executions, capsys):
    runpy.run_path(str(EXAMPLES / example / "app.py"), run_name="__main__")
    output = capsys.readouterr().out
    assert "[Mock]" in output
    if example == "data-processing":
        assert executions == [
            "Luyi14-pm-mentor", "Luyi14-spec-pipeline",
            "Luyi14-coding-ethics", "Luyi14-acceptance-testing",
        ]
    else:
        assert executions == ["Luyi14-code-review"]


def test_web_tool_accepts_only_snippets_and_never_executes_them(executions):
    pytest.importorskip("fastapi")

    module = runpy.run_path(str(EXAMPLES / "web-tool" / "app.py"))
    assert not executions

    async def exercise():
        transport = httpx.ASGITransport(app=module["create_app"]())
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            for body in ({"code": "   "}, {"code": "x" * 2001}, {"code": "x", "path": "other"}):
                assert (await client.post("/review", json=body)).status_code == 422
            response = await client.post("/review", json={"code": "raise RuntimeError('input is text')"})
            assert response.status_code == 200
            assert response.json()["mock"] is True
            assert "[Mock] Luyi14-code-review" in response.json()["output"]

    asyncio.run(exercise())
    assert executions == ["Luyi14-code-review"]
