"""Cache, network and pagination behaviour for the I/O docs fetcher.

Every test serves the gitbook through an :class:`httpx.MockTransport`;
the root conftest fails any request that reaches a real transport. The
multi-part tests use ``fixtures/io_docs_pages/part{0,1,2}.txt``: three
trimmed parts of the real paginated ``llms-full.txt`` dump, with the
gitbook's ``> This is part N of M`` preamble and ``[Next Page](...)``
footer (absolute link on part 0, site-relative link on part 1, none on
the last part).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from pathlib import Path

import httpx
import pytest

from swatplus_ai.retrieval.sources.io_docs import (
    IO_DOCS_URL,
    IODocsFetchError,
    fetch_io_docs,
)

_PAYLOAD = b"# time.sim\n\nFake dump for tests.\n"
_PAGES_DIR = Path(__file__).parent / "fixtures" / "io_docs_pages"
_PART_URLS = (IO_DOCS_URL, f"{IO_DOCS_URL}/1", f"{IO_DOCS_URL}/2")


class _Server:
    """MockTransport-backed fake gitbook that records every requested URL."""

    def __init__(self, pages: Mapping[str, bytes | Callable[[], httpx.Response]]) -> None:
        self.pages = dict(pages)
        self.calls: list[str] = []
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.calls.append(url)
        page = self.pages.get(url)
        if page is None:
            return httpx.Response(404, content=b"No content found")
        if callable(page):
            return page()
        return httpx.Response(200, content=page)


def _three_part_server() -> _Server:
    return _Server(
        {url: (_PAGES_DIR / f"part{i}.txt").read_bytes() for i, url in enumerate(_PART_URLS)}
    )


def test_fetcher_downloads_and_caches(tmp_path: Path) -> None:
    server = _Server({IO_DOCS_URL: _PAYLOAD})
    first = fetch_io_docs(tmp_path, transport=server.transport)
    second = fetch_io_docs(tmp_path, transport=server.transport)

    assert first == tmp_path / "llms-full.txt"
    assert first.read_bytes() == _PAYLOAD
    assert second == first
    assert server.calls == [IO_DOCS_URL], "second call should hit the cache"

    manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["sha256"] == hashlib.sha256(_PAYLOAD).hexdigest()
    assert manifest["url"] == IO_DOCS_URL
    assert manifest["size_bytes"] == len(_PAYLOAD)
    assert manifest["page_count"] == 1
    assert manifest["fetched_at"].endswith("Z")


def test_fetcher_follows_next_page_links_and_strips_pagination(tmp_path: Path) -> None:
    server = _three_part_server()
    corpus_path = fetch_io_docs(tmp_path, transport=server.transport)

    # Absolute link on part 0, site-relative link on part 1, none on part 2.
    assert server.calls == list(_PART_URLS)
    corpus = corpus_path.read_text(encoding="utf-8")
    assert "[Next Page]" not in corpus
    assert "> This is part" not in corpus
    assert "> Page index:" not in corpus
    # Sections from every part made it in, in order.
    first = corpus.index("# Introduction to SWAT+")
    middle = corpus.index("# soils.sol")
    last = corpus.index("# Output File Format")
    assert first < middle < last
    # The last section of each part is not glued to the next part's text.
    assert "# surq\\_lag" in corpus
    assert "\n---\n" not in corpus.split("# surq\\_lag", 1)[1].split("# Routing Units", 1)[0]

    payload = corpus_path.read_bytes()
    manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["page_count"] == 3
    assert manifest["sha256"] == hashlib.sha256(payload).hexdigest()
    assert manifest["size_bytes"] == len(payload)


def test_fetcher_follows_preamble_next_part_without_footer(tmp_path: Path) -> None:
    part0 = (
        b"> This is part 1 of 2 of the full documentation (pages 1-1 of 2).\n"
        b"> Next part: https://swatplus.gitbook.io/io-docs/llms-full.txt/1\n\n"
        b"# time.sim\n\nFirst part.\n"
    )
    part1 = b"> This is part 2 of 2 of the full documentation.\n\n# print.prt\n\nSecond part.\n"
    server = _Server({IO_DOCS_URL: part0, f"{IO_DOCS_URL}/1": part1})
    corpus = fetch_io_docs(tmp_path, transport=server.transport).read_text(encoding="utf-8")
    assert len(server.calls) == 2
    assert "# time.sim" in corpus
    assert "# print.prt" in corpus
    assert ">" not in corpus


def test_fetcher_refetches_on_force(tmp_path: Path) -> None:
    server = _Server({IO_DOCS_URL: _PAYLOAD})
    fetch_io_docs(tmp_path, transport=server.transport)
    fetch_io_docs(tmp_path, force=True, transport=server.transport)
    assert len(server.calls) == 2


def test_fetcher_refetches_on_sha_mismatch(tmp_path: Path) -> None:
    server = _Server({IO_DOCS_URL: _PAYLOAD})
    fetch_io_docs(tmp_path, transport=server.transport)
    # Corrupt the cached corpus so its sha no longer matches the manifest.
    (tmp_path / "llms-full.txt").write_bytes(b"tampered")
    fetch_io_docs(tmp_path, transport=server.transport)
    assert len(server.calls) == 2
    assert (tmp_path / "llms-full.txt").read_bytes() == _PAYLOAD


def test_fetcher_refetches_first_part_only_cache(tmp_path: Path) -> None:
    # A cache written before pagination was followed has a valid sha but
    # no page_count: it holds part 0 only, so it must be refreshed.
    (tmp_path / "llms-full.txt").write_bytes(_PAYLOAD)
    legacy_manifest = {
        "url": IO_DOCS_URL,
        "sha256": hashlib.sha256(_PAYLOAD).hexdigest(),
        "size_bytes": len(_PAYLOAD),
        "fetched_at": "2026-04-21T22:49:39Z",
    }
    (tmp_path / "manifest.json").write_text(json.dumps(legacy_manifest), encoding="utf-8")
    server = _three_part_server()
    fetch_io_docs(tmp_path, transport=server.transport)
    assert server.calls == list(_PART_URLS)
    manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["page_count"] == 3


def test_fetcher_raises_on_network_error(tmp_path: Path) -> None:
    def boom() -> httpx.Response:
        raise httpx.ConnectError("network down")

    server = _Server({IO_DOCS_URL: boom})
    with pytest.raises(IODocsFetchError) as exc:
        fetch_io_docs(tmp_path, transport=server.transport)
    assert IO_DOCS_URL in str(exc.value)


def test_fetcher_raises_on_http_error_status(tmp_path: Path) -> None:
    server = _Server({IO_DOCS_URL: lambda: httpx.Response(500, content=b"server boom")})
    with pytest.raises(IODocsFetchError):
        fetch_io_docs(tmp_path, transport=server.transport)


def test_fetcher_raises_when_a_later_part_fails(tmp_path: Path) -> None:
    # Part 2 missing: a partial corpus must never be cached.
    server = _three_part_server()
    del server.pages[_PART_URLS[2]]
    with pytest.raises(IODocsFetchError, match=r"llms-full\.txt/2"):
        fetch_io_docs(tmp_path, transport=server.transport)
    assert not (tmp_path / "manifest.json").exists()


def test_fetcher_raises_when_fewer_parts_than_announced(tmp_path: Path) -> None:
    lonely = b"> This is part 1 of 3 of the full documentation.\n\n# time.sim\n\nBody.\n"
    server = _Server({IO_DOCS_URL: lonely})
    with pytest.raises(IODocsFetchError, match="announces 3 parts"):
        fetch_io_docs(tmp_path, transport=server.transport)


def test_fetcher_raises_on_pagination_loop(tmp_path: Path) -> None:
    looping = f"# time.sim\n\nBody.\n\n---\n\n[Next Page]({IO_DOCS_URL})\n".encode()
    server = _Server({IO_DOCS_URL: looping})
    with pytest.raises(IODocsFetchError, match="pagination loop"):
        fetch_io_docs(tmp_path, transport=server.transport)


def test_fetcher_refuses_next_page_on_another_site(tmp_path: Path) -> None:
    foreign = (
        b"# time.sim\n\nBody.\n\n---\n\n[Next Page](https://example.invalid/llms-full.txt/1)\n"
    )
    server = _Server({IO_DOCS_URL: foreign})
    with pytest.raises(IODocsFetchError, match="another site"):
        fetch_io_docs(tmp_path, transport=server.transport)
    assert server.calls == [IO_DOCS_URL]


def test_fetcher_creates_cache_dir_when_missing(tmp_path: Path) -> None:
    server = _Server({IO_DOCS_URL: _PAYLOAD})
    nested = tmp_path / "does" / "not" / "exist"
    result = fetch_io_docs(nested, transport=server.transport)
    assert result.is_file()
    assert (nested / "manifest.json").is_file()
