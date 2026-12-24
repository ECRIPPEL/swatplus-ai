"""Suite-wide isolation: no real network, cwd, home dir or OS keyring.

These autouse guards apply to every test:

* ``_isolated_cwd``: each test runs with its ``tmp_path`` as the working
  directory, so nothing is written where pytest was launched from.
* ``_block_real_network``: the real httpx transports are replaced with a
  stub that fails the test (``httpx.MockTransport`` keeps working).
* ``isolated_home``: the home directory and ``LOCALAPPDATA`` are a
  per-test empty folder, so no test reads or writes the real
  ``%LOCALAPPDATA%/SWATplus-ai``.
* ``memory_token_store``: :func:`swatplus_ai.llm.credentials.default_store`
  returns a fresh :class:`MemoryTokenStore`; request it by name for a
  handle on that store.
* ``no_listeners``: each test starts with no event listener.

Opt-in fixtures:

* ``no_real_retrieval``: short-circuits the grounding layer's retrieval.
* ``primed_cache``: a retrieval cache directory pre-populated with the
  committed I/O docs excerpt, so :func:`swatplus_ai.retrieval.retrieve`
  runs BM25 for real without fetching anything.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any, NoReturn

import httpx
import pytest

from swatplus_ai import events
from swatplus_ai.llm.tokens import MemoryTokenStore
from swatplus_ai.prompts.builder import StaticPassage
from swatplus_ai.retrieval.sources.io_docs import IO_DOCS_URL

_IO_DOCS_EXCERPT = Path(__file__).parent / "retrieval" / "fixtures" / "io_docs_excerpt.txt"


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)


@pytest.fixture(autouse=True)
def _block_real_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    attempts: list[str] = []

    def _refuse(request: httpx.Request) -> NoReturn:
        target = f"{request.method} {request.url}"
        attempts.append(target)
        pytest.fail(
            f"test attempted a real HTTP request ({target}); use httpx.MockTransport, "
            "a primed cache, or the no_real_retrieval fixture instead"
        )

    def _sync(self: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        _refuse(request)

    async def _async(self: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        _refuse(request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _sync)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _async)
    yield
    if attempts:
        pytest.fail(f"real HTTP request(s) attempted during the test: {', '.join(attempts)}")


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(home / "AppData" / "Local"))
    return home


@pytest.fixture(autouse=True)
def no_listeners(monkeypatch: pytest.MonkeyPatch) -> list[events.Listener]:
    listeners: list[events.Listener] = []
    monkeypatch.setattr(events, "_LISTENERS", listeners)
    return listeners


@pytest.fixture(autouse=True)
def memory_token_store(monkeypatch: pytest.MonkeyPatch) -> MemoryTokenStore:
    store = MemoryTokenStore()
    monkeypatch.setattr("swatplus_ai.llm.credentials.default_store", lambda: store)
    return store


@pytest.fixture
def no_real_retrieval(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patch the grounding retrieval steps to return no passages."""

    def _empty(findings: Sequence[Any], **_kwargs: Any) -> tuple[StaticPassage, ...]:
        del findings
        return ()

    monkeypatch.setattr("swatplus_ai.prompts.grounding.retrieve_passages_for_findings", _empty)

    def _empty_question(question: str, **_kwargs: Any) -> tuple[StaticPassage, ...]:
        del question
        return ()

    monkeypatch.setattr(
        "swatplus_ai.prompts.grounding.retrieve_passages_for_question", _empty_question
    )

    def _empty_terms(terms: Sequence[str], **_kwargs: Any) -> tuple[StaticPassage, ...]:
        del terms
        return ()

    monkeypatch.setattr("swatplus_ai.prompts.grounding.retrieve_passages_for_terms", _empty_terms)
    monkeypatch.setattr("swatplus_ai.prompts.grounding.retrieve_passages_for_context", _empty_terms)


@pytest.fixture
def primed_cache(tmp_path: Path) -> Path:
    """Return a cache_dir pre-populated with the committed I/O docs excerpt."""
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    payload = _IO_DOCS_EXCERPT.read_bytes()
    (cache_dir / "llms-full.txt").write_bytes(payload)
    manifest = {
        "url": IO_DOCS_URL,
        "sha256": hashlib.sha256(payload).hexdigest(),
        "size_bytes": len(payload),
        "page_count": 1,
        "fetched_at": "2026-04-21T00:00:00Z",
    }
    (cache_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return cache_dir
