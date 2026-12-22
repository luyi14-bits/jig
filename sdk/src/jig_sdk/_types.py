"""Public values and errors for the synchronous Jig SDK."""

from __future__ import annotations

from dataclasses import dataclass
from os import PathLike
from typing import Callable, Literal, TypeAlias, Union

Json: TypeAlias = Union[None, bool, int, float, str, list["Json"], dict[str, "Json"]]


class JigError(Exception):
    """A stable machine-readable code, without handler or payload details."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class Action:
    tool: str
    resource: str
    args: Json


@dataclass(frozen=True, slots=True)
class Tool:
    validate: Callable[[Action], bool]
    execute: Callable[[Action], Json]


@dataclass(frozen=True, slots=True)
class Grant:
    role: str
    tool: str
    resource: str
    access: Literal["allow", "review"] = "review"


@dataclass(frozen=True, slots=True)
class Outcome:
    status: Literal["pending", "executed", "rejected", "cancelled"]
    ticket: str | None = None
    output: Json = None


@dataclass(frozen=True, slots=True)
class Review:
    ticket: str
    role: str
    request_id: str
    revision: int
    action: Action


@dataclass(frozen=True, slots=True)
class Capabilities:
    """Compiled backend. Actual isolation is checked on every launch."""

    backend: Literal["windows-lpac", "unsupported"]
    runtimes: tuple[Literal["python", "node"], ...]


@dataclass(frozen=True, slots=True)
class ReadOnlyFile:
    """Expose the contents of one host file under a relative guest path."""

    source: str | PathLike[str]
    target: str


@dataclass(frozen=True, slots=True)
class IsolationReport:
    """Process exit and new pending proposals. No action has been dispatched."""

    isolation: Literal["windows-lpac"]
    exit_code: int
    requests: int
    reviews: tuple[Review, ...]
