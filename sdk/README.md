# Jig SDK for Python 0.12.0

Put this synchronous SDK in the trusted application **before** it invokes a
tool. A private Rust process checks the role, request ID, resource, policy and
approval. Only a matching execution callback can invoke a registered handler.

Python 3.10+ · No Python runtime dependencies · [MITNC-1.0](LICENSE) ·
[Rust core](https://github.com/luyi14-bits/jig/tree/main) ·
[TypeScript](https://github.com/luyi14-bits/jig/tree/sdk/typescript)

## Install from source

Use matching 0.12.0 checkouts. With Python and Rust installed, build the host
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

## Run an isolated script

On Windows use `Firewall.run_isolated` to start an untrusted Python or Node.js
script in its own low-privilege AppContainer (LPAC). A one-process Job limits
child creation. The trusted parent keeps the original workspace, credentials,
network clients and approval controls. Never import the guest script into the
trusted Python process.

[The complete example](examples/isolation.py) tries to write a temporary
host file directly, receives a permission error, then proposes a tool request.
Only the separate operator step can write the file.

```powershell
python ./jig-python/sdk/examples/isolation.py
```

The host selects a role, absolute local paths, arguments and a list of files.
Use an existing `Firewall` with the desired tools and grants.

```python
from pathlib import Path
from jig_sdk import ReadOnlyFile

if "python" not in host.capabilities().runtimes:
    raise RuntimeError("This host cannot isolate Python")
report = host.run_isolated(
    "editor", Path("guest.py").absolute(),
    files=[ReadOnlyFile(Path("title.txt").absolute(), "data/title.txt")],
    timeout_secs=10,
)
print(report.isolation, report.exit_code, report.requests)
for review in report.reviews:
    print(review.request_id, review.action)
    host.reject(review.ticket)  # Safe default until an operator authorizes it.
```

- `capabilities()` reports the compiled backend. An unsupported system returns
  `Capabilities("unsupported", ())`. A positive capability report cannot
  guarantee the runtime or OS setup. A failed launch never falls back to a
  normal process.
- The default Python executable is the base interpreter, including when the
  parent uses a virtual environment. For Node.js pass `runtime="node"` and
  set `executable` to the absolute path of the trusted `node.exe`. Use `.py` for
  Python and `.js`, `.cjs` or `.mjs` for Node. The host supplies the runtime
  flags. `args` contains script arguments only. Use no secrets in arguments.
- On Windows, the Rust host grants the interpreter the `registryRead`
  capability needed for runtime initialization. This permits some registry
  reads. No networking capability is granted. Python starts with
  `-I -S -B -u -X utf8` and searches only the staged `Lib`, `DLLs` and
  `app` directories. The normal site's installed packages are unavailable.
- `ReadOnlyFile(source, target)` copies one file into the isolated working
  directory. Targets are ordinary relative paths using `/`. Grant only the
  files needed. Do not assume installed packages, neighboring scripts or
  environment variables are available. The runtime and any approved copies
  are readable by the guest.
- The guest writes one UTF-8 JSON object per line on stdout, flushes, and reads
  one JSON reply on stdin. It supplies exactly `request_id`, `tool`, `resource`
  and `args`. Up to 128 frames are allowed, each bounded at 512 KiB. Even
  an `allow` grant queues a proposal. The guest sees `{"status":"pending"}`
  or a denial with a code. Tickets and execution results remain private.
- The call returns an `IsolationReport`. Check `exit_code` and inspect
  `reviews` before approving anything. A nonzero exit can leave proposals.
  Reject or cancel unwanted requests. A failed or timed-out run cancels its
  own new requests. Existing reviews remain independent. The timeout covers
  1–600 seconds of guest runtime, with extra time for staging and cleanup.
- This protection applies to the newly created child only. Other processes,
  including arbitrary code in the trusted host, retain their original access.
  A guest can still access resources Windows shares with the container and its
  own container storage. Check workspace ACLs before deploying. See the
  [Rust isolation guide](https://github.com/luyi14-bits/jig/blob/main/docs/sandbox.md).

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

During an isolated launch the SDK extends only the pipe deadline to at least
the selected guest timeout plus 30 seconds. Keep the Rust binary, private
stdio, callbacks, review UI and receipts away from agents. Giving a caller
only a role-bound `Agent` controls dispatcher access, but cannot isolate
arbitrary code already executing inside the application.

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
responses, changed approval targets and repeated execution frames. On Windows,
the isolation tests compare the same Python script inside and outside LPAC
using private temporary files, a child process and a loopback listener. The
Node guest test also requires Node.js on the test runner's PATH.
