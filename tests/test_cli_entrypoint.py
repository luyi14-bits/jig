# SPDX-License-Identifier: LicenseRef-MITNC-1.0
"""Offline CLI regressions. No model calls, listening sockets or package downloads."""

import os
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from jig.cli import main as cli
from jig.contrib.plugin_market import PluginMarket
from jig.core.skill_registry import SkillRegistry


ROOT = Path(__file__).resolve().parents[1]
MODULE = ("-m", "jig.cli")
LAUNCHER = (str(ROOT / "run.py"),)
SKILL = "---\nname: demo\ndescription: 测试 ⚡\n---\nRead this body.\n"


def invoke(cwd, *args, launcher=MODULE, stdin="", encoding="utf-8", **env):
    # No inherited provider keys, project configuration or local skill paths.
    base = {k: os.environ[k] for k in ("SYSTEMROOT", "PATH", "TEMP", "TMP") if k in os.environ}
    return subprocess.run(
        [sys.executable, *launcher, *args], cwd=cwd, timeout=20,
        input=stdin, capture_output=True, encoding=encoding,
        env=dict(base, PYTHONPATH=str(ROOT / "src"), PYTHONIOENCODING=encoding,
                 DEEPSEEK_API_KEY="", HOME=str(cwd), USERPROFILE=str(cwd), **env),
    )


@pytest.mark.parametrize("launcher", [MODULE, ("-m", "jig.cli.main"), LAUNCHER])
def test_launchers_forward_options_without_starting_chat(tmp_path, launcher):
    result = invoke(tmp_path, "--help", launcher=launcher)
    assert result.returncode == 0, result.stderr
    assert "--run" in result.stdout and "--market-install" in result.stdout
    assert "Bye!" not in result.stdout


@pytest.mark.parametrize(("launcher", "args", "stdin"), [
    (LAUNCHER, [], "\nQUIT\n"), (MODULE, ["--chat"], ""),
])
def test_chat_starts_with_bundled_skills_and_exits_on_quit_or_eof(tmp_path, launcher, args, stdin):
    result = invoke(tmp_path, *args, launcher=launcher, stdin=stdin)
    assert result.returncode == 0, result.stderr
    assert "已加载 11 个 skill" in result.stdout and "Bye!" in result.stdout


def test_directory_precedence_and_legacy_windows_pipes(tmp_path):
    directory = tmp_path / "我的技能"
    directory.mkdir()
    (directory / "SKILL.md").write_text(SKILL, encoding="utf-8")
    listed = invoke(tmp_path, "--list", JIG_SKILLS_DIR=directory.name, encoding="gbk")
    assert listed.returncode == 0, listed.stderr
    assert "demo: 测试" in listed.stdout and "总计: 1" in listed.stdout
    explicit = invoke(tmp_path, "-s", directory.name, "-l", launcher=LAUNCHER, JIG_SKILLS_DIR="missing")
    assert explicit.returncode == 0 and "demo: 测试 ⚡" in explicit.stdout
    missing = invoke(tmp_path, "--list", "-s", "missing")
    assert missing.returncode == 1 and "目录不存在" in missing.stderr
    assert "Traceback" not in missing.stderr


def test_inspect_attaches_real_body_once_and_rejects_unknown_skills(tmp_path, capsys):
    for name in ("demo", "extra"):
        folder = tmp_path / name
        folder.mkdir()
        (folder / "SKILL.md").write_text(SKILL.replace("demo", name), encoding="utf-8")
    args = ["-s", str(tmp_path), "--inspect", "demo", "-v", "--attach"]
    assert cli.main([*args, "extra,extra"]) == 0
    assert capsys.readouterr().out.count("Read this body.") == 2
    assert cli.main([*args, "missing"]) == 1
    assert "missing" in capsys.readouterr().err


@pytest.mark.parametrize(("response", "status"), [("[Mock] 离线演示", 0), ("❌ 失败", 1), ("错误: 输入为空", 1)])
def test_run_uses_sdk_once_and_returns_exit_status(tmp_path, monkeypatch, capsys, response, status):
    calls = []

    class FakeJig:
        def __init__(self, skills_dir, **kwargs):
            assert Path(skills_dir) == tmp_path.resolve()

        def run_result(self, prompt):
            from jig.orchestrator.dispatcher import DispatchResult
            calls.append(prompt)
            return DispatchResult("failed" if status else "mock", response)

    monkeypatch.setattr(cli, "Jig", FakeJig)
    assert cli.main(["-s", str(tmp_path), "--run", "测试"]) == status
    output = capsys.readouterr()
    assert calls == ["测试"] and response in (output.err if status else output.out)


def test_provider_exception_never_prints_raw_error(monkeypatch, capsys):
    def fail(self, prompt):
        raise RuntimeError("private endpoint with credentials")

    monkeypatch.setattr(cli.Jig, "run_result", fail)
    assert cli.main(["--run", "hello"]) == 1
    output = capsys.readouterr()
    assert "执行失败" in output.err and "credentials" not in output.err + output.out


def test_real_pipeline_marks_offline_demo_and_reports_missing_skills(tmp_path, monkeypatch, capsys):
    from jig.settings import settings

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "")
    monkeypatch.setattr(settings, "deepseek_api_key", "")
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: pytest.fail("unexpected DNS lookup"))
    monkeypatch.setattr(socket.socket, "connect", lambda *a, **kw: pytest.fail("unexpected connection"))
    assert cli.main(["-s", str(ROOT / "skills"), "--run", "hello"]) == 0
    assert "[Mock]" in capsys.readouterr().out
    empty = tmp_path / "empty"
    empty.mkdir()
    assert cli.main(["-s", str(empty), "--run", "hello"]) == 1
    assert "失败" in capsys.readouterr().err


@pytest.mark.parametrize("filename", ["任务.JSON", "dataset"])
def test_eval_preserves_the_source_and_supports_bom(tmp_path, filename, capsys):
    source = tmp_path / filename
    source.write_text('[{"input":"案例","expected":"案例"}]', encoding="utf-8-sig")
    original = source.read_bytes()
    assert cli.main(["--eval", str(source)]) == 0
    assert "回显基线" in capsys.readouterr().out
    assert "Passed: 1" in (tmp_path / f"{source.stem}-report.md").read_text(encoding="utf-8")
    assert cli.main(["--eval", str(source), "--report", str(source)]) == 1
    assert "不能指向原评测集" in capsys.readouterr().err
    assert source.read_bytes() == original


def test_eval_alias_creates_relative_report_and_rejects_malformed_rows(tmp_path):
    source = tmp_path / "dataset.json"
    source.write_text('[{"input":"hello","expected":"hello"}]', encoding="utf-8")
    report = tmp_path / "reports" / "out.md"
    args = ["eval", "dataset.json", "--report", "reports/out.md"]
    result = invoke(tmp_path, *args, launcher=LAUNCHER)
    assert result.returncode == 0 and report.exists()
    original = report.read_bytes()
    source.write_text('[null, {"input":0}]', encoding="utf-8")
    invalid = invoke(tmp_path, *args)
    assert invalid.returncode == 1 and "Traceback" not in invalid.stderr
    assert report.read_bytes() == original


@pytest.mark.parametrize("args", [["--list", "--chat"], ["--attach", "demo"], ["--report", "out.md"], ["--run", " "]])
def test_invalid_arguments_are_usage_errors(args):
    with pytest.raises(SystemExit) as exc:
        cli.main(args)
    assert exc.value.code == 2


@pytest.mark.parametrize(("flag", "port"), [("--server", 8000), ("--server-async", 8001)])
def test_servers_are_local_by_default_without_opening_sockets(tmp_path, monkeypatch, flag, port):
    pytest.importorskip("fastapi")
    running = []
    monkeypatch.setitem(sys.modules, "uvicorn", SimpleNamespace(
        run=lambda app, host, port: running.append((host, port, os.getenv("JIG_SKILLS_DIR")))))
    monkeypatch.setenv("JIG_SKILLS_DIR", "missing")
    assert cli.main([flag, "-s", str(tmp_path)]) == 0
    assert running == [("127.0.0.1", port, str(tmp_path.resolve()))]
    assert os.getenv("JIG_SKILLS_DIR") == "missing"


def test_market_rejects_even_explicit_bundled_subdirectories(tmp_path, monkeypatch):
    from jig.contrib import plugin_market

    monkeypatch.setattr(plugin_market, "_BUNDLED_SKILLS", tmp_path.resolve())
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("pip must not run"))
    with pytest.raises(ValueError, match="只读"):
        PluginMarket(tmp_path / "child").install_package("example")
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("name", ["", "--upgrade", "../outside", "https://example.invalid", "a b", "CON"])
def test_market_rejects_non_package_inputs_before_starting_pip(tmp_path, monkeypatch, name):
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("pip must not run"))
    with pytest.raises(ValueError):
        PluginMarket(tmp_path).install_package(name)


def fake_download(monkeypatch, entries, status=0):
    def download(command, **options):
        assert command[1:4] == ["-m", "pip", "download"]
        assert "--only-binary=:all:" in command and "--no-deps" in command
        assert command[-1] == "test_pkg==1.0"
        folder = Path(command[command.index("--dest") + 1])
        assert Path(options["cwd"]) == folder and not list(folder.iterdir())
        with ZipFile(folder / "test_pkg-1.0-py3-none-any.whl", "w") as wheel:
            for name, content in entries.items():
                wheel.writestr(name, content)
        return subprocess.CompletedProcess(command, status, stderr="private index credentials")

    monkeypatch.setattr(subprocess, "run", download)


def test_market_installs_only_validated_skill_files_with_no_pip_or_import(tmp_path, monkeypatch):
    fake_download(monkeypatch, {
        "pkg/SKILL.md": SKILL.replace("\n", "\r\n"), "pkg/extra/SKILL.md": SKILL.replace("demo", "extra"),
        "pkg/__init__.py": "raise AssertionError", "../../outside.py": "raise AssertionError",
    })
    registry = SkillRegistry()
    registry.register_skill_dir(tmp_path)
    assert "已安装" in registry.install_market_package("test_pkg==1.0")
    assert registry.get("demo") and registry.get("extra")
    assert PluginMarket(tmp_path).list_installed() == ["test-pkg"]
    assert [f.name for f in tmp_path.rglob("*") if f.is_file()] == ["SKILL.md", "SKILL.md"]
    with pytest.raises(ValueError, match="已存在"):
        PluginMarket(tmp_path).install_package("test_pkg==1.0")


@pytest.mark.parametrize(("entries", "status"), [
    ({"pkg/SKILL.md": SKILL}, 1), ({"pkg/README.md": SKILL}, 0),
    ({"pkg/SKILL.md": SKILL, "pkg/invalid/SKILL.md": "invalid"}, 0),
    ({"pkg/SKILL.md": SKILL, "pkg/same/SKILL.md": SKILL}, 0),
])
def test_market_failures_are_nonzero_and_leave_no_partial_install(tmp_path, monkeypatch, capsys, entries, status):
    fake_download(monkeypatch, entries, status)
    assert cli.main(["-s", str(tmp_path), "--market-install", "test_pkg==1.0"]) == 1
    output = capsys.readouterr()
    assert "错误" in output.err and "credentials" not in output.err + output.out
    assert list(tmp_path.iterdir()) == []
