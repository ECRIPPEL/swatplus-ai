"""Tests for the chat session and its transcript store (``swatplus_ai.chat``)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from swatplus_ai.chat import MAX_HISTORY_MESSAGES, ChatSession, ChatStore
from swatplus_ai.llm.backends.mock import MockBackend
from swatplus_ai.llm.interface import LLMError, Message
from swatplus_ai.prompts import ProjectSummary, StaticPassage, build_chat_messages, grounding
from tests.helpers import Finding

PASSAGE = StaticPassage(
    id="io:print.prt:nyskip",
    title="nyskip",
    body="Number of years to skip before printing output.",
    source="https://swatplus.gitbook.io/io-docs",
)


class _Recording(MockBackend):
    """Mock backend that keeps every message list it was sent."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.seen: list[list[Message]] = []

    async def respond(self, messages: list[Message], **kwargs: Any) -> Any:
        self.seen.append(list(messages))
        return await super().respond(messages, **kwargs)


class _Failing(MockBackend):
    async def respond(self, messages: list[Message], **kwargs: Any) -> Any:
        raise LLMError("provider down")


@pytest.fixture
def one_passage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(grounding, "retrieve_passages_for_context", lambda terms, **_: (PASSAGE,))


def _session(backend: MockBackend, store: ChatStore | None = None) -> ChatSession:
    return ChatSession(
        summary=ProjectSummary(n_channels=3),
        findings=(),
        backend=backend,
        store=store,
        retrieval_cache_dir=Path("unused"),
    )


# --- store ---------------------------------------------------------------------------


def test_store_round_trip_and_lookup(tmp_path: Path) -> None:
    store = ChatStore.new(tmp_path)
    assert store.session_id.startswith("chat-")
    assert store.load() == []
    store.append(Message(role="user", content="Wie viel? ¿cuánto?"))
    store.append(Message(role="assistant", content="42"))
    assert [m.content for m in store.load()] == ["Wie viel? ¿cuánto?", "42"]
    record = json.loads(store.path.read_text(encoding="utf-8").splitlines()[0])
    assert set(record) == {"time", "role", "content"}
    assert ChatStore.find(tmp_path, "last").path == store.path
    assert ChatStore.find(tmp_path, store.session_id).path == store.path
    with pytest.raises(FileNotFoundError, match="no saved chat"):
        ChatStore.find(tmp_path, "chat-nope")
    with pytest.raises(FileNotFoundError, match="no saved chat"):
        ChatStore.find(tmp_path / "empty", "last")


# --- messages ------------------------------------------------------------------------


def test_chat_messages_keep_passages_on_the_current_question_only() -> None:
    history = [Message(role="user", content="q1"), Message(role="assistant", content="a1")]
    system, *middle, last = build_chat_messages(
        (), ProjectSummary(n_hrus=7), history, "q2", [PASSAGE]
    )
    assert system.role == "system"
    assert system.content.startswith("# SWAT+ Project Assistant")
    assert "{{" not in system.content
    assert "- n_hrus: 7" in system.content
    assert middle == history
    assert last.role == "user"
    assert last.content.startswith("q2\n\n## SWAT+ documentation on the names in this question")
    assert "[io:print.prt:nyskip] nyskip" in last.content


def _finding(rule: str, severity: str) -> Finding:
    return Finding(
        id=f"{rule}:x",
        severity=severity,  # type: ignore[arg-type]
        location=None,
        evidence={},
        rule_ref=rule,
        message=f"{rule} says so",
    )


def test_chat_findings_keep_the_setup_check_and_the_run_outputs_apart() -> None:
    # 1.0: the chat listed both groups as one, so on the Setup Check screen
    # (3 warnings) it spoke of 11 warnings and 4 notes.
    setup = (_finding("setup.a", "warning"), _finding("setup.b", "warning"))
    outputs = (_finding("instream.nitrogen", "info"), _finding("wb.surq_vs_cn", "warning"))
    system, last = build_chat_messages(
        setup, ProjectSummary(), [], "how many warnings?", evaluation=outputs, screen="Setup Check"
    )
    text = system.content
    head_setup = text.index("### Setup Check findings (0 error, 2 warning, 0 info)")
    head_outputs = text.index("### Run output findings (0 error, 1 warning, 1 info)")
    assert head_setup < text.index("- warning: setup.a: setup.a says so") < head_outputs
    assert head_outputs < text.index("- info: instream.nitrogen: instream.nitrogen says so")
    assert last.content.startswith("how many warnings?\n\n## Screen\n\nAsked on the Setup Check")


def test_an_unknown_screen_is_left_out() -> None:
    # The host names the screen from its key; an unknown key names none.
    _, last = build_chat_messages((), ProjectSummary(), [], "q", screen=None)
    assert "## Screen" not in last.content


# --- session -------------------------------------------------------------------------


async def test_ask_answers_records_and_checks_citations(one_passage: None, tmp_path: Path) -> None:
    del one_passage
    store = ChatStore.new(tmp_path)
    backend = _Recording(replies=["See [doc:io:print.prt:nyskip] and [doc:io:made:up]."])
    session = _session(backend, store)
    response = await session.ask("What does nyskip do?")
    assert response.unknown_citations == ("io:made:up",)
    assert [m.role for m in session.history] == ["user", "assistant"]
    assert session.history[0].content == "What does nyskip do?"
    assert [m.content for m in store.load()] == [m.content for m in session.history]


async def test_only_the_last_messages_are_sent(one_passage: None) -> None:
    del one_passage
    backend = _Recording()
    session = _session(backend)
    session.history = [
        Message(role="user" if i % 2 == 0 else "assistant", content=f"m{i}") for i in range(30)
    ]
    await session.ask("latest?")
    sent = backend.seen[0]
    assert len(sent) == MAX_HISTORY_MESSAGES + 2  # system + window + question
    assert sent[1].content == "m10"
    assert len(session.history) == 32


async def test_a_backend_failure_leaves_the_history_unchanged(
    one_passage: None, tmp_path: Path
) -> None:
    del one_passage
    store = ChatStore.new(tmp_path)
    session = _session(_Failing(), store)
    with pytest.raises(LLMError):
        await session.ask("anything")
    assert session.history == []
    assert not store.path.exists()
