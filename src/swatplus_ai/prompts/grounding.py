"""Retrieval-grounded Module 1 prompt composition.

This module is the single seam between the deterministic prompt
assembler (:mod:`swatplus_ai.prompts.builder`) and the retrieval layer
(:mod:`swatplus_ai.retrieval`). It turns a sequence of :class:`Finding`
objects into the set of :class:`StaticPassage` snippets the Module 1
prompt ships alongside them, so the LLM sees deterministic facts *plus*
I/O-spec excerpts and the formatter can validate ``[doc:<id>]``
citations against the exact set the model actually received.

Design notes:

* The retriever is injectable so unit tests pass a fake without
  touching the retrieval package or the network. The signature
  ``(query, k)`` is a subset of the real
  :func:`swatplus_ai.retrieval.retrieve` signature. When no retriever
  is injected, the real one is used with ``cache_dir`` (the analysed
  project's ``swatplus_studio_v1/app/cache/retrieval`` in a ``check`` run).
* Query strategy V1 is intentionally coarse: one retrieval call per
  distinct rule id (findings of the same rule share the topic, so a
  rule that fires on 300 HRUs costs one query, not 300), ``k=3`` per
  call, dedup handles globally, cap the total at ``max_passages=12``.
  Refining the query (rule-specific templates, expansion, filtering by
  ``file``) waits for evidence from real projects; anything else is
  premature tuning.
* Degrades gracefully on every known failure mode of :func:`retrieve`:
  exception per call, empty tuple, empty findings. The ``check`` CLI
  must never crash because retrieval did: a rule whose retrieval fails
  contributes no passages, and with none at all the prompt is the
  un-grounded one. This module is the only degrade layer for retrieval;
  SWAT+ Studio's ``run_setup_check`` adds none.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

from swatplus_ai.findings import INTERNAL_ERROR_KEY
from swatplus_ai.findings import FindingLike as Finding
from swatplus_ai.llm.interface import Message
from swatplus_ai.prompts.builder import (
    ProjectSummary,
    StaticPassage,
    build_finding_detail_prompt,
    build_module1_prompt,
    build_module2_prompt,
    build_module3_prompt,
)
from swatplus_ai.retrieval import RetrievedPassage, retrieve

_LOG = logging.getLogger(__name__)

DEFAULT_K_PER_FINDING = 3
DEFAULT_MAX_PASSAGES = 12
DEFAULT_K_PER_QUESTION = 5
DEFAULT_K_PER_TERM = 2
DEFAULT_MAX_CALIBRATION_PASSAGES = 16
_MAX_MESSAGES_PER_QUERY = 3


class Retriever(Protocol):
    """Structural type for the retrieval callable grounding depends on.

    Matches the positional-or-keyword ``(query, k)`` prefix of
    :func:`swatplus_ai.retrieval.retrieve`; integration tests pass a
    ``lambda q, k=3: retrieve(q, k=k, cache_dir=<tmp>)`` or simply the
    ``cache_dir`` argument of the grounding functions.
    """

    def __call__(
        self,
        query: str,
        k: int = ...,
    ) -> tuple[RetrievedPassage, ...]: ...


def retrieve_passages_for_findings(
    findings: Sequence[Finding],
    *,
    k: int = DEFAULT_K_PER_FINDING,
    max_passages: int = DEFAULT_MAX_PASSAGES,
    retriever: Retriever | None = None,
    cache_dir: Path | None = None,
) -> tuple[StaticPassage, ...]:
    """Retrieve I/O-spec passages for every rule that fired, dedup, cap.

    Findings are grouped by rule id and each group costs one retrieval
    call with ``k`` hits; the hits serve every finding of that rule.
    Passages with the same :attr:`RetrievedPassage.handle` are deduped
    across rules (highest BM25 score wins so downstream ranking stays
    honest); the global total is capped at ``max_passages`` by score to
    keep the prompt's ``Static reference passages`` block bounded
    regardless of basin scale.

    ``cache_dir`` is forwarded to the real
    :func:`~swatplus_ai.retrieval.retrieve` when ``retriever`` is
    ``None``; an injected ``retriever`` owns its own cache and
    ``cache_dir`` is ignored.

    Exceptions from the retriever are logged and swallowed per rule:
    a network blip or a corrupt cache must not kill the surrounding
    ``check`` run. Empty findings returns ``()`` without invoking the
    retriever at all.
    """
    if not findings:
        return ()

    search = retriever if retriever is not None else _default_retriever(cache_dir)
    best: dict[str, RetrievedPassage] = {}
    for rule_id, rule_findings in _group_by_rule(findings).items():
        query = _rule_query(rule_id, rule_findings)
        if not query.strip():
            continue
        try:
            hits = search(query, k=k)
        except Exception as exc:
            _LOG.warning(
                "retrieval failed for rule %s: %s: %s",
                rule_id,
                type(exc).__name__,
                exc,
            )
            continue
        for passage in hits:
            prev = best.get(passage.handle)
            if prev is None or passage.score > prev.score:
                best[passage.handle] = passage

    ranked = sorted(best.values(), key=lambda p: p.score, reverse=True)
    capped = ranked[:max_passages]
    return tuple(_to_static_passage(p) for p in capped)


def build_grounded_module1_prompt(
    findings: Sequence[Finding],
    project_summary: ProjectSummary,
    *,
    k: int = DEFAULT_K_PER_FINDING,
    max_passages: int = DEFAULT_MAX_PASSAGES,
    retriever: Retriever | None = None,
    cache_dir: Path | None = None,
) -> tuple[list[Message], tuple[StaticPassage, ...]]:
    """Compose the retrieval step and the prompt assembler into one call.

    Returns ``(messages, passages)``. The caller hands ``messages``
    straight to an :class:`~swatplus_ai.llm.interface.LLMBackend` and
    feeds ``passages`` into
    :func:`swatplus_ai.prompts.formatter.collect_handles` alongside
    ``findings`` so the reply validator sees the same handle set the
    model was shown. ``retriever`` and ``cache_dir`` are forwarded to
    :func:`retrieve_passages_for_findings`.
    """
    passages = retrieve_passages_for_findings(
        findings,
        k=k,
        max_passages=max_passages,
        retriever=retriever,
        cache_dir=cache_dir,
    )
    messages = build_module1_prompt(list(findings), project_summary, list(passages))
    return messages, passages


def build_grounded_finding_detail_prompt(
    finding: Finding,
    project_summary: ProjectSummary,
    *,
    retriever: Retriever | None = None,
    cache_dir: Path | None = None,
) -> tuple[list[Message], tuple[StaticPassage, ...]]:
    """The "detail this finding" prompt, with the I/O docs passages for its rule."""
    passages = retrieve_passages_for_findings([finding], retriever=retriever, cache_dir=cache_dir)
    return build_finding_detail_prompt(finding, project_summary, list(passages)), passages


def build_grounded_module3_prompt(
    findings: Sequence[Finding],
    project_summary: ProjectSummary,
    *,
    k: int = DEFAULT_K_PER_FINDING,
    max_passages: int = DEFAULT_MAX_PASSAGES,
    retriever: Retriever | None = None,
    cache_dir: Path | None = None,
) -> tuple[list[Message], tuple[StaticPassage, ...]]:
    """:func:`build_grounded_module1_prompt` with the Module 3 (evaluation) template."""
    passages = retrieve_passages_for_findings(
        findings,
        k=k,
        max_passages=max_passages,
        retriever=retriever,
        cache_dir=cache_dir,
    )
    messages = build_module3_prompt(list(findings), project_summary, list(passages))
    return messages, passages


def retrieve_passages_for_terms(
    terms: Sequence[str],
    *,
    k_per_term: int = DEFAULT_K_PER_TERM,
    retriever: Retriever | None = None,
    cache_dir: Path | None = None,
) -> tuple[StaticPassage, ...]:
    """I/O-docs passages on named things, such as the calibrated parameters.

    Each term is one query; of its hits only those whose text names the
    term count, at most ``k_per_term``. Every term's best passage comes
    before any second one, so a long list of terms is covered first by
    breadth. A retriever failure is logged and that term yields nothing.
    """
    search = retriever if retriever is not None else _default_retriever(cache_dir)
    ranked: list[list[RetrievedPassage]] = []
    for term in dict.fromkeys(t.strip() for t in terms if t.strip()):
        try:
            hits = search(term, k=k_per_term + 2)
        except Exception as exc:
            _LOG.warning("retrieval failed for %s: %s: %s", term, type(exc).__name__, exc)
            continue
        named = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(term)}(?![A-Za-z0-9_])", re.IGNORECASE)
        ranked.append([h for h in hits if named.search(h.text)][:k_per_term])
    passages: dict[str, StaticPassage] = {}
    for rank in range(k_per_term):  # every term's first hit, then every term's second...
        for named_hits in ranked:
            if rank < len(named_hits):
                static = _to_static_passage(named_hits[rank])
                passages.setdefault(static.id, static)
    return tuple(passages.values())


def build_grounded_module2_prompt(
    findings: Sequence[Finding],
    project_summary: ProjectSummary,
    *,
    terms: Sequence[str] = (),
    k: int = DEFAULT_K_PER_FINDING,
    k_per_term: int = DEFAULT_K_PER_TERM,
    max_passages: int = DEFAULT_MAX_CALIBRATION_PASSAGES,
    retriever: Retriever | None = None,
    cache_dir: Path | None = None,
) -> tuple[list[Message], tuple[StaticPassage, ...]]:
    """The Module 2 (calibration) prompt, grounded in passages on its parameters.

    ``terms`` are the calibrated parameters' names, searched with
    :func:`retrieve_passages_for_terms`, so the I/O docs on what the
    parameters do reach the prompt. The ``cal.*`` findings are reports of
    the run (counts and ranges) and query nothing; other findings that run
    at this stage (setup rules such as ``hru.can_max_uniform``) query as in
    Module 1, and their passages come first. The total is capped at
    ``max_passages``.
    """
    others = [f for f in findings if not f.rule_ref.startswith("cal.")]
    by_finding = retrieve_passages_for_findings(
        others, k=k, max_passages=max_passages, retriever=retriever, cache_dir=cache_dir
    )
    by_term = retrieve_passages_for_terms(
        terms, k_per_term=k_per_term, retriever=retriever, cache_dir=cache_dir
    )
    passages: dict[str, StaticPassage] = {}
    for passage in (*by_finding, *by_term):
        passages.setdefault(passage.id, passage)
    capped = tuple(list(passages.values())[:max_passages])
    messages = build_module2_prompt(list(findings), project_summary, list(capped))
    return messages, capped


def retrieve_passages_for_question(
    question: str,
    *,
    k: int = DEFAULT_K_PER_QUESTION,
    retriever: Retriever | None = None,
    cache_dir: Path | None = None,
) -> tuple[StaticPassage, ...]:
    """I/O-docs passages for one free-text question (a chat turn).

    The question itself is the BM25 query. A retriever failure is logged
    and yields no passages, as for the findings: the turn still gets an
    answer, grounded in the findings and the summary only.
    """
    if not question.strip():
        return ()
    search = retriever if retriever is not None else _default_retriever(cache_dir)
    try:
        hits = search(question, k=k)
    except Exception as exc:
        _LOG.warning("retrieval failed for a chat question: %s: %s", type(exc).__name__, exc)
        return ()
    return tuple(_to_static_passage(p) for p in hits)


def retrieve_passages_for_context(
    terms: Sequence[str],
    *,
    max_passages: int = DEFAULT_K_PER_QUESTION,
    retriever: Retriever | None = None,
    cache_dir: Path | None = None,
) -> tuple[StaticPassage, ...]:
    """I/O-docs passages for a chat turn: those that name the context's SWAT+ names.

    ``terms`` come most relevant first (see
    the host, SWAT+ Studio's ``documentation_terms``); each
    gives at most one passage, and only one whose text names it, so a
    question with nothing to look up gets no passages rather than
    unrelated ones.
    """
    found = retrieve_passages_for_terms(
        terms, k_per_term=1, retriever=retriever, cache_dir=cache_dir
    )
    return found[:max_passages]


def _default_retriever(cache_dir: Path | None) -> Retriever:
    def _search(query: str, k: int = DEFAULT_K_PER_FINDING) -> tuple[RetrievedPassage, ...]:
        return retrieve(query, k=k, cache_dir=cache_dir)

    return _search


def _group_by_rule(findings: Sequence[Finding]) -> dict[str, list[Finding]]:
    # dicts keep insertion order, so rules are queried in the order their
    # first finding appears.
    # A rule that could not run has nothing in the docs to look up.
    groups: dict[str, list[Finding]] = {}
    for finding in findings:
        if finding.evidence.get(INTERNAL_ERROR_KEY):
            continue
        groups.setdefault(finding.rule_ref, []).append(finding)
    return groups


def _rule_query(rule_id: str, findings: Sequence[Finding]) -> str:
    # Rule id (e.g. "setup.files_present") carries the topic; messages
    # carry the specific facts ("Required file missing: time.sim").
    # Concatenating both gives BM25 enough signal without the noise of
    # evidence dicts or Python-side identifiers that a modeler wouldn't
    # grep the docs for. A rule that fires many times usually repeats
    # one pattern, so the first few distinct messages are enough.
    messages = list(dict.fromkeys(f.message for f in findings))
    return " ".join([rule_id, *messages[:_MAX_MESSAGES_PER_QUERY]])


def _to_static_passage(passage: RetrievedPassage) -> StaticPassage:
    meta = passage.metadata
    # Prefer the markdown section title when the chunker captured one;
    # fall back to the SWAT+ filename the chunk came from; last resort
    # is the handle itself so the block always has a non-empty title.
    title_candidate = meta.get("section") or meta.get("file") or passage.handle
    # Strip the ``doc:`` marker prefix: the formatter treats ``doc:`` as
    # citation syntax (``[doc:<id>]``), so the ``<id>`` stored on the
    # passage must be the bare form. The ``io:`` source segment stays
    # intact: it names the corpus a passage came from.
    handle_id = passage.handle.removeprefix("doc:")
    return StaticPassage(
        id=handle_id,
        title=str(title_candidate),
        body=passage.text,
        source=passage.source_ref,
    )


__all__ = [
    "DEFAULT_K_PER_FINDING",
    "DEFAULT_MAX_PASSAGES",
    "Retriever",
    "build_grounded_module1_prompt",
    "build_grounded_module2_prompt",
    "build_grounded_module3_prompt",
    "retrieve_passages_for_context",
    "retrieve_passages_for_findings",
    "retrieve_passages_for_question",
    "retrieve_passages_for_terms",
]
