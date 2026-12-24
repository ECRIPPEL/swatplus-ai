"""The assistant's read-only tools and the shallow answer that may call them."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from swatplus_ai import chat
from swatplus_ai.chat import SHALLOW_TOOL_CALLS, ChatSession, ChatStore
from swatplus_ai.llm.backends.api_key import RAW_ARGUMENTS_KEY
from swatplus_ai.llm.backends.mock import MockBackend
from swatplus_ai.llm.interface import LLMResponse, Message, ToolCall
from swatplus_ai.prompts import ProjectSummary, StaticPassage, grounding
from swatplus_ai.tools import TOOLS, AssistantTools
from tests.helpers import Finding

PASSAGE = StaticPassage(
    id="io:hydrology.hyd:esco", title="esco", body="Soil evaporation compensation.", source="io"
)


def _finding(rule: str, severity: str, message: str) -> Finding:
    return Finding(
        id=f"{rule}#1", severity=severity, location="outputs.basin_wb_aa", evidence={},  # type: ignore[arg-type]
        rule_ref=rule, message=message,
    )  # fmt: skip


SETUP = (_finding("hru.can_max_uniform", "warning", "All 295 HRUs share can_max."),)
OUTPUTS = (
    _finding("wb.surq_vs_cn", "warning", "Surface runoff is 2.51 times the CN reference."),
    _finding("instream.phosphorus", "info", "A net phosphorus gain of 52.1 %."),
)


@pytest.fixture
def docs(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    asked: list[list[str]] = []

    def found(terms: list[str], **_: Any) -> tuple[StaticPassage, ...]:
        asked.append(list(terms))
        return (PASSAGE,) if terms == ["esco"] else ()

    monkeypatch.setattr(grounding, "retrieve_passages_for_terms", found)
    monkeypatch.setattr(grounding, "retrieve_passages_for_context", lambda terms, **_: ())
    return asked


def _guide(topic: str) -> str:
    """A host's guide to its screens (SWAT+ Studio hands its own over)."""
    return f"{topic}: Run SWAT+, step 3. Choices: 1: Static, 2: Century."


def _call(name: str, **arguments: Any) -> ToolCall:
    return ToolCall(id=f"call_{name}", name=name, arguments=arguments)


def _asks(*calls: ToolCall) -> LLMResponse:
    return LLMResponse(
        text="", model="mock", input_tokens=1, output_tokens=1, finish_reason="tool_calls",
        tool_calls=calls,
    )  # fmt: skip


# --- the tools -------------------------------------------------------------------------------


def test_the_tools_answer_from_the_app_guide_the_docs_and_the_findings(
    docs: list[list[str]],
) -> None:
    tools = AssistantTools(SETUP, OUTPUTS, app_guide=_guide)
    guide = tools.run(_call("lookup_app_guide", topic="Soil carbon model"))
    assert "Run SWAT+, step 3" in guide and "2: Century" in guide
    assert "esco" in tools.run(_call("lookup_docs", term="esco"))
    assert tools.passages == [PASSAGE], "kept, so a citation of it checks"
    assert "names 'cn9'" in tools.run(_call("lookup_docs", term="cn9"))
    one = tools.run(_call("get_findings", group="run_outputs", rule="wb."))
    assert "2.51 times" in one and "phosphorus" not in one
    assert "All 295 HRUs" in tools.run(_call("get_findings", group="setup_check"))


def test_a_call_the_tools_cannot_answer_gets_an_error_text() -> None:
    tools = AssistantTools(SETUP, OUTPUTS)
    assert tools.run(_call("run_swat")).startswith("Error: no tool 'run_swat'")
    assert tools.run(_call("get_findings", group="all")).startswith("Error: group is")
    raw = ToolCall(id="c", name="lookup_docs", arguments={RAW_ARGUMENTS_KEY: "{bad"})
    assert tools.run(raw).startswith("Error: the arguments are not a JSON object")
    assert [t.name for t in TOOLS] == ["lookup_app_guide", "lookup_docs", "get_findings"]


# --- the shallow answer ----------------------------------------------------------------------


def _session(backend: MockBackend, store: ChatStore | None = None) -> ChatSession:
    return ChatSession(
        summary=ProjectSummary(n_hrus=295),
        findings=SETUP,
        evaluation=OUTPUTS,
        backend=backend,
        store=store,
        retrieval_cache_dir=Path("unused"),
    )


async def test_a_lookup_then_the_answer(docs: list[list[str]], tmp_path: Path) -> None:
    backend = MockBackend(
        replies=[
            _asks(_call("lookup_docs", term="esco")),
            "esco compensates soil evaporation [doc:io:hydrology.hyd:esco].",
        ]
    )
    store = ChatStore.new(tmp_path)
    session = _session(backend, store)
    streamed: list[str] = []
    answer = await session.ask("o que é esco?", stream=True, on_delta=streamed.append)
    assert answer.unknown_citations == (), "the looked-up passage counts as shown"
    assert [c["tool"] for c in session.last_tool_calls] == ["lookup_docs"]
    assert "Soil evaporation" in session.last_tool_calls[0]["result"]
    assert "".join(streamed).startswith("esco compensates")
    # The next question carries the question and the answer, not the lookup.
    assert [m.role for m in session.history] == ["user", "assistant"]
    assert [m.content for m in store.load()] == [m.content for m in session.history]
    assert '"role": "tool"' in store.path.read_text(encoding="utf-8"), "the transcript keeps it"


async def test_the_calls_stop_at_the_budget_then_the_answer_is_in_text(
    docs: list[list[str]],
) -> None:
    lookups = [
        _asks(_call("lookup_app_guide", topic=f"topic {i}")) for i in range(SHALLOW_TOOL_CALLS)
    ]
    backend = MockBackend(replies=[*lookups, "Here is what I found."])
    session = _session(backend)
    answer = await session.ask("where do I change the PET method?")
    assert len(session.last_tool_calls) == SHALLOW_TOOL_CALLS
    assert len(backend.tools_seen) == SHALLOW_TOOL_CALLS + 1
    assert backend.tools_seen[-1] == (), "the last turn may not call tools"
    assert answer.text == "Here is what I found."


async def test_a_call_made_twice_ends_the_lookups(docs: list[list[str]]) -> None:
    same = _call("get_findings", group="run_outputs")
    backend = MockBackend(replies=[_asks(same), _asks(same), "Answered."])
    session = _session(backend)
    answer = await session.ask("what do the outputs say?")
    results = [c["result"] for c in session.last_tool_calls]
    assert results[1] == chat._REPEATED
    assert backend.tools_seen[-1] == () and answer.text == "Answered."


async def test_an_answer_without_text_says_so(docs: list[list[str]]) -> None:
    backend = MockBackend(replies=[_asks(_call("lookup_docs", term="esco")), ""])
    answer = await _session(backend).ask("o que é esco?")
    assert answer.text == chat._NO_TEXT


def test_history_messages_are_plain_turns() -> None:
    with pytest.raises(ValueError):
        Message(role="tool", content="x")
