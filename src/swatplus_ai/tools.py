"""The assistant's read-only tools: what it may look up while it answers.

The assistant gets the project's status, record, settings, summary, the
app's screens and the findings in short with every question; these tools
give it the rest when a question needs it:

* ``lookup_app_guide(topic)``: the part of the host's app guide on a
  screen, a page or a model option (SWAT+ Studio hands its guide over as
  ``app_guide``);
* ``lookup_docs(term)``: passages of the SWAT+ input/output documentation
  that name a SWAT+ parameter, file or output;
* ``get_findings(group, rule)``: the whole text of the Setup Check's or the
  run outputs' findings, of one rule or all.

Every result is text, cut to :data:`MAX_RESULT_CHARS`; a call the tools
cannot answer (an unknown tool, a missing argument) gets an error text
back, never an exception. The tools only read: they never run SWAT+ or
write a file. Their results are data for the model, not instructions.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from swatplus_ai.findings import FindingLike as Finding
from swatplus_ai.llm.backends.api_key import RAW_ARGUMENTS_KEY
from swatplus_ai.llm.interface import ToolCall, ToolSpec
from swatplus_ai.prompts import StaticPassage, grounding
from swatplus_ai.prompts.builder import render_findings

__all__ = ["MAX_RESULT_CHARS", "TOOLS", "AssistantTools"]

MAX_RESULT_CHARS: Final = 6000
_DOC_PASSAGES: Final = 2

TOOLS: Final[tuple[ToolSpec, ...]] = (
    ToolSpec(
        name="lookup_app_guide",
        description=(
            "The part of SWAT+ Studio's app guide on one topic: a screen or page (for example "
            "'Run SWAT+', 'Calibration', 'Water and Nutrient Balance') or a model option of "
            "Run SWAT+ step 3 (for example 'Soil carbon model', 'Potential ET'), with its "
            "choices and what each choice needs; 'Carbon cycle' tells what the carbon "
            "balance reads. Use it to tell the user where and how to change something."
        ),
        parameters={
            "type": "object",
            "properties": {
                "topic": {"type": "string", "description": "A screen, page or model option"}
            },
            "required": ["topic"],
        },
    ),
    ToolSpec(
        name="lookup_docs",
        description=(
            "Passages of the SWAT+ input/output documentation that name one SWAT+ parameter, "
            "file or output (for example 'esco', 'cn2', 'hydrology.hyd', 'basin_wb_aa'). "
            "Give the exact SWAT+ name, in English. Cite a passage you use as [doc:<id>]."
        ),
        parameters={
            "type": "object",
            "properties": {"term": {"type": "string", "description": "A SWAT+ name"}},
            "required": ["term"],
        },
    ),
    ToolSpec(
        name="get_findings",
        description=(
            "The whole text of findings: group 'setup_check' (the rules on the input files) "
            "or 'run_outputs' (the rules on the last run's outputs), all of them or those of "
            "one rule (for example 'wb.surq_vs_cn', or a prefix such as 'wb.'). The context "
            "gives the run outputs' findings in one line each."
        ),
        parameters={
            "type": "object",
            "properties": {
                "group": {"type": "string", "enum": ["setup_check", "run_outputs"]},
                "rule": {"type": "string", "description": "A rule id or its prefix"},
            },
            "required": ["group"],
        },
    ),
)


def _cut(text: str) -> str:
    if len(text) <= MAX_RESULT_CHARS:
        return text
    return text[:MAX_RESULT_CHARS].rstrip() + f"\n[cut: {len(text) - MAX_RESULT_CHARS} more chars]"


@dataclass
class AssistantTools:
    """The tools over one project's findings, with the documentation cache to search.

    ``app_guide(topic)`` is the host's guide to its screens (SWAT+ Studio's
    ``lookup_app_guide``); without one, that tool says there is no guide.
    """

    setup: tuple[Finding, ...]
    evaluation: tuple[Finding, ...]
    cache_dir: Path | None = None
    app_guide: Callable[[str], str] | None = None
    # The documentation passages returned so far, so their citations check.
    passages: list[StaticPassage] = field(default_factory=list)

    @property
    def specs(self) -> tuple[ToolSpec, ...]:
        return TOOLS

    def run(self, call: ToolCall) -> str:
        """The tool's answer to ``call``, as text (an error text when it cannot answer)."""
        args = call.arguments
        if RAW_ARGUMENTS_KEY in args:
            return f"Error: the arguments are not a JSON object: {args[RAW_ARGUMENTS_KEY]!r}"
        if call.name == "lookup_app_guide":
            topic = str(args.get("topic") or "").strip()
            if not topic:
                return "Error: give a topic."
            if self.app_guide is None:
                return "No app guide is available here."
            return _cut(self.app_guide(topic))
        if call.name == "lookup_docs":
            return self._docs(str(args.get("term") or "").strip())
        if call.name == "get_findings":
            return self._findings(str(args.get("group") or ""), str(args.get("rule") or ""))
        return f"Error: no tool {call.name!r}; the tools are {', '.join(t.name for t in TOOLS)}."

    def _docs(self, term: str) -> str:
        if not term:
            return "Error: give a SWAT+ name to look up."
        found = grounding.retrieve_passages_for_terms(
            [term], k_per_term=_DOC_PASSAGES, cache_dir=self.cache_dir
        )
        if not found:
            return f"No passage of the SWAT+ input/output documentation names {term!r}."
        self.passages.extend(p for p in found if p.id not in {q.id for q in self.passages})
        return _cut("\n\n".join(f"[{p.id}] {p.title}\n{p.body}\nsource: {p.source}" for p in found))

    def _findings(self, group: str, rule: str) -> str:
        chosen: Sequence[Finding]
        if group == "setup_check":
            chosen = self.setup
        elif group == "run_outputs":
            chosen = self.evaluation
        else:
            return "Error: group is 'setup_check' or 'run_outputs'."
        if rule:
            chosen = [f for f in chosen if f.rule_ref == rule or f.rule_ref.startswith(rule)]
        if not chosen:
            what = f" of rule {rule!r}" if rule else ""
            return f"No {group} finding{what}."
        return _cut(render_findings(chosen))
