"""A conversation with the assistant about one SWAT+ project.

A :class:`ChatSession` holds what every turn needs: the project summary,
the findings (the Setup Check's and the run outputs'), the LLM backend
and the conversation so far. The host gives the rest through its
:class:`ChatContext`, read again for each question: the project's status,
record and settings, the app's screens, the SWAT+ names a question uses
and the guide to its screens (SWAT+ Studio's
``swatplus_studio.assistant.context.StudioContext``). Each question gets
the I/O-docs passages on those names
(:func:`~swatplus_ai.prompts.grounding.retrieve_passages_for_context`),
sent with that question only, so the stored history stays plain text. A
backend that answers with tools may look up the rest
(:mod:`swatplus_ai.tools`), up to :data:`SHALLOW_TOOL_CALLS` calls an
answer; the calls and their results go to the transcript, not to the
history the next questions carry. Replies are checked like the setup
report: a ``[doc:<id>]`` handle the model was not shown is reported as
unknown.

Transcripts are JSON lines in a folder the host chooses (:class:`ChatStore`;
SWAT+ Studio keeps them in the project), one record per message, so a
conversation can be resumed.
"""

from __future__ import annotations

import asyncio
import json
import secrets
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Protocol, cast

from swatplus_ai import events
from swatplus_ai.findings import FindingLike
from swatplus_ai.llm.interface import LLMBackend, LLMError, Message, ToolCapableBackend
from swatplus_ai.prompts import (
    FormattedResponse,
    ProjectSummary,
    build_chat_messages,
    collect_handles,
    format_module1_response,
    grounding,
)
from swatplus_ai.tools import AssistantTools

MAX_HISTORY_MESSAGES: Final = 20
"""Prior messages sent with each question (ten exchanges). Older ones stay in the transcript."""

BRIEF_INSTRUCTION: Final = "(Answer in at most two sentences.)"
"""Appended to a question asked with ``brief=True`` (the UI's compact assistant bar)."""

SHALLOW_TOOL_CALLS: Final = 2
"""Tool calls a shallow answer may make; then it answers with what it found."""

ANSWER_TIMEOUT_S: Final = 240.0
"""How long one answer may take, its tool calls included."""

_REPEATED = "Error: this call was made already in this answer; answer with what you found."
_USED_UP = "Error: the tool calls of this answer are used up; answer with what you found."
_NO_TEXT = (
    "I could not finish this answer with the lookups I may make. "
    "Ask again, or ask a narrower question."
)


class ChatContext(Protocol):
    """What the host writes for each question (SWAT+ Studio reads its project for it)."""

    def documentation_terms(self, question: str) -> Sequence[str]:
        """The SWAT+ names in ``question`` to look up in the documentation."""
        ...

    def status(
        self, findings: Sequence[FindingLike], evaluation: Sequence[FindingLike]
    ) -> str | None:
        """What blocks or weakens the work on the project, as text."""
        ...

    def settings(self) -> str | None:
        """The project's settings on the app's screens, as text."""
        ...

    def record(self) -> str | None:
        """The project's record (what happened to it), as JSON text."""
        ...

    def app_screens(self) -> str:
        """The app's screens, as text."""
        ...

    def screen_name(self, key: str | None) -> str | None:
        """The name of the screen ``key`` a question was asked on; None for an unknown key."""
        ...

    def app_guide(self, topic: str) -> str:
        """The part of the app guide on ``topic`` (a screen, a page, a model option)."""
        ...


class NoContext:
    """A context with nothing in it: for a conversation without a host (and tests)."""

    def documentation_terms(self, question: str) -> Sequence[str]:
        return ()

    def status(
        self, findings: Sequence[FindingLike], evaluation: Sequence[FindingLike]
    ) -> str | None:
        return None

    def settings(self) -> str | None:
        return None

    def record(self) -> str | None:
        return None

    def app_screens(self) -> str:
        return ""

    def screen_name(self, key: str | None) -> str | None:
        return None

    def app_guide(self, topic: str) -> str:
        return "No app guide is available here."


async def send_messages(
    backend: LLMBackend,
    messages: list[Message],
    *,
    stream: bool,
    on_delta: Callable[[str], None] | None,
    model: str | None,
) -> str:
    """Send ``messages`` to ``backend`` and return the full reply text."""
    if stream:
        chunks: list[str] = []
        async for delta in backend.stream(messages, model=model):
            chunks.append(delta)
            if on_delta is not None:
                on_delta(delta)
        return "".join(chunks)
    llm_response = await backend.complete(messages, model=model)
    return llm_response.text


class ChatStore:
    """The JSON-lines transcript of one chat, appended one message at a time."""

    def __init__(self, path: Path) -> None:
        self.path = path

    @property
    def session_id(self) -> str:
        return self.path.stem

    @classmethod
    def new(cls, chats_dir: Path) -> ChatStore:
        """A store for a new chat; the file is created by the first message."""
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        return cls(chats_dir / f"chat-{stamp}-{secrets.token_hex(2)}.jsonl")

    @classmethod
    def find(cls, chats_dir: Path, session: str) -> ChatStore:
        """The saved chat ``session``: its id, or ``"last"`` for the newest one."""
        if session == "last":
            saved = sorted(chats_dir.glob("chat-*.jsonl"))
            if not saved:
                raise FileNotFoundError(f"no saved chat in {chats_dir}")
            return cls(saved[-1])
        path = chats_dir / f"{session.removesuffix('.jsonl')}.jsonl"
        if not path.is_file():
            raise FileNotFoundError(f"no saved chat {session!r} in {chats_dir}")
        return cls(path)

    def load(self) -> list[Message]:
        if not self.path.is_file():
            return []
        lines = self.path.read_text(encoding="utf-8").splitlines()
        records = [json.loads(line) for line in lines if line.strip()]
        # Tool calls are kept for the record; the conversation is the
        # questions and the answers.
        return [
            Message(role=r["role"], content=r["content"])
            for r in records
            if r.get("role") in ("user", "assistant")
        ]

    def append(self, message: Message) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "time": datetime.now(UTC).isoformat(timespec="seconds"),
            "role": message.role,
            "content": message.content,
        }
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    def append_tool_call(self, call: dict[str, Any]) -> None:
        """Keep one tool call of an answer: its tool, arguments and result."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        record = {"time": datetime.now(UTC).isoformat(timespec="seconds"), "role": "tool", **call}
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")


@dataclass
class ChatSession:
    """One conversation about a project, its context written by the host."""

    summary: ProjectSummary
    findings: tuple[FindingLike, ...]
    backend: LLMBackend
    evaluation: tuple[FindingLike, ...] = ()
    context: ChatContext = field(default_factory=NoContext)
    store: ChatStore | None = None
    history: list[Message] = field(default_factory=list)
    model: str | None = None
    # Where the documentation corpus is cached (the host's choice; the
    # assistant's own folder when None).
    retrieval_cache_dir: Path | None = None
    # The tool calls of the last answer (tool, arguments, result), for its record.
    last_tool_calls: list[dict[str, Any]] = field(default_factory=list)

    @property
    def session_id(self) -> str | None:
        """The transcript's id, or ``None`` when the chat is not saved."""
        return None if self.store is None else self.store.session_id

    async def ask(
        self,
        question: str,
        *,
        stream: bool = False,
        on_delta: Callable[[str], None] | None = None,
        brief: bool = False,
        screen: str | None = None,
    ) -> FormattedResponse:
        """Answer ``question`` and add the exchange to the history (and the transcript).

        ``brief`` asks for a short answer and ``screen`` is the key of the
        screen it was asked on (the context names it); the history keeps
        the plain question. A backend failure propagates and leaves the
        history unchanged.
        """
        cache_dir = self.retrieval_cache_dir
        context = self.context
        # The documentation on the SWAT+ names the question uses; the rest
        # (the findings' files, a parameter) the assistant looks up.
        terms = list(context.documentation_terms(question))
        passages = grounding.retrieve_passages_for_context(terms, cache_dir=cache_dir)
        tools = AssistantTools(
            self.findings, self.evaluation, cache_dir=cache_dir, app_guide=context.app_guide
        )
        with_tools = isinstance(self.backend, ToolCapableBackend)
        messages = build_chat_messages(
            self.findings,
            self.summary,
            self.history[-MAX_HISTORY_MESSAGES:],
            f"{question}\n\n{BRIEF_INSTRUCTION}" if brief else question,
            passages,
            evaluation=self.evaluation,
            screen=context.screen_name(screen),
            app_screens=context.app_screens(),
            # Read again each time: the host's screens may have changed them,
            # and a run or a calibration block may have ended since.
            settings=context.settings(),
            record=context.record(),
            status=context.status(self.findings, self.evaluation),
            tool_budget=SHALLOW_TOOL_CALLS if with_tools else 0,
        )
        calls: list[dict[str, Any]] = []
        if with_tools:
            try:
                async with asyncio.timeout(ANSWER_TIMEOUT_S):
                    raw = await self._answer_with_tools(
                        messages, tools, calls, on_delta if stream else None
                    )
            except TimeoutError as exc:
                raise LLMError(f"the answer took longer than {ANSWER_TIMEOUT_S:.0f} s") from exc
        else:
            raw = await send_messages(
                self.backend, messages, stream=stream, on_delta=on_delta, model=self.model
            )
        self.last_tool_calls = calls
        handles = collect_handles((*self.findings, *self.evaluation), [*passages, *tools.passages])
        response = format_module1_response(raw, handles)
        question_message = Message(role="user", content=question)
        answer_message = Message(role="assistant", content=raw)
        self.history += [question_message, answer_message]
        if self.store is not None:
            self.store.append(question_message)
            for call in calls:
                self.store.append_tool_call(call)
            self.store.append(answer_message)
        return response

    async def _answer_with_tools(
        self,
        messages: list[Message],
        tools: AssistantTools,
        calls: list[dict[str, Any]],
        on_text: Callable[[str], None] | None,
    ) -> str:
        """Answer, looking up what the context gives in short: up to
        :data:`SHALLOW_TOOL_CALLS` calls, then an answer in text.

        A call made twice ends the lookups; the last turn may not call tools,
        so the user always gets an answer. Each call goes to ``calls``.
        """
        backend = cast(ToolCapableBackend, self.backend)
        conversation = list(messages)
        texts: list[str] = []
        seen: set[str] = set()
        used = 0
        while True:
            may_call = used < SHALLOW_TOOL_CALLS
            if texts and on_text is not None:
                on_text("\n\n")  # the next turn's text, after the one shown
            answer = await backend.respond(
                conversation,
                tools=tools.specs,
                model=self.model,
                on_text=on_text,
                may_call=may_call,
            )
            if answer.text.strip():
                texts.append(answer.text.strip())
            if not answer.tool_calls or not may_call:
                break
            conversation.append(
                Message(role="assistant", content=answer.text, tool_calls=answer.tool_calls)
            )
            for call in answer.tool_calls:
                key = f"{call.name}:{json.dumps(call.arguments, sort_keys=True)}"
                if key in seen:
                    result, used = _REPEATED, SHALLOW_TOOL_CALLS
                elif used >= SHALLOW_TOOL_CALLS:
                    result = _USED_UP
                else:
                    result = tools.run(call)
                    used += 1
                    seen.add(key)
                    events.emit("llm_tool_call_chosen", tool_name=call.name, level="shallow")
                calls.append({"tool": call.name, "arguments": call.arguments, "result": result})
                conversation.append(Message(role="tool", tool_call_id=call.id, content=result))
        if not texts:
            if on_text is not None:
                on_text(_NO_TEXT)
            return _NO_TEXT
        return "\n\n".join(texts)


__all__ = [
    "ANSWER_TIMEOUT_S",
    "BRIEF_INSTRUCTION",
    "MAX_HISTORY_MESSAGES",
    "SHALLOW_TOOL_CALLS",
    "ChatContext",
    "ChatSession",
    "ChatStore",
    "NoContext",
    "send_messages",
]
