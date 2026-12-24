"""What the assistant reports as it works, for the host to record.

The harness keeps no log of its own: :func:`emit` hands each event (an
LLM call, its tokens and duration...) to the listeners the host added
with :func:`add_listener` (SWAT+ Studio writes them to its telemetry). A
listener that fails is ignored; with no listener an event goes nowhere.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

Listener = Callable[[str, dict[str, Any]], None]

_LISTENERS: list[Listener] = []
_log = logging.getLogger(__name__)


def add_listener(listener: Listener) -> None:
    """Have ``listener(event_type, fields)`` called for every event (once, however often added)."""
    if listener not in _LISTENERS:
        _LISTENERS.append(listener)


def remove_listener(listener: Listener) -> None:
    """Stop calling ``listener``; nothing happens when it was not added."""
    if listener in _LISTENERS:
        _LISTENERS.remove(listener)


def emit(event_type: str, **fields: Any) -> None:
    """Hand one event to every listener."""
    for listener in list(_LISTENERS):
        try:
            listener(event_type, fields)
        except Exception:  # recording an event must never stop the assistant
            _log.warning("an event listener failed on %s", event_type, exc_info=True)


__all__ = ["Listener", "add_listener", "emit", "remove_listener"]
