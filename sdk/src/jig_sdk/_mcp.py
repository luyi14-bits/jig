"""Allowlisted adapter at an existing MCP client's tools/call boundary."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from ._firewall import Agent
from ._types import Action, JigError, Json, Outcome


@dataclass(frozen=True, slots=True)
class McpRoute:
    tool: str
    resource: str


class McpAdapter:
    """The application registers routes and keeps its raw MCP client private."""

    def __init__(self, agent: Agent, routes: Mapping[str, McpRoute]):
        self._agent = agent
        self._routes = dict(routes)
        if any(not isinstance(r, McpRoute) for r in self._routes.values()):
            raise JigError("invalid_arguments")

    def dispatch(self, request_id: str, method: str, params: dict[str, Json]) -> Outcome:
        if method != "tools/call":
            raise JigError("unknown_tool")
        if type(params) is not dict or set(params) - {"name", "arguments"}:
            raise JigError("invalid_arguments")
        name, args = params.get("name"), params.get("arguments", {})
        if type(name) is not str or type(args) is not dict:
            raise JigError("invalid_arguments")
        route = self._routes.get(name)
        if route is None:
            raise JigError("unknown_tool")
        return self._agent.submit(request_id, Action(route.tool, route.resource, args))
