# litfetch

Resolve a scholarly article identifier to its **retrievable artifacts** — the
full-text body and any supplementary material — and fetch their bytes.

litfetch is two cooperating seams:

- a **fetch ladder** — pluggable `Fetcher` backends (Europe PMC Bookshelf, PMC
  Open Access S3, Europe PMC, Elsevier OA, Springer OA) tried in priority order;
  the first to serve the body wins, returning a `Blob` (a `File` plus its bytes);
- an optional **resolver layer** — pluggable `Resolver`s that enrich what you
  know about an article (`pmid` → `pmcid`/`doi`, etc.) so the ladder can act.

You hand it an `ArticleIds` bundle (any of `pmid` / `pmcid` / `doi` / `bookid`).
Resolution is **demand-driven**: a resolver only runs when the next fetcher needs
a `pmid`, `pmcid`, or `doi` you don't yet have, and runs at most once.

An article is modelled as a **file-set**: a collection of `File` references (the
body in its various media types, plus supplementary material, distinguished by
`FileKind`), each hosted upstream. litfetch fetches the raw artifacts and reports
their access terms; it does **not** render them. To turn a fetched JATS/Elsevier
body into markdown, run [litdown](https://github.com/populationgenomics/litdown)
on the bytes yourself (see [Render to markdown](#render-to-markdown)).

The examples below are a tour; [`docs/api.md`](docs/api.md) is the full
reference for the public surface.

## Install

```sh
pip install litfetch
```

bioRxiv / medRxiv preprint full text needs a browser-fingerprint HTTP client,
enabled by the `biorxiv` extra:

```sh
pip install 'litfetch[biorxiv]'
```

## Usage

### Fetch the body

Hand `fetch_body` an `ArticleIds`; the default ladder serves the first available
body as a `Blob`:

```python
from litfetch import ArticleIds, fetch_body

blob = await fetch_body(ArticleIds(pmcid='PMC5334499'))
if blob:
    print(blob.file.source, blob.file.media_type, len(blob.content))
```

### Render to markdown

litfetch returns raw bytes, not markdown. Convert a JATS/Elsevier body with
[litdown](https://github.com/populationgenomics/litdown) — you pick and pin the
converter:

```python
import io
import litdown
from litfetch import ArticleIds, fetch_body

blob = await fetch_body(ArticleIds(pmcid='PMC5334499'))
if blob:
    markdown = litdown.convert(io.BytesIO(blob.content))
```

### Inject your own resolver

A resolver is an async `(ArticleIds, Http) -> ArticleIds` — the session running
it supplies the `Http`. Enrich from whatever you have — a corpus client, a local
cache, an API — and `merge` it in (this one ignores `Http`, hence `_http`):

```python
from litfetch import ArticleIds, Http, fetch_body

async def my_resolver(ids: ArticleIds, _http: Http) -> ArticleIds:
    if not ids.pmid:
        return ids
    pmcid, doi = await my_corpus.lookup(ids.pmid)
    return ids.merge(ArticleIds(pmcid=pmcid, doi=doi))

blob = await fetch_body(ArticleIds(pmid='29622564'), resolver=my_resolver)
```

### Use a bundled resolver

Bundled resolvers are constructed with their config, then passed in the same
slot. `chain(...)` composes several (yours first, fallbacks after); it stops
once `pmid`, `pmcid`, and `doi` are all known:

```python
from litfetch import ArticleIds, fetch_body
from litfetch.resolvers import SemanticScholarResolver, NcbiIdConverterResolver, chain

resolver = chain(
    my_resolver,                              # your own
    SemanticScholarResolver(api_key=S2_KEY),  # bundled
    NcbiIdConverterResolver(tool='myapp'),    # bundled
)
blob = await fetch_body(ArticleIds(pmid='29622564'), resolver=resolver)
```

Polite-pool identification (NCBI/Crossref `email`, Unpaywall's required `email`)
comes from a session `contact`, not a hardcoded default — set it on the session:
`async with litfetch.Session(contact='you@example.org') as s: await s.fetch_body(...)`.

`default_resolver()` is a batteries-included, keyless chain
(Europe PMC search + NCBI ID Converter).

An API key that a host takes as an `api_key` query parameter (OpenAlex,
Springer) is masked in httpx2's request log line; importing litfetch installs
that filter on the `httpx2` logger.

### No resolver — you already hold the IDs

A non-PubMed paper you only have a DOI for, plus your own Elsevier key:

```python
blob = await fetch_body(
    ArticleIds(doi='10.1016/j.cell.2020.01.001'),
    credentials={'elsevier_api_key': key},
)
```

### A Bookshelf book part

An NCBI Bookshelf book part — a GeneReviews chapter, say — is reached by its
Bookshelf accession (`NBK` + digits), passed as `bookid`;
[`ArticleIds`](docs/api.md#articleids) explains why the caller supplies it. The
ladder fetches the BITS XML (JATS's book tag set) from Europe PMC:

```python
blob = await fetch_body(ArticleIds(bookid='NBK1247'))
```

### Supplementary material

`list_files` enumerates the file-set (references, no bytes); `fetch_file`
materialises one:

```python
from litfetch import ArticleIds, FileKind, list_files, fetch_file

files = await list_files(ArticleIds(pmcid='PMC5334499'), kind=FileKind.SUPPLEMENTARY)
for file in files:
    blob = await fetch_file(file)
```

A listing that any source cannot complete raises `ListingError`, whose
`source` names the source that failed: a failed lookup is never reported as no
files. An empty tuple means every source asked completed its listing and none
listed a file of the `kind` asked for (see
[`list_files`](docs/api.md#list_files)).

### Access terms

Read the licence from the fetched bytes, falling back to an access authority
(Unpaywall) when the bytes carry none:

```python
from litfetch import ArticleIds, extract_source_metadata, resolve_access

meta = extract_source_metadata(blob)          # from the JATS/Elsevier bytes
if meta.licence is None:
    meta = await resolve_access(ArticleIds(doi='10.1016/j.cell.2020.01.001'), email='you@example.org')
```

Unpaywall requires the `email`: without one (or, on a `Session`, its
`contact`), `resolve_access` raises `ValueError`. It raises `AccessLookupError` when the
lookup fails (see [`resolve_access`](docs/api.md#resolve_access)).

### Resolvers stand alone

Each resolver is usable on its own as a cross-reference tool, independent of
fetching. A resolver is given the `Http` to use, so run it inside a session:

```python
from litfetch import ArticleIds, Session
from litfetch.resolvers import SemanticScholarResolver

async with Session() as s:
    ids = await SemanticScholarResolver()(ArticleIds(doi='10.1016/j.cell.2020.01.001'), s)
print(ids.pmid, ids.pmcid)
```

### Batch: one session, a scope per paper

The one-shot functions above each open a throwaway session. For many papers,
hold one `Session` (pooled connection, shared pacing) and open a `scope` per
paper — the scope caches within itself, so a duplicate upstream call (e.g.
Unpaywall for both licence and PDF) is fetched once:

```python
from litfetch import ArticleIds, Session, UpstreamError

unlisted, unresolved = {}, {}  # no usable answer from an upstream: ask again later
async with Session(contact='you@example.org') as session:
    for doi in dois:
        async with session.scope() as s:
            try:
                files = await s.list_files(ArticleIds(doi=doi))
            except UpstreamError as e:
                unlisted[doi] = e
            try:
                access = await s.resolve_access(ArticleIds(doi=doi))
            except UpstreamError as e:
                unresolved[doi] = e
```

Each call raises when an upstream gives no usable answer (`ListingError`,
`AccessLookupError`), so without the `except` one throttled lookup ends the
batch; caught apart, a failed access lookup does not discard the listing.

## Extending

- **A new body fetcher:** implement the `Fetcher` protocol — a `name`, a
  `requires: frozenset[str]` of the `ArticleIds` fields it needs, and an async
  `fetch(ids, *, credentials, http)` returning a body `Blob` or `None`.
  Add it to a `fetchers=` list (or your own `default_fetchers`).
- **A new file source:** implement the `FileSource` protocol — a `name`, the
  `kinds` of file it can list, and
  async `list_files(ids, ...)` / `fetch_file(file, ...)` — to enumerate and
  materialise an article's file-set (body renditions and supplementary alike).
  `list_files` raises `ListingError` when it cannot complete its listing.
- **A new resolver:** write an async `ArticleIds -> ArticleIds` that fills gaps
  via `ArticleIds.merge` and never overwrites a known id.

## Development

```sh
uv sync
uv run ruff check . && uv run ruff format --check .
uv run pyright
uv run pytest
```
