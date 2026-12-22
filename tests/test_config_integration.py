"""Configuration contracts. All storage and credentials are test-local."""

import json
import os

import pytest

from jig import AgentFactory, ConfigManager
from jig.core.agent_factory import Agent
from jig.core.agent_runtime import AgentRuntime
from jig.core.config_manager import MCPEndpoint
from jig.core.skill_def import SkillDef
from jig.core.skill_parser import SkillParseError, SkillParser
from jig.settings import Settings, settings


def skill(**kwargs):
    return SkillDef(name="Luyi14-pm-mentor", description="Test role", **kwargs)


def test_override_roundtrip_does_not_rename_the_agent(tmp_path):
    path = tmp_path / "nested" / "config.json"
    manager = ConfigManager(path)
    manager.set_agent_model("pm", "flash")
    manager.set_agent_display_name("pm", "Product")
    manager.set_agent_model("Luyi14-pm-mentor", "pro")
    original = skill(agent_name="Original", model_name="provider-model")
    agent = AgentFactory.create_agent(original, config=ConfigManager(path))
    assert agent.skill_name == original.name
    assert agent.config.display_name == "Product"
    assert agent.config.model_grade == agent.config.model_override == "pro"
    assert agent.config.session_config.model == settings.pro_model
    assert agent.config.session_config.temperature == settings.pro_temperature
    assert agent.prepare_handover("next", "ok").source_agent == original.name
    plain = AgentFactory.resolve_config(original)
    assert plain.display_name == "Original"
    assert plain.model_override == plain.session_config.model == "provider-model"


def test_runtime_is_initialized_once_for_both_construction_paths():
    built = AgentFactory.create_agent(skill())
    direct = Agent(built.config)
    assert isinstance(direct.runtime, AgentRuntime)
    assert direct.runtime is direct.runtime and built.runtime is not direct.runtime
    assert built.runtime.get_timeline() == []


def test_role_constraints_intersect_and_empty_means_no_tools(tmp_path):
    path = tmp_path / "config.json"
    cfg = ConfigManager(path)
    cfg.set_agent_permissions("pm", allow_tools=["Read", "Grep"], deny_tools=["Grep"])
    cfg.set_agent_permissions("Luyi14-pm-mentor", allow_tools=["Write", "Read", "Grep"])
    cfg.enable_risk_mode()
    policy = AgentFactory.resolve_config(skill(), config=ConfigManager(path))
    assert policy.permits_tool("Read")
    assert not policy.permits_tool("Grep")
    assert not policy.permits_tool("Write")
    cfg.set_agent_permissions("pm", allow_tools=[])
    updated = AgentFactory.resolve_config(skill(), config=ConfigManager(path))
    assert not updated.permits_tool("Read")
    assert policy.permits_tool("Read")


def test_legacy_mcp_and_extra_fields_survive_api_key_clear(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({
        "mcp_servers": [{"name": "local", "url": "http://localhost:9000/mcp"}],
        "deepseek_api_key": "previous-test-value", "theme": "dark",
    }), encoding="utf-8")
    cfg = ConfigManager(path)
    assert cfg.mcp_servers[0].type == "http"
    assert cfg.mcp_servers[0].url == "http://localhost:9000/mcp"
    assert "previous-test-value" not in repr(cfg._config)
    cfg.clear_api_key()
    cfg.add_mcp_server(MCPEndpoint(name="extra", type="http", url="https://example.com/mcp"))
    assert [s.name for s in ConfigManager(path).mcp_servers] == ["local", "extra"]
    assert json.loads(path.read_text(encoding="utf-8"))["theme"] == "dark"
    assert "previous-test-value" not in path.read_text(encoding="utf-8")
    if os.name == "posix":
        assert path.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("data", [
    "{broken",
    '{"agent_overrides":{"pm":{"allow_tools":"Read"}}}',
    '{"agent_overrides":{"pm":{"model":"invalid"}}}',
    '{"agent_overrides":{"pm":{"deny_tool":["Read"]}}}',
])
def test_invalid_existing_file_is_not_silently_ignored(tmp_path, data):
    path = tmp_path / "config.json"
    path.write_text(data, encoding="utf-8")
    with pytest.raises(ValueError):
        ConfigManager(path)
    assert path.read_text(encoding="utf-8") == data


def test_validation_and_atomic_write_failure_leave_old_configuration(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    cfg = ConfigManager(path)
    cfg.set_agent_model("pm", "flash")
    original = path.read_bytes()
    with pytest.raises(ValueError):
        cfg.set_agent_model("pm", "unknown")
    assert cfg.get_agent_model("pm") == "flash"
    assert path.read_bytes() == original

    def fail_replace(*args):
        raise OSError("simulated write failure")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError):
        cfg.set_agent_model("pm", "pro")
    assert cfg.get_agent_model("pm") == "flash"
    assert path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [path]


def test_changed_file_is_not_overwritten_by_a_stale_writer(tmp_path):
    path = tmp_path / "config.json"
    cfg = ConfigManager(path)
    cfg.set_agent_model("pm", "flash")
    other = ConfigManager(path)
    cfg.set_agent_model("pm", "pro")
    with pytest.raises(OSError, match="changed"):
        other.set_agent_display_name("pm", "Stale")
    assert ConfigManager(path).get_agent_model("pm") == "pro"


@pytest.mark.parametrize("setting", [
    "tools: Read", "tools: [42]", "tools: [{type: unknown}]", "model: invalid",
])
def test_malformed_policy_declarations_are_rejected(setting):
    with pytest.raises(SkillParseError):
        SkillParser.parse_content(f"---\nname: bad\ndescription: test\n{setting}\n---")


def test_implicit_grade_is_distinct_from_an_explicit_flash_choice():
    implicit = AgentFactory.resolve_config(skill())
    explicit = AgentFactory.resolve_config(skill(model="flash"))
    assert implicit.model_grade == settings.default_model_mapping["pm"]
    assert implicit.model_override is None
    assert explicit.model_grade == explicit.model_override == "flash"


def test_settings_diagnostics_do_not_contain_credentials():
    cfg = Settings(_env_file=None, deepseek_api_key="test-value-do-not-log")
    assert cfg.api_key_configured
    assert "test-value-do-not-log" not in repr(cfg)
    assert "test-value-do-not-log" not in cfg.model_dump_json()


def test_sop_tree_and_approval_survive_parser_and_factory():
    parsed = SkillParser.parse_content("""---
name: approval
description: Review
sop:
  name: outer
  sub_steps:
    - name: evaluate
      skill_ref: checker
      requires_approval: true
---
""")
    attached = skill()
    resolved = AgentFactory.create_agent(parsed, [attached]).config
    assert resolved.sop_definition.sub_steps[0].requires_approval is True
    assert resolved.attached_skills == [attached]
    assert resolved.model_override is None
    with pytest.raises(SkillParseError):
        SkillParser.parse_content("---\nname: bad\ndescription: sample\nsop: {name: sample, requires_approval: maybe}\n---")
