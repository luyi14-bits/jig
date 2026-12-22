# MCP and A2A over HTTP

The FastAPI service exposes two JSON-RPC bindings alongside the original REST routes. Both protocol paths resolve a registered skill through the application's dispatcher and run it with the same runner factory, configured provider, approval gates and tool permissions.

| Route | Purpose |
| --- | --- |
| `POST /mcp` | MCP Streamable HTTP, including initialization, ping, tool listing and tool calls |
| `GET /.well-known/agent-card.json` | A2A 1.0 Agent Card with the available skills and JSON-RPC endpoint |
| `POST /a2a` | A2A 1.0 `SendMessage` for direct text responses |
| `GET /mcp/tools`, `POST /mcp/call` | Existing Jig-specific REST calls |

## Start the service

From the repository root, install the server extra and run the application.

```sh
python -m pip install -e ".[server]"
python -m uvicorn jig.server.app:app --host 127.0.0.1 --port 8000
```

Discovery works without a provider. Configure your provider before requesting a real skill result. Jig marks offline demonstrations, pending approvals and failed tool executions as errors in the MCP result. A2A reports an error when there is no completed reply.

Without `JIG_PROTOCOL_TOKEN`, protocol calls require both a loopback peer and a loopback hostname. For a remote deployment, set the token in the service's secret store before startup, set `JIG_PUBLIC_URL` to the public HTTPS base URL and use a TLS reverse proxy. Expose only the three protocol paths listed above. The protocol credential does **not** protect the legacy REST service, approval endpoints, or any other path. Restrict those separately. Do not expose a local deployment through an unauthenticated proxy.

Both clients accept a raw token as a keyword argument, disallow redirects and require HTTPS for bearer credentials outside loopback. The A2A interface advertised by the card must have the same origin as the discovery URL. The request body limit is 1 MiB. Only use trusted endpoints and registered skills you intend to execute. A configured provider may incur charges.

## Discover and call an MCP tool

```python
import os
from jig.adapters.protocol_http import MCPHTTPClient

base = os.getenv("JIG_PUBLIC_URL", "http://127.0.0.1:8000").rstrip("/")
token = os.getenv("JIG_PROTOCOL_TOKEN")
with MCPHTTPClient(base + "/mcp", token=token) as client:
    print(client.initialize()["protocolVersion"])
    print([tool["name"] for tool in client.list_tools()])
    reply = client.call_tool("Luyi14-pm-mentor", {"prompt": "List two product risks."})
    if reply.get("isError"):
        raise RuntimeError(reply["content"][0]["text"])
    print(reply["content"][0]["text"])
```

The server negotiates [MCP Streamable HTTP](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports) revisions `2025-11-25`, `2025-06-18` and `2025-03-26`. It returns JSON for requests and HTTP 202 for notifications. It has no standalone SSE subscription, so `GET /mcp` returns HTTP 405. The client also supports peers that reply over SSE, use session IDs and paginate tool lists. Jig does not advertise MCP resources, prompts, subscriptions or a stdio server.

To expose a remote tool to a model, use `Jig.bind_mcp_tool(skill, name, endpoint, token=...)`. The tool name must already be permitted by the role and local configuration. Listing a tool or registering an A2A peer does not grant it model execution rights.

## Call an A2A agent

```python
import os
from jig import Jig
from jig.adapters.protocol_http import A2AHTTPClient

base = os.getenv("JIG_PUBLIC_URL", "http://127.0.0.1:8000").rstrip("/")
token = os.getenv("JIG_PROTOCOL_TOKEN")
with A2AHTTPClient(base, token=token) as client:
    card = client.discover()
    print([skill["id"] for skill in card["skills"]])

sdk = Jig(api_key="")
try:
    sdk.register_peer("reviewer", base, skill="Luyi14-pm-mentor", token=token)
    print(sdk.run_external("reviewer", "Summarize the release criteria."))
finally:
    sdk.close()
```

The [A2A 1.0 JSON-RPC binding](https://a2a-protocol.org/latest/specification/) uses `A2A-Version: 1.0` and text parts. Jig reads the optional `metadata.skill` key on the request to select a named skill. Without it the server selects `Luyi14-pm-mentor`. A missing skill yields an error. The client preserves the native response through `send_message()`. The synchronous SDK adapter expects an immediate agent message. It does not poll tasks, subscribe to events, negotiate file parts or retry failed submissions.

An explicit `run_external` call sends the supplied prompt directly to the named peer. To delegate one stage inside a model-backed pipeline, call `sdk.bind_peer("Luyi14-spec-pipeline", "reviewer")` after registration. That peer receives the stage input and its response is handed to the next stage. Offline pipelines refuse automatic peer dispatch. The remote peer controls its own tools, so check its access policy before sharing a request or previous stage output.

## Reproduce the interoperability tests

```sh
python -m pip install -e ".[test,interop]"
python -m pytest -q tests/test_protocol_http.py
```

The suite starts the actual Jig FastAPI entry point in a separate loopback process with a local provider that reverses text. Official MCP and A2A clients discover and call it. The reverse-direction suite starts the official stateful FastMCP SSE server and official A2A JSON-RPC routes, then calls both with Jig clients. Without the optional SDKs, pytest skips the independent reference checks. No live provider account or second physical machine is required.

## Bind integrations to the ordinary workflow

Use trusted endpoints. The MCP tool name must already be permitted by the target role. The server schema is validated before each handler runs. No credentials belong in the prompt.

```python
from jig import Jig
from jig.adapters.model_provider import OpenAIProvider

provider = OpenAIProvider(model="local", base_url="http://127.0.0.1:8181/v1")
pipeline = Jig(provider=provider)
try:
    pipeline.bind_mcp_tool("Luyi14-pm-mentor", "Read", "http://127.0.0.1:8080/mcp")
    pipeline.register_peer("planner", "http://127.0.0.1:8081", skill="Luyi14-spec-pipeline")
    pipeline.bind_peer("Luyi14-spec-pipeline", "planner")
    print(pipeline.run_result("Look up the ticket and draft a plan", include_repo=False))
finally:
    pipeline.close()
```

This example requires a model with function calling, a trusted MCP service exposing `Read`, and an A2A planner. The planner receives the current task and its assembled context. Configure only peers allowed to receive that data. A single step can make up to four tool rounds and eight calls. A disconnect after a tool or peer starts requires [operator reconciliation](recovery.md). Do not bind a remote service back to its own routed role.
