"""Tests for OpenAIBackend (Responses API): success, 401, 429, SSE parsing, tools."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from swatplus_ai.llm.backends.api_key import RAW_ARGUMENTS_KEY, OpenAIBackend
from swatplus_ai.llm.interface import (
    AuthError,
    LLMError,
    Message,
    RateLimitError,
    ToolCall,
    ToolSpec,
)

_MESSAGES = [
    Message(role="system", content="be terse"),
    Message(role="user", content="hi"),
]
_TOOL = ToolSpec(
    name="get_basin_area",
    description="The drainage area of a basin, in km2.",
    parameters={"type": "object", "properties": {"basin": {"type": "string"}}},
)


def _openai_success(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content.decode("utf-8"))
    assert request.url.path == "/v1/responses"
    assert body["model"] == "gpt-4o-mini"
    assert body["instructions"] == "be terse"
    assert body["input"] == [{"role": "user", "content": "hi"}]
    return httpx.Response(
        200,
        json={
            "id": "resp_1",
            "object": "response",
            "model": "gpt-4o-mini",
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "hello"}],
                }
            ],
            "usage": {"input_tokens": 4, "output_tokens": 1, "total_tokens": 5},
        },
    )


async def test_complete_happy_path() -> None:
    client = httpx.AsyncClient(transport=httpx.MockTransport(_openai_success))
    try:
        backend = OpenAIBackend(api_key="sk-test", client=client)
        resp = await backend.complete(_MESSAGES)
        assert resp.text == "hello"
        assert resp.input_tokens == 4
        assert resp.output_tokens == 1
        assert resp.finish_reason == "stop"
        assert resp.model == "gpt-4o-mini"
        assert resp.tool_calls == ()
    finally:
        await client.aclose()


async def test_auth_header_uses_bearer() -> None:
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["authorization"] = request.headers.get("authorization", "")
        return _openai_success(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        backend = OpenAIBackend(api_key="sk-xyz", client=client)
        await backend.complete(_MESSAGES)
    finally:
        await client.aclose()
    assert captured["authorization"] == "Bearer sk-xyz"


async def test_401_raises_auth_error() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "invalid key"}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        backend = OpenAIBackend(api_key="bad", client=client)
        with pytest.raises(AuthError):
            await backend.complete(_MESSAGES)
    finally:
        await client.aclose()


async def test_429_raises_rate_limit_error() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": {"message": "slow down"}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        backend = OpenAIBackend(api_key="sk", client=client)
        with pytest.raises(RateLimitError):
            await backend.complete(_MESSAGES)
    finally:
        await client.aclose()


def _sse(*events: dict[str, Any]) -> str:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events) + (
        ": keepalive\n\n"
    )


_TEXT_EVENTS = (
    {"type": "response.created", "response": {"id": "resp_1"}},
    {"type": "response.output_text.delta", "delta": "Hel"},
    {"type": "response.output_text.delta", "delta": "lo"},
    {
        "type": "response.completed",
        "response": {"usage": {"input_tokens": 9, "output_tokens": 2}},
    },
)


def _streamed(*events: dict[str, Any], seen: list[dict[str, Any]] | None = None) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, text=_sse(*events)
        )

    return handler


async def test_stream_parses_sse_text_deltas() -> None:
    seen: list[dict[str, Any]] = []
    client = httpx.AsyncClient(transport=httpx.MockTransport(_streamed(*_TEXT_EVENTS, seen=seen)))
    try:
        backend = OpenAIBackend(api_key="sk-test", client=client)
        chunks = [chunk async for chunk in backend.stream(_MESSAGES)]
    finally:
        await client.aclose()
    assert "".join(chunks) == "Hello"
    assert seen[0]["stream"] is True
    assert "tools" not in seen[0], "no tools offered on a plain text answer"


async def test_respond_offers_tools_and_assembles_the_call() -> None:
    call = {
        "type": "function_call",
        "id": "fc_1",
        "call_id": "call_1",
        "name": "get_basin_area",
        "arguments": '{"basin":"Robit"}',
    }
    seen: list[dict[str, Any]] = []
    events = (
        {"type": "response.output_item.added", "item": {**call, "arguments": ""}},
        {"type": "response.function_call_arguments.delta", "delta": '{"basin":'},
        {"type": "response.function_call_arguments.done", "arguments": call["arguments"]},
        {"type": "response.output_item.done", "item": call},
        {
            "type": "response.completed",
            "response": {"usage": {"input_tokens": 112, "output_tokens": 22}},
        },
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(_streamed(*events, seen=seen)))
    try:
        backend = OpenAIBackend(api_key="sk-test", client=client)
        resp = await backend.respond(_MESSAGES, tools=[_TOOL])
    finally:
        await client.aclose()
    (tool,) = seen[0]["tools"]
    assert tool == {
        "type": "function",
        "name": "get_basin_area",
        "description": _TOOL.description,
        "parameters": _TOOL.parameters,
        "strict": False,
    }
    assert resp.finish_reason == "tool_calls"
    assert resp.tool_calls == (
        ToolCall(id="call_1", name="get_basin_area", arguments={"basin": "Robit"}),
    )
    assert (resp.input_tokens, resp.output_tokens) == (112, 22)


async def test_the_call_and_its_result_go_back_as_items() -> None:
    seen: list[dict[str, Any]] = []
    history = [
        *_MESSAGES,
        Message(
            role="assistant",
            tool_calls=(
                ToolCall(id="call_1", name="get_basin_area", arguments={"basin": "Robit"}),
            ),
        ),
        Message(role="tool", tool_call_id="call_1", content='{"area_km2": 1234.5}'),
    ]
    streamed: list[str] = []
    client = httpx.AsyncClient(transport=httpx.MockTransport(_streamed(*_TEXT_EVENTS, seen=seen)))
    try:
        backend = OpenAIBackend(api_key="sk-test", client=client)
        resp = await backend.respond(history, tools=[_TOOL], on_text=streamed.append)
    finally:
        await client.aclose()
    assert seen[0]["input"] == [
        {"role": "user", "content": "hi"},
        {
            "type": "function_call",
            "call_id": "call_1",
            "name": "get_basin_area",
            "arguments": '{"basin": "Robit"}',
        },
        {"type": "function_call_output", "call_id": "call_1", "output": '{"area_km2": 1234.5}'},
    ]
    assert resp.text == "Hello" and streamed == ["Hel", "lo"]
    assert resp.finish_reason == "stop" and resp.tool_calls == ()


async def test_arguments_that_are_not_an_object_are_kept_raw() -> None:
    call = {"type": "function_call", "call_id": "c", "name": "get_basin_area", "arguments": "{bad"}
    events = (
        {"type": "response.output_item.done", "item": call},
        {"type": "response.completed", "response": {"usage": {}}},
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(_streamed(*events)))
    try:
        resp = await OpenAIBackend(api_key="sk", client=client).respond(_MESSAGES, tools=[_TOOL])
    finally:
        await client.aclose()
    assert resp.tool_calls[0].arguments == {RAW_ARGUMENTS_KEY: "{bad"}


async def test_a_failed_response_raises() -> None:
    events = ({"type": "response.failed", "response": {"error": {"message": "boom"}}},)
    client = httpx.AsyncClient(transport=httpx.MockTransport(_streamed(*events)))
    try:
        backend = OpenAIBackend(api_key="sk", client=client)
        with pytest.raises(LLMError, match="boom"):
            await backend.respond(_MESSAGES, tools=[_TOOL])
    finally:
        await client.aclose()
