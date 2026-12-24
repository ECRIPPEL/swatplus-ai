"""Fetch and cache the SWAT+ I/O specification (``llms-full.txt``).

The gitbook at ``https://swatplus.gitbook.io/io-docs/`` is the canonical
authority for SWAT+ input/output file semantics (per the
``project_upstream_as_truth`` principle). The gitbook publishes a flat
LLM-oriented dump at ``/llms-full.txt`` that concatenates every page
with preserved markdown headers; that dump is what the retrieval layer
ingests.

The dump is paginated: ``/llms-full.txt`` is only the first part, each
part opens with a ``> This is part N of M ...`` blockquote and ends with
a ``[Next Page](<url>)`` footer pointing at ``/llms-full.txt/1``,
``/llms-full.txt/2`` and so on. :func:`fetch_io_docs` follows those
links until a part has none, strips the pagination preamble and footer
from every part, and caches the concatenation as one corpus file next
to a manifest. No parsing happens here; that's
:mod:`swatplus_ai.retrieval.chunking.io_spec`.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import httpx

IO_DOCS_URL: Final = "https://swatplus.gitbook.io/io-docs/llms-full.txt"
_CORPUS_FILENAME: Final = "llms-full.txt"
_MANIFEST_FILENAME: Final = "manifest.json"
_FETCH_TIMEOUT_SECONDS: Final = 30.0

MAX_PAGES: Final = 100
"""Upper bound on followed ``Next Page`` links (the live dump has about a dozen)."""

# Leading blockquote of every part: ``> This is part 2 of 12 ...`` followed
# by more ``>`` lines (previous / next part, page index).
_PART_PREAMBLE_RE: Final = re.compile(
    r"\A\s*>[ \t]*This is part \d+ of (?P<total>\d+)\b[^\n]*(?:\n>[^\n]*)*\n?"
)
_PREAMBLE_NEXT_RE: Final = re.compile(r"^>[ \t]*Next part:[ \t]*(?P<url>\S+)", re.MULTILINE)
# Trailing ``---`` rule plus ``[Next Page](<url>)`` link at the very end.
_NEXT_PAGE_FOOTER_RE: Final = re.compile(
    r"(?:^-{3,}[ \t]*\n\s*)?^\[Next Page\]\((?P<url>[^)\s]+)\)\s*\Z",
    re.MULTILINE,
)


class IODocsFetchError(RuntimeError):
    """Raised when the I/O docs dump cannot be fetched from the gitbook.

    The retrieval layer is fail-graceful by contract: a network error
    surfaces as this exception so callers can swap to an empty result
    instead of inventing a passage. Never caught inside this module;
    always re-raised with context.
    """


def fetch_io_docs(
    cache_dir: Path,
    *,
    force: bool = False,
    transport: httpx.BaseTransport | None = None,
) -> Path:
    """Download every part of the SWAT+ I/O spec dump into ``cache_dir``.

    Returns the path of the cached corpus file. On subsequent calls,
    the file on disk is re-read, its SHA-256 is recomputed, and the
    cached copy is reused when it still matches the manifest. A
    mismatch (corrupt / truncated cache) triggers an automatic refetch
    so callers never silently index partial content. A manifest without
    ``page_count`` was written before pagination was followed and
    describes a first-part-only corpus, so it is treated as stale too.

    :param cache_dir: Directory that will hold ``llms-full.txt`` and
        ``manifest.json``. Created if missing.
    :param force: When ``True``, always refetch and overwrite the cache.
    :param transport: Optional ``httpx`` transport; tests pass an
        :class:`httpx.MockTransport`. ``None`` uses the real network.
    :raises IODocsFetchError: Wraps any ``httpx`` transport error,
        non-2xx response, or broken pagination (loop, foreign host,
        too many parts, fewer parts than the dump announces).
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    corpus_path = cache_dir / _CORPUS_FILENAME
    manifest_path = cache_dir / _MANIFEST_FILENAME

    if not force and _cache_is_valid(corpus_path, manifest_path):
        return corpus_path

    payload, page_count = _download_all_parts(IO_DOCS_URL, transport=transport)
    corpus_path.write_bytes(payload)
    manifest_path.write_text(
        json.dumps(
            _build_manifest(payload, IO_DOCS_URL, page_count=page_count),
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    return corpus_path


def read_manifest(cache_dir: Path) -> dict[str, Any] | None:
    """Return the cached manifest as a dict, or ``None`` when absent / unreadable."""
    try:
        manifest = json.loads((cache_dir / _MANIFEST_FILENAME).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return manifest if isinstance(manifest, dict) else None


def _cache_is_valid(corpus_path: Path, manifest_path: Path) -> bool:
    if not corpus_path.is_file() or not manifest_path.is_file():
        return False
    manifest = read_manifest(manifest_path.parent)
    if manifest is None:
        return False
    expected_sha = manifest.get("sha256")
    page_count = manifest.get("page_count")
    if not isinstance(expected_sha, str) or not isinstance(page_count, int) or page_count < 1:
        return False
    actual_sha = hashlib.sha256(corpus_path.read_bytes()).hexdigest()
    return actual_sha == expected_sha


def _download_all_parts(
    url: str,
    *,
    transport: httpx.BaseTransport | None,
) -> tuple[bytes, int]:
    """Follow ``Next Page`` links from ``url``; return the joined corpus and part count."""
    origin = httpx.URL(url)
    parts: list[str] = []
    seen: set[str] = set()
    declared_total: int | None = None
    next_url: httpx.URL | None = origin
    with httpx.Client(
        transport=transport,
        timeout=_FETCH_TIMEOUT_SECONDS,
        follow_redirects=True,
    ) as client:
        while next_url is not None:
            key = str(next_url)
            if key in seen:
                raise IODocsFetchError(f"pagination loop at {key} while fetching {url}")
            if len(parts) >= MAX_PAGES:
                raise IODocsFetchError(f"{url} has more than {MAX_PAGES} parts; refusing to go on")
            seen.add(key)
            raw = _download(client, next_url)
            body, total, link = _strip_pagination(raw)
            if total is not None:
                declared_total = total
            parts.append(body)
            next_url = None if link is None else _resolve_link(origin, next_url, link)

    if declared_total is not None and declared_total != len(parts):
        raise IODocsFetchError(
            f"{url} announces {declared_total} parts but only {len(parts)} were fetched"
        )
    corpus = "\n\n\n".join(part for part in parts if part) + "\n"
    return corpus.encode("utf-8"), len(parts)


def _download(client: httpx.Client, url: httpx.URL) -> str:
    try:
        response = client.get(url)
        response.raise_for_status()
    except httpx.HTTPError as exc:
        raise IODocsFetchError(f"failed to fetch {url}: {exc}") from exc
    try:
        return response.content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise IODocsFetchError(f"{url} is not valid UTF-8: {exc}") from exc


def _strip_pagination(text: str) -> tuple[str, int | None, str | None]:
    """Remove the part preamble and the ``Next Page`` footer from one part.

    Returns ``(body, declared_total, next_link)``. ``declared_total`` is
    the ``M`` of ``part N of M`` when the preamble carries it;
    ``next_link`` comes from the footer, falling back to the preamble's
    ``Next part:`` line, and is ``None`` on the last part.
    """
    declared_total: int | None = None
    next_link: str | None = None
    preamble = _PART_PREAMBLE_RE.match(text)
    if preamble is not None:
        declared_total = int(preamble.group("total"))
        next_in_preamble = _PREAMBLE_NEXT_RE.search(preamble.group(0))
        if next_in_preamble is not None:
            next_link = next_in_preamble.group("url")
        text = text[preamble.end() :]
    footer = _NEXT_PAGE_FOOTER_RE.search(text)
    if footer is not None:
        next_link = footer.group("url")
        text = text[: footer.start()]
    return text.strip(), declared_total, next_link


def _resolve_link(origin: httpx.URL, current: httpx.URL, link: str) -> httpx.URL:
    resolved = current.join(link)
    if resolved.scheme != origin.scheme or resolved.host != origin.host:
        raise IODocsFetchError(
            f"refusing to follow pagination link to another site: {resolved} (from {current})"
        )
    return resolved


def _build_manifest(payload: bytes, url: str, *, page_count: int) -> dict[str, str | int]:
    return {
        "url": url,
        "sha256": hashlib.sha256(payload).hexdigest(),
        "size_bytes": len(payload),
        "page_count": page_count,
        "fetched_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
