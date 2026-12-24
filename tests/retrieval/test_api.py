"""End-to-end pins for :func:`swatplus_ai.retrieval.retrieve`.

Every test primes the cache directory with the committed fixture and
a matching manifest (``primed_cache`` in ``tests/conftest.py``) so the
fetcher's SHA check short-circuits to the cache. No network traffic is
allowed: the root conftest's real-network guard fails any test that
reaches a real httpx transport, so the suite never silently depends on
gitbook uptime.
"""

from __future__ import annotations

import hashlib
import json
import pickle
from collections.abc import Iterable
from pathlib import Path

import pytest

from swatplus_ai.retrieval import RetrievedPassage, api, retrieve
from swatplus_ai.retrieval.index.bm25 import BM25Index
from swatplus_ai.retrieval.sources.io_docs import IO_DOCS_URL
from swatplus_ai.retrieval.types import Chunk


def test_retrieve_end_to_end_returns_passages(primed_cache: Path) -> None:
    results = retrieve("day_start beginning day simulation", cache_dir=primed_cache)
    assert results, "expected at least one hit for day_start query"
    assert all(isinstance(passage, RetrievedPassage) for passage in results)
    top = results[0]
    assert top.handle.startswith("doc:io:")
    assert top.score > 0.0
    # source_ref is promoted out of metadata into the passage shape.
    assert top.source_ref.startswith("https://")
    assert "source_ref" not in top.metadata


def test_retrieve_respects_k(primed_cache: Path) -> None:
    results = retrieve("simulation", k=2, cache_dir=primed_cache)
    assert len(results) <= 2


def test_retrieve_with_file_filter(primed_cache: Path) -> None:
    results = retrieve(
        "day",
        k=5,
        filters={"file": "time.sim"},
        cache_dir=primed_cache,
    )
    assert results, "filter should still match at least one time.sim chunk"
    assert all(passage.metadata.get("file") == "time.sim" for passage in results)


def test_retrieve_scores_are_descending(primed_cache: Path) -> None:
    results = retrieve("print output", k=5, cache_dir=primed_cache)
    scores = [passage.score for passage in results]
    assert scores == sorted(scores, reverse=True)


def test_retrieve_empty_query_returns_empty(primed_cache: Path) -> None:
    assert retrieve("", cache_dir=primed_cache) == ()


def test_retrieve_unknown_term_returns_empty(primed_cache: Path) -> None:
    assert retrieve("zzzzznonexistentterm", cache_dir=primed_cache) == ()


@pytest.fixture
def fresh_memo(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start from an empty in-process index memo (as a new process would)."""
    monkeypatch.setattr(api, "_INDEX_MEMO", {})


@pytest.fixture
def builds(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The sizes of the indexes built, in order."""
    built: list[int] = []
    real_build = BM25Index.build

    def _counting_build(self: BM25Index, chunks: Iterable[Chunk]) -> None:
        real_build(self, chunks)
        built.append(self.size)

    monkeypatch.setattr(BM25Index, "build", _counting_build)
    return built


def test_retrieve_writes_no_index_file(primed_cache: Path, fresh_memo: None) -> None:
    del fresh_memo
    before = sorted(p.name for p in primed_cache.iterdir())
    retrieve("day_start", cache_dir=primed_cache)
    assert sorted(p.name for p in primed_cache.iterdir()) == before


def test_retrieve_builds_the_index_once_per_process(
    primed_cache: Path, fresh_memo: None, builds: list[int]
) -> None:
    del fresh_memo
    first = retrieve("day_start", cache_dir=primed_cache)
    retrieve("day_end", cache_dir=primed_cache)
    retrieve("print output", cache_dir=primed_cache)
    assert len(builds) == 1, "the memo serves the later queries"
    assert first, "the memoised index answers queries"


def test_retrieve_rebuilds_when_the_corpus_changes(
    primed_cache: Path, fresh_memo: None, builds: list[int]
) -> None:
    del fresh_memo
    retrieve("day_start", cache_dir=primed_cache)
    # A corpus change: new corpus + manifest (still structurally valid
    # markdown so the chunker works).
    new_payload = b"# time.sim\n\nA minimal replacement corpus.\n"
    (primed_cache / "llms-full.txt").write_bytes(new_payload)
    manifest = {
        "url": IO_DOCS_URL,
        "sha256": hashlib.sha256(new_payload).hexdigest(),
        "size_bytes": len(new_payload),
        "page_count": 1,
        "fetched_at": "2026-04-21T01:00:00Z",
    }
    (primed_cache / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    retrieve("time.sim", cache_dir=primed_cache)
    assert len(builds) == 2
    assert builds[1] == 1, "the new index holds the one-section replacement corpus"


class _Payload:
    """Pickles to a call that creates ``marker``: what a hostile cache file could hold."""

    def __init__(self, marker: Path) -> None:
        self.marker = marker

    def __reduce__(self) -> tuple[object, tuple[Path]]:
        return (Path.touch, (self.marker,))


def test_a_pickle_in_a_project_cache_is_never_loaded(
    primed_cache: Path, fresh_memo: None, tmp_path: Path
) -> None:
    # A project shared by someone else may carry any file in its cache;
    # versions up to 0.6.0 unpickled bm25_index.pkl, running its code.
    del fresh_memo
    marker = tmp_path / "code_ran"
    planted = primed_cache / "bm25_index.pkl"
    planted.write_bytes(pickle.dumps(_Payload(marker), protocol=4))
    assert retrieve("day_start beginning day simulation", cache_dir=primed_cache)
    assert not marker.exists()
    assert not planted.exists(), "the old index file is removed"


def test_the_default_cache_dir_is_the_assistants_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The host (SWAT+ Studio) passes the project's; without one, the assistant's folder.
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    assert api._default_cache_dir() == tmp_path / "local" / "SWATplus-ai" / "cache" / "retrieval"
