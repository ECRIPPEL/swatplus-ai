"""Tool calls across the backends: the interface, Anthropic, the ChatGPT plan route, the mock.

The OpenAI API-key backend's tool tests are in ``test_openai.py``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from swatplus_ai.llm.backends import chatgpt
from swatplus_ai.llm.backends.api_key import AnthropicBackend, OpenAIBackend
from swatplus_ai.llm.backends.mock import MockBackend
from swatplus_ai.llm.interface import (
    LLMResponse,
    Message,
    RateLimitError,
    ToolCall,
    ToolCapableBackend,
    ToolSpec,
)
from tests.llm.test_chatgpt import _plain_store, _session

TOOL = ToolSpec(
    name="get_basin_area",
    description="The drainage area of a basin, in km2.",
    parameters={"type": "object", "properties": {"basin": {"type": "string"}}},
)
CALL = ToolCall(id="call_1", name="get_basin_area", arguments={"basin": "Robit"})
HISTORY = [
    Message(role="system", content="be terse"),
    Message(role="user", content="How big is Robit?"),
    Message(role="assistant", content="Let me look.", tool_calls=(CALL,)),
    Message(role="tool", tool_call_id="call_1", content='{"area_km2": 1234.5}'),
]


def _sse(*events: tuple[str, dict[str, Any]]) -> bytes:
    return "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events).encode()


# --- the interface ---------------------------------------------------------------------------


def test_a_tool_message_names_the_call_it_answers() -> None:
    with pytest.raises(ValidationError, match="tool_call_id"):
        Message(role="tool", content="42")
    with pytest.raises(ValidationError, match="only a tool message"):
        Message(role="user", content="42", tool_call_id="call_1")
    with pytest.raises(ValidationError, match="only an assistant message"):
        Message(role="user", content="42", tool_calls=(CALL,))
    assert Message(role="user", content="hi").tool_calls == ()


def test_a_tool_name_is_what_every_provider_takes() -> None:
    with pytest.raises(ValidationError):
        ToolSpec(name="get basin area", description="", parameters={})


def test_every_backend_answers_with_tools() -> None:
    assert isinstance(MockBackend(), ToolCapableBackend)
    assert isinstance(AnthropicBackend(api_key="sk"), ToolCapableBackend)


# --- Anthropic -------------------------------------------------------------------------------


async def test_anthropic_offers_tools_and_assembles_the_streamed_call() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse(
                (
                    "message_start",
                    {"message": {"usage": {"input_tokens": 120, "output_tokens": 1}}},
                ),
                (
                    "content_block_start",
                    {"index": 0, "content_block": {"type": "text", "text": ""}},
                ),
                (
                    "content_block_delta",
                    {"index": 0, "delta": {"type": "text_delta", "text": "Looking."}},
                ),
                (
                    "content_block_start",
                    {
                        "index": 1,
                        "content_block": {
                            "type": "tool_use",
                            "id": "toolu_1",
                            "name": "get_basin_area",
                            "input": {},
                        },
                    },
                ),
                (
                    "content_block_delta",
                    {
                        "index": 1,
                        "delta": {"type": "input_json_delta", "partial_json": '{"basin": "Ro'},
                    },
                ),
                (
                    "content_block_delta",
                    {"index": 1, "delta": {"type": "input_json_delta", "partial_json": 'bit"}'}},
                ),
                ("content_block_stop", {"index": 1}),
                (
                    "message_delta",
                    {"delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 30}},
                ),
                ("message_stop", {}),
            ),
        )

    streamed: list[str] = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        backend = AnthropicBackend(api_key="sk", client=client)
        resp = await backend.respond(HISTORY[:2], tools=[TOOL], on_text=streamed.append)
    assert seen[0]["tools"] == [
        {"name": "get_basin_area", "description": TOOL.description, "input_schema": TOOL.parameters}
    ]
    assert resp.text == "Looking." and streamed == ["Looking."]
    assert resp.finish_reason == "tool_calls"
    assert resp.tool_calls == (
        ToolCall(id="toolu_1", name="get_basin_area", arguments={"basin": "Robit"}),
    )
    assert (resp.input_tokens, resp.output_tokens) == (120, 30)


def test_anthropic_sends_calls_as_tool_use_and_results_as_one_user_turn() -> None:
    second = ToolCall(id="call_2", name="get_basin_area", arguments={"basin": "URU"})
    history = [
        *HISTORY[:2],
        Message(role="assistant", tool_calls=(CALL, second)),
        Message(role="tool", tool_call_id="call_1", content="1234.5"),
        Message(role="tool", tool_call_id="call_2", content="189000"),
    ]
    body = AnthropicBackend(api_key="sk")._build_body(history, "m", 100, 0.2, stream=True)
    assert body["system"] == "be terse"
    assert body["messages"] == [
        {"role": "user", "content": "How big is Robit?"},
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "call_1",
                    "name": "get_basin_area",
                    "input": {"basin": "Robit"},
                },
                {
                    "type": "tool_use",
                    "id": "call_2",
                    "name": "get_basin_area",
                    "input": {"basin": "URU"},
                },
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "call_1", "content": "1234.5"},
                {"type": "tool_result", "tool_use_id": "call_2", "content": "189000"},
            ],
        },
    ]


# --- the ChatGPT plan route -----------------------------------------------------------------


async def test_the_plan_route_takes_tools_in_its_own_body(tmp_path: Path) -> None:
    seen: list[dict[str, Any]] = []
    call = {
        "type": "function_call",
        "call_id": "call_9",
        "name": "get_basin_area",
        "arguments": '{"basin":"Robit"}',
    }

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(
            200,
            content=_sse(
                ("response.output_item.done", {"item": call}),
                (
                    "response.completed",
                    {"response": {"usage": {"input_tokens": 112, "output_tokens": 22}}},
                ),
            ),
        )

    store = _plain_store(tmp_path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        backend = chatgpt.ChatGPTBackend(store, _session(), client=client)
        resp = await backend.respond(HISTORY, tools=[TOOL])
    body = seen[0]
    assert (body["store"], body["stream"], body["model"]) == (False, True, "gpt-plan")
    assert "temperature" not in body and "max_output_tokens" not in body
    assert body["tools"][0]["name"] == "get_basin_area"
    assert body["input"][1:] == [
        {"role": "assistant", "content": "Let me look."},
        {
            "type": "function_call",
            "call_id": "call_1",
            "name": "get_basin_area",
            "arguments": '{"basin": "Robit"}',
        },
        {"type": "function_call_output", "call_id": "call_1", "output": '{"area_km2": 1234.5}'},
    ]
    assert resp.tool_calls == (
        ToolCall(id="call_9", name="get_basin_area", arguments={"basin": "Robit"}),
    )


async def test_a_used_up_plan_is_still_a_rate_limit_with_tools(tmp_path: Path) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        failed = {"response": {"error": {"code": "subscription_sharing_usage_limit_exceeded"}}}
        return httpx.Response(200, content=_sse(("response.failed", failed)))

    store = _plain_store(tmp_path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        backend = chatgpt.ChatGPTBackend(store, _session(), client=client)
        with pytest.raises(RateLimitError, match="used up"):
            await backend.respond(HISTORY[:2], tools=[TOOL])


# --- the mock --------------------------------------------------------------------------------


async def test_the_mock_scripts_a_turn_that_asks_for_tools() -> None:
    asks = LLMResponse(
        text="", model="mock", input_tokens=1, output_tokens=1, finish_reason="tool_calls",
        tool_calls=(CALL,),
    )  # fmt: skip
    backend = MockBackend(replies=[asks, "Robit drains 1,234.5 km2."], chunk_size=5)
    first = await backend.respond(HISTORY[:2], tools=[TOOL])
    streamed: list[str] = []
    second = await backend.respond(HISTORY, tools=[TOOL], on_text=streamed.append)
    assert first.tool_calls == (CALL,) and first.finish_reason == "tool_calls"
    assert second.text == "Robit drains 1,234.5 km2." and "".join(streamed) == second.text
    assert backend.tools_seen == [(TOOL,), (TOOL,)]


# --- a last turn in text only ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("backend_of", "events", "expected"),
    [
        (
            lambda client: AnthropicBackend(api_key="sk", client=client),
            [("message_stop", {})],
            {"type": "none"},
        ),
        (
            lambda client: OpenAIBackend(api_key="sk", client=client),
            [("response.completed", {"response": {"usage": {}}})],
            "none",
        ),
    ],
)
async def test_a_last_turn_keeps_the_tools_but_may_not_call_them(
    backend_of: Any, events: list[tuple[str, dict[str, Any]]], expected: object
) -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, content=_sse(*events))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        backend = backend_of(client)
        await backend.respond(HISTORY, tools=[TOOL])
        await backend.respond(HISTORY, tools=[TOOL], may_call=False)
    assert "tool_choice" not in seen[0]
    assert seen[1]["tool_choice"] == expected and seen[1]["tools"], "still defined"
