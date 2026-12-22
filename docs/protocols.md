# Native protocol service

The `jig` executable serves HTTP/1.1, MCP Streamable HTTP and A2A JSON-RPC in one process. The same `Engine` and `Guard` handle workflow, skill and tool calls. Python is only used by an optional interoperability test.

## Start locally

This PowerShell example generates a temporary service credential and keeps its value out of the command line. Run the server in a workspace whose readable files may be shared with all authenticated users.

```powershell
$env:JIG_SERVICE_TOKEN = [Guid]::NewGuid().ToString("N")
jig --root . serve 127.0.0.1:8787
```

The default engine runs offline. Use `--live` before `serve` with a configured model endpoint, model identifier and key (`JIG_MODEL_URL`, `JIG_MODEL`, `JIG_MODEL_KEY`). Add `--tools` only when model-initiated tool access is intended. The token identifies a single trust boundary. All users with that token share the workspace and recent history.

* Send `Authorization: Bearer <JIG_SERVICE_TOKEN>` over a protected connection. With a token configured, only `GET /health` is public. Without a token, binding is restricted to loopback and only health and discovery are available. A bearer header alone cannot enable execution on an unconfigured server.
* The native listener speaks plain HTTP. For remote use, restrict the listener to a trusted reverse proxy, terminate TLS there and set `JIG_PUBLIC_URL` to the external HTTPS base URL. If the base includes a path prefix, strip it at the proxy. Preserve the public Host or use the local listener address. The server validates Host and any Origin header and ignores forwarded host headers.
* Use JSON request bodies of at most 1 MiB. Prompt and optional serialized context together can contain at most 102400 characters. The service caps active connections at 128 and concurrent jobs at 16. An exhausted job pool returns HTTP 503.

## HTTP API

| Method and path | Contract |
| --- | --- |
| `GET /health` | Current service version and health status |
| `POST /execute` | Run a workflow with `{"prompt":"Review the handover","context":{"project":"sample"}}`. Context is optional. |
| `POST /stream` | Same input. Server-sent events emit `start`, a `step` after each completed stage, then `result` or `error`. |
| `GET /status` | Up to 128 recent run IDs and statuses, newest first |
| `GET /status/{session_id}` | Snapshot of the result returned by this process. Unknown IDs return 404. |
| `POST /guard/check` | Preview `{"tool":"List","args":{"path":"."}}` without queuing or executing it |
| `POST /guard/execute` | Apply the current policy to the same request shape |
| `GET /mcp/tools`, `POST /mcp/call` | HTTP convenience routes for discovery and invocation with `{"name":"Luyi14-pm-mentor","arguments":{"prompt":"Plan the review"}}` |

Read the response's `status` even on HTTP 200. Only `completed` identifies a completed live run. Offline results are marked `mock`. A `pending` result requires an operator. The history buffer records returned snapshots, including pending results. It is cleared on restart and does not track subsequent local CLI decisions. Disconnecting a stream does not revoke work already in flight.

Direct guard requests always run as `Luyi14-pm-mentor`. They accept only `tool` and `args`. The service provides no approval, workflow resume, peer binding or policy editing endpoint. An operator must inspect requests locally with `jig pending`, use `jig approve ID` or `jig reject ID` for individual actions, and `jig resume SESSION REVIEW_ID approve|reject|answer` for workflow-bound actions. The current review ID and prompt are available to the operator through `jig pending` and excluded from HTTP results. Reuse the original workspace, trusted policy, peer bindings and workflow options.

## MCP and A2A

* MCP clients POST a JSON-RPC 2.0 request to `/mcp` with `Accept: application/json, text/event-stream`. The stateless server implements `initialize`, notifications (HTTP 202), `ping`, `tools/list` and `tools/call`. It negotiates versions `2025-11-25`, `2025-06-18` and `2025-03-26`. Each bundled skill takes one text `prompt`. The reply includes text content, the run as `structuredContent`, and `isError` for every non-completed run. GET streams are unavailable and return 405.
* A2A clients discover `/.well-known/agent-card.json` and POST `SendMessage` to `/a2a` with `A2A-Version: 1.0`. Supply a `ROLE_USER` message, a unique `messageId` and text parts. Optional `params.metadata.skill` selects a bundled skill. The default is `Luyi14-pm-mentor`. Only a completed run returns a `ROLE_AGENT` message. An incomplete run returns JSON-RPC error `-32006`. This binding supports synchronous text messages only. It provides no task lifecycle, uploads, push notifications or streaming.

## Calling an external peer

Bind an MCP endpoint including its path, or an A2A base URL without the discovery suffix. Supply peer credentials through `JIG_PEER_TOKEN_<name>` or pass the optional token directly to `Guard::bind_peer`. URLs must use HTTPS outside loopback and cannot embed credentials, queries or fragments.

```powershell
'{"role":"Luyi14-pm-mentor","tool":"MCP","args":{"peer":"tools","tool":"double","arguments":{"value":21}}}' |
    jig --peer tools=https://tools.example.org/mcp act -
'{"role":"Luyi14-pm-mentor","tool":"A2A","args":{"peer":"agent","prompt":"Review the release plan"}}' |
    jig --peer agent=https://agent.example.org act -
```

Examples use reserved domains. Replace them with operator-approved services. A pending action exits with code 2. Inspect its destination and arguments, then repeat the relevant `--peer` binding when deciding the ticket. Only approval starts a connection. Both transports disable proxies, redirects and automatic retries. A2A accepts only a same-origin JSONRPC 1.0 interface. MCP handles paginated discovery, stateful sessions, JSON and SSE responses, and closes the session when supported. Individual replies are capped at 8 MiB. A transport failure after dispatch can leave the remote outcome unknown. Check the peer before issuing a fresh request.

## Reproduce the interoperability checks

```powershell
cargo test --test network
python -m venv .venv-interop
$env:JIG_INTEROP_PYTHON = (Resolve-Path .venv-interop/Scripts/python.exe).Path
& $env:JIG_INTEROP_PYTHON -m pip install "mcp==1.30.0" "a2a-sdk[http-server]==1.4.1" uvicorn
cargo test --test network -- --include-ignored
```

On Unix, use the environment's `bin/python`. The ordinary suite launches the actual Rust CLI and an isolated HTTP model fixture on loopback. It checks expected text, step events, authorization, ticket consumption, and zero incoming TCP connections for denied, pending and rejected requests. A second listener verifies that redirects and cross-origin agent cards receive no forwarded connection. The opt-in test calls Jig with both official SDKs, then calls independent SDK servers from Rust after approval. This checks separate processes on the same machine. It does not exercise a public TLS deployment or a paid model.
