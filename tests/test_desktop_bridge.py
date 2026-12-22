# SPDX-License-Identifier: LicenseRef-MITNC-1.0
"""Exercise the actual Python desktop entry point and its Tauri IPC contract offline."""

import json
import os
import re
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from jig import desktop_bridge as bridge
from jig.core.config_manager import ConfigManager
from jig.orchestrator.dispatcher import DispatchResult


ROOT = Path(__file__).resolve().parents[1]
LEGACY_KEY = "local-only-fixture"
SESSION_KEY = "ephemeral-fixture"


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("JIG_SKILLS_DIR", str(ROOT / "skills"))
    monkeypatch.setattr(bridge.settings, "deepseek_api_key", "")
    monkeypatch.setattr(bridge.settings, "deepseek_base_url", "https://api.deepseek.com/v1")
    fail = lambda *a, **kw: pytest.fail("The desktop test must not access the network")
    monkeypatch.setattr(socket.socket, "connect", fail)
    monkeypatch.setattr(socket, "getaddrinfo", fail)


def call(tmp_path, request, *, ok=True, skills=None):
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "PATH", "TEMP", "TMP") if k in os.environ}
    env.update(USERPROFILE=str(tmp_path), HOME=str(tmp_path), DEEPSEEK_API_KEY="",
               JIG_SKILLS_DIR=str(skills or ROOT / "skills"))
    raw = request if isinstance(request, bytes) else json.dumps(request, ensure_ascii=False).encode("utf-8")
    result = subprocess.run(
        [sys.executable, "-I", "-m", "jig.desktop_bridge"],
        input=raw, capture_output=True, timeout=20, cwd=tmp_path, env=env,
    )
    assert result.returncode == (0 if ok else 1), result.stderr
    assert LEGACY_KEY.encode() not in result.stdout + result.stderr
    data = json.loads(result.stdout.decode("utf-8"))
    assert data["ok"] is ok
    return data["data"] if ok else data["error"]


def test_installed_entrypoint_lists_real_agents_and_preserves_overrides(tmp_path):
    cfg = ConfigManager(tmp_path / ".tree-sop" / "config.json")
    cfg.api_key = LEGACY_KEY
    cfg.set_agent_display_name("Luyi14-pm-mentor", "需求负责人")
    data = call(tmp_path, {"action": "list_skills"})
    assert data["has_saved_key"] is True
    assert len(data["agents"]) == 11
    pm = next(agent for agent in data["agents"] if agent["name"] == "Luyi14-pm-mentor")
    assert pm["display_name"] == "需求负责人" and pm["description"] and pm["model"]


def test_real_entrypoint_offline_and_failure_are_distinct(tmp_path):
    prompt = "用户说 'hello' \\\\ 路径\n第二行 \"quoted\""
    demo = call(tmp_path, {"action": "run_pipeline", "prompt": prompt})
    assert demo["status"] == "mock" and "[Mock]" in demo["summary"]
    assert len(demo["completed_steps"]) == 4 and demo["session_id"]
    empty = tmp_path / "empty"
    empty.mkdir()
    failed = call(tmp_path, {"action": "run_pipeline", "prompt": prompt}, skills=empty)
    assert failed["status"] == "failed" and "未完成" in failed["summary"]
    assert call(tmp_path, {"action": "list_skills"}, skills=empty)["agents"] == []


def test_ambient_and_saved_keys_do_not_enable_an_offline_request(tmp_path, monkeypatch):
    cfg = ConfigManager(tmp_path / "config.json")
    cfg.api_key = LEGACY_KEY
    monkeypatch.setattr(bridge.settings, "deepseek_api_key", "ambient-fixture")
    result = bridge.handle({"action": "run_pipeline", "prompt": "hello", "mode": "offline"}, cfg)
    assert result["status"] == "mock"


@pytest.mark.parametrize(("mode", "key", "status"), [
    ("saved", LEGACY_KEY, "completed"), ("session", SESSION_KEY, "failed"),
    ("session", SESSION_KEY, "pending"), ("offline", "", "mock"),
])
def test_request_is_passed_once_as_data_with_explicit_status(tmp_path, monkeypatch, mode, key, status):
    cfg = ConfigManager(tmp_path / "config.json")
    cfg.api_key = LEGACY_KEY
    calls = []
    prompt = "引号'、中文、\\斜线\n换行"

    class FakeJig:
        def __init__(self, *, api_key, config):
            assert api_key == key and config is cfg

        def run_result(self, text, *, include_repo):
            calls.append((text, include_repo))
            summary = "error with " + SESSION_KEY if status == "failed" else "内容"
            return DispatchResult(status, summary, "session-1", completed_steps=("pm",))

    monkeypatch.setattr(bridge, "Jig", FakeJig)
    result = bridge.handle({"action": "run_pipeline", "mode": mode, "key": SESSION_KEY, "prompt": prompt}, cfg)
    assert calls == [(prompt, False)]
    assert result["status"] == status and result["completed_steps"] == ["pm"]
    assert SESSION_KEY not in str(result) and LEGACY_KEY not in str(result)
    assert SESSION_KEY not in (tmp_path / "config.json").read_text(encoding="utf-8")


def test_never_route_desktop_credentials_to_an_alternate_base_url(tmp_path, monkeypatch):
    cfg = ConfigManager(tmp_path / "config.json")
    cfg.api_key = LEGACY_KEY
    monkeypatch.setattr(bridge.settings, "deepseek_base_url", "https://example.invalid/v1")
    monkeypatch.setattr(bridge, "Jig", lambda **kw: pytest.fail("provider must not be created"))
    for mode in ("saved", "session"):
        request = {"action": "run_pipeline", "prompt": "hello", "mode": mode, "key": SESSION_KEY}
        with pytest.raises(bridge.BridgeError, match="官方接口"):
            bridge.handle(request, cfg)


def test_address_book_is_local_only_and_clearing_does_not_destroy_other_settings(tmp_path):
    path = tmp_path / ".tree-sop" / "config.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"deepseek_api_key": LEGACY_KEY, "extra": 123,
                                "mcp_servers": [{"name": "old", "url": "https://example.invalid/?token=hidden"}]}))
    after = call(tmp_path, {"action": "clear_saved_key"})
    assert after["has_saved_key"] is False and "hidden" not in str(after)
    assert json.loads(path.read_text(encoding="utf-8"))["extra"] == 123
    cfg = ConfigManager(path)
    new = {"action": "add_mcp_server", "name": "demo", "url": "https://example.invalid/path"}
    result = bridge.handle(new, cfg)
    assert result["mcp_servers"][-1] == {"name": "demo", "origin": "https://example.invalid"}
    assert ConfigManager(path).mcp_servers[-1].url == new["url"]
    with pytest.raises(bridge.BridgeError):
        bridge.handle(new, cfg)
    for bad in ("python -m tool", "https://user:password@example.invalid", "https://example.invalid?secret=q"):
        with pytest.raises(bridge.BridgeError):
            bridge.handle({**new, "name": "invalid", "url": bad}, cfg)
    bridge.handle({"action": "remove_mcp_server", "name": "demo"}, cfg)
    assert [item.name for item in ConfigManager(path).mcp_servers] == ["old"]


@pytest.mark.parametrize("bad", [b"{broken", b"[]", {"action": "run_pipeline", "prompt": " "},
                                 {"action": "unknown", "unused": LEGACY_KEY}])
def test_malformed_requests_return_one_safe_json_error(tmp_path, bad):
    assert call(tmp_path, bad, ok=False)


def test_frontend_command_names_match_tauri_registration():
    # A static cross-language guard. Native compilation remains a separate check.
    app = (ROOT / "desktop/src/App.tsx").read_text(encoding="utf-8")
    rust = (ROOT / "desktop/src-tauri/src/lib.rs").read_text(encoding="utf-8")
    frontend = set(re.findall(r'invoke(?:<[^>]+>)?\("(\w+)"', app))
    commands = set(re.findall(r"#\[tauri::command\]\s+async fn (\w+)", rust))
    registered = set(re.findall(r"\w+", rust.split("tauri::generate_handler![", 1)[1].split("]", 1)[0]))
    assert frontend == commands == registered
    assert {"run_pipeline", "list_skills"} <= frontend
    assert '"-I", "-m", "jig.desktop_bridge"' in rust
    assert "agent_harness" not in rust and "FALLBACK_AGENTS" not in app
