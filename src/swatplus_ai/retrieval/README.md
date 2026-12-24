# `swatplus_ai.retrieval` — retrieval API contract

Current scope: SWAT+ I/O spec corpus only, BM25 only, no embeddings.
Module 1 (`swatplus-studio check`) consumes `retrieve()` through
`swatplus_ai.prompts.grounding`: one query per rule that fired,
and the retrieved handles are the citation allowlist for the reply.

## TL;DR

```python
from swatplus_ai.retrieval import retrieve

passages = retrieve("day_lag_max surface runoff lag", k=5)
for p in passages:
    print(p.handle, round(p.score, 3))
    print(p.text[:200])
```

First call from a cold cache downloads
`https://swatplus.gitbook.io/io-docs/llms-full.txt`. The dump is
paginated (12 parts in October 2026: `/llms-full.txt`, `/llms-full.txt/1`
... `/llms-full.txt/11`); the fetcher follows every `[Next Page](...)`
link, strips the pagination preamble and footer of each part, and
caches the concatenation (about 1.6 MB, 1190 doc pages) with a
manifest (`sha256`, `size_bytes`, `page_count`, `fetched_at`). It then
chunks the corpus and builds a BM25 index in memory (well under a
second). Subsequent calls reuse the cached corpus, and calls in the same
process reuse the index. The index is never written to disk, so no file
in a project folder (which may come from someone else) is ever
deserialised.

The cache lives inside the analysed project, next to the session logs:

```
<TxtInOut>/swatplus_studio_v1/cache/retrieval/    # llms-full.txt, manifest.json
```

where `<project>` is the SWAT+ Editor project root when the path given
to `check` is that root or one of its `Scenarios/<name>/TxtInOut`
folders, and the TxtInOut folder itself otherwise
(`swatplus_studio.project_state`). `check` passes that directory
explicitly; a bare `retrieve()` call applies the same rule to the
current directory. Override the location with the `cache_dir` keyword
argument.

## Public surface

```python
def retrieve(
    query: str,
    k: int = 5,
    filters: Mapping[str, Any] | None = None,
    *,
    cache_dir: Path | None = None,
) -> tuple[RetrievedPassage, ...]: ...


class RetrievedPassage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    handle: str  # stable citation token — see "Handles" below
    text: str  # chunk body, including its markdown header
    score: float  # BM25 score, descending across the returned tuple
    source_ref: str  # canonical URL of the underlying document
    metadata: Mapping[str, Any]  # {"file": "<swatplus-file>", "section": "<title>", ...}
```

Those two names — `retrieve` and `RetrievedPassage` — are the entire
contract. Everything else (the chunker, the BM25 wrapper, the fetcher)
is implementation detail and may change without a contract bump.

## Handles

Every passage carries a deterministic `handle` of the form:

```
doc:io:<swatplus-file>:<section-slug>              # single-section chunk
doc:io:<swatplus-file>:<section-slug>:<sub-slug>   # sub-chunk of a large section
doc:io:_general:<section-slug>                     # category pages, pages before any file page
```

Examples (all present in the October 2026 corpus):

- `doc:io:time.sim:day-start`
- `doc:io:parameters.bsn:surq-lag`
- `doc:io:weather-sta.cli:wgn`
- `doc:io:file.cio:master-file-file-cio:climate` (sub-chunk of a large page)
- `doc:io:_general:introduction-to-swat`

Rules:

- **Deterministic.** Same corpus bytes in → same handles out, same
  order. Pinned by a test; changing the chunker is a contract change.
- **Unique.** When the same handle would come out twice (two
  `# Calibration` pages, a field documented twice), later occurrences
  get a `-2`, `-3` ... suffix on the last segment.
- **Slug convention.** Lowercase, dash-separated. Markdown escapes
  (`day\_start`, `snow\.sno`) and HTML entities (`&#x20;`) are stripped
  before slugifying. Dots in filenames are preserved in the `<file>`
  segment but act as separators inside a slug.
- **File context.** The `<file>` segment comes from the last *file
  page* (`# time.sim`, `# Master File (file.cio)`, `# 'object'.con`)
  before the chunk. Field pages (`# day_start`,
  `# name (weather_sta.cli)`) never switch it: the parenthesised text
  only disambiguates the field name and is not always a real filename.
  Category pages (`# Simulation Settings`, `# Basin`, theory chapters)
  reset it to `_general`.
- **Source-prefixed.** The `<source>` segment is `io` for I/O docs.
- **Never invented.** The chunker only emits handles it derived from
  the corpus. Downstream code (e.g. Module 1's response formatter)
  validates every `[doc:<id>]` citation against the handles present
  in the passages it was given.

## Filters

Filtering is by metadata equality. The only documented key is `file`:

```python
retrieve("nutrients", filters={"file": "nutrients.sol"})
```

Filtering happens *before* BM25 ranking so a narrow filter still
returns up to `k` hits.

## Failure modes

- **Network error on first call.** Raises
  `swatplus_ai.retrieval.sources.io_docs.IODocsFetchError`. Callers
  that must not fail on network outages should catch it and fall back
  to an empty passage list — the retrieval layer never invents content.
- **Empty or whitespace-only query.** Returns `()` without touching
  the index.
- **No term overlap.** Returns `()` (BM25 scores of zero are dropped
  deliberately; they would be noise, not signal).
- **An old `bm25_index.pkl`** (the saved index of versions up to
  0.6.0). Deleted, never read.
- **Cache written before pagination was followed** (manifest without
  `page_count`). Treated as stale and refetched.

## What it does *not* do (yet)

- No embeddings, no hybrid rerank, no semantic search.
- No calibration-tool profiles, no Moriasi papers.
- No `filters` predicates beyond metadata equality on `file`. Keyed
  filtering by category / rev / tool is not implemented.
