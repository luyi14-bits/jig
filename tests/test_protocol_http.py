"""Cross-process network contracts using only loopback and deterministic local work."""

import asyncio
import multiprocessing
import os
import secrets
import socket
from pathlib import Path

import httpx
import pytest

from jig import Jig
from jig.adapters.protocol_http import A2AHTTPClient, MCPHTTPClient


SKILL = "Luyi14-pm-mentor"


def _reference_app(port):
    """Build both endpoints with official implementations, without Jig route code."""
    from a2a.server.agent_execution import AgentExecutor
    from a2a.server.request_handlers import DefaultRequestHandler
    from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
    from a2a.server.tasks import InMemoryTaskStore
    from a2a.types import AgentCard, AgentCapabilities, AgentInterface, AgentSkill, Message, Part, Role
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("reference", json_response=False, stateless_http=False)

    @mcp.tool()
    def double(value: int) -> int:
        return 2 * value

    @mcp.tool()
    def Read(key: str) -> str:
        return {"ticket": "RIVER-42"}[key]

    app = mcp.streamable_http_app()

    class Echo(AgentExecutor):
        async def execute(self, context, event_queue):
            await event_queue.enqueue_event(Message(
                message_id="echo-response", role=Role.ROLE_AGENT,
                parts=[Part(text=context.get_user_input().upper())],
            ))

        async def cancel(self, context, event_queue):
            raise AssertionError("Unexpected cancellation")

    card = AgentCard(
        name="echo", description="Uppercase text", version="1",
        supported_interfaces=[AgentInterface(url=f"http://127.0.0.1:{port}/rpc",
                                             protocol_binding="JSONRPC", protocol_version="1.0")],
        capabilities=AgentCapabilities(), default_input_modes=["text/plain"], default_output_modes=["text/plain"],
        skills=[AgentSkill(id="upper", name="upper", description="Uppercase", tags=["text"])],
    )
    handler = DefaultRequestHandler(agent_executor=Echo(), task_store=InMemoryTaskStore(), agent_card=card)
    app.routes.extend(create_agent_card_routes(card))
    app.routes.extend(create_jsonrpc_routes(handler, "/rpc"))
    return app


def _jig_app(token):
    from jig.adapters.model_provider import ModelResponse
    from jig.core.skill_registry import SkillRegistry
    from jig.orchestrator.dispatcher import Dispatcher
    from jig.settings import settings

    settings.deepseek_api_key = ""
    os.environ.pop("JIG_PUBLIC_URL", None)
    os.environ["JIG_PROTOCOL_TOKEN"] = token
    from jig.server.app import app

    path = Path("SKILL.md")
    path.write_text(f"---\nname: {SKILL}\ndescription: Reverse the prompt\n---\nReverse text.", encoding="utf-8")
    registry = SkillRegistry()
    registry.load_single(path)

    class LocalProvider:
        model_name = "offline"

        def chat(self, messages, **kwargs):
            result = messages[-1]["content"][::-1]
            return ModelResponse(f"processed: {result}", self.model_name, {})

    app.state.dispatcher = Dispatcher(registry=registry, provider=LocalProvider())
    return app


def _serve(directory, connection, stop, token, reference):
    import uvicorn
    os.chdir(directory)

    async def run():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            app = _reference_app(sock.getsockname()[1]) if reference else _jig_app(token)
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
            task = asyncio.create_task(server.serve(sockets=[sock]))
            while not server.started:
                if task.done():
                    await task
                    return
                await asyncio.sleep(0.02)
            connection.send(sock.getsockname()[1])
            connection.close()
            while not stop.is_set():
                await asyncio.sleep(0.05)
            server.should_exit = True
            await task

    asyncio.run(run())


def _spawn(tmp_path_factory, *, reference=False):
    ctx = multiprocessing.get_context("spawn")
    recv, send = ctx.Pipe(duplex=False)
    token = secrets.token_urlsafe()
    stop = ctx.Event()
    process = ctx.Process(target=_serve, args=(tmp_path_factory.mktemp("wire"), send, stop, token, reference))
    process.start()
    send.close()
    try:
        assert recv.poll(20), "Timed out starting protocol test server"
        port = recv.recv()
        yield f"http://127.0.0.1:{port}", token
    finally:
        recv.close()
        stop.set()
        process.join(5)
        if process.is_alive():
            process.terminate()
            process.join(5)
        assert process.exitcode == 0


@pytest.fixture(scope="module")
def service(tmp_path_factory):
    yield from _spawn(tmp_path_factory)


@pytest.fixture(scope="module")
def reference_service(tmp_path_factory):
    pytest.importorskip("mcp")
    pytest.importorskip("a2a")
    yield from _spawn(tmp_path_factory, reference=True)


def test_jig_client_calls_official_stateful_mcp_server_over_sse(reference_service):
    base, _ = reference_service
    with MCPHTTPClient(base + "/mcp") as client:
        assert {tool["name"] for tool in client.list_tools()} == {"double", "Read"}
        result = client.call_tool("double", {"value": 21})
        assert result["content"][0]["text"] == "42"
        assert not result.get("isError")


def test_jig_client_discovers_official_a2a_server_and_calls_advertised_path(reference_service):
    base, _ = reference_service
    with A2AHTTPClient(base) as client:
        assert client.discover()["name"] == "echo"
        reply = client.send_message("hello reference")
        assert reply["message"]["parts"][0]["text"] == "HELLO REFERENCE"


def test_mcp_cross_process(service):
    base, token = service
    with MCPHTTPClient(base + "/mcp", token=token) as client:
        assert client.initialize()["serverInfo"]["name"] == "jig-toolguard"
        assert [tool["name"] for tool in client.list_tools()] == [SKILL]
        result = client.call_tool(SKILL, {"prompt": "abc中文"})
        assert result["isError"] is False
        assert result["structuredContent"] == {"status": "completed", "result": "processed: 文中cba"}
        with pytest.raises(RuntimeError, match="-32602"):
            client.call_tool("missing", {"prompt": "unused"})


def test_a2a_discovery_message_and_adapter(service, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("JIG_SKILLS_DIR", raising=False)
    base, token = service
    with A2AHTTPClient(base, token=token) as client:
        assert client.discover()["skills"][0]["id"] == SKILL
        result = client.send_message("hello", skill=SKILL)
        assert result["message"]["parts"] == [{"text": "processed: olleh"}]
        with pytest.raises(RuntimeError, match="-32602"):
            client.send_message("hello", skill="missing")
    class LocalBackend:
        model_name = "unused"

        def chat(self, *args, **kwargs):
            pytest.fail("A peer-bound role must not fall back to the local backend")

    sdk = Jig(provider=LocalBackend())
    sdk.register_peer("peer", base, skill=SKILL, token=token)
    try:
        assert sdk.run_external("peer", "1234") == "processed: 4321"
        sdk.bind_peer(SKILL, "peer")
        result = sdk.run_skill(SKILL, "1234")
        assert result.decisions == ["PIPELINE_COMPLETED"]
        assert result.artifacts["output"] == "processed: 4321"
        assert not result.artifacts["mock"]
    finally:
        sdk.close()


def test_wire_validation_and_authorization(service):
    base, token = service
    with httpx.Client(base_url=base, trust_env=False) as http:
        assert http.get("/.well-known/agent-card.json").status_code == 401
        assert http.post("/mcp", json={}).status_code == 401
        http.headers["Authorization"] = f"Bearer {token}"
        assert http.get("/health").json()["status"] == "ok"
        assert http.get("/mcp/tools").json()["tools"][0]["name"] == SKILL
        assert http.get("/mcp").status_code == 405
        assert http.post("/mcp", headers={"Origin": "https://unexpected.test"}, json={}).status_code == 403
        assert http.post("/mcp", json={}).json()["error"]["code"] == -32600
        request = {"jsonrpc": "2.0", "id": 17, "method": "ping"}
        assert http.post("/mcp", json=request, headers={"MCP-Protocol-Version": "bad"}).status_code == 400
        assert http.post("/mcp", json=request).json() == {"jsonrpc": "2.0", "id": 17, "result": {}}
        assert http.post("/a2a", json=request).json()["error"]["code"] == -32009
        reply = http.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert reply.status_code == 202 and reply.content == b""


def test_official_mcp_client(service):
    pytest.importorskip("mcp")
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async def check():
        base, token = service
        async with httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}, trust_env=False) as http:
            async with streamable_http_client(base + "/mcp", http_client=http) as (read, write, _):
                async with ClientSession(read, write) as session:
                    assert (await session.initialize()).serverInfo.name == "jig-toolguard"
                    assert [tool.name for tool in (await session.list_tools()).tools] == [SKILL]
                    reply = await session.call_tool(SKILL, {"prompt": "official"})
                    assert not reply.isError
                    assert reply.content[0].text == "processed: laiciffo"

    asyncio.run(check())


def test_official_a2a_client(service):
    pytest.importorskip("a2a")
    from a2a.client import ClientConfig, create_client
    from a2a.types import Message, Part, Role, SendMessageRequest

    async def check():
        base, token = service
        async with httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}, trust_env=False) as http:
            client = await create_client(base, ClientConfig(streaming=False, httpx_client=http))
            try:
                request = SendMessageRequest(message=Message(
                    message_id="test-id", role=Role.ROLE_USER, parts=[Part(text="official")],
                ))
                replies = [item async for item in client.send_message(request)]
                assert len(replies) == 1
                assert replies[0].message.role == Role.ROLE_AGENT
                assert replies[0].message.parts[0].text == "processed: laiciffo"
            finally:
                await client.close()

    asyncio.run(check())


def test_official_peers_are_executed_inside_the_four_stage_pipeline(reference_service, tmp_path, monkeypatch):
    from jig.adapters.model_provider import ModelResponse

    monkeypatch.chdir(tmp_path)
    base, _ = reference_service
    calls = []

    class Backend:
        def chat(self, messages, **kwargs):
            calls.append((list(messages), kwargs))
            if len(calls) == 1:
                assert kwargs["tools"][0]["function"]["name"] == "Read"
                return ModelResponse("", "test", {}, "tool_calls", tool_calls=[
                    {"id": "one", "type": "function", "function": {
                        "name": "Read", "arguments": '{"key":"ticket"}'}}])
            if len(calls) == 2:
                assert "RIVER-42" in messages[-1]["content"]
                return ModelResponse("received river-42", "test", {})
            return ModelResponse("done", "test", {})

    app = Jig(provider=Backend())
    try:
        app.bind_mcp_tool(SKILL, "Read", base + "/mcp")
        app.register_peer("upper", base)
        app.bind_peer("Luyi14-spec-pipeline", "upper")
        result = app.run_result("look up the ticket", include_repo=False)
        assert result.status == "completed" and len(result.completed_steps) == 4
        assert "RECEIVED RIVER-42" in calls[2][0][-1]["content"]
        assert len(calls) == 4  # PM twice, specification peer, two local stages.
    finally:
        app.close()
