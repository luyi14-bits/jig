"""Role-bound clients and host-only review operations."""

from __future__ import annotations

import json
import os
import threading
from dataclasses import asdict, dataclass
from typing import Any, Callable, Iterable, Literal, Mapping

from ._isolation import Proposals, capabilities, launch_fields
from ._types import Action, Capabilities, Grant, IsolationReport, JigError, Outcome, ReadOnlyFile, Review, Tool
from ._wire import MAX_SEND, Channel, encode, require

_VERSION = "0.12.0"
_STATES = {
    "validating", "pending", "executing", "executed", "rejected", "cancelled",
    "revoked", "expired", "failed",
}
_ERRORS = {
    "invalid_name", "invalid_resource", "invalid_capacity", "duplicate_grant",
    "duplicate_role", "duplicate_tool", "unknown_role", "unknown_tool", "denied",
    "invalid_arguments", "too_large", "duplicate_request", "capacity_exceeded",
    "no_such_request", "not_pending", "policy_changed", "cancelled", "expired",
    "tool_failed", "storage_unavailable", "unavailable", "isolation_failed",
    "protocol_error",
}


def _rules(grants: Iterable[Grant]) -> list[dict[str, str]]:
    rules = []
    for g in grants:
        if (type(g) is not Grant or g.access not in ("allow", "review")
                or any(type(x) is not str for x in (g.role, g.tool, g.resource, g.access))):
            raise JigError("invalid_arguments")
        rules.append(asdict(g))
    return rules


def _action(action: Action) -> dict[str, Any]:
    return {"tool": action.tool, "resource": action.resource, "args": action.args}


@dataclass(frozen=True)
class _Request:
    role: str
    request_id: str
    snapshot: bytes
    review: bool


class Agent:
    """A trusted dispatcher can expose these methods to one caller."""

    __slots__ = ("__send", "__cancel")

    def __init__(self, send: Callable[[str, Action, bool], Outcome],
                 cancel: Callable[[str], Outcome]):
        self.__send = send
        self.__cancel = cancel

    def submit(self, request_id: str, action: Action) -> Outcome:
        return self.__send(request_id, action, False)

    def request_review(self, request_id: str, action: Action) -> Outcome:
        return self.__send(request_id, action, True)

    def cancel(self, request_id: str) -> Outcome:
        return self.__cancel(request_id)


class Firewall:
    """Own the Rust child, policy, tool registry and approval authority."""

    def __init__(
        self, *, roles: Iterable[str], tools: Mapping[str, Tool], grants: Iterable[Grant] = (),
        host_path: str | os.PathLike[str] | None = None,
        receipt_dir: str | os.PathLike[str] | None = None, capacity: int | None = None,
        timeout: float = 30.0,
    ):
        if isinstance(roles, str):
            raise JigError("invalid_name")
        registered = list(roles)
        if any(type(name) is not str for name in (*registered, *tools)):
            raise JigError("invalid_name")
        self._roles = frozenset(registered)
        self._tools = dict(tools)
        for tool in self._tools.values():
            if not isinstance(tool, Tool) or not callable(tool.validate) or not callable(tool.execute):
                raise JigError("invalid_arguments")
        self._policy: dict[tuple[str, str, str], str] = {}
        self._tickets: dict[str, _Request] = {}
        self._lock = threading.Lock()
        self._owner: int | None = None
        self._seq = 0
        self._revision = 0
        options: dict[str, Any] = {}
        if receipt_dir is not None:
            if not os.path.isabs(receipt_dir):
                raise JigError("storage_unavailable")
            options["receipt_dir"] = os.fspath(receipt_dir)
        if capacity is not None:
            if type(capacity) is not int or capacity <= 0:
                raise JigError("invalid_capacity")
            options["capacity"] = capacity
        rules = _rules(grants)
        self._channel = Channel(host_path, timeout)
        try:
            self._call("init", roles=registered, tools=list(self._tools), grants=rules, **options)
        except BaseException:
            self._channel.stop()
            raise

    def __enter__(self) -> Firewall:
        self._channel.ensure_live()
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def close(self) -> None:
        # Closing stdin / terminating our private child never retries an operation.
        if not self._channel.closed:
            self._call("close")

    def bind(self, role: str) -> Agent:
        if type(role) is not str or role not in self._roles:
            raise JigError("unknown_role")
        self._channel.ensure_live()

        def send(request_id: str, action: Action, force: bool) -> Outcome:
            if not isinstance(action, Action):
                raise JigError("invalid_arguments")
            if type(action.tool) is not str:
                raise JigError("invalid_name")
            if type(action.resource) is not str:
                raise JigError("invalid_resource")
            # Capture once, before sending anything. Callbacks never see this object.
            frozen = json.loads(encode(_action(action)))
            return self._call("submit", role=role, request_id=request_id, action=frozen,
                              force_review=force)

        def cancel(request_id: str) -> Outcome:
            return self._call("cancel", role=role, request_id=request_id)

        return Agent(send, cancel)

    def capabilities(self) -> Capabilities:
        """Query isolation support in the connected Rust binary."""
        return self._call("capabilities")

    def run_isolated(
        self, role: str, script: str | os.PathLike[str], *,
        runtime: Literal["python", "node"] = "python",
        executable: str | os.PathLike[str] | None = None,
        args: Iterable[str] = (), files: Iterable[ReadOnlyFile] = (), timeout_secs: int = 10,
    ) -> IsolationReport:
        """Launch an isolated script. Inspect its exit and proposals before approval."""
        if type(role) is not str or role not in self._roles:
            raise JigError("unknown_role")
        fields = launch_fields(runtime, script, executable, args, files, timeout_secs)
        return self._call("isolate", role=role, **fields)

    def approve(self, ticket: str) -> Outcome:
        return self._call("approve", ticket=ticket)

    def reject(self, ticket: str) -> Outcome:
        return self._call("reject", ticket=ticket)

    def review(self, ticket: str) -> Review:
        return self._call("review", ticket=ticket)

    def pending(self) -> list[Review]:
        return self._call("pending")

    def status(self, role: str, request_id: str) -> str:
        return self._call("status", role=role, request_id=request_id)

    def replace_policy(self, grants: Iterable[Grant]) -> None:
        self._call("replace_policy", grants=_rules(grants))

    def _call(self, op: str, **fields: Any) -> Any:
        if self._owner == threading.get_ident() or not self._lock.acquire(timeout=self._channel.timeout):
            raise JigError("unavailable")
        self._owner = threading.get_ident()
        try:
            if op == "close":
                self._channel.stop(graceful=True)
                return None
            if any(type(fields[k]) is not str for k in ("role", "request_id", "ticket") if k in fields):
                raise JigError("invalid_name")
            seq = self._seq + 1
            payload = encode({"v": 1, "seq": seq, "op": op, **fields})
            if len(payload) > MAX_SEND:
                raise JigError("too_large")
            self._seq = seq
            try:
                return self._drive(op, fields, payload)
            except JigError as exc:
                if exc.code in ("protocol_error", "unavailable"):
                    self._channel.stop()
                raise
            except BaseException:
                self._channel.stop()
                raise
        finally:
            self._owner = None
            self._lock.release()

    def _request(self, op: str, data: dict[str, Any]) -> _Request | None:
        if op == "approve" and type(data["ticket"]) is str:
            return self._tickets.get(data["ticket"])
        if op == "submit":
            action = data["action"]
            rule = self._policy.get((data["role"], action["tool"], action["resource"]))
            if rule in ("allow", "review"):
                return _Request(data["role"], data["request_id"], encode(action),
                                data["force_review"] or rule == "review")
        return None

    def _drive(self, op: str, data: dict[str, Any], payload: bytes) -> Any:
        request = self._request(op, data)
        validated = executed = False
        checked: Action | None = None
        output: bytes | None = None
        header = {"v": 1, "seq": self._seq}
        isolated = Proposals(data["role"]) if op == "isolate" else None
        timeout = self._channel.timeout
        if isolated is not None:
            timeout = max(timeout, data["timeout_secs"] + 30.0)
        while True:
            frame = self._channel.exchange(payload, timeout=timeout)
            require(all(type(frame.get(k)) is int and frame.pop(k) == v for k, v in header.items()))
            event = frame.pop("event", None)
            if event == "error":
                code = frame.get("code")
                require(set(frame) == {"code"} and type(code) is str and code in _ERRORS)
                # A completed callback cannot turn into a denial. JSON null is
                # encoded as b"null". Only a failed callback leaves output unset.
                if executed or code == "tool_failed":
                    require(executed and output is None and code == "tool_failed")
                if op == "approve" and request:
                    self._tickets.pop(data["ticket"], None)
                raise JigError(code)
            if isolated is not None:
                if event == "result":
                    report = isolated.finish(frame, self._revision)
                    self._register_reviews(report)
                    return report
                require(event == "validate" and set(frame) == {"action"})
                self._channel.ensure_live()
                ok = isolated.validate(frame["action"], self._tools, self._policy)
                payload = encode({**header, "op": "validated", "ok": ok})
                continue
            if event == "result":
                return self._result(op, data, frame, request, validated, executed, output)
            require(event in ("validate", "execute") and set(frame) == {"action"})
            if request is None or encode(frame["action"]) != request.snapshot:
                raise JigError("protocol_error")
            action = Action(**frame["action"])
            tool = self._tools[action.tool]
            self._channel.ensure_live()
            if event == "validate":
                require(checked is None)
                checked = action
                try:
                    validated = (tool.validate(action) is True and
                                 encode(_action(action)) == request.snapshot)
                except Exception:
                    validated = False
                payload = encode({**header, "op": "validated", "ok": validated})
            else:
                require(validated and not executed and (op == "approve" or not request.review))
                try:
                    require(checked is not None and encode(_action(checked)) == request.snapshot)
                except JigError:
                    raise JigError("protocol_error") from None
                self._channel.ensure_live()
                executed = True
                try:
                    output = encode(tool.execute(action))
                    payload = encode({**header, "op": "completed", "ok": True,
                                      "output": json.loads(output)})
                    if len(payload) > MAX_SEND:
                        output = None
                except Exception:
                    output = None
                if output is None:
                    payload = encode({**header, "op": "completed", "ok": False, "output": None})

    def _register_reviews(self, report: IsolationReport) -> None:
        # Publish the whole batch only after checking for collisions with prior runs.
        active = {(item.role, item.request_id) for item in self._tickets.values()}
        pending = {}
        for item in report.reviews:
            require(item.ticket not in self._tickets and (item.role, item.request_id) not in active)
            pending[item.ticket] = _Request(item.role, item.request_id, encode(_action(item.action)), True)
        self._tickets.update(pending)

    def _review(self, row: Any) -> Review:
        require(type(row) is dict and set(row) == {
            "ticket", "role", "request_id", "revision", "action"
        })
        require(type(row["ticket"]) is str and type(row["revision"]) is int and row["revision"] == self._revision)
        req = self._tickets.get(row["ticket"])
        if (req is None or row["role"] != req.role or row["request_id"] != req.request_id
                or encode(row["action"]) != req.snapshot):
            raise JigError("protocol_error")
        return Review(**{**row, "action": Action(**row["action"])})

    def _result(self, op: str, data: dict[str, Any], row: dict[str, Any],
                req: _Request | None, valid: bool, executed: bool, output: bytes | None) -> Any:
        status = row.pop("status", None)
        if op == "capabilities":
            require(status == "capabilities")
            return capabilities(row)
        if op in ("init", "replace_policy"):
            if op == "init":
                require(status == "ready" and row == {"version": _VERSION})
            else:
                require(status == "updated" and not row)
            self._policy = {(g["role"], g["tool"], g["resource"]): g["access"]
                            for g in data["grants"]}
            self._revision += 1
            self._tickets.clear()
            return None
        if op == "review":
            require(status == "review" and set(row) == {"review"})
            item = self._review(row["review"])
            require(item.ticket == data["ticket"])
            return item
        if op == "pending":
            require(status == "pending_list" and set(row) == {"reviews"} and type(row["reviews"]) is list)
            reviews = [self._review(item) for item in row["reviews"]]
            alive = {r.ticket for r in reviews}
            require(len(alive) == len(reviews))
            # The Rust host removes expired tickets before it returns the list.
            self._tickets = {ticket: self._tickets[ticket] for ticket in alive}
            return reviews
        if op == "status":
            require(status == "state" and set(row) == {"state"} and
                    type(row["state"]) is str and row["state"] in _STATES)
            return row["state"]
        if op == "reject":
            require(status == "rejected" and not row and data["ticket"] in self._tickets)
            del self._tickets[data["ticket"]]
            return Outcome("rejected")
        if op == "cancel":
            require(status == "cancelled" and not row)
            self._tickets = {ticket: item for ticket, item in self._tickets.items()
                             if (item.role, item.request_id) != (data["role"], data["request_id"])}
            return Outcome("cancelled")
        if req is None or not valid:
            raise JigError("protocol_error")
        if op == "submit" and req.review:
            ticket = row.get("ticket")
            require(status == "pending" and set(row) == {"ticket"} and type(ticket) is str
                    and bool(ticket) and ticket not in self._tickets and not executed)
            self._tickets[ticket] = req
            return Outcome("pending", ticket=ticket)
        require(status == "executed" and set(row) == {"output"} and executed
                and output == encode(row["output"]))
        if op == "approve":
            del self._tickets[data["ticket"]]
        return Outcome("executed", output=row["output"])
