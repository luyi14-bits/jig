"""Explicit per-role model tools with bounded calls and no implicit network access."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import json
import re
from typing import Callable

from .mcp_client import MCPClient, ToolGuard


class ToolSessionError(Exception):
    """Do not replay an operation whose effects may already have occurred."""


@dataclass(frozen=True)
class Binding:
    schema: dict
    handler: Callable
    validator: object


class ToolBindings:
    def __init__(self):
        self._bindings: dict[str, dict[str, Binding]] = {}

    def bind(self, skill: str, name: str, handler: Callable, parameters: dict, description: str):
        from jsonschema import Draft202012Validator

        if not re.fullmatch("[A-Za-z0-9_-]{1,64}", name) or not ToolGuard.check(skill, name):
            raise PermissionError("Tool is not allowed for this role")
        MCPClient({name: handler}, agent_role=skill)
        if not isinstance(parameters, dict) or parameters.get("type") != "object":
            raise ValueError("Expected an object schema")
        # Never fetch external references from a supplied tool schema.
        def verify(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    if key in {"$ref", "$dynamicRef", "$recursiveRef"} and not str(item).startswith("#"):
                        raise ValueError("Remote schema references are not supported")
                    verify(item)
            elif isinstance(value, list):
                for item in value:
                    verify(item)
        verify(parameters)
        schema = deepcopy(parameters)
        Draft202012Validator.check_schema(schema)
        definition = {"name": name, "description": description, "parameters": schema}
        self._bindings.setdefault(skill, {})[name] = Binding(
            {"type": "function", "function": definition}, handler, Draft202012Validator(schema))

    def bound(self, role: str) -> bool:
        return bool(self._bindings.get(role))

    def session(self, config, *, before_effect=None):
        enabled = {name: binding for name, binding in self._bindings.get(config.skill_name, {}).items()
                   if config.permits_tool(name) and ToolGuard.check(config.skill_name, name)}
        return ToolSession(config.skill_name, enabled, before_effect) if enabled else None


class ToolSession:
    """Validate an entire batch before performing its first side effect."""

    def __init__(self, role: str, bindings: dict[str, Binding], before_effect=None):
        self.before_effect = before_effect
        self.role = role
        self.bindings = bindings
        self.schemas = [deepcopy(item.schema) for item in bindings.values()]
        self._executed = set()

    def run(self, calls: list) -> list[dict]:
        if not isinstance(calls, list) or not calls or len(self._executed) + len(calls) > 8:
            raise ToolSessionError("Invalid tool batch size")
        requests = []
        for call in calls:
            name = call["function"]["name"]
            key = call["id"]
            raw = call["function"]["arguments"]
            if (call.get("type") != "function" or not isinstance(key, str) or not key
                    or key in self._executed or name not in self.bindings
                    or not isinstance(raw, str) or len(raw) > 32768):
                raise ToolSessionError("Unknown, duplicate or malformed tool request")
            args = json.loads(raw)
            self.bindings[name].validator.validate(args)
            if not ToolGuard.check(self.role, name, json.dumps(args, ensure_ascii=False)):
                raise ToolSessionError("Tool denied")
            self._executed.add(key)
            requests.append((name, key, args))
        if self.before_effect:
            self.before_effect()
        outputs = []
        for name, key, args in requests:
            client = MCPClient({name: self.bindings[name].handler}, agent_role=self.role)
            value = client.call(name, **args)
            text = json.dumps(value, ensure_ascii=False, allow_nan=False)
            if len(text) > 65536:
                raise ToolSessionError("Tool result too large")
            outputs.append({"role": "tool", "tool_call_id": key, "content": text})
        return outputs
