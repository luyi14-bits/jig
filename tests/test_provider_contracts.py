"""Offline contracts for Chat Completions and the model router."""

import asyncio
import json
from functools import partial

import httpx
import pytest

from jig.adapters.deepseek_adapter import DeepSeekAdapter
from jig.adapters.model_provider import (
    DeepSeekProvider,
    ModelResponse,
    ModelRouter,
    OpenAIProvider,
)


@pytest.fixture(params=[DeepSeekProvider, OpenAIProvider])
def provider(request):
    return request.param(api_key="test", model="demo")


@pytest.fixture
def transport(monkeypatch):
    def install(handler):
        for name in ("Client", "AsyncClient"):
            client = partial(getattr(httpx, name), transport=httpx.MockTransport(handler))
            monkeypatch.setattr(httpx, name, client)

    return install


def collect(provider, **kwargs):
    async def run():
        return [chunk async for chunk in provider.chat_stream([], **kwargs)]

    return asyncio.run(run())


def test_stream_respects_finish_reason_and_ignores_metadata(provider, transport):
    def respond(request):
        payload = json.loads(request.content)
        assert payload["stream"] and payload["reasoning_effort"] == "high"
        assert payload["model"] == "override"
        return httpx.Response(200, text=(
            ': heartbeat\n\n'
            'data: {"choices":[{"delta":{"content":null},"finish_reason":null}]}\n\n'
            'data:{"choices":[{"delta":{"content":"hello"},"finish_reason":null}]}\n\n'
            'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n\n'
            'data: {"choices":[],"usage":{"completion_tokens":1}}\n\n'
            'data: [DONE]\n\n'
        ))

    transport(respond)
    chunks = collect(provider, reasoning_effort="high", model="override")
    assert "".join(chunk.content for chunk in chunks) == "hello"
    assert [chunk.finish_reason for chunk in chunks if chunk.done] == ["length"]


@pytest.mark.parametrize("status,body", [
    (429, "sensitive body"),
    (200, 'data: {"error":{"message":"sensitive body"}}\n\n'),
    (200, 'data: invalid\n\ndata: [DONE]\n\n'),
    (200, 'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'),
])
def test_stream_errors_are_explicit_and_redacted(provider, transport, status, body):
    transport(lambda request: httpx.Response(status, text=body))
    with pytest.raises(RuntimeError) as exc:
        collect(provider)
    assert "sensitive body" not in str(exc.value)
    if status != 200:
        assert str(status) in str(exc.value)


def test_chat_rejects_invalid_content_instead_of_caching_it(provider, transport):
    transport(lambda request: httpx.Response(
        200, json={"choices": [{"message": {"content": {"unexpected": True}}}]},
    ))
    with pytest.raises(RuntimeError, match="content"):
        provider.chat([])


def test_chat_http_errors_do_not_expose_response_body(provider, transport):
    transport(lambda request: httpx.Response(401, text="sensitive body"))
    with pytest.raises(RuntimeError, match="401") as exc:
        provider.chat([])
    assert "sensitive body" not in str(exc.value)


def test_tool_calls_round_trip_without_implying_execution(provider, transport):
    tools = [{"type": "function", "function": {"name": "lookup"}}]
    calls = [{"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}]

    def respond(request):
        payload = json.loads(request.content)
        assert payload["tools"] == tools and payload["tool_choice"] == "auto"
        choice = {"message": {"tool_calls": calls, "content": None}, "finish_reason": "tool_calls"}
        if payload.get("stream"):
            delta = {"delta": {"tool_calls": calls}}
            return httpx.Response(200, text='data: ' + json.dumps({"choices": [delta]}) + '\n\ndata: [DONE]\n\n')
        return httpx.Response(200, json={"choices": [choice], "model": "demo"})

    transport(respond)
    response = provider.chat([], tools=tools, tool_choice="auto")
    assert response.content == "" and response.tool_calls == calls
    chunks = collect(provider, tools=tools, tool_choice="auto")
    assert chunks[0].tool_calls == calls
    assert chunks[-1].done and len(chunks) == 2


def test_deepseek_uses_configured_endpoint_and_explicit_override(monkeypatch, transport):
    from jig.settings import settings

    monkeypatch.setattr(settings, "deepseek_base_url", "https://configured.test/v1/")
    urls = []

    def respond(request):
        urls.append(str(request.url))
        assert "authorization" not in request.headers
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    transport(respond)
    DeepSeekProvider().chat([])
    DeepSeekProvider(base_url="https://override.test/v1/").chat([])
    assert urls == [f"https://{host}.test/v1/chat/completions" for host in ("configured", "override")]


def test_router_isolates_complete_request_and_cached_model(monkeypatch):
    router = ModelRouter()
    calls = []

    def respond(messages, **kwargs):
        calls.append(messages)
        return ModelResponse(str(len(calls)), "served-version", {})

    for name in ("first", "second"):
        provider = OpenAIProvider(model="same")
        monkeypatch.setattr(provider, "chat", respond)
        router.register(name, provider)
    messages = [{"role": "user", "content": "a" + "x" * 250}]
    assert router.chat(messages).content == "1"
    cached = router.chat(messages, provider="first")
    assert cached.cache_hit and cached.model == "served-version"
    assert router.chat(messages, provider="second").content == "2"
    assert router.chat(messages, temperature=0.0).content == "3"
    assert router.chat(messages, model="override").content == "4"
    assert router.chat([{"role": "user", "content": "b" + "x" * 250}]).content == "5"
    router.register("first", router.get("second"))
    assert router.chat(messages).content == "6"
    assert len(calls) == 6


def test_router_skips_incomplete_responses_and_tool_requests(monkeypatch):
    router = ModelRouter()
    provider = OpenAIProvider()
    router.register("default", provider)
    calls = []

    def respond(messages, **kwargs):
        calls.append(kwargs)
        reason = "stop" if kwargs.get("tools") else "length"
        return ModelResponse("partial", "demo", {}, finish_reason=reason)

    monkeypatch.setattr(provider, "chat", respond)
    for _ in range(2):
        assert router.chat([]).finish_reason == "length"
        assert not router.chat([], tools=[{"type": "function"}]).cache_hit
    assert len(calls) == 4


@pytest.mark.parametrize("choice", ["auto", "none", "required"])
def test_deepseek_keeps_tool_choice_keywords_and_requested_model(choice):
    payload = DeepSeekAdapter().prepare_request(
        [], tools=[{"type": "function", "function": {"name": "lookup"}}],
        tool_choice=choice, model="deepseek-v4-pro",
    )
    assert payload["tool_choice"] == choice
    assert payload["model"] == "deepseek-v4-pro"
    if choice == "required":
        assert payload["thinking"] == {"type": "disabled"}


def test_deepseek_named_tool_choice_handles_thinking_constraint(transport):
    def respond(request):
        data = json.loads(request.content)
        assert data["thinking"] == {"type": "disabled"}
        assert data["tool_choice"] == {"type": "function", "function": {"name": "lookup"}}
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    transport(respond)
    provider = DeepSeekProvider()
    provider.chat([], tool_choice="lookup")
    with pytest.raises(ValueError, match="thinking"):
        provider.chat([], tool_choice="required", thinking={"type": "enabled"})


@pytest.mark.parametrize("fields", [{}, {"finish_reason": None}, {"finish_reason": ""}])
def test_missing_finish_is_incomplete_and_never_cached(provider, transport, fields):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "partial"}, **fields}]})

    transport(respond)
    router = ModelRouter()
    router.register("provider", provider)
    for _ in range(2):
        assert router.chat([]).finish_reason == "incomplete"
    assert len(requests) == 2
