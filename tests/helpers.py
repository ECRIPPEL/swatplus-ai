"""Findings for the tests: what a host's finding looks like to the assistant."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict

from swatplus_ai.findings import Severity


class Finding(BaseModel):
    """A finding with the fields the assistant reads (:class:`~swatplus_ai.findings.FindingLike`).

    Built like SWAT+ Studio's own (``id``, ``severity``, ``location``,
    ``evidence``, ``rule_ref``, ``message``, ``references``, ``sources``).
    """

    model_config = ConfigDict(frozen=True)

    id: str
    severity: Severity
    location: str | None
    evidence: dict[str, Any]
    rule_ref: str
    message: str
    references: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()
