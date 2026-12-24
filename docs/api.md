# litfetch API reference

The public surface of `litfetch` — everything in `litfetch.__all__`, plus the
bundled resolvers in `litfetch.resolvers`. For a task-oriented walkthrough see
the [README](../README.md); this page is the reference.

Conventions:

- Every network call is `async`.
- The operations are **methods on [`Session`](#session)** — `fetch_body`,
  `list_files`, `fetch_file`, `resolve_access`, `related_ids`. Hold a session
  (`async with litfetch.Session() as s: await s.fetch_body(...)`) to pool the
  connection and pace across calls; open a [`scope`](#sessionscope) per unit of
  work to coalesce duplicate requests. Module-level functions of the same names
  are one-shot conveniences that open an ephemeral session for a single call.
  Signatures below show the one-shot form; the method form is identical without
  the implicit session. See [Sessions and HTTP](#sessions-and-http).
- The source and resolver protocols take an `http: Http` — the session running
  them supplies it.
- `credentials: Mapping[str, object]` carries per-user publisher keys; see
  [Credentials](#credentials).
- All data types are frozen dataclasses (or `NamedTuple`); treat them as values.

## Identity

### `ArticleIds`

```python
@dataclasses.dataclass(frozen=True)
class ArticleIds:
    pmid: str | None = None
    pmcid: str | None = None
    doi: str | None = None
    bookid: str | None = None
```

The immutable identity bundle — any subset of `pmid` / `pmcid` / `doi` /
`bookid`. Resolvers enrich it; fetchers consume whichever identifier they
`require`.

`pmid`, `pmcid`, and `doi` are the **resolvable** identifiers
(`litfetch.ids.RESOLVABLE`): a resolver can supply any of them from another, and
[`fetch_body`](#fetch_body)'s demand-driven resolution, [`chain`](#chain)'s stop
condition, and [`chain_batch`](#batch-resolution)'s `required` all key on this
set. `bookid` is an NCBI Bookshelf accession (`NBK` + digits) naming a book
part — a GeneReviews chapter, say. A book part has no PMCID, and no resolver is
asked for its accession; PubMed's record carries it, so the caller supplies it.

- `merge(self, other: ArticleIds) -> ArticleIds` — fill this bundle's gaps from
  `other`; a known identifier is never overwritten.
- `has(self, fields: Iterable[str]) -> bool` — whether every named identifier is
  present (e.g. `ids.has({'pmcid'})`).

## Fetching the body

### `fetch_body`

```python
async def fetch_body(          # also Session.fetch_body(self, ...)
    article_ids: ArticleIds,
    *,
    resolver: Resolver | None = None,
    fetchers: Sequence[Fetcher] | None = None,
    credentials: Mapping[str, object] | None = None,
) -> Blob | None
```

Walk the fetcher ladder in priority order and return the first non-`None` body
`Blob`, or `None` when nothing serves it. Resolution is **demand-driven**: when
the next fetcher needs a resolvable identifier (`pmid`, `pmcid`, `doi`; see
[`ArticleIds`](#articleids)) that `article_ids` lacks, `resolver` is invoked
**once** (memoised) to enrich the bundle, then the walk continues; a fetcher
whose requirement is still unmet is skipped. `fetchers` defaults to
[`default_fetchers()`](#default_fetchers). The blob carries raw bytes —
rendering (e.g. XML → markdown) is the caller's concern.

### `Fetcher` protocol

```python
class Fetcher(Protocol):
    name: str
    requires: frozenset[str]

    async def fetch(
        self,
        article_ids: ArticleIds,
        *,
        credentials: Mapping[str, object] | None = None,
        http: Http,
    ) -> Blob | None
```

`requires` names the `ArticleIds` fields the fetcher needs to act; `fetch_body`
runs the resolver when a resolvable one is missing and skips the fetcher while
any is absent. Return the body `Blob` or `None` if this source can't serve the
article.

### Bundled fetchers

| Class | `name` | `requires` | Source |
| --- | --- | --- | --- |
| `EuropePmcBookshelfFetcher()` | `europe_pmc_bookshelf` | `{'bookid'}` | Europe PMC REST (`/{bookid}/bookXML`): an NCBI Bookshelf book part as BITS, served as `JATS_XML`; a miss is a 200 `<fullTextXMLBean>` envelope and declines; a `bookid` not of the form `NBK<digits>` raises `ValueError` |
| `PmcOaFetcher()` | `pmc_oa_s3` | `{'pmcid'}` | PMC Open Access S3 bucket (JATS body; also backs the file-set) |
| `EuropePmcFetcher()` | `europe_pmc` | `{'pmcid'}` | Europe PMC REST (`/{pmcid}/fullTextXML`) |
| `ElsevierFetcher()` | `elsevier_oa` | `{'doi'}` | Elsevier article TDM API (needs `elsevier_api_key`); Crossref locates the XML link |
| `SpringerFetcher()` | `springer_oa` | `{'doi'}` | Springer Nature OpenAccess JATS API (needs `springer_api_key`) |
| `BiorxivFetcher(*, impersonate='chrome')` | `biorxiv` | `{'doi'}` | bioRxiv / medRxiv preprints; needs the `biorxiv` extra (`curl_cffi`) to pass Cloudflare |

`BiorxivFetcher` is **not** in `default_fetchers()` — add it explicitly to a
`fetchers=` list.

### `default_fetchers`

```python
def default_fetchers() -> tuple[Fetcher, ...]
```

The production ladder in priority order: `EuropePmcBookshelfFetcher`,
`PmcOaFetcher`, `EuropePmcFetcher`, `ElsevierFetcher`, `SpringerFetcher`. The
Bookshelf rung heads it because a present `bookid` is decisive (a book part has
no PMCID) and costs one GET, so a bundle carrying one is never spent on PMC rungs
or a resolver call first. A function (not a module constant) so callers can
prepend their own fetchers without import-time side effects. A publisher fetcher
with no matching credential is a no-op.

## The file-set

An article's file-set is its body renditions plus supplementary material, each a
`File` reference (no bytes). `list_files` enumerates; `fetch_file` materialises.

### `list_files`

```python
async def list_files(         # also Session.list_files(self, ...)
    article_ids: ArticleIds,
    *,
    sources: Sequence[FileSource] | None = None,
    kind: FileKind | None = None,
    credentials: Mapping[str, object] | None = None,
) -> tuple[File, ...]
```

Enumerate the file-set across **all** `sources` (a union, not first-wins).
`kind` optionally keeps only `BODY` or only `SUPPLEMENTARY` files; a source
whose `kinds` excludes it is not asked, so `kind=FileKind.SUPPLEMENTARY` asks
`PmcOaFetcher` alone of the default sources. `sources` defaults to
[`default_file_sources()`](#default_file_sources).

Raises `ListingError` when a source cannot complete its listing. Nothing is
returned, not even the other sources' files, so a union missing that source's
files is never mistaken for a complete one. Unlike `fetch_body` and
`fetch_file`, whose `None` lets a ladder move on, a listing has no next rung:
the caller records what it returns as the file-set.

Every bundled source raises it:

- `PmcOaFetcher`: a transport failure or non-200 status on any page (after the
  session's retries), a page it cannot read in full, or a continuation token
  that repeats.
- `UnpaywallFileSource`, `SemanticScholarFileSource`, `CrossrefFileSource`,
  `SpringerFileSource`: each makes one lookup, and raises on a transport
  failure, an error status (after the session's retries), a redirect or a 200
  it cannot read. "The upstream has no record of the article" is not a failure
  and lists nothing: a 404 from Unpaywall, Semantic Scholar or Crossref, and a
  200 whose `records` is empty from Springer (a 200 without `records` is a
  failure). One redirect is followed:
  Crossref's from an aliased DOI to its primary record.

So a listing fails while any one source that makes a request is failing. A
throttled or unavailable upstream may answer a later retry; the keyless Semantic
Scholar endpoint draws on a rate-limited pool shared by every keyless caller,
and a `semantic_scholar_api_key` takes a caller out of it. A contact or
credential the upstream refuses fails every listing until it is corrected:
Springer answers a bad key with a 401, Unpaywall a missing or placeholder email
with a 422, which it also sends to an email over its rate limit. Inside a
[`scope`](#sessionscope) a 4xx other than 429 is cached, so that answer stands
until the scope ends.

`ListingError.source` is the `name` of the source that failed (`None` when a
source's own `list_files` is called directly), and the underlying transport or
parse error, when there is one, is chained as `__cause__`. To record a file-set
without the sources that fail, list again without each; inside a
[`scope`](#sessionscope) the sources that answered are served from the cache:

```python
sources = list(default_file_sources())
lacking = []  # names of the sources the recorded file-set is missing
async with session.scope() as s:
    while True:
        try:
            files = await s.list_files(ids, sources=sources)
            break
        except ListingError as e:
            lacking.append(e.source)
            sources = [src for src in sources if src.name != e.source]
```

An empty tuple means every source asked completed its listing and none listed a
file of the `kind` asked for. A source makes no request and lists nothing when
it lacks what the request needs: an identifier in `article_ids` (no `pmcid` for
`PmcOaFetcher`), a contact for `UnpaywallFileSource`, a `springer_meta_api_key`
for `SpringerFileSource`. That is not an error, so a file-set recorded without
a contact or without the Springer key holds nothing from that source and
nothing says so: configure both to have those sources asked.

### `fetch_file`

```python
async def fetch_file(         # also Session.fetch_file(self, ...)
    file: File,
    *,
    sources: Sequence[FileSource] | None = None,
    credentials: Mapping[str, object] | None = None,
) -> Blob | None
```

Download one `File`'s bytes, routing to the source whose `name` matches
`file.source`. Returns `None` when no registered source claims it.

### `FileSource` protocol

```python
class FileSource(Protocol):
    name: str
    kinds: frozenset[FileKind]

    async def list_files(
        self,
        article_ids: ArticleIds,
        *,
        credentials: Mapping[str, object] | None = None,
        http: Http,
    ) -> tuple[File, ...]

    async def fetch_file(
        self,
        file: File,
        *,
        credentials: Mapping[str, object] | None = None,
        http: Http,
    ) -> Blob | None
```

A `list_files` that cannot complete its listing raises `ListingError` rather
than return the files gathered before the failure, or none. An empty tuple
states that the source found no file: its upstream holds none for the article,
or the source did not ask for want of an identifier, contact or credential.
`kinds` names every
`FileKind` the source can list and is required: `Session.list_files` raises
`TypeError` for a source whose `kinds` is not a frozenset of `FileKind`, and
`ValueError` for a listed file of a kind its source does not declare.

### Bundled file sources

| Class | `name` | Needs | Yields |
| --- | --- | --- | --- |
| `PmcOaFetcher()` | `pmc_oa_s3` | `pmcid` | JATS/PDF body renditions + supplementary material |
| `UnpaywallFileSource(*, email=None)` | `unpaywall` | `doi` + a contact | the best-OA-location PDF as a `BODY` `application/pdf` `File` |
| `SemanticScholarFileSource()` | `semantic_scholar` | `doi`, `pmid` or `pmcid` | the `openAccessPdf` URL as a `BODY` `application/pdf` `File` |
| `CrossrefFileSource()` | `crossref_tdm` | `doi` | text-mining `link[]` (PDF + XML) as `BODY` renditions, `media_type` from `content-type` |
| `SpringerFileSource()` | `springer` | `doi` + `springer_meta_api_key` | the Springer openURL PDF as a `BODY` `application/pdf` `File` |

`PmcOaFetcher` appears here as well as in the fetcher ladder — one class
implementing both `Fetcher` and `FileSource`, because the PMC OA bucket serves
the body *and* enumerates the file-set from the same S3 prefix. There is no
separate `PmcOaFileSource`.

A discovered PDF surfaces in the file-set as a `BODY` rendition
(`media_type='application/pdf'`) — never through `fetch_body`, which stays
XML-only. `UnpaywallFileSource` reuses the same DOI-keyed record as
`resolve_access`; inside a [`scope`](#sessionscope) the record is fetched once.
`SemanticScholarFileSource` reads an optional S2 key from
`credentials['semantic_scholar_api_key']` (higher pace; the keyless endpoint
works without it). `SpringerFileSource` uses the Meta API
(`credentials['springer_meta_api_key']`) for the openURL PDF + `openaccess`
flag; a non-OA article's `File` is marked `credential_key=INSTITUTIONAL` (see
[Credentials](#credentials)) so the consumer routes the fetch through an
entitled client. `fetch_file` follows redirects (the openURL resolves to the
PDF).

### `default_file_sources`

```python
def default_file_sources() -> tuple[FileSource, ...]
```

The sources `list_files`/`fetch_file` query by default: `PmcOaFetcher`,
`UnpaywallFileSource`, `SemanticScholarFileSource`, `CrossrefFileSource` and
`SpringerFileSource`. A source with no usable identifier, contact or credential
makes no request and lists nothing.

## Resolvers

A resolver enriches an `ArticleIds` bundle so the fetch ladder can act.

### `Resolver`

```python
Resolver = Callable[[ArticleIds, Http], Awaitable[ArticleIds]]
```

Any async `(ArticleIds, Http) -> ArticleIds` is a resolver. It should fill gaps
via `ArticleIds.merge` and never overwrite a known identifier. The `Http` is
threaded at call time — the session running the resolver supplies it — so a
resolver holds no client of its own.

### `chain`

```python
def chain(*resolvers: Resolver) -> Resolver
```

Compose resolvers into one, run in order, stopping early once `pmid`, `pmcid`,
and `doi` — the resolvable identifiers (see [`ArticleIds`](#articleids)) — are
all known. Put your own resolver first, fallbacks after.

### `default_resolver`

```python
def default_resolver() -> Resolver
```

A batteries-included, keyless chain: `EuropePmcResolver` + `NcbiIdConverterResolver`.

### Bundled resolvers

Each is importable from `litfetch.resolvers`, constructed with its config, then
passed to `fetch_body(resolver=...)` (directly or via `chain`). Each is a no-op
when the bundle lacks an identifier it can key on.

```python
EuropePmcResolver()
# pmid -> pmcid via the Europe PMC search API.

NcbiIdConverterResolver(*, tool='litfetch')
# any of pmid/pmcid/doi cross-referenced via NCBI ID Converter; always keyless.
# tool + the session contact (if any) identify the caller per NCBI policy.

SemanticScholarResolver(*, api_key=None)
# identifiers cross-referenced via Semantic Scholar's externalIds endpoint;
# api_key optional (the public endpoint is keyless but rate-limited). Paces at
# the keyed or unkeyed S2 rate depending on api_key.
```

Resolvers stand alone as cross-reference tools — call one directly on an
`ArticleIds` inside a session (`await EuropePmcResolver()(ids, session)`) without
fetching anything.

### Batch resolution

Resolving one `ArticleIds` at a time re-pays each source's per-source rate domain
per paper. A `BatchResolver` enriches a whole sequence in one pass, collapsing N
lookups into `ceil(N / cap)` requests. Use it as an upfront pre-pass over a
corpus, then fetch each body with an already-complete bundle
(`fetch_body(enriched, resolver=None)`); `fetch_body` itself is unchanged.

```python
BatchResolver = Callable[
    [Sequence[ArticleIds], Http],
    Awaitable[tuple[Sequence[ArticleIds], set[int]]],
]
```

Length- and order-preserving: result element `i` is input element `i`, merged
(never overwriting a known id).

The `set[int]` is the **abandoned indices**. An index is a position in the input
sequence — index `i` means "the whole `ArticleIds` at `batch[i]`", so the caller
retries with `[batch[i] for i in abandoned]`. It is *not* a per-id-field flag: an
`ArticleIds` never fails partially. An element is abandoned when it is still
incomplete **and** some source gave up on it after retry-exhaustion (a transport
failure, or a 429/5xx that outlived every retry) — never answered, as opposed to
answered-with-no-match. Whatever a source *did* resolve for that element is still
merged in; the index only says "un-answered, worth retrying". A genuine absence
is never in the set, so retrying the abandoned slice converges instead of
re-running (and re-paying for) the whole batch.

Indices rather than the bundles themselves because the result is already aligned
to the input by position, and because a repeated id resolves once but occupies
several positions — indices name every position to retry without collapsing the
repeats. The failure signal rides this tuple, so `ArticleIds` stays `str | None`
(an id is known or not — a lookup's outcome is not a property of the id).

```python
def chain_batch(*resolvers: BatchResolver, required: Iterable[str] = litfetch.ids.RESOLVABLE) -> BatchResolver
```

Composes batch resolvers, feeding each only the elements still missing a
`required` field (the per-element analogue of `chain`'s early-stop). `required`
is parameterizable: a caller resolving for the PMC ladder passes `('pmcid',)` so
later resolvers don't chase a `doi`/`pmid` the ladder never keys on. It may name
only resolvable identifiers (see [`ArticleIds`](#articleids)); anything else
raises `ValueError`. An index is in the returned abandoned set iff the element is
*still* incomplete on `required` and some resolver abandoned it; one a later
resolver completed is dropped.

```python
def default_batch_resolver(*, openalex_api_key=None) -> BatchResolver
```

The batteries-included chain, symmetric with `default_resolver` and reaching the
same coverage: `NcbiIdConverterBatchResolver` → `EuropePmcBatchResolver` →
`OpenAlexResolver`. Keyless unless `openalex_api_key` is given, which goes to
`OpenAlexResolver(api_key=...)`.

```python
NcbiIdConverterBatchResolver(*, tool='litfetch')
# any of pmid/pmcid/doi, one auto-detecting call per 200-id chunk (no idtype, so
# a mixed-scheme batch resolves together). Shares the record mapping with the
# per-item NcbiIdConverterResolver.

EuropePmcBatchResolver()
# pmid -> pmcid, OR-ing each 100-pmid chunk into one EXT_ID search. Covers the
# UKPMC-only PMC ids NCBI lacks — why the batch chain reaches per-item parity.

OpenAlexResolver(*, api_key=None)
# doi -> pmid/pmcid via the works filter, 50 DOIs/call, id-only (no bibliographic
# record). Covers the doi-bearing papers NCBI could not route. The session
# contact is sent as mailto (polite pool); paces at Rate.OPENALEX. Without a key,
# requests share OpenAlex's small per-IP keyless daily budget; a key is sent as
# the api_key query parameter and draws on its own budget. Raises ValueError on
# an empty key or one holding whitespace.
```

Each dedups repeated ids on the wire (one lookup per distinct id, fanned back to
every matching index) and self-chunks at its own cap; concurrency is bounded by
the session's per-host pacer, not a per-resolver knob. A source with no bulk
endpoint is simply not offered as a `BatchResolver` — compose it per-item and own
that cost visibly rather than laundering N requests behind a batch signature.

## Access terms

litfetch reports the licence / OA status of a fetched artifact (see `CONTEXT.md`)
but returns it **raw** — mapping to an SPDX id is the consumer's job. The
`basis` field records where the term came from.

### `extract_source_metadata`

```python
def extract_source_metadata(blob: Blob) -> SourceMetadata
```

Read the licence *from the body bytes* — JATS `<permissions>/<license>` or
Elsevier `<openaccessUserLicense>` — with `basis='artifact'` (authoritative for
exactly those bytes). A JATS article is read from the `<permissions>` of its
`<article-meta>`, then from a `<license>` placed directly in the
`<article-meta>`; a BITS `<book-part-wrapper>` (a Bookshelf book part) from the
`<permissions>` of the part's own `<book-part-meta>` first, then of the book's
`<book-meta>`, so the part's terms win over the book's. A `<permissions>`
anywhere else in such a document (a figure's) states no terms for it. Any other
document — a BITS `<book>`, or an article with no `<article-meta>` — is
searched whole: its elements are tried in document order, and the first whose
child `<license>` elements state terms is read.

For JATS, `licence` is the URL the `<license>` states — its own `xlink:href`,
else its first `<ali:license_ref>` not marked `specific-use="textmining"` (or
`"tdm"`), else the Creative Commons licence its `<ext-link>`s name when they
name one (the deed and its legal code are one licence; a deed beside a CC0
data waiver is two), else its first text-mining `<ali:license_ref>` — and only
when it states none, its `license-type` word, then its text. Any other
`<ext-link>` (a permissions desk, a publisher's terms page) is prose, not a
statement of the licence. When one element holds several `<license>` elements
the first that states terms is read, except that one whose URL is a text-mining
`<ali:license_ref>` is passed over for a sibling that states terms of any kind,
a word or text included.

An `<ali:license_ref>` is read as stated: its `start_date` is not consulted, so
a licence dated to start after an embargo is reported before that date.

A document that parses and states no licence returns `licence` and `access`
`None` with `basis='artifact'`; the root element is not checked, so this holds
for any well-formed XML under a JATS or Elsevier media type. An empty
`SourceMetadata` (all `None`) means the bytes were not read: a media type that
carries no licence (e.g. PDF), or a body that does not parse. Synchronous — it
parses bytes you already hold.

### `resolve_access`

```python
async def resolve_access(     # also Session.resolve_access(self, ...)
    article_ids: ArticleIds,
    *,
    email: str | None = None,
) -> SourceMetadata
```

Assert the licence / OA status from **Unpaywall**, keyed on the DOI, with
`basis='unpaywall'` — for a paper whose bytes carry none. Returns an empty
`SourceMetadata` when there is no DOI, Unpaywall has no record of it, or the
record states neither. Unpaywall **requires** an `email`; it defaults to the
session `contact` and can be overridden here. With neither, `resolve_access`
raises `ValueError`, whatever `article_ids` holds; it raises the same for an
`article_ids.doi` that is not a valid DOI.

Raises `AccessLookupError` when the lookup fails — a transport failure, a status
other than 200 or 404 (after the session's retries) or a record it cannot read —
so "no answer" is never returned as "no terms". The statuses and their caching
are those of `UnpaywallFileSource` under [`list_files`](#list_files); the
underlying transport or parse error, when there is one, is chained as
`__cause__`.

## Relations

### `related_ids`

```python
async def related_ids(        # also Session.related_ids(self, ...)
    article_ids: ArticleIds,
) -> tuple[Related, ...]
```

Find preprint/published counterparts, keyed on the DOI: follows bioRxiv/medRxiv
preprints to their published version (details API) and consults Crossref
relations bidirectionally. Each hit is a single-DOI `ArticleIds` tagged with its
`RelationType`. Empty when there is no DOI or nothing links; a lookup that fails
contributes nothing.

### `Related`

```python
class Related(NamedTuple):
    relation: RelationType
    ids: ArticleIds
```

### `RelationType`

```python
class RelationType(enum.Enum):
    PREPRINT = 'preprint'
    PUBLISHED = 'published'
```

## Data types

### `Blob`

```python
@dataclasses.dataclass(frozen=True)
class Blob:
    file: File       # the reference this blob materialises
    content: bytes   # the fetched bytes
```

### `File`

```python
@dataclasses.dataclass(frozen=True)
class File:
    kind: FileKind
    source: str                      # name of the source that can fetch it
    media_type: str | None = None
    uri: str | None = None           # upstream location; fetched on demand
    filename: str | None = None
    credential_key: str | None = None
    size_bytes: int | None = None
    description: str | None = None
```

A reference to one file in the file-set, hosted upstream — not its bytes. Only
litfetch can construct one (it knows the upstream layout and auth).

### `FileKind`

```python
class FileKind(enum.Enum):
    BODY = 'body'                    # the article full text
    SUPPLEMENTARY = 'supplementary'  # figures, datasets, tables
```

### `SourceMetadata`

```python
@dataclasses.dataclass(frozen=True)
class SourceMetadata:
    licence: str | None = None   # raw: the stated URL, else license-type or text
    access: str | None = None    # raw: e.g. 'open-access', an Unpaywall oa_status
    basis: str | None = None     # 'artifact' (from bytes) or 'unpaywall' (asserted)
```

## Errors

```python
class UpstreamError(Exception)           # .status: int | None
class ListingError(UpstreamError)        # .source: str | None
class AccessLookupError(UpstreamError)
```

`UpstreamError` is the base of the errors raised when an upstream gave no usable
answer: `ListingError` from [`list_files`](#list_files) and `AccessLookupError`
from [`resolve_access`](#resolve_access). Catch it to handle both alike. The
record lookups those are built on (`litfetch.crossref.fetch_work`,
`litfetch.unpaywall.fetch_record`, `litfetch.semantic_scholar.fetch_paper`)
raise a subclass of it when called directly.

`status` is the HTTP status the upstream answered with, when that status is the
failure, and `None` for a transport failure or a response that could not be
read. A 429 or a 5xx may clear on a later retry; a 401 or 403 recurs until the
credential is corrected; a 3xx is a redirect the lookup did not follow. Unpaywall's 422 does not say which: it sends one both
for an email it refuses and for an email over its rate limit.

Not every operation raises on a failed lookup. [`related_ids`](#related_ids)
and the bundled resolvers log one and return what they had, since for them a
missing answer leaves the caller's input as it was.

## Credentials

`credentials` is a plain mapping of per-user keys, passed through to whichever
fetcher/source needs one. Recognised keys:

| Key | Used by | For |
| --- | --- | --- |
| `elsevier_api_key` | `ElsevierFetcher` | a per-user [dev.elsevier.com](https://dev.elsevier.com) key (not a shared service key) |
| `springer_api_key` | `SpringerFetcher` | a per-user [dev.springernature.com](https://dev.springernature.com) OpenAccess API key |
| `springer_meta_api_key` | `SpringerFileSource` | a Springer Meta API key (distinct from the OpenAccess key; the two are not interchangeable) |
| `semantic_scholar_api_key` | `SemanticScholarFileSource` | an optional S2 key; raises the request pace (the endpoint is keyless otherwise) |

A fetcher whose credential is absent simply declines (returns `None`); it is not
an error.

**`INSTITUTIONAL` marker.** A `File.credential_key` is normally a key in this
map. The exception is `litfetch.INSTITUTIONAL` (`'litfetch:institutional'` — the
`litfetch:` prefix keeps it from colliding with a user credentials key): it marks a
file that needs *institutional entitlement* — a subscription reached through an
EZproxy-style client — rather than a map key. `SpringerFileSource` sets it on a
non-OA article's PDF. The consumer routes such a file through its entitled
`client_factory` (see [Sessions and HTTP](#sessions-and-http)); an openly-fetchable
file leaves `credential_key` `None`.

## Serialisation

`litfetch.serde` maps the data types to/from JSON-able `dict`s so a consumer can
persist a file-set in its own store. litfetch owns the *structure*, not the wire
format or storage. Each type has a `*_to_dict` / `*_from_dict` pair:
`article_ids`, `file`, `source_metadata`. These live in `litfetch.serde` and are
not re-exported at the top level — reach them via `from litfetch import serde`.

## Sessions and HTTP

A `Session` owns the HTTP client and the per-host pacing state, and it is the
object callers hold to run litfetch (see [ADR 0001](adr/0001-http-session-seam.md)).
The operations are methods on it; the source and resolver layers receive it as
the `Http` they issue requests on. `Http`, `Rate`, and `RetryPolicy` live in
`litfetch._http` and are re-exported at the top level.

### `Session`

```python
class Session:
    def __init__(
        self,
        *,
        client_factory: Callable[[], httpx2.AsyncClient] | None = None,
        retry: RetryPolicy = <default>,
        timeout: float = 30.0,
        contact: str | None = None,
    ) -> None
    async def __aenter__(self) -> Session   # builds the client via client_factory
    async def __aexit__(self, *exc) -> None  # closes it (a scope leaves it open)
    def scope(self) -> Session               # child with its own cache; see below
    @property
    def client(self) -> httpx2.AsyncClient    # escape hatch; valid only in-context
    async def get(self, url, *, params=None, headers=None, rate=Rate.DEFAULT,
                  follow_redirects=False) -> httpx2.Response
    # operations: fetch_body, list_files, fetch_file, resolve_access, related_ids
```

An async context manager. `client_factory` is the injection point for a proxy,
an institutional EZproxy (see [Institutional access](institutional-access.md)),
or CA-cert configuration; the default builds a client with a litfetch
`User-Agent` and `timeout`. `contact` (an email) is the caller's polite-pool
identity — see [Contact](#contact) below. `get` paces per `rate` then issues a
retrying GET (see [`RetryPolicy`](#retrypolicy)) — and, inside a `scope`, serves
a repeat request from cache; `client` exposes the raw `httpx2.AsyncClient` for
what `get` doesn't cover (POST, streaming). `follow_redirects` is off by default
(an API move should surface, not be chased silently); `fetch_file` downloads
pass it through to follow publisher PDF redirects.

```python
async with litfetch.Session() as s:
    blob = await s.fetch_body(ids)
    files = await s.list_files(ids)   # same session: shares pool + pacing
```

### `Session.scope`

```python
def scope(self) -> Session
```

Returns a child session sharing the parent's client and pacing state but with
its own short-lived response cache. Enter one per unit of work (a paper): inside
it, `get` caches a *deterministic* response (2xx and 4xx-except-429; never a
transient 5xx/429) keyed by URL + params + headers, so a duplicate request is
served without a round-trip. The cache dies when the scope exits, so it cannot
grow across a run; a bare session (no scope) does not cache.

```python
async with litfetch.Session() as session:      # long-lived: pool + pacing
    for pid in paper_ids:
        async with session.scope() as s:        # short-lived: cache
            await s.fetch_body(ArticleIds(pmid=pid), resolver=resolver)
```

### `Http`

```python
class Http(Protocol):
    async def get(
        self,
        url: str,
        *,
        params: Mapping[str, str | int] | None = None,
        headers: Mapping[str, str] | None = None,
        rate: Rate = Rate.DEFAULT,
        follow_redirects: bool = False,
    ) -> httpx2.Response
```

The one-method surface a source or resolver depends on. `Session` implements it.
A third-party fetcher receives an `Http`, calls `.get(...)`, and is faked in a
test with any object exposing that method.

### `Rate`

```python
class Rate(enum.Enum):
    DEFAULT       # no throttle (S3, publisher CDNs)
    NCBI_UNKEYED  # ~3 req/s
    NCBI_KEYED    # ~10 req/s
    S2_UNKEYED    # ~1 req/s (Semantic Scholar public pool)
    S2_KEYED      # ~10 req/s
```

A named politeness rate chosen at the call site (key-presence decides
keyed/unkeyed). `rate.min_interval` is the minimum seconds between requests to
one host; the timing state is shared per host on the `Session`.

### `RetryPolicy`

```python
@dataclasses.dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    base_delay: float = 0.5   # seconds; exponential-with-jitter backoff
    max_delay: float = 8.0
```

Governs `Session.get`'s retry of a transport error or a retryable status (429,
500, 502, 503, 504); a 429/503 `Retry-After` (integer seconds) overrides the
backoff, capped at `max_delay`. Lives in `litfetch._http`; pass a custom one via
`Session(retry=...)`.

### Contact

litfetch ships **no default contact email** — the maintainer's address is not
baked into the package. Set `Session(contact='you@example.org')` to identify
your calls; it flows to two places:

- the default `client_factory`'s `User-Agent` — `litfetch/<version>
  (mailto:<contact>)` (bare `litfetch/<version>` when unset), which Crossref
  reads for its polite pool;
- the polite-pool **params** — Unpaywall's required `email`, NCBI's `email` —
  via `http.contact`, which the sources read at request time.

A `scope` inherits its parent's `contact`. Without a contact: the User-Agent
carries no `mailto`, NCBI/Crossref omit the param (they still answer, just
outside the polite pool), and **Unpaywall is not asked** (it requires an email):
`UnpaywallFileSource` lists nothing and `resolve_access` raises `ValueError`.
For a one-shot, `resolve_access(..., email=...)` and
`UnpaywallFileSource(email=...)` take the contact directly.
