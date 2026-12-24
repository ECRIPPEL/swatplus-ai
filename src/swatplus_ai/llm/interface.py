"""Provider-agnostic contracts for LLM backends.

Modules never talk to a specific provider — they consume :class:`LLMBackend`
and receive :class:`LLMResponse` objects. Adding another auth scheme or a
local model later means implementing one more class, nothing else.

Tools: a :class:`ToolCapableBackend` answers a turn with
:meth:`~ToolCapableBackend.respond`, given :class:`ToolSpec` definitions;
the answer may ask for :class:`ToolCall` s instead of (or besides) text.
The caller runs them and sends each result back as a ``tool`` message
(``tool_call_id`` naming the call) after the ``assistant`` message that
asked for it (``tool_calls``). Each backend translates these to its
provider's format.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Sequence
from typing import Any, Literal, Protocol, Self, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator

Role = Literal["system", "user", "assistant", "tool"]


class ToolSpec(BaseModel):
    """A tool the model may call: its name, what it does, and its arguments' JSON schema."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    description: str
    parameters: dict[str, Any]  # a JSON schema of type "object"


class ToolCall(BaseModel):
    """One call the model asked for: an id to answer it by, the tool and its arguments."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class Message(BaseModel):
    """One turn in an LLM conversation.

    An ``assistant`` message may carry the ``tool_calls`` it asked for; a
    ``tool`` message carries one call's result in ``content``, with the
    call's id in ``tool_call_id``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    role: Role
    content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None

    @model_validator(mode="after")
    def _tool_fields(self) -> Self:
        if self.role == "tool" and not self.tool_call_id:
            raise ValueError("a tool message names the call it answers (tool_call_id)")
        if self.role != "tool" and self.tool_call_id is not None:
            raise ValueError("only a tool message answers a call (tool_call_id)")
        if self.tool_calls and self.role != "assistant":
            raise ValueError("only an assistant message asks for tool calls")
        return self


class LLMResponse(BaseModel):
    """Complete (non-streaming) LLM response plus accounting metadata."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str
    model: str
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    finish_reason: str = Field(
        description=(
            "Provider-normalized stop reason: 'stop' (natural end), 'length' "
            "(max_tokens hit), 'tool_calls' (the model asks for tools), "
            "'content_filter', or 'error'."
        )
    )
    tool_calls: tuple[ToolCall, ...] = ()


class LLMError(Exception):
    """Base class for every LLM-backend error. Safe for modules to catch."""


class AuthError(LLMError):
    """Credentials missing, invalid, or revoked."""


class RateLimitError(LLMError):
    """Provider returned HTTP 429 or an equivalent throttling signal."""


@runtime_checkable
class LLMBackend(Protocol):
    """Minimum interface every provider backend implements.

    Implementations must be safe to call concurrently from multiple tasks
    (each call carries its own state; no mutable instance data beyond the
    HTTP client and credentials).
    """

    async def complete(
        self,
        messages: list[Message],
        *,
        model: str | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.7,
    ) -> LLMResponse:
        """Return a fully-materialized response for ``messages``."""
        ...

    def stream(
        self,
        messages: list[Message],
        *,
        model: str | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.7,
    ) -> AsyncIterator[str]:
        """Yield incremental text deltas as the provider streams tokens.

        The iterator terminates when the provider signals end-of-message. On
        error (auth, rate-limit, transport) the iterator raises the matching
        :class:`LLMError` subclass at the point the error is observed.
        """
        ...


@runtime_checkable
class ToolCapableBackend(Protocol):
    """A backend that answers a turn with tools: text, tool calls, or both."""

    async def respond(
        self,
        messages: list[Message],
        *,
        tools: Sequence[ToolSpec] = (),
        model: str | None = None,
        max_tokens: int = 1024,
        on_text: Callable[[str], None] | None = None,
        may_call: bool = True,
    ) -> LLMResponse:
        """Answer ``messages``, streaming any text to ``on_text`` as it comes.

        The response carries the text, the ``tool_calls`` the model asked
        for (``finish_reason`` ``"tool_calls"``) and the token counts. With
        ``may_call`` false the tools stay defined (earlier calls in
        ``messages`` refer to them) but the model must answer in text.
        Errors raise the matching :class:`LLMError`, as :meth:`LLMBackend.stream`.
        """
        ...


def split_system(messages: list[Message]) -> tuple[str | None, list[Message]]:
    """Split a leading system message out of ``messages``.

    Anthropic's Messages API takes the system prompt as a top-level field
    rather than as a role in the message list; OpenAI folds it into messages
    directly. Backends use this helper to normalize the difference.
    """
    if messages and messages[0].role == "system":
        return messages[0].content, messages[1:]
    return None, messages
