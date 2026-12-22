"""Explicit local configuration shared with the desktop address book.

The legacy API key property persists plaintext by explicit request. Prefer
DEEPSEEK_API_KEY for model requests. Loading these preferences never enables a
provider, runs an MCP command, or weakens ToolGuard.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, field, fields, replace
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Literal

from pydantic import ConfigDict, StrictBool, StringConstraints
from pydantic.dataclasses import dataclass

CONFIG_DIR = Path.home() / ".tree-sop"
CONFIG_PATH = CONFIG_DIR / "config.json"
_STRICT = ConfigDict(extra="forbid", hide_input_in_errors=True, validate_assignment=True)
_Name = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")]
_Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, pattern=r"^[^\r\n]+$")]


@dataclass(config=_STRICT)
class MCPEndpoint:
    """Address-book entry only. The desktop also writes legacy {name, url} rows."""

    name: _Label
    type: Literal["stdio", "http", "sse"] = "stdio"
    command: str = field(default="", repr=False)
    args: list[str] = field(default_factory=list, repr=False)
    env: dict[str, str] = field(default_factory=dict, repr=False)
    url: str = field(default="", repr=False)


@dataclass(config=_STRICT)
class AgentOverride:
    """Only narrow tool permissions. An omitted allowlist differs from an empty one."""

    model: Literal["pro", "flash"] | None = None
    display_name: _Label | None = None
    allow_tools: list[_Label] | None = None
    deny_tools: list[_Label] = field(default_factory=list)


@dataclass(config=_STRICT)
class AppConfig:
    deepseek_api_key: str = field(default="", repr=False)
    mcp_servers: list[MCPEndpoint] = field(default_factory=list)
    agent_overrides: dict[_Name, AgentOverride] = field(default_factory=dict)
    risk_mode: StrictBool = False
    risk_mode_acknowledged_at: str | None = None


class ConfigManager:
    """Read and atomically update an explicitly selected local JSON file."""

    def __init__(self, config_path: str | Path | None = None) -> None:
        self._path = Path(config_path).expanduser() if config_path else CONFIG_PATH
        self._extra: dict = {}
        self._config = AppConfig()
        self._source = self._read()
        if self._source is not None:
            try:
                data = json.loads(self._source.decode("utf-8-sig"))
                if not isinstance(data, dict):
                    raise ValueError
                for endpoint in data.get("mcp_servers", []):
                    if isinstance(endpoint, dict) and "url" in endpoint and "type" not in endpoint:
                        endpoint["type"] = "http"
                known = {f.name for f in fields(AppConfig)}
                self._extra = {k: v for k, v in data.items() if k not in known}
                self._config = AppConfig(**{k: v for k, v in data.items() if k in known})
            except (ValueError, TypeError):
                # Do not log raw JSON, validation inputs, or credentials.
                raise ValueError("Invalid Jig configuration. The original file was not changed.") from None

    def _read(self) -> bytes | None:
        try:
            return self._path.read_bytes()
        except FileNotFoundError:
            return None

    def _commit(self, candidate: AppConfig) -> None:
        # Revalidate nested lists too, even when modified through the legacy
        # mutable agent_overrides / mcp_servers properties.
        validated = AppConfig(**asdict(candidate))
        data = {**self._extra, **asdict(validated)}
        for override in data["agent_overrides"].values():
            for key in list(override):
                if override[key] is None:
                    del override[key]
        encoded = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temp = None
        try:
            # Same-directory replacement keeps the prior file intact on failure.
            with NamedTemporaryFile(dir=self._path.parent, delete=False) as output:
                temp = Path(output.name)
                output.write(encoded)
                output.flush()
                os.fsync(output.fileno())
            if self._read() != self._source:
                raise OSError("Jig configuration changed on disk. Reload before saving.")
            os.replace(temp, self._path)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
        self._config = validated
        self._source = encoded

    def save(self) -> None:
        self._commit(self._config)

    @property
    def api_key(self) -> str:
        return self._config.deepseek_api_key

    @api_key.setter
    def api_key(self, value: str) -> None:
        """Explicitly persist a plaintext key for legacy desktop compatibility."""
        self._commit(replace(self._config, deepseek_api_key=value))

    def clear_api_key(self) -> None:
        """Remove the saved credential while retaining the other preferences."""
        self.api_key = ""

    @property
    def mcp_servers(self) -> list[MCPEndpoint]:
        return self._config.mcp_servers

    def add_mcp_server(self, endpoint: MCPEndpoint) -> None:
        self._commit(replace(self._config, mcp_servers=[*self.mcp_servers, endpoint]))

    def remove_mcp_server(self, name: str) -> None:
        self._commit(replace(self._config, mcp_servers=[s for s in self.mcp_servers if s.name != name]))

    @property
    def agent_overrides(self) -> dict[str, AgentOverride]:
        return self._config.agent_overrides

    def set_agent_config(self, agent_name: str, values: dict) -> None:
        """Validate and apply a partial override, leaving other agents unchanged."""
        original = self.agent_overrides.get(agent_name, AgentOverride())
        updated = AgentOverride(**{**asdict(original), **values})
        self._commit(replace(self._config, agent_overrides={**self.agent_overrides, agent_name: updated}))

    def set_agent_model(self, agent_name: str, model: str | None) -> None:
        self.set_agent_config(agent_name, {"model": model})

    def set_agent_display_name(self, agent_name: str, display_name: str | None) -> None:
        self.set_agent_config(agent_name, {"display_name": display_name})

    def set_agent_permissions(self, agent_name: str, *, allow_tools: list[str] | None = None,
                              deny_tools: list[str] | None = None) -> None:
        """Update supplied restrictions only. Use set_agent_config to restore defaults."""
        updates = {"allow_tools": allow_tools, "deny_tools": deny_tools}
        self.set_agent_config(agent_name, {k: v for k, v in updates.items() if v is not None})

    def get_agent_display_name(self, agent_name: str, default: str = "") -> str:
        override = self.agent_overrides.get(agent_name)
        return (override.display_name if override else None) or default

    def get_agent_model(self, agent_name: str, default: str = "") -> str:
        override = self.agent_overrides.get(agent_name)
        return (override.model if override else None) or default

    def resolve_override(self, name: str, role: str) -> AgentOverride:
        """Exact skill names take precedence, but neither entry can widen permissions."""
        result = AgentOverride()
        for key in dict.fromkeys((role, name)):
            if key not in self.agent_overrides:
                continue
            override = AgentOverride(**asdict(self.agent_overrides[key]))
            result.model = override.model or result.model
            result.display_name = override.display_name or result.display_name
            if override.allow_tools is not None:
                allowed = override.allow_tools
                if result.allow_tools is not None:
                    allowed = [tool for tool in allowed if tool in result.allow_tools]
                result.allow_tools = allowed
            result.deny_tools.extend(override.deny_tools)
        return result

    def enable_risk_mode(self) -> None:
        """Record a local acknowledgement only. This never bypasses tool policies."""
        self._commit(replace(self._config, risk_mode=True,
                             risk_mode_acknowledged_at=datetime.now(timezone.utc).isoformat()))

    def disable_risk_mode(self) -> None:
        self._commit(replace(self._config, risk_mode=False))

    @property
    def risk_mode_enabled(self) -> bool:
        return self._config.risk_mode
