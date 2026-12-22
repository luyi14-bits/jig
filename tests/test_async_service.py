"""Offline HTTP tests of the optional compact Jig service."""

import asyncio
import threading
from types import SimpleNamespace

import httpx
import pytest

pytest.importorskip("fastapi")

from jig.server.async_app import app
from jig.core.skill_registry import SkillRegistry
from jig.orchestrator.dispatcher import Dispatcher


def test_execute_runs_off_loop_with_server_skills_only(monkeypatch, tmp_path):
    calls = []
    event_loop_thread = threading.get_ident()
    monkeypatch.setenv("JIG_SKILLS_DIR", str(tmp_path))

    original_register = SkillRegistry.register_skill_dir

    def register(self, directory):
        calls.append((str(directory), threading.get_ident()))
        original_register(self, directory)

    def dispatch(self, prompt, *, include_repo=True, **kwargs):
        assert include_repo is False
        calls.append((prompt, threading.get_ident()))
        return SimpleNamespace(summary="finished")

    monkeypatch.setattr(SkillRegistry, "register_skill_dir", register)
    monkeypatch.setattr(Dispatcher, "dispatch", dispatch)

    async def request():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post("/execute", json={"prompt": "hello"})
            assert response.status_code == 200
            assert response.json() == {"result": "finished"}
            health = await client.get("/health")
            assert health.json() == {"status": "ok", "version": app.version}

    asyncio.run(request())
    assert [arg for arg, _ in calls] == [str(tmp_path.resolve()), "hello"]
    assert all(thread != event_loop_thread for _, thread in calls)


def test_rejects_client_skill_directories_and_invalid_input(monkeypatch):
    def unexpected_dispatch(*args, **kwargs):
        pytest.fail("invalid requests must not reach the dispatcher")

    monkeypatch.setattr(Dispatcher, "dispatch", unexpected_dispatch)

    async def request():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            for data in (
                {"prompt": "hello", "skill_dir": "other"},
                {"prompt": ""},
                {"prompt": "   "},
                {"prompt": "a" * 102401},
            ):
                response = await client.post("/execute", json=data)
                assert response.status_code == 422

    asyncio.run(request())
