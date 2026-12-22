# Jig SDK for Python 0.11.0

Put this synchronous SDK in the trusted application **before** it invokes a
tool. A private Rust process checks the role, request ID, resource, policy and
approval. Only a matching execution callback can invoke a registered handler.

Python 3.10+ · No Python runtime dependencies · [MITNC-1.0](LICENSE) ·
[Rust core](https://github.com/luyi14-bits/jig/tree/main) ·
[TypeScript](https://github.com/luyi14-bits/jig/tree/sdk/typescript)

## Install from source

Use matching 0.11.0 checkouts. With Python and Rust installed, build the host
once and install the SDK in your chosen Python environment.

```sh
git clone --branch main https://github.com/luyi14-bits/jig.git jig-core
git clone --branch sdk/python https://github.com/luyi14-bits/jig.git jig-python
cargo build --release --locked --manifest-path jig-core/Cargo.toml -p jig-sdk-host
python -m pip install ./jig-python/sdk
```

Set `JIG_SDK_HOST` to the executable's absolute path, or supply `host_path=...`
to `Firewall`. The wheel does not download or bundle Rust. The root-level
`jig-toolguard` 0.7.0 workflow package remains independent.

```powershell
$env:JIG_SDK_HOST = (Resolve-Path ./jig-core/target/release/jig-sdk-host.exe).Path
python ./jig-python/sdk/examples/dispatcher.py
python ./jig-python/sdk/examples/mcp_client.py
```

```sh
export JIG_SDK_HOST="$PWD/jig-core/target/release/jig-sdk-host"
python ./jig-python/sdk/examples/dispatcher.py
python ./jig-python/sdk/examples/mcp_client.py
```

## Gate a dispatcher

```python
from jig_sdk import Action, Firewall, Grant, Tool

calls = []

def draft(action):
    calls.append(action.args)
    return action.args

with Firewall(
    roles=["editor"],
    tools={"draft": Tool(lambda a: isinstance(a.args, str) and bool(a.args.strip()), draft)},
    grants=[Grant("editor", "draft", "posts/first", "review")],
) as host:
    editor = host.bind("editor")
    result = editor.submit("post1", Action("draft", "posts/first", "hello"))
    assert result.status == "pending" and calls == []

    # Demo decision only. Authenticate the reviewer separately in production.
    review = host.review(result.ticket)
    if review.action == Action("draft", "posts/first", "hello"):
        done = host.approve(review.ticket)
        assert done.output == "hello"
        assert calls == ["hello"]
    else:
        host.reject(review.ticket)
```

- Retain `Firewall` in the trusted application. Map each authenticated caller to
  `host.bind(role)`. Forward requests only to that agent's `submit`,
  `request_review` and `cancel` operations. Never take role or approval from the model.
- A missing grant denies the call. An `allow` grant permits immediate execution.
  `request_review(id, action)` forces an allowed call into review. Use unique
  request IDs per role. Names use 1–64 ASCII letters, digits, underscores, dots or
  dashes and start with a letter or digit. Resources are slash-separated names up
  to 256 bytes. Matching is exact and case-sensitive.
- Use `host.pending()`, `host.review(ticket)` and `host.status(role, id)` on the
  operator side. Reviews are copies. Approval revalidates the original action.
  `host.replace_policy(grants)` revokes open tickets. `agent.cancel(id)` and
  `host.reject(ticket)` discard pending work. Neither operation undoes execution.
- Keep validators pure and synchronous. They must return `True` to accept the
  exact action. Handlers must return JSON. Use finite numbers within the safe
  integer range (±9007199254740991), string keys and ordinary JSON containers.
  The core limits action arguments to 256 KiB. A full request or callback reply
  must fit in a 1 MiB UTF-8 line. Keep large results in application-owned storage.
- Set `receipt_dir` to an existing, private absolute directory to reserve request
  IDs across processes. Receipts prevent replays. They do not restore a queue
  or prove a side effect succeeded. `capacity` bounds requests tracked by a host.

## Adapt an MCP client

[The runnable example](examples/mcp_client.py) takes a synchronous
`call_tool(name, arguments)` function and uses a local recording implementation
for the demonstration. Pass a wrapper around your trusted client that returns
JSON. At the existing MCP boundary, register fixed routes.

```python
from jig_sdk import McpAdapter, McpRoute

# Inside a host configured with the example's {"text": str} validator.
mcp = McpAdapter(host.bind("editor"), {"save": McpRoute("draft", "posts/first")})
result = mcp.dispatch("post2", "tools/call", {"name": "save", "arguments": {"text": "hi"}})
```

The adapter accepts only `tools/call` with `name` and optional object `arguments`.
It does not implement MCP transport. The handler owns the raw client, maps
the granted resource to a fixed target and rejects arguments that change it.
There is no pass-through for other methods or unregistered names.

## Failure and isolation boundaries

Catch `JigError` and inspect `.code`, for example `denied`, `invalid_arguments`,
`duplicate_request`, `not_pending` or `tool_failed`. A protocol error or dead
child closes the channel. A timeout waiting for the session lock fails the caller.
No automatic retry, restart or direct invocation occurs. A failure **after**
dispatch may have an unknown external outcome. Check it before acting again.
Callbacks run on the calling thread and must set their own deadlines.

Use `with Firewall(...)` or `close()`. One host serializes exchanges. The default
`timeout=30.0` seconds applies to lock acquisition and each pipe exchange.
Recursive use of the same host from a callback fails. Do not wait for another
thread to reenter the same host. Cancellation waits for the current exchange,
including validation and execution. It cannot interrupt a direct call in progress.

This is a protocol boundary inside a trusted Python application. Code that can
run arbitrary Python, introspect the process, access the raw client or call the
OS directly is outside its protection. Keep the binary, private stdio, callbacks,
review UI and receipts away from agents. See the
[Rust process isolation guide](https://github.com/luyi14-bits/jig/blob/main/docs/sandbox.md)
for supported launch targets. The Python wheel does not sandbox an interpreter.

## Verify the installed package

From the SDK directory with `JIG_SDK_HOST` set and the wheel installed, run

```sh
python -I -m unittest discover -s tests -v
python -I examples/dispatcher.py
python -I examples/mcp_client.py
```

The integration tests require the Rust binary. They check file effects, concurrent
duplicate requests, cancellation, receipts, policy changes, callback failures,
MCP routing and forced child termination. Separate protocol tests inject malformed
responses, changed approval targets and repeated execution frames.
