"""API-key backends for Anthropic (Messages API) and OpenAI (Responses API).

These are the default, stable backends. Both speak raw HTTP via
:mod:`httpx` (no vendor SDKs) so the wire contract is explicit and the
same transport mocking works across the whole test suite. Shared
request/response machinery lives in :mod:`._http`; the per-provider
logic here is the wire shape (endpoint, body, headers, SSE event
schema) and nothing else.

Both classes expose a ``client`` injection point so tests can plug in
``httpx.MockTransport`` without reaching inside the backend.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import aclosing
from time import perf_counter
from typing import Any, ClassVar

import httpx

import swatplus_ai.events as telemetry
from swatplus_ai.llm.backends._http import request_json, stream_sse
from swatplus_ai.llm.interface import (
    LLMError,
    LLMResponse,
    Message,
    ToolCall,
    ToolSpec,
    split_system,
)

_DEFAULT_TIMEOUT = httpx.Timeout(60.0, connect=10.0)


# Arguments a provider sent that are not a JSON object: kept under this key so
# the caller can send the model an error instead of running the tool.
RAW_ARGUMENTS_KEY = "_raw_arguments"


class _Turn:
    """What one streamed answer gave: its text and the tool calls it assembled."""

    def __init__(self) -> None:
        self.text: list[str] = []
        self._calls: dict[object, dict[str, Any]] = {}

    def start(self, key: object, call_id: str, name: str) -> None:
        """A tool call whose arguments arrive in pieces (``add_arguments``)."""
        self._calls[key] = {"id": call_id, "name": name, "arguments": []}

    def add_arguments(self, key: object, piece: str) -> None:
        if key in self._calls:
            self._calls[key]["arguments"].append(piece)

    def finish(self, call_id: str, name: str, arguments: str) -> None:
        """A tool call that arrives whole."""
        self._calls[call_id] = {"id": call_id, "name": name, "arguments": [arguments]}

    def tool_calls(self) -> tuple[ToolCall, ...]:
        calls = []
        for call in self._calls.values():
            raw = "".join(call["arguments"]).strip()
            try:
                arguments = json.loads(raw) if raw else {}
            except ValueError:
                arguments = None
            if not isinstance(arguments, dict):
                arguments = {RAW_ARGUMENTS_KEY: raw}
            calls.append(ToolCall(id=call["id"], name=call["name"], arguments=arguments))
        return tuple(calls)


class _BaseBackend:
    """Shared orchestration (HTTP client lifecycle + complete/stream flow).

    Subclasses supply provider-specific hooks:

    - :meth:`_endpoint` — URL to POST against.
    - :meth:`_build_body` — request body dict.
    - :meth:`_auth_headers` — HTTP headers carrying credentials.
    - :meth:`_parse_response` — non-streaming response → :class:`LLMResponse`.
    - :meth:`_parse_sse_delta` — SSE frame → ``(text_delta_or_None, done)``.
    - :meth:`_parse_sse_accounting` — SSE frame → optional dict with any
      of ``input_tokens`` / ``output_tokens`` / ``finish_reason``.
      Kept separate from ``_parse_sse_delta`` because the usage /
      stop-reason payloads ride on *different* events than the text
      deltas (Anthropic: ``message_start`` + ``message_delta``; OpenAI:
      the trailing ``choices=[]`` + ``usage`` frame).
    """

    DEFAULT_MODEL: ClassVar[str] = ""
    # Provider tag for telemetry. Subclasses override; kept on the
    # protocol class (``_AnthropicProtocol`` / ``_ResponsesProtocol``) so
    # every backend speaking the same wire protocol reports the same
    # ``provider`` value without each subclass re-declaring it.
    PROVIDER: ClassVar[str] = ""
    # Whether :meth:`stream` stops reading as soon as ``_parse_sse_delta``
    # reports the end of the message. Only safe when every accounting
    # frame arrives *before* the end marker: true for Anthropic (usage and
    # stop_reason ride on ``message_delta``, ahead of ``message_stop``),
    # false for OpenAI (the usage frame trails the ``finish_reason`` chunk,
    # so termination is left to ``[DONE]`` / the server closing the stream).
    STOP_ON_DONE: ClassVar[bool] = False

    def __init__(self, *, client: httpx.AsyncClient | None = None) -> None:
        if client is None:
            self._client = httpx.AsyncClient(timeout=_DEFAULT_TIMEOUT)
            self._owns_client = True
        else:
            self._client = client
            self._owns_client = False

    async def aclose(self) -> None:
        """Close the underlying HTTP client iff this backend created it."""
        if self._owns_client:
            await self._client.aclose()

    # ---- provider hooks (override in subclasses) -----------------------------
    def _endpoint(self) -> str:
        raise NotImplementedError

    def _auth_headers(self) -> dict[str, str]:
        raise NotImplementedError

    def _build_body(
        self,
        messages: list[Message],
        model: str,
        max_tokens: int,
        temperature: float,
        *,
        stream: bool,
        tools: Sequence[ToolSpec] = (),
    ) -> dict[str, Any]:
        raise NotImplementedError

    def _parse_response(self, data: dict[str, Any]) -> LLMResponse:
        raise NotImplementedError

    def _parse_sse_tool(self, frame: dict[str, Any], turn: _Turn) -> None:
        """Add what one SSE frame says of a tool call to ``turn`` (none by default)."""
        del frame, turn

    def _no_tool_calls(self, body: dict[str, Any]) -> None:
        """Make ``body`` ask for a text answer although it defines tools."""
        del body

    def _parse_sse_delta(self, frame: dict[str, Any]) -> tuple[str | None, bool]:
        raise NotImplementedError

    def _parse_sse_accounting(self, frame: dict[str, Any]) -> dict[str, Any] | None:
        """Pull token counts / ``finish_reason`` out of one SSE frame.

        Return ``None`` for frames that carry neither (every text-delta
        frame in practice). Returned keys are merged into the running
        accounting dict in :meth:`stream`, so a later frame overrides an
        earlier value — Anthropic's ``message_delta`` supplies the
        *final* ``output_tokens`` by doing exactly that.
        """
        return None

    # ---- public API ----------------------------------------------------------
    async def complete(
        self,
        messages: list[Message],
        *,
        model: str | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.7,
    ) -> LLMResponse:
        resolved_model = model or self.DEFAULT_MODEL
        body = self._build_body(messages, resolved_model, max_tokens, temperature, stream=False)
        t0 = perf_counter()
        try:
            data = await request_json(
                self._client,
                "POST",
                self._endpoint(),
                headers=self._auth_headers(),
                json_body=body,
                provider=self.PROVIDER,
            )
            response = self._parse_response(data)
        except Exception as exc:
            # Emit before re-raising so the failure is on disk even if
            # the process dies inside the caller (JsonlFileSink flushes
            # per line). Same pattern as the parser's parse_error event.
            telemetry.emit(
                "llm_call",
                provider=self.PROVIDER,
                model=resolved_model,
                input_tokens=0,
                output_tokens=0,
                finish_reason="error",
                duration_ms=round((perf_counter() - t0) * 1000),
                streaming=False,
                exception=type(exc).__name__,
            )
            raise
        telemetry.emit(
            "llm_call",
            provider=self.PROVIDER,
            model=response.model,
            input_tokens=response.input_tokens,
            output_tokens=response.output_tokens,
            finish_reason=response.finish_reason,
            duration_ms=round((perf_counter() - t0) * 1000),
            streaming=False,
        )
        return response

    async def stream(
        self,
        messages: list[Message],
        *,
        model: str | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.7,
    ) -> AsyncIterator[str]:
        resolved_model = model or self.DEFAULT_MODEL
        body = self._build_body(messages, resolved_model, max_tokens, temperature, stream=True)
        accounting: dict[str, Any] = {
            "input_tokens": 0,
            "output_tokens": 0,
            "finish_reason": "stop",
        }
        t0 = perf_counter()
        frames = stream_sse(
            self._client,
            "POST",
            self._endpoint(),
            headers=self._auth_headers(),
            json_body=body,
            provider=self.PROVIDER,
        )
        try:
            # ``aclosing`` releases the HTTP response as soon as the loop
            # exits, including the early ``break`` below, instead of
            # leaving it open until the generator is garbage-collected.
            async with aclosing(frames):
                async for frame in frames:
                    delta, done = self._parse_sse_delta(frame)
                    acct = self._parse_sse_accounting(frame)
                    if acct:
                        accounting.update(acct)
                    if delta:
                        yield delta
                    if done and self.STOP_ON_DONE:
                        # Anthropic: ``message_stop`` ends the message and the
                        # final usage already arrived on ``message_delta``.
                        # Returning here means a proxy that holds the
                        # connection open afterwards cannot turn a finished
                        # answer into a read timeout. OpenAI keeps reading
                        # (see ``STOP_ON_DONE``).
                        break
        except Exception as exc:
            # GeneratorExit is a BaseException, not Exception — a
            # consumer's early break won't fire this branch, which is
            # the right semantics (no metric for a caller-side abort).
            telemetry.emit(
                "llm_call",
                provider=self.PROVIDER,
                model=resolved_model,
                input_tokens=accounting["input_tokens"],
                output_tokens=accounting["output_tokens"],
                finish_reason="error",
                duration_ms=round((perf_counter() - t0) * 1000),
                streaming=True,
                exception=type(exc).__name__,
            )
            raise
        telemetry.emit(
            "llm_call",
            provider=self.PROVIDER,
            model=resolved_model,
            input_tokens=accounting["input_tokens"],
            output_tokens=accounting["output_tokens"],
            finish_reason=accounting["finish_reason"],
            duration_ms=round((perf_counter() - t0) * 1000),
            streaming=True,
        )

    async def respond(
        self,
        messages: list[Message],
        *,
        tools: Sequence[ToolSpec] = (),
        model: str | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.7,
        on_text: Callable[[str], None] | None = None,
        may_call: bool = True,
    ) -> LLMResponse:
        """Answer one turn with ``tools`` offered (``may_call`` false: in text only).

        The text streams to ``on_text`` as it comes; the response carries it
        whole, the tool calls the model asks for (``finish_reason``
        ``"tool_calls"``) and the token counts (see
        :class:`~swatplus_ai.llm.interface.ToolCapableBackend`).
        """
        resolved_model = model or self.DEFAULT_MODEL
        body = self._build_body(
            messages, resolved_model, max_tokens, temperature, stream=True, tools=tools
        )
        if tools and not may_call:
            self._no_tool_calls(body)
        accounting: dict[str, Any] = {
            "input_tokens": 0,
            "output_tokens": 0,
            "finish_reason": "stop",
        }
        turn = _Turn()
        t0 = perf_counter()
        frames = stream_sse(
            self._client,
            "POST",
            self._endpoint(),
            headers=self._auth_headers(),
            json_body=body,
            provider=self.PROVIDER,
        )
        try:
            async with aclosing(frames):
                async for frame in frames:
                    delta, done = self._parse_sse_delta(frame)
                    acct = self._parse_sse_accounting(frame)
                    if acct:
                        accounting.update(acct)
                    self._parse_sse_tool(frame, turn)
                    if delta:
                        turn.text.append(delta)
                        if on_text is not None:
                            on_text(delta)
                    if done and self.STOP_ON_DONE:
                        break
        except Exception as exc:
            telemetry.emit(
                "llm_call",
                provider=self.PROVIDER,
                model=resolved_model,
                input_tokens=accounting["input_tokens"],
                output_tokens=accounting["output_tokens"],
                finish_reason="error",
                duration_ms=round((perf_counter() - t0) * 1000),
                streaming=True,
                exception=type(exc).__name__,
            )
            raise
        calls = turn.tool_calls()
        finish = "tool_calls" if calls else str(accounting["finish_reason"])
        telemetry.emit(
            "llm_call",
            provider=self.PROVIDER,
            model=resolved_model,
            input_tokens=accounting["input_tokens"],
            output_tokens=accounting["output_tokens"],
            finish_reason=finish,
            duration_ms=round((perf_counter() - t0) * 1000),
            streaming=True,
            tool_calls=len(calls),
        )
        return LLMResponse(
            text="".join(turn.text),
            model=resolved_model,
            input_tokens=int(accounting["input_tokens"]),
            output_tokens=int(accounting["output_tokens"]),
            finish_reason=finish,
            tool_calls=calls,
        )


# ----- Anthropic ----------------------------------------------------------------


class _AnthropicProtocol(_BaseBackend):
    """Anthropic Messages API wire protocol, auth-agnostic."""

    DEFAULT_MODEL: ClassVar[str] = "claude-haiku-4-5-20251001"
    PROVIDER: ClassVar[str] = "anthropic"
    API_URL: ClassVar[str] = "https://api.anthropic.com/v1/messages"
    STOP_ON_DONE: ClassVar[bool] = True
    ANTHROPIC_VERSION: ClassVar[str] = "2023-06-01"

    def _endpoint(self) -> str:
        return self.API_URL

    def _build_body(
        self,
        messages: list[Message],
        model: str,
        max_tokens: int,
        temperature: float,
        *,
        stream: bool,
        tools: Sequence[ToolSpec] = (),
    ) -> dict[str, Any]:
        system, rest = split_system(messages)
        body: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "messages": _anthropic_messages(rest),
        }
        if system is not None:
            body["system"] = system
        if stream:
            body["stream"] = True
        if tools:
            body["tools"] = [
                {"name": t.name, "description": t.description, "input_schema": t.parameters}
                for t in tools
            ]
        return body

    def _parse_response(self, data: dict[str, Any]) -> LLMResponse:
        blocks = data.get("content", []) or []
        text = "".join(
            str(block.get("text", ""))
            for block in blocks
            if isinstance(block, dict) and block.get("type") == "text"
        )
        usage = data.get("usage", {}) or {}
        stop = data.get("stop_reason") or "stop"
        return LLMResponse(
            text=text,
            model=str(data.get("model", "")),
            input_tokens=int(usage.get("input_tokens", 0)),
            output_tokens=int(usage.get("output_tokens", 0)),
            finish_reason=_normalize_anthropic_stop(str(stop)),
        )

    def _parse_sse_delta(self, frame: dict[str, Any]) -> tuple[str | None, bool]:
        event = frame.get("event")
        data = frame.get("data", {}) or {}
        if event == "content_block_delta":
            delta = data.get("delta", {}) or {}
            if delta.get("type") == "text_delta":
                text = delta.get("text")
                return (str(text) if text else None, False)
        if event == "message_stop":
            return (None, True)
        return (None, False)

    def _parse_sse_accounting(self, frame: dict[str, Any]) -> dict[str, Any] | None:
        event = frame.get("event")
        data = frame.get("data", {}) or {}
        if event == "message_start":
            message = data.get("message", {}) or {}
            usage = message.get("usage", {}) or {}
            result: dict[str, Any] = {}
            if "input_tokens" in usage:
                result["input_tokens"] = int(usage["input_tokens"])
            if "output_tokens" in usage:
                result["output_tokens"] = int(usage["output_tokens"])
            return result or None
        if event == "message_delta":
            delta = data.get("delta", {}) or {}
            usage = data.get("usage", {}) or {}
            result = {}
            stop = delta.get("stop_reason")
            if stop:
                result["finish_reason"] = _normalize_anthropic_stop(str(stop))
            if "output_tokens" in usage:
                result["output_tokens"] = int(usage["output_tokens"])
            return result or None
        return None

    def _no_tool_calls(self, body: dict[str, Any]) -> None:
        body["tool_choice"] = {"type": "none"}

    def _parse_sse_tool(self, frame: dict[str, Any], turn: _Turn) -> None:
        event = frame.get("event")
        data = frame.get("data", {}) or {}
        if event == "content_block_start":
            block = data.get("content_block", {}) or {}
            if block.get("type") == "tool_use":
                turn.start(data.get("index"), str(block.get("id")), str(block.get("name")))
        elif event == "content_block_delta":
            delta = data.get("delta", {}) or {}
            if delta.get("type") == "input_json_delta":
                turn.add_arguments(data.get("index"), str(delta.get("partial_json") or ""))


def _anthropic_messages(rest: list[Message]) -> list[dict[str, Any]]:
    """Messages API turns: text as plain content, tool calls as ``tool_use`` blocks of
    the assistant turn, tool results as ``tool_result`` blocks of one user turn."""
    turns: list[dict[str, Any]] = []
    for m in rest:
        if m.role == "tool":
            block = {"type": "tool_result", "tool_use_id": m.tool_call_id, "content": m.content}
            last = turns[-1] if turns else None
            if last and last["role"] == "user" and isinstance(last["content"], list):
                last["content"].append(block)
            else:
                turns.append({"role": "user", "content": [block]})
        elif m.tool_calls:
            blocks: list[dict[str, Any]] = (
                [{"type": "text", "text": m.content}] if m.content else []
            )
            blocks += [
                {"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments}
                for c in m.tool_calls
            ]
            turns.append({"role": "assistant", "content": blocks})
        else:
            turns.append({"role": m.role, "content": m.content})
    return turns


def _normalize_anthropic_stop(reason: str) -> str:
    # Anthropic: "end_turn" / "max_tokens" / "stop_sequence" / "tool_use"
    return {
        "end_turn": "stop",
        "stop_sequence": "stop",
        "max_tokens": "length",
        "tool_use": "tool_calls",
    }.get(reason, reason)


class AnthropicBackend(_AnthropicProtocol):
    """Anthropic Messages API backend using an ``x-api-key``-authenticated request."""

    def __init__(self, api_key: str, *, client: httpx.AsyncClient | None = None) -> None:
        # Validate before ``super().__init__`` builds an HTTP client that a
        # failed constructor would leave unclosed.
        if not api_key:
            raise LLMError("AnthropicBackend requires a non-empty api_key")
        super().__init__(client=client)
        self._api_key = api_key

    def _auth_headers(self) -> dict[str, str]:
        return {
            "x-api-key": self._api_key,
            "anthropic-version": self.ANTHROPIC_VERSION,
            "content-type": "application/json",
        }


# ----- OpenAI -------------------------------------------------------------------


class _ResponsesProtocol(_BaseBackend):
    """OpenAI Responses API wire protocol, auth-agnostic (an API key, or the ChatGPT plan).

    The system prompt goes as ``instructions``; text turns as role items;
    tool calls as ``function_call`` items and their results as
    ``function_call_output`` items, both by ``call_id``. The stream ends on
    ``response.completed`` (or ``response.incomplete``), which carries the
    usage; a tool call arrives whole on ``response.output_item.done``.
    """

    DEFAULT_MODEL: ClassVar[str] = "gpt-4o-mini"
    PROVIDER: ClassVar[str] = "openai"
    API_URL: ClassVar[str] = "https://api.openai.com/v1/responses"
    # The usage rides on ``response.completed``, the end marker itself.
    STOP_ON_DONE: ClassVar[bool] = True

    def _endpoint(self) -> str:
        return self.API_URL

    def _build_body(
        self,
        messages: list[Message],
        model: str,
        max_tokens: int,
        temperature: float,
        *,
        stream: bool,
        tools: Sequence[ToolSpec] = (),
    ) -> dict[str, Any]:
        system, rest = split_system(messages)
        body: dict[str, Any] = {
            "model": model,
            "input": _responses_input(rest),
            "max_output_tokens": max_tokens,
            "temperature": temperature,
        }
        if system is not None:
            body["instructions"] = system
        if stream:
            body["stream"] = True
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                    "strict": False,
                }
                for t in tools
            ]
        return body

    def _no_tool_calls(self, body: dict[str, Any]) -> None:
        body["tool_choice"] = "none"

    def _error(self, data: dict[str, Any]) -> LLMError:
        """The error a ``response.failed`` or ``error`` event reports."""
        error = data.get("error") or (data.get("response") or {}).get("error") or {}
        if isinstance(error, dict):
            detail = str(error.get("message") or error.get("code") or "unknown error")
        else:
            detail = str(error)
        return LLMError(f"{self.PROVIDER} answered with an error: {detail}")

    def _parse_response(self, data: dict[str, Any]) -> LLMResponse:
        text: list[str] = []
        turn = _Turn()
        for item in data.get("output", []) or []:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "message":
                for part in item.get("content", []) or []:
                    if isinstance(part, dict) and part.get("type") == "output_text":
                        text.append(str(part.get("text", "")))
            elif item.get("type") == "function_call":
                turn.finish(
                    str(item.get("call_id")),
                    str(item.get("name")),
                    str(item.get("arguments") or ""),
                )
        usage = data.get("usage", {}) or {}
        calls = turn.tool_calls()
        status = str(data.get("status") or "completed")
        finish = "tool_calls" if calls else ("length" if status == "incomplete" else "stop")
        return LLMResponse(
            text="".join(text),
            model=str(data.get("model", "")),
            input_tokens=int(usage.get("input_tokens", 0)),
            output_tokens=int(usage.get("output_tokens", 0)),
            finish_reason=finish,
            tool_calls=calls,
        )

    def _parse_sse_delta(self, frame: dict[str, Any]) -> tuple[str | None, bool]:
        data = frame.get("data", {}) or {}
        kind = frame.get("event") or data.get("type")
        if kind == "response.output_text.delta":
            delta = data.get("delta")
            return (str(delta) if delta else None, False)
        if kind in ("response.completed", "response.incomplete"):
            return (None, True)
        if kind in ("response.failed", "error"):
            raise self._error(data)
        return (None, False)

    def _parse_sse_accounting(self, frame: dict[str, Any]) -> dict[str, Any] | None:
        data = frame.get("data", {}) or {}
        kind = frame.get("event") or data.get("type")
        if kind not in ("response.completed", "response.incomplete"):
            return None
        result: dict[str, Any] = {
            "finish_reason": "stop" if kind == "response.completed" else "length"
        }
        usage = (data.get("response") or {}).get("usage") or {}
        if "input_tokens" in usage:
            result["input_tokens"] = int(usage["input_tokens"])
        if "output_tokens" in usage:
            result["output_tokens"] = int(usage["output_tokens"])
        return result

    def _parse_sse_tool(self, frame: dict[str, Any], turn: _Turn) -> None:
        data = frame.get("data", {}) or {}
        kind = frame.get("event") or data.get("type")
        if kind != "response.output_item.done":
            return
        item = data.get("item", {}) or {}
        if item.get("type") == "function_call":
            turn.finish(
                str(item.get("call_id")),
                str(item.get("name")),
                str(item.get("arguments") or ""),
            )


def _responses_input(rest: list[Message]) -> list[dict[str, Any]]:
    """Responses API input items: role items for text, then each tool call and result."""
    items: list[dict[str, Any]] = []
    for m in rest:
        if m.role == "tool":
            items.append(
                {"type": "function_call_output", "call_id": m.tool_call_id, "output": m.content}
            )
            continue
        if m.content or not m.tool_calls:
            role = "developer" if m.role == "system" else m.role
            items.append({"role": role, "content": m.content})
        for c in m.tool_calls:
            items.append(
                {
                    "type": "function_call",
                    "call_id": c.id,
                    "name": c.name,
                    "arguments": json.dumps(c.arguments),
                }
            )
    return items


class OpenAIBackend(_ResponsesProtocol):
    """OpenAI Responses API backend using ``Authorization: Bearer <key>``."""

    def __init__(self, api_key: str, *, client: httpx.AsyncClient | None = None) -> None:
        # Validate before ``super().__init__`` builds an HTTP client that a
        # failed constructor would leave unclosed.
        if not api_key:
            raise LLMError("OpenAIBackend requires a non-empty api_key")
        super().__init__(client=client)
        self._api_key = api_key

    def _auth_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "content-type": "application/json",
        }
