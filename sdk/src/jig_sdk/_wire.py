"""Private, bounded JSON Lines transport for the trusted Rust process."""

from __future__ import annotations

import json
import math
import os
import subprocess
import tempfile
import threading
from typing import Any

from ._types import JigError

# Limits include the newline on the wire.
MAX_SEND = 1024 * 1024 - 1
MAX_RECV = 16 * 1024 * 1024


def require(ok: bool) -> None:
    if not ok:
        raise JigError("protocol_error")


def _check_json(value: Any, remaining: int) -> None:
    if remaining < 0:
        raise ValueError
    # Ignore neither non-string keys nor coercions (tuple, enum, custom objects).
    if type(value) is dict:
        for key, child in value.items():
            if type(key) is not str:
                raise ValueError
            _check_json(child, remaining - 1)
    elif type(value) is list:
        for child in value:
            _check_json(child, remaining - 1)
    elif type(value) in (int, float):
        if abs(value) > (1 << 53) - 1:
            raise ValueError
    elif type(value) not in (type(None), str, bool):
        raise ValueError


def encode(value: Any, *, depth: int = 100) -> bytes:
    try:
        _check_json(value, depth)
        return json.dumps(
            value, allow_nan=False, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError, RuntimeError):
        raise JigError("invalid_arguments") from None


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _decode(line: bytes) -> dict[str, Any]:
    try:
        value = json.loads(line.decode("utf-8"), object_pairs_hook=_unique)
        # Reject non-finite numbers, out-of-range integers and unpaired surrogates.
        # Review lists wrap the same action in more objects than a submit frame.
        encode(value, depth=110)
    except (JigError, ValueError, RecursionError):
        raise JigError("protocol_error") from None
    require(type(value) is dict)
    return value


class Channel:
    def __init__(self, path: str | os.PathLike[str] | None, timeout: float):
        path = os.fspath(path) if path is not None else os.environ.get("JIG_SDK_HOST")
        if type(path) is not str or not os.path.isabs(path) or "\0" in path:
            raise JigError("unavailable")
        if os.name == "nt" and (not os.path.splitdrive(path)[0] or not path.lower().endswith(".exe")):
            raise JigError("unavailable")
        if not math.isfinite(timeout) or not 0 < timeout <= threading.TIMEOUT_MAX:
            raise ValueError("timeout must be positive and finite")
        self.timeout = timeout
        self.closed = False
        flags = 0
        if os.name == "nt":
            flags = subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
        if os.name == "nt":
            # Only the trusted Rust broker stages files here. The guest gets a
            # distinct, isolated profile and never inherits this environment.
            temp = os.path.abspath(tempfile.gettempdir())
            env.update(TEMP=temp, TMP=temp)
        try:
            self.child = subprocess.Popen(
                [path], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=flags, shell=False,
                env=env,
            )
        except (ValueError, OSError):
            raise JigError("unavailable") from None

    def ensure_live(self) -> None:
        if self.closed or self.child.poll() is not None:
            raise JigError("unavailable")

    def exchange(self, payload: bytes, *, timeout: float | None = None) -> dict[str, Any]:
        self.ensure_live()
        require(len(payload) <= MAX_SEND)
        proc = self.child
        assert proc.stdin is not None and proc.stdout is not None
        # A wedged host must not leave the caller waiting indefinitely. The timer
        # covers pipe I/O only. Trusted application callbacks run on the caller.
        timer = threading.Timer(self.timeout if timeout is None else timeout, proc.kill)
        timer.daemon = True
        timer.start()
        try:
            proc.stdin.write(payload + b"\n")
            proc.stdin.flush()
            line = proc.stdout.readline(MAX_RECV + 1)
        except (ValueError, OSError):
            raise JigError("unavailable") from None
        finally:
            timer.cancel()
        if not line:
            raise JigError("unavailable")
        require(line.endswith(b"\n") and len(line) <= MAX_RECV)
        return _decode(line)

    def stop(self, *, graceful: bool = False) -> None:
        if self.closed:
            return
        self.closed = True
        proc = self.child
        if graceful and proc.stdin:
            try:
                proc.stdin.close()
                proc.wait(timeout=min(1.0, self.timeout))
            except (OSError, subprocess.TimeoutExpired):
                pass
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        for pipe in (proc.stdin, proc.stdout):
            if pipe:
                try:
                    pipe.close()
                except OSError:
                    pass
