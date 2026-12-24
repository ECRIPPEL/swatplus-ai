"""Module 1 prompt assembler.

Pure functions that turn a set of deterministic findings (any
:class:`~swatplus_ai.findings.FindingLike`),
a :class:`ProjectSummary`, and zero-or-more :class:`StaticPassage`
snippets into a two-message conversation (``system`` + ``user``) suitable
for any backend that speaks the
:class:`swatplus_ai.llm.interface.Message` contract.

The system prompt body lives in ``module1_system.md`` next to this
module. It is versioned data, not code: edit the markdown to change
tone or add ground rules; edit this file only to change the *shape* of
the rendering (what blocks exist, in what order, with what placeholders).
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from importlib.resources import files
from typing import Final

from pydantic import BaseModel, ConfigDict

from swatplus_ai.findings import INTERNAL_ERROR_KEY, Severity
from swatplus_ai.findings import FindingLike as Finding
from swatplus_ai.llm.interface import Message

_TEMPLATE_RESOURCE = "module1_system.md"
_MODULE2_TEMPLATE_RESOURCE = "module2_system.md"
_MODULE3_TEMPLATE_RESOURCE = "module3_system.md"
_CHAT_TEMPLATE_RESOURCE = "chat_system.md"
_FINDING_DETAIL_RESOURCE = "setup_finding_detail.md"

_SEVERITY_ORDER: tuple[Severity, ...] = ("error", "warning", "info")
# The evidence of a finding detailed alone, as JSON; a longer one is cut here.
EVIDENCE_CHARS: Final = 2000

_USER_OPENING = (
    "Based on the structured findings and project summary above, please "
    "provide a diagnostic report: (1) summarize the project, (2) list "
    "errors with suggested fixes, (3) list warnings with context, "
    "(4) note any setup concerns not captured by the rules."
)

_MODULE2_USER_OPENING = (
    "Based on the structured findings and project summary above, please "
    "provide a calibration report: (1) say where the calibration stands and "
    "what needs action first, (2) for each finished iteration, explain the "
    "Morris ranking and which criteria rejected the runs, (3) comment on how "
    "the ranges narrowed and which parameters the accepted runs constrained "
    "or left open, (4) say whether the results support moving on to the "
    "next iteration or to the validation, and what to check if not."
)

_MODULE3_USER_OPENING = (
    "Based on the structured findings and project summary above, please "
    "provide an evaluation report: (1) summarize the simulated water "
    "balance, (2) assess the fit at each gauge, daily and monthly, "
    "(3) explain what the shortfalls point to, (4) say whether the run "
    "looks ready for calibration and which processes it should target."
)


class ProjectSummary(BaseModel):
    """Condensed, LLM-friendly view of a parsed SWAT+ project.

    A parsed project carries hundreds of fields across dozens of nested
    models; dropping the whole thing into a prompt would blow through
    context windows and bury the signal. This summary keeps only the
    headline numbers the LLM actually needs to orient itself: the same
    numbers a modeler would read off QSWAT+ before opening the TxtInOut
    folder. The host fills it (SWAT+ Studio's
    ``swatplus_studio.assistant.summary.summarize_project``).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    sim_start_year: int | None = None
    sim_end_year: int | None = None
    warmup_years: int | None = None
    n_hrus: int | None = None
    n_channels: int | None = None
    n_aquifers: int | None = None
    n_subbasins: int | None = None
    pet_method: int | None = None
    basin_area_km2: float | None = None


class StaticPassage(BaseModel):
    """One static documentation snippet handed to the prompt builder.

    Passages come from the retrieval layer (converted in
    :mod:`swatplus_ai.prompts.grounding`) or are inlined by hand, e.g.
    in tests. This model defines the contract only; no retrieval logic
    is implemented here.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    title: str
    body: str
    source: str


def _load_template(resource: str = _TEMPLATE_RESOURCE) -> str:
    """Read a markdown template shipped alongside this module."""
    return files("swatplus_ai.prompts").joinpath(resource).read_text(encoding="utf-8")


def _render_project_summary(summary: ProjectSummary) -> str:
    lines = []
    for field, value in summary.model_dump().items():
        pretty = "unknown" if value is None else str(value)
        lines.append(f"- {field}: {pretty}")
    return "\n".join(lines)


# What the LLM reads for a rule whose check raised: the exception text
# stays in the CLI and the log.
_INTERNAL_ERROR_MESSAGE = (
    "SWAT+ Studio could not evaluate this rule (an internal error of the tool); "
    "its result is unknown and says nothing about the project."
)


def _render_findings(findings: Sequence[Finding], *, level: int = 3, evidence: bool = False) -> str:
    if not findings:
        return "No findings emitted by the rule engine."
    hashes = "#" * level
    groups: dict[Severity, list[Finding]] = {sev: [] for sev in _SEVERITY_ORDER}
    for f in findings:
        groups[f.severity].append(f)
    blocks: list[str] = []
    for sev in _SEVERITY_ORDER:
        # Group by rule; the sort is stable, so a rule's findings keep
        # their emission order. Headings name the rule (``rule_ref``),
        # not the per-finding id, so each rule reads as one group.
        for f in sorted(groups[sev], key=lambda finding: finding.rule_ref):
            refs = ", ".join(f.references) if f.references else "none"
            loc = f.location if f.location is not None else "none"
            message = _INTERNAL_ERROR_MESSAGE if f.evidence.get(INTERNAL_ERROR_KEY) else f.message
            block = (
                f"{hashes} {sev}: {f.rule_ref}\n"
                f"- location: {loc}\n"
                f"- message: {message}\n"
                f"- references: {refs}"
            )
            if f.sources:
                # Upstream links (changelog, Fortran source): plain URLs the
                # model may pass on, never ``[doc:...]`` citation handles.
                block += f"\n- sources: {', '.join(f.sources)}"
            shown = _render_evidence(f) if evidence else None
            if shown is not None:
                block += f"\n- evidence: {shown}"
            blocks.append(block)
    return "\n\n".join(blocks)


# The screens the assistant bar is on (the UI sends the key), as the
# chat's question names them.
def _render_evidence(finding: Finding) -> str | None:
    """The finding's evidence as compact JSON (cut at :data:`EVIDENCE_CHARS`), or None."""
    values = {k: v for k, v in finding.evidence.items() if k != INTERNAL_ERROR_KEY}
    if not values:
        return None
    text = json.dumps(values, default=str, ensure_ascii=False, sort_keys=True)
    if len(text) > EVIDENCE_CHARS:
        text = text[:EVIDENCE_CHARS] + " (cut)"
    return text


def _count_findings(findings: Sequence[Finding]) -> str:
    counts = {sev: sum(f.severity == sev for f in findings) for sev in _SEVERITY_ORDER}
    return ", ".join(f"{counts[sev]} {sev}" for sev in _SEVERITY_ORDER)


def render_findings(findings: Sequence[Finding]) -> str:
    """Findings in full (message, location, references, sources), grouped by severity."""
    return _render_findings(findings, level=3)


# A run output finding in the chat's context: its first sentence, cut to this.
_SHORT_FINDING_CHARS = 240


def _first_sentence(text: str) -> str:
    """The message's first sentence (cut), for a finding given in one line."""
    flat = " ".join(text.split())
    end = flat.find(". ", 40)
    first = flat if end < 0 else flat[: end + 1]
    return first if len(first) <= _SHORT_FINDING_CHARS else first[: _SHORT_FINDING_CHARS - 1] + "…"


def _finding_line(f: Finding, *, whole: bool) -> str:
    message = _INTERNAL_ERROR_MESSAGE if f.evidence.get(INTERNAL_ERROR_KEY) else f.message
    where = f" ({f.location})" if f.location else ""
    refs = f" [refs: {', '.join(f.references)}]" if f.references else ""
    text = " ".join(message.split()) if whole else _first_sentence(message)
    return f"- {f.severity}: {f.rule_ref}{where}: {text}{refs}"


def _render_chat_findings(setup: Sequence[Finding], evaluation: Sequence[Finding]) -> str:
    """The chat's findings in two groups, as the screens show (or do not show) them.

    The Setup Check's errors and warnings come whole (the screen lists
    them); its info notes and the findings on the run's outputs in one
    line each, whole through the ``get_findings`` tool.
    """

    def ordered(findings: Sequence[Finding]) -> list[Finding]:
        rank = {sev: i for i, sev in enumerate(_SEVERITY_ORDER)}
        return sorted(findings, key=lambda f: (rank[f.severity], f.rule_ref))

    setup_lines = [_finding_line(f, whole=f.severity != "info") for f in ordered(setup)]
    output_lines = [_finding_line(f, whole=False) for f in ordered(evaluation)]
    return (
        f"### Setup Check findings ({_count_findings(setup)})\n\n"
        "The rules on the project's input files, from its last Setup Check. The "
        "Setup Check screen lists these errors and warnings, one entry per "
        "finding as counted here; it does not list the info notes.\n\n"
        + ("\n".join(setup_lines) or "None.")
        + f"\n\n### Run output findings ({_count_findings(evaluation)})\n\n"
        "The rules on the outputs of the project's last run (water balance, "
        "nutrients, fit at the gauges). No screen lists them: the Evaluation "
        "screen shows the balances and the fit, not these findings. One line "
        "each here; get_findings gives their whole text and numbers. None when "
        "the project has no run outputs.\n\n" + ("\n".join(output_lines) or "None.")
    )


def _render_static_passages(passages: Sequence[StaticPassage] | None) -> str:
    if not passages:
        return "None provided."
    blocks: list[str] = []
    for p in passages:
        blocks.append(f"## [{p.id}] {p.title}\n{p.body}\nsource: {p.source}")
    return "\n\n".join(blocks)


def build_module1_prompt(
    findings: Sequence[Finding],
    project_summary: ProjectSummary,
    static_passages: Sequence[StaticPassage] | None = None,
) -> list[Message]:
    """Build the full Module 1 prompt as a 2-message conversation.

    Returns ``[Message(role="system", content=<rendered template>),
    Message(role="user", content=<opening question>)]``. The caller
    is responsible for dispatching the list to an
    :class:`~swatplus_ai.llm.interface.LLMBackend`.
    """
    return _build(_TEMPLATE_RESOURCE, _USER_OPENING, findings, project_summary, static_passages)


def build_finding_detail_prompt(
    finding: Finding,
    project_summary: ProjectSummary,
    static_passages: Sequence[StaticPassage] | None = None,
) -> list[Message]:
    """The Setup Check's "detail this error / warning" question for one finding.

    A fixed question: the UI sends only the finding, never free text.
    """
    kind = "error" if finding.severity == "error" else "warning"
    opening = f"Detail this {kind} of the setup check for my project."
    return _build(
        _FINDING_DETAIL_RESOURCE,
        opening,
        [finding],
        project_summary,
        static_passages,
        evidence=True,
    )


def build_module2_prompt(
    findings: Sequence[Finding],
    project_summary: ProjectSummary,
    static_passages: Sequence[StaticPassage] | None = None,
) -> list[Message]:
    """Build the Module 2 (calibration) prompt, shaped like :func:`build_module1_prompt`."""
    return _build(
        _MODULE2_TEMPLATE_RESOURCE,
        _MODULE2_USER_OPENING,
        findings,
        project_summary,
        static_passages,
    )


def build_module3_prompt(
    findings: Sequence[Finding],
    project_summary: ProjectSummary,
    static_passages: Sequence[StaticPassage] | None = None,
) -> list[Message]:
    """Build the Module 3 (evaluation) prompt, shaped like :func:`build_module1_prompt`."""
    return _build(
        _MODULE3_TEMPLATE_RESOURCE,
        _MODULE3_USER_OPENING,
        findings,
        project_summary,
        static_passages,
    )


def build_chat_messages(
    findings: Sequence[Finding],
    project_summary: ProjectSummary,
    history: Sequence[Message],
    question: str,
    static_passages: Sequence[StaticPassage] | None = None,
    *,
    evaluation: Sequence[Finding] = (),
    screen: str | None = None,
    settings: str | None = None,
    record: str | None = None,
    status: str | None = None,
    tool_budget: int = 0,
    app_screens: str = "",
) -> list[Message]:
    """Messages for one chat turn: the system prompt, the prior turns, then ``question``.

    The system prompt carries the context in levels: the project's
    ``status`` first, then the project: its ``record``, its ``settings``
    and its summary; then the findings (the Setup Check's ``findings`` and
    the run outputs' ``evaluation``, in their own groups) and the app's
    screens (``app_screens``). The host writes these texts (SWAT+ Studio's
    ``swatplus_studio.assistant``). The ``screen`` the question was asked on
    (its name, "Calibration") and the documentation passages travel in the
    last user message only, so ``history`` stays the plain questions and
    answers.
    """
    system = (
        _load_template(_CHAT_TEMPLATE_RESOURCE)
        .replace("{{PROJECT_STATUS}}", status or "Not worked out for this conversation.")
        .replace(
            "{{TOOL_BUDGET}}",
            f"You may call tools at most {tool_budget} times for this answer."
            if tool_budget
            else "None are offered for this answer.",
        )
        .replace("{{APP_SCREENS}}", app_screens or "Not given for this conversation.")
        .replace("{{PROJECT_SETTINGS}}", settings or "Not read for this conversation.")
        .replace(
            "{{PROJECT_RECORD}}",
            f"```json\n{record}\n```" if record else "The project has no record yet.",
        )
        .replace("{{PROJECT_SUMMARY}}", _render_project_summary(project_summary))
        .replace("{{FINDINGS}}", _render_chat_findings(findings, evaluation))
    )
    where = f"## Screen\n\nAsked on the {screen} screen.\n\n" if screen else ""
    docs = (
        "## SWAT+ documentation on the names in this question\n\n"
        f"{_render_static_passages(static_passages)}"
        if static_passages
        else ""
    )
    turn = f"{question}\n\n{where}{docs}".rstrip()
    return [
        Message(role="system", content=system),
        *history,
        Message(role="user", content=turn),
    ]


def _build(
    resource: str,
    opening: str,
    findings: Sequence[Finding],
    project_summary: ProjectSummary,
    static_passages: Sequence[StaticPassage] | None,
    *,
    evidence: bool = False,
) -> list[Message]:
    template = _load_template(resource)
    system = (
        template.replace("{{PROJECT_SUMMARY}}", _render_project_summary(project_summary))
        .replace("{{FINDINGS}}", _render_findings(findings, evidence=evidence))
        .replace("{{STATIC_PASSAGES}}", _render_static_passages(static_passages))
    )
    return [
        Message(role="system", content=system),
        Message(role="user", content=opening),
    ]


__all__ = [
    "ProjectSummary",
    "StaticPassage",
    "build_chat_messages",
    "build_finding_detail_prompt",
    "build_module1_prompt",
    "build_module2_prompt",
    "build_module3_prompt",
    "render_findings",
]
