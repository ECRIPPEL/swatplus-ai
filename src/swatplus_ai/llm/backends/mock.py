"""In-process deterministic backend for tests and offline dev.

``MockBackend`` never hits the network — it returns a canned reply (or a
per-call scripted sequence of replies) and echoes the last user message
when no script is configured. Use it in unit tests that exercise
prompt-assembler / module code without binding to a real provider.

A scripted reply may be an :class:`~swatplus_ai.llm.interface.LLMResponse`
instead of a string, to script a turn that asks for tools: ``respond``
returns it as it is (``complete`` and ``stream`` use its text).
``tools_seen`` keeps the tools offered on each ``respond`` call.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Sequence
from time import perf_counter
from typing import ClassVar

import swatplus_ai.events as telemetry
from swatplus_ai.llm.interface import LLMResponse, Message, ToolSpec


class MockBackend:
    """Deterministic :class:`~swatplus_ai.llm.interface.LLMBackend` for tests.

    Parameters
    ----------
    replies:
        Optional sequence of canned replies (strings, or responses that
        ask for tools), consumed in order on each ``complete``/``stream``/
        ``respond`` call. When exhausted (or not
        provided), the backend falls back to echoing the last user
        message, prefixed with ``"[mock] "``.
    model:
        Name reported in :attr:`LLMResponse.model`.
    chunk_size:
        Number of characters per streamed delta. Keeps streaming tests
        realistic without coupling to any real provider's chunking.
    """

    PROVIDER: ClassVar[str] = "mock"
    DEFAULT_MODEL: ClassVar[str] = "mock-model"

    def __init__(
        self,
        replies: Sequence[str | LLMResponse] | None = None,
        *,
        model: str = DEFAULT_MODEL,
        chunk_size: int = 8,
    ) -> None:
        self._replies: list[str | LLMResponse] = list(replies) if replies else []
        self._call_index = 0
        self._model = model
        self._chunk_size = chunk_size
        self.tools_seen: list[tuple[ToolSpec, ...]] = []

    def _next_scripted(self, messages: list[Message]) -> str | LLMResponse:
        if self._call_index < len(self._replies):
            reply = self._replies[self._call_index]
            self._call_index += 1
            return reply
        return self._echo(messages)

    def _next_reply(self, messages: list[Message]) -> str:
        reply = self._next_scripted(messages)
        return reply.text if isinstance(reply, LLMResponse) else reply

    def _echo(self, messages: list[Message]) -> str:
        last_user = next(
            (m.content for m in reversed(messages) if m.role == "user"),
            "",
        )
        # Echo the question only: prompts add sections (passages, a length
        # instruction) after a blank line.
        return f"[mock] {last_user.split(chr(10) * 2, 1)[0]}"

    async def complete(
        self,
        messages: list[Message],
        *,
        model: str | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.7,
    ) -> LLMResponse:
        resolved_model = model or self._model
        t0 = perf_counter()
        try:
            reply = self._next_reply(messages)
            response = LLMResponse(
                text=reply,
                model=resolved_model,
                input_tokens=sum(len(m.content) for m in messages),
                output_tokens=len(reply),
                finish_reason="stop",
            )
        except Exception as exc:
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
        # Same ``llm_call`` accounting as :meth:`complete`, with
        # ``streaming=True``, so a mock-backed run leaves the same trail in
        # the session log as a real one. A consumer that stops early
        # (``GeneratorExit``) records nothing, matching the real backends.
        resolved_model = model or self._model
        t0 = perf_counter()
        try:
            reply = self._next_reply(messages)
            for i in range(0, len(reply), self._chunk_size):
                yield reply[i : i + self._chunk_size]
        except Exception as exc:
            telemetry.emit(
                "llm_call",
                provider=self.PROVIDER,
                model=resolved_model,
                input_tokens=0,
                output_tokens=0,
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
            input_tokens=sum(len(m.content) for m in messages),
            output_tokens=len(reply),
            finish_reason="stop",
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
        """The next scripted reply: a response as scripted, or a text answer.

        With ``may_call`` false the tools are recorded as none offered.
        """
        self.tools_seen.append(tuple(tools) if may_call else ())
        reply = self._next_scripted(messages)
        if isinstance(reply, LLMResponse):
            response = reply
        else:
            response = LLMResponse(
                text=reply,
                model=model or self._model,
                input_tokens=sum(len(m.content) for m in messages),
                output_tokens=len(reply),
                finish_reason="stop",
            )
        if on_text is not None:
            for i in range(0, len(response.text), self._chunk_size):
                on_text(response.text[i : i + self._chunk_size])
        telemetry.emit(
            "llm_call",
            provider=self.PROVIDER,
            model=response.model,
            input_tokens=response.input_tokens,
            output_tokens=response.output_tokens,
            finish_reason=response.finish_reason,
            duration_ms=0,
            streaming=True,
            tool_calls=len(response.tool_calls),
        )
        return response
