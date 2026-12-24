"""What the assistant reads of a finding: the host's findings fit :class:`FindingLike`.

SWAT+ Studio's checks produce findings (a rule that fired, where, with its
evidence); the assistant only reads them, so it declares the fields it
needs instead of importing the Studio's class. The two constants are the
ones the Studio's findings use (a test of the Studio keeps them equal).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final, Literal, Protocol

Severity = Literal["info", "warning", "error"]

# The evidence key a finding carries when its rule could not be evaluated.
INTERNAL_ERROR_KEY: Final = "internal_error"

# What a reference handle ([doc:<handle>]) may be made of.
REFERENCE_HANDLE_PATTERN: Final = r"[A-Za-z0-9_.\-:]+"


class FindingLike(Protocol):
    """One finding as the assistant reads it."""

    @property
    def severity(self) -> Severity: ...

    @property
    def rule_ref(self) -> str: ...

    @property
    def message(self) -> str: ...

    @property
    def location(self) -> str | None: ...

    @property
    def evidence(self) -> Mapping[str, Any]: ...

    @property
    def references(self) -> Sequence[str]: ...

    @property
    def sources(self) -> Sequence[str]: ...


__all__ = ["INTERNAL_ERROR_KEY", "REFERENCE_HANDLE_PATTERN", "FindingLike", "Severity"]
