"""Host-only launch and validation of review-only guest proposals."""

from __future__ import annotations

import os
import re
import sys
from collections import Counter
from typing import Any, Iterable, Mapping

from ._types import Action, Capabilities, IsolationReport, JigError, ReadOnlyFile, Review, Tool
from ._wire import encode, require

MAX_REQUESTS = 128


def capabilities(row: dict[str, Any]) -> Capabilities:
    require(set(row) == {"backend", "runtimes"})
    if row["backend"] == "windows-lpac" and row["runtimes"] == ["python", "node"]:
        return Capabilities("windows-lpac", ("python", "node"))
    if row["backend"] == "unsupported" and row["runtimes"] == []:
        return Capabilities("unsupported", ())
    raise JigError("protocol_error")


def _path(value: str | os.PathLike[str]) -> str:
    try:
        path = os.fspath(value)
    except TypeError:
        raise JigError("invalid_arguments") from None
    if (type(path) is not str or "\0" in path or not os.path.isabs(path)
            or (os.name == "nt" and not os.path.splitdrive(path)[0])):
        raise JigError("invalid_arguments")
    # Do not resolve symlinks here. Rust must check the original path.
    return path


def launch_fields(runtime: str, script: str | os.PathLike[str],
                  executable: str | os.PathLike[str] | None, args: Iterable[str],
                  files: Iterable[ReadOnlyFile], timeout_secs: int) -> dict[str, Any]:
    if (type(runtime) is not str or runtime not in ("python", "node")
            or type(timeout_secs) is not int or not 1 <= timeout_secs <= 600
            or isinstance(args, (str, bytes)) or isinstance(files, (str, bytes))):
        raise JigError("invalid_arguments")
    if executable is None:
        if runtime != "python":
            raise JigError("invalid_arguments")
        # A virtual environment launcher may need to create a second process.
        executable = getattr(sys, "_base_executable", None) or sys.executable
    try:
        argv = list(args)
        manifest = list(files)
    except TypeError:
        raise JigError("invalid_arguments") from None
    if any(type(a) is not str or "\0" in a for a in argv):
        raise JigError("invalid_arguments")
    if any(type(f) is not ReadOnlyFile or type(f.target) is not str for f in manifest):
        raise JigError("invalid_arguments")
    return {"runtime": runtime, "executable": _path(executable), "script": _path(script),
            "args": argv, "timeout_secs": timeout_secs,
            "files": [{"source": _path(f.source), "target": f.target} for f in manifest]}


def _snapshot(value: Any) -> bytes:
    try:
        return encode(value)
    except JigError:
        raise JigError("protocol_error") from None


class Proposals:
    """An isolated run may validate multiple actions, but cannot execute any."""

    def __init__(self, role: str):
        self.role = role
        self._seen = 0
        self._validated: Counter[bytes] = Counter()

    def validate(self, obj: Any, tools: Mapping[str, Tool],
                 policy: Mapping[tuple[str, str, str], str]) -> bool:
        self._seen += 1
        require(self._seen <= MAX_REQUESTS and type(obj) is dict
                and set(obj) == {"tool", "resource", "args"}
                and type(obj["tool"]) is str and type(obj["resource"]) is str)
        tool = tools.get(obj["tool"])
        if tool is None or (self.role, obj["tool"], obj["resource"]) not in policy:
            raise JigError("protocol_error")
        original = _snapshot(obj)
        action = Action(**obj)
        try:
            if tool.validate(action) is not True:
                return False
            after = {"tool": action.tool, "resource": action.resource, "args": action.args}
            if encode(after) != original:
                return False
        except Exception:
            return False
        self._validated[original] += 1
        return True

    def finish(self, result: dict[str, Any], revision: int) -> IsolationReport:
        require(set(result) == {"status", "isolation", "exit_code", "requests", "reviews"}
                and result["status"] == "isolated" and result["isolation"] == "windows-lpac"
                and type(result["exit_code"]) is int and 0 <= result["exit_code"] <= 0xffffffff
                and type(result["requests"]) is int and self._seen <= result["requests"] <= MAX_REQUESTS
                and type(result["reviews"]) is list and len(result["reviews"]) <= self._seen)
        reviews: list[Review] = []
        tickets: set[str] = set()
        ids: set[str] = set()
        for item in result["reviews"]:
            require(type(item) is dict
                    and set(item) == {"role", "request_id", "ticket", "revision", "action"}
                    and item["role"] == self.role and type(item["revision"]) is int
                    and item["revision"] == revision and type(item["ticket"]) is str
                    and bool(item["ticket"]) and item["ticket"] not in tickets
                    and type(item["request_id"]) is str and item["request_id"] not in ids
                    and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", item["request_id"]) is not None)
            key = _snapshot(item["action"])
            require(self._validated[key] > 0)
            self._validated[key] -= 1
            tickets.add(item["ticket"])
            ids.add(item["request_id"])
            reviews.append(Review(**{**item, "action": Action(**item["action"])}))
        return IsolationReport("windows-lpac", result["exit_code"], result["requests"], tuple(reviews))
