"""Public retrieval entry point: :func:`retrieve`.

Orchestrates the three retrieval primitives (fetcher
:mod:`swatplus_ai.retrieval.sources.io_docs`, chunker
:mod:`swatplus_ai.retrieval.chunking.io_spec`, and BM25 index
:mod:`swatplus_ai.retrieval.index.bm25`) behind a single stable
signature. Module 1 consumes it through
:mod:`swatplus_ai.prompts.grounding`.

The contract is deliberately narrow: one source (SWAT+ I/O spec), one
ranker (BM25), one handle shape (``doc:io:<file>:<slug>`` or the
sub-chunk variant with a fourth segment). Embeddings or a hybrid
rerank would arrive as new public entry points, not as extra kwargs on
this one.

Indexes are built in memory and memoised in-process per ``(cache dir,
corpus SHA-256)``: a ``check`` run issues one query per rule, and only
the first one pays for building the index (well under a second). The
index is never saved: a cache file inside a project folder, which may
come from someone else, is never deserialised.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

from swatplus_ai.paths import user_dir
from swatplus_ai.retrieval.chunking.io_spec import chunk_io_docs
from swatplus_ai.retrieval.index.bm25 import BM25Index
from swatplus_ai.retrieval.sources.io_docs import IO_DOCS_URL, fetch_io_docs, read_manifest
from swatplus_ai.retrieval.types import Chunk, RetrievedPassage

# Where versions up to 0.6.0 saved the index (a pickle); removed on sight, never read.
_OLD_INDEX_FILENAME: Final = "bm25_index.pkl"

_INDEX_MEMO: dict[tuple[str, str], BM25Index] = {}
"""Loaded indexes keyed by ``(absolute cache dir, corpus sha256)``."""


def retrieve(
    query: str,
    k: int = 5,
    filters: Mapping[str, Any] | None = None,
    *,
    cache_dir: Path | None = None,
) -> tuple[RetrievedPassage, ...]:
    """Top-``k`` passage retrieval over the SWAT+ I/O spec corpus.

    First call from a cold ``cache_dir`` fetches every part of the
    gitbook ``llms-full.txt`` dump into ``cache_dir``; each process then
    chunks the cached corpus and builds its BM25 index in memory once,
    and later calls in the same process reuse it while the corpus
    SHA-256 still matches. A corpus refresh (new gitbook content)
    builds a new index.

    :param query: Free-form text query. Tokenised with the same rule
        the index used.
    :param k: Maximum number of passages to return. Passes with BM25
        score ``0`` are always dropped, so ``k`` is an upper bound.
    :param filters: Optional metadata equality predicate. The documented
        key is ``{"file": "<swatplus_file>"}``, which restricts results to
        chunks from a single SWAT+ file (e.g. ``"print.prt"``).
    :param cache_dir: Directory for the corpus + index cache. SWAT+ Studio
        passes the project's (``<TxtInOut>/swatplus_studio_v1/app/cache/retrieval``);
        the default is the assistant's own (:func:`swatplus_ai.paths.user_dir`,
        ``cache/retrieval``). Tests pass a ``tmp_path``.
    :returns: Tuple of :class:`RetrievedPassage`, ordered by descending
        BM25 score. Empty when the query is empty, the corpus contains
        no matching tokens, or the filter eliminates every candidate.
    """
    resolved_cache = cache_dir if cache_dir is not None else _default_cache_dir()
    index = _load_index(resolved_cache)
    hits = index.search(query, k=k, filters=filters)
    return tuple(_to_passage(chunk, score) for chunk, score in hits)


def _default_cache_dir() -> Path:
    """The assistant's own cache, when the host names none (SWAT+ Studio names the project's)."""
    return user_dir() / "cache" / "retrieval"


def _load_index(cache_dir: Path) -> BM25Index:
    """Return the BM25 index for ``cache_dir``, from memory or built from the corpus."""
    corpus_path = fetch_io_docs(cache_dir)
    corpus_sha = _corpus_sha(cache_dir)
    memo_key = (os.path.abspath(cache_dir), corpus_sha)
    cached = _INDEX_MEMO.get(memo_key)
    if cached is not None:
        return cached
    with contextlib.suppress(OSError):
        (cache_dir / _OLD_INDEX_FILENAME).unlink(missing_ok=True)
    index = BM25Index()
    index.build(chunk_io_docs(corpus_path, source_ref=IO_DOCS_URL))
    # Drop the index of a previous corpus version for the same directory.
    for stale in [key for key in _INDEX_MEMO if key[0] == memo_key[0]]:
        del _INDEX_MEMO[stale]
    _INDEX_MEMO[memo_key] = index
    return index


def _corpus_sha(cache_dir: Path) -> str:
    # ``fetch_io_docs`` has just checked the corpus bytes against the
    # manifest (or rewritten both), so the manifest sha is the corpus sha.
    manifest = read_manifest(cache_dir)
    sha = manifest.get("sha256") if manifest is not None else None
    if not isinstance(sha, str):
        raise RuntimeError(f"retrieval cache manifest in {cache_dir} has no sha256")
    return sha


def _to_passage(chunk: Chunk, score: float) -> RetrievedPassage:
    metadata = dict(chunk.metadata)
    source_ref = str(metadata.pop("source_ref", IO_DOCS_URL))
    return RetrievedPassage(
        handle=chunk.handle,
        text=chunk.text,
        score=score,
        source_ref=source_ref,
        metadata=metadata,
    )
