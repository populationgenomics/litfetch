"""Tests for the fetch seam: fetchers, the ladder, and the file-set."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence

import httpx2
import pytest

import litfetch
from litfetch import _http, artifacts, crossref, fetchers, ids, semantic_scholar, sessions, unpaywall
from tests import conftest

_DOI = '10.1016/j.test.2024.01.001'
_ELS_CREDS = {'elsevier_api_key': 'k'}
_EMAIL = 'test@example.org'  # Unpaywall requires an email; litfetch ships no default


def _xml_path(numeric: str, version: int) -> str:
    return f'/PMC{numeric}.{version}/PMC{numeric}.{version}.xml'


async def _fetch(
    fetcher: fetchers.Fetcher,
    article_ids: ids.ArticleIds,
    *,
    credentials: Mapping[str, object] | None = None,
) -> artifacts.Blob | None:
    """Run a fetcher directly inside an ephemeral session (built after patch_transport)."""
    async with sessions.Session() as s:
        return await fetcher.fetch(article_ids, credentials=credentials, http=s)


# --- PMC OA S3 fetch -----------------------------------------------------


async def test_pmc_oa_fetcher_short_circuits_when_no_pmcid() -> None:
    assert await _fetch(fetchers.PmcOaFetcher(), ids.ArticleIds(pmid='1'), credentials=None) is None


async def test_pmc_oa_fetcher_returns_jats_artifact(patch_transport: conftest.InstallTransport) -> None:
    patch_transport({f'GET {_xml_path("9", 1)}': [httpx2.Response(200, content=conftest.MINIMAL_JATS)]})
    blob = await _fetch(fetchers.PmcOaFetcher(), ids.ArticleIds(pmcid='PMC9'), credentials=None)
    assert blob is not None
    assert blob.file.kind is artifacts.FileKind.BODY
    assert blob.file.source == 'pmc_oa_s3'
    assert blob.file.media_type == artifacts.JATS_XML
    assert blob.file.uri == fetchers._pmc_versioned_xml_url('9', 1)
    assert blob.content == conftest.MINIMAL_JATS


async def test_pmc_oa_fetcher_falls_through_404s(patch_transport: conftest.InstallTransport) -> None:
    transport = patch_transport(
        {
            f'GET {_xml_path("9", 1)}': [httpx2.Response(404)],
            f'GET {_xml_path("9", 2)}': [httpx2.Response(404)],
            f'GET {_xml_path("9", 3)}': [httpx2.Response(200, content=conftest.MINIMAL_JATS)],
        }
    )
    blob = await _fetch(fetchers.PmcOaFetcher(), ids.ArticleIds(pmcid='PMC9'), credentials=None)
    assert blob is not None
    assert len(transport.calls) == 3


async def test_pmc_oa_fetcher_returns_none_when_all_404(patch_transport: conftest.InstallTransport) -> None:
    patch_transport(
        {f'GET {_xml_path("9", v)}': [httpx2.Response(404)] for v in range(1, fetchers._PMC_OA_MAX_VERSION + 1)}
    )
    assert await _fetch(fetchers.PmcOaFetcher(), ids.ArticleIds(pmcid='PMC9'), credentials=None) is None


# --- fetch_body dispatcher -----------------------------------------------


class _FakeFetcher:
    def __init__(
        self,
        name: str,
        blob: artifacts.Blob | None,
        requires: frozenset[str] = frozenset(),
    ) -> None:
        self.name = name
        self.requires = requires
        self._blob = blob
        self.calls: list[ids.ArticleIds] = []
        self.last_credentials: Mapping[str, object] | None = None

    async def fetch(
        self,
        article_ids: ids.ArticleIds,
        *,
        credentials: Mapping[str, object] | None = None,
        http: _http.Http | None = None,
    ) -> artifacts.Blob | None:
        del http
        self.calls.append(article_ids)
        self.last_credentials = credentials
        return self._blob


class _SpyResolver:
    def __init__(self, returns: ids.ArticleIds) -> None:
        self._returns = returns
        self.calls = 0

    async def __call__(self, article_ids: ids.ArticleIds, http: object) -> ids.ArticleIds:
        del http
        self.calls += 1
        return article_ids.merge(self._returns)


def _ok(source: str = 'fake') -> artifacts.Blob:
    return artifacts.Blob(
        file=artifacts.File(
            kind=artifacts.FileKind.BODY,
            source=source,
            media_type=artifacts.JATS_XML,
            uri=f'https://example/{source}',
        ),
        content=b'<x/>',
    )


async def test_dispatcher_first_non_none_wins() -> None:
    f1 = _FakeFetcher('first', blob=None)
    f2 = _FakeFetcher('second', blob=_ok('second'))
    f3 = _FakeFetcher('third', blob=_ok('third'))
    blob = await sessions.fetch_body(ids.ArticleIds(pmcid='PMC1'), fetchers=(f1, f2, f3))
    assert blob is not None
    assert blob.file.source == 'second'
    assert len(f1.calls) == 1
    assert len(f2.calls) == 1
    assert f3.calls == []


async def test_dispatcher_returns_none_when_all_none() -> None:
    ladder = (_FakeFetcher('a', None), _FakeFetcher('b', None))
    assert await sessions.fetch_body(ids.ArticleIds(pmcid='PMC1'), fetchers=ladder) is None


async def test_dispatcher_passes_ids_and_credentials() -> None:
    f = _FakeFetcher('only', blob=None)
    await sessions.fetch_body(ids.ArticleIds(pmcid='PMC42', doi=_DOI), fetchers=(f,), credentials=_ELS_CREDS)
    assert f.calls[0] == ids.ArticleIds(pmcid='PMC42', doi=_DOI)
    assert f.last_credentials == _ELS_CREDS


async def test_resolver_not_called_when_fetcher_already_satisfied() -> None:
    resolver = _SpyResolver(ids.ArticleIds(pmcid='PMCx'))
    f = _FakeFetcher('s', blob=_ok('s'), requires=frozenset({'pmcid'}))
    blob = await sessions.fetch_body(ids.ArticleIds(pmcid='PMC1'), resolver=resolver, fetchers=(f,))
    assert blob is not None
    assert resolver.calls == 0


async def test_resolver_called_once_and_memoised() -> None:
    resolver = _SpyResolver(ids.ArticleIds(pmcid='PMC1'))
    f1 = _FakeFetcher('first', blob=None, requires=frozenset({'pmcid'}))
    f2 = _FakeFetcher('second', blob=_ok('second'), requires=frozenset({'pmcid'}))
    blob = await sessions.fetch_body(ids.ArticleIds(pmid='1'), resolver=resolver, fetchers=(f1, f2))
    assert blob is not None
    assert blob.file.source == 'second'
    assert resolver.calls == 1
    assert f1.calls[0] == ids.ArticleIds(pmid='1', pmcid='PMC1')


async def test_fetcher_skipped_when_still_unsatisfiable_after_resolve() -> None:
    resolver = _SpyResolver(ids.ArticleIds())  # adds nothing
    f = _FakeFetcher('needs_doi', blob=_ok('needs_doi'), requires=frozenset({'doi'}))
    blob = await sessions.fetch_body(ids.ArticleIds(pmid='1'), resolver=resolver, fetchers=(f,))
    assert blob is None
    assert resolver.calls == 1
    assert f.calls == []


async def test_fetch_body_skips_unsatisfied_fetchers_without_resolver() -> None:
    f = _FakeFetcher('needs_doi', blob=_ok('needs_doi'), requires=frozenset({'doi'}))
    assert await sessions.fetch_body(ids.ArticleIds(pmid='1'), fetchers=(f,)) is None
    assert f.calls == []


async def test_resolver_not_called_for_a_requirement_no_resolver_supplies() -> None:
    # A missing bookid is not a reason to resolve: nothing in RESOLVABLE is wanted.
    resolver = _SpyResolver(ids.ArticleIds(pmcid='PMCx'))
    f = _FakeFetcher('needs_bookid', blob=_ok('needs_bookid'), requires=frozenset({'bookid'}))
    assert await sessions.fetch_body(ids.ArticleIds(pmid='1'), resolver=resolver, fetchers=(f,)) is None
    assert resolver.calls == 0
    assert f.calls == []


async def test_default_dispatcher_returns_pmc_oa_end_to_end(patch_transport: conftest.InstallTransport) -> None:
    patch_transport({f'GET {_xml_path("9", 1)}': [httpx2.Response(200, content=conftest.MINIMAL_JATS)]})
    blob = await sessions.fetch_body(ids.ArticleIds(pmcid='PMC9'))
    assert blob is not None
    assert blob.file.source == 'pmc_oa_s3'


def test_default_fetchers_order() -> None:
    assert [f.name for f in fetchers.default_fetchers()] == [
        'europe_pmc_bookshelf',
        'pmc_oa_s3',
        'europe_pmc',
        'elsevier_oa',
        'springer_oa',
    ]


# --- Europe PMC ----------------------------------------------------------

_EPMC_FT_PATH = '/europepmc/webservices/rest/PMC9/fullTextXML'
# Europe PMC's answer for an id it has no copy of: HTTP 200 with this envelope (the article
# endpoint 404s instead; the book endpoint only ever does this).
_EPMC_MISS_BEAN = (
    b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    b'<fullTextXMLBean><fullTextXML><pmId>NBK999999999</pmId>'
    b'<message>Article is not either Open Access article or a valid NBK/PM ID</message>'
    b'<isOpenAccess>N</isOpenAccess></fullTextXML></fullTextXMLBean>'
)


async def test_europe_pmc_fetches_for_known_pmcid(patch_transport: conftest.InstallTransport) -> None:
    transport = patch_transport({f'GET {_EPMC_FT_PATH}': [httpx2.Response(200, content=conftest.MINIMAL_JATS)]})
    blob = await _fetch(fetchers.EuropePmcFetcher(), ids.ArticleIds(pmcid='PMC9'), credentials=None)
    assert blob is not None
    assert blob.file.source == 'europe_pmc'
    assert blob.file.media_type == artifacts.JATS_XML
    assert len(transport.calls) == 1


async def test_europe_pmc_short_circuits_without_pmcid() -> None:
    assert await _fetch(fetchers.EuropePmcFetcher(), ids.ArticleIds(pmid='9'), credentials=None) is None


async def test_europe_pmc_returns_none_on_404(patch_transport: conftest.InstallTransport) -> None:
    patch_transport({f'GET {_EPMC_FT_PATH}': [httpx2.Response(404)]})
    assert await _fetch(fetchers.EuropePmcFetcher(), ids.ArticleIds(pmcid='PMC9')) is None


# --- Europe PMC Bookshelf ------------------------------------------------

_BOOKID = 'NBK1247'
_EPMC_BOOK_URL = f'{fetchers._EUROPE_PMC_BASE}/{_BOOKID}/bookXML'
_EPMC_BOOK_PATH = f'/europepmc/webservices/rest/{_BOOKID}/bookXML'
_NON_ASCII_DIGITS = 'NBK\u0661\u0662'  # Arabic-Indic digits: a Unicode-aware digit class would accept them
_KELVIN_K = 'NB\u212a1247'  # U+212A KELVIN SIGN: Unicode case-folding maps it onto K


def test_bookshelf_fetcher_requires_only_bookid() -> None:
    assert fetchers.EuropePmcBookshelfFetcher.requires == frozenset({'bookid'})


async def test_bookshelf_fetches_for_known_bookid(patch_transport: conftest.InstallTransport) -> None:
    transport = patch_transport({f'GET {_EPMC_BOOK_PATH}': [httpx2.Response(200, content=conftest.MINIMAL_BITS)]})
    blob = await _fetch(fetchers.EuropePmcBookshelfFetcher(), ids.ArticleIds(bookid=_BOOKID))
    assert blob is not None
    assert blob.file.kind is artifacts.FileKind.BODY
    assert blob.file.source == 'europe_pmc_bookshelf'
    assert blob.file.media_type == artifacts.JATS_XML
    assert blob.file.uri == _EPMC_BOOK_URL
    assert blob.content == conftest.MINIMAL_BITS
    assert len(transport.calls) == 1


@pytest.mark.parametrize('raw', ['nbk1247', ' NBK1247 ', 'Nbk1247'])
async def test_bookshelf_normalises_bookid_into_url(patch_transport: conftest.InstallTransport, raw: str) -> None:
    # The transport is keyed on the canonical path: an un-normalised id would be an unexpected request.
    transport = patch_transport({f'GET {_EPMC_BOOK_PATH}': [httpx2.Response(200, content=conftest.MINIMAL_BITS)]})
    blob = await _fetch(fetchers.EuropePmcBookshelfFetcher(), ids.ArticleIds(bookid=raw))
    assert blob is not None
    assert blob.file.uri == _EPMC_BOOK_URL
    assert transport.calls[0][1] == _EPMC_BOOK_URL


@pytest.mark.parametrize(
    'raw', ['1247', 'NBK', 'NBKx1', 'PMC1247', 'NBK1247/../PMC9', 'NBK1247?x=1', _NON_ASCII_DIGITS, _KELVIN_K]
)
async def test_bookshelf_rejects_malformed_bookid(patch_transport: conftest.InstallTransport, raw: str) -> None:
    patch_transport({})  # any request is unexpected: the id is refused before a URL is built
    with pytest.raises(ValueError, match='Bookshelf accession'):
        await _fetch(fetchers.EuropePmcBookshelfFetcher(), ids.ArticleIds(bookid=raw))


@pytest.mark.parametrize(
    ('fetcher', 'article_ids', 'path'),
    [
        (fetchers.EuropePmcBookshelfFetcher(), ids.ArticleIds(bookid=_BOOKID), _EPMC_BOOK_PATH),
        (fetchers.EuropePmcFetcher(), ids.ArticleIds(pmcid='PMC9'), _EPMC_FT_PATH),
    ],
)
async def test_europe_pmc_declines_a_miss_envelope(
    patch_transport: conftest.InstallTransport, fetcher: fetchers.Fetcher, article_ids: ids.ArticleIds, path: str
) -> None:
    # A 200 whose body is the <fullTextXMLBean> message is "no copy", not a body to hand on.
    patch_transport({f'GET {path}': [httpx2.Response(200, content=_EPMC_MISS_BEAN)]})
    assert await _fetch(fetcher, article_ids) is None


async def test_bookshelf_returns_none_on_empty_body(patch_transport: conftest.InstallTransport) -> None:
    patch_transport({f'GET {_EPMC_BOOK_PATH}': [httpx2.Response(200, content=b'')]})
    assert await _fetch(fetchers.EuropePmcBookshelfFetcher(), ids.ArticleIds(bookid=_BOOKID)) is None


async def test_bookshelf_short_circuits_without_bookid(patch_transport: conftest.InstallTransport) -> None:
    patch_transport({})  # any request is unexpected
    assert await _fetch(fetchers.EuropePmcBookshelfFetcher(), ids.ArticleIds(pmcid='PMC9')) is None


async def test_europe_pmc_warns_on_unexpected_status(
    patch_transport: conftest.InstallTransport, caplog: pytest.LogCaptureFixture
) -> None:
    # Neither a hit nor a "no copy" 404: the fetcher still declines, but says why.
    patch_transport({f'GET {_EPMC_BOOK_PATH}': [httpx2.Response(403)]})
    with caplog.at_level(logging.WARNING, logger='litfetch.fetchers'):
        blob = await _fetch(fetchers.EuropePmcBookshelfFetcher(), ids.ArticleIds(bookid=_BOOKID))
    assert blob is None
    assert 'Unexpected status 403' in caplog.text
    assert _EPMC_BOOK_URL in caplog.text


async def test_ladder_skips_bookshelf_without_bookid(patch_transport: conftest.InstallTransport) -> None:
    patch_transport({})  # any request is unexpected
    blob = await sessions.fetch_body(ids.ArticleIds(pmid='9'), fetchers=[fetchers.EuropePmcBookshelfFetcher()])
    assert blob is None


async def test_default_ladder_serves_bookshelf_book_part(patch_transport: conftest.InstallTransport) -> None:
    patch_transport({f'GET {_EPMC_BOOK_PATH}': [httpx2.Response(200, content=conftest.MINIMAL_BITS)]})
    blob = await sessions.fetch_body(ids.ArticleIds(bookid=_BOOKID))
    assert blob is not None
    assert blob.file.source == 'europe_pmc_bookshelf'


def _pmc_rungs_decline() -> dict[str, list[httpx2.Response]]:
    """Scripts under which every PMC rung of the default ladder 404s for PMC9."""
    scripts = {f'GET {_xml_path("9", v)}': [httpx2.Response(404)] for v in range(1, fetchers._PMC_OA_MAX_VERSION + 1)}
    scripts[f'GET {_EPMC_FT_PATH}'] = [httpx2.Response(404)]
    return scripts


async def test_default_ladder_serves_bookshelf_first_without_resolving(
    patch_transport: conftest.InstallTransport,
) -> None:
    # A present bookid is decisive: one GET, no PMC rung, and no resolver call chasing a PMCID.
    transport = patch_transport({f'GET {_EPMC_BOOK_PATH}': [httpx2.Response(200, content=conftest.MINIMAL_BITS)]})
    resolver = _SpyResolver(ids.ArticleIds(pmcid='PMC9'))
    blob = await sessions.fetch_body(ids.ArticleIds(pmid='9', bookid=_BOOKID), resolver=resolver)
    assert blob is not None
    assert blob.file.source == 'europe_pmc_bookshelf'
    assert resolver.calls == 0
    assert [key for key, _url, _body in transport.calls] == [f'GET {_EPMC_BOOK_PATH}']


async def test_default_ladder_falls_through_to_pmc_when_bookshelf_declines(
    patch_transport: conftest.InstallTransport,
) -> None:
    transport = patch_transport(
        {
            f'GET {_EPMC_BOOK_PATH}': [httpx2.Response(200, content=_EPMC_MISS_BEAN)],
            f'GET {_xml_path("9", 1)}': [httpx2.Response(200, content=conftest.MINIMAL_JATS)],
        }
    )
    blob = await sessions.fetch_body(ids.ArticleIds(pmcid='PMC9', bookid=_BOOKID))
    assert blob is not None
    assert blob.file.source == 'pmc_oa_s3'
    assert transport.calls[0][0] == f'GET {_EPMC_BOOK_PATH}'


async def test_default_ladder_never_resolves_for_a_bookshelf_only_gap(
    patch_transport: conftest.InstallTransport,
) -> None:
    # pmcid and doi are known, so the Bookshelf rung's unmet bookid must not cost a resolver call.
    patch_transport(_pmc_rungs_decline())
    resolver = _SpyResolver(ids.ArticleIds(pmid='1'))
    blob = await sessions.fetch_body(ids.ArticleIds(pmcid='PMC9', doi=_DOI), resolver=resolver)
    assert blob is None
    assert resolver.calls == 0


# --- bioRxiv / medRxiv (opt-in) ------------------------------------------

_BIORXIV_DOI = '10.1101/2020.11.30.403378'
_DETAILS_BIORXIV = f'/details/biorxiv/{_BIORXIV_DOI}'
_DETAILS_MEDRXIV = f'/details/medrxiv/{_BIORXIV_DOI}'
_JATS_URL = 'https://www.biorxiv.org/content/test.source.xml'


def _details(jats_url: str) -> httpx2.Response:
    return httpx2.Response(200, json={'collection': [{'version': '1', 'jatsxml': jats_url}]})


async def test_biorxiv_short_circuits_without_doi() -> None:
    assert await _fetch(fetchers.BiorxivFetcher(), ids.ArticleIds(pmid='1'), credentials=None) is None


async def test_biorxiv_ignores_non_preprint_doi() -> None:
    # Not a CSH-prefix DOI: returns None without any API or impersonated call.
    assert await _fetch(fetchers.BiorxivFetcher(), ids.ArticleIds(doi=_DOI), credentials=None) is None


async def test_biorxiv_fetches_jats_via_impersonation(
    patch_transport: conftest.InstallTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_transport({f'GET {_DETAILS_BIORXIV}': [_details(_JATS_URL)]})
    seen = {}

    async def fake_impersonated(url: str, *, impersonate: str) -> bytes:
        seen['url'] = url
        seen['impersonate'] = impersonate
        return conftest.MINIMAL_JATS

    monkeypatch.setattr(fetchers, '_fetch_impersonated', fake_impersonated)
    blob = await _fetch(fetchers.BiorxivFetcher(), ids.ArticleIds(doi=_BIORXIV_DOI), credentials=None)
    assert blob is not None
    assert blob.file.source == 'biorxiv'
    assert blob.file.media_type == artifacts.JATS_XML
    assert blob.file.uri == _JATS_URL
    assert blob.content == conftest.MINIMAL_JATS
    assert seen == {'url': _JATS_URL, 'impersonate': 'chrome'}


async def test_biorxiv_falls_back_to_medrxiv(
    patch_transport: conftest.InstallTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_transport(
        {
            f'GET {_DETAILS_BIORXIV}': [httpx2.Response(200, json={'collection': []})],
            f'GET {_DETAILS_MEDRXIV}': [_details(_JATS_URL)],
        }
    )

    async def fake_impersonated(url: str, *, impersonate: str) -> bytes:
        del url, impersonate
        return conftest.MINIMAL_JATS

    monkeypatch.setattr(fetchers, '_fetch_impersonated', fake_impersonated)
    blob = await _fetch(fetchers.BiorxivFetcher(), ids.ArticleIds(doi=_BIORXIV_DOI), credentials=None)
    assert blob is not None
    assert blob.file.source == 'biorxiv'


async def test_biorxiv_returns_none_when_no_jats(
    patch_transport: conftest.InstallTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_transport(
        {
            f'GET {_DETAILS_BIORXIV}': [httpx2.Response(200, json={'collection': [{'version': '1'}]})],
            f'GET {_DETAILS_MEDRXIV}': [httpx2.Response(200, json={'collection': []})],
        }
    )

    async def boom(url: str, *, impersonate: str) -> bytes | None:
        del url, impersonate
        raise AssertionError('impersonated fetch must not run without a jatsxml link')

    monkeypatch.setattr(fetchers, '_fetch_impersonated', boom)
    assert await _fetch(fetchers.BiorxivFetcher(), ids.ArticleIds(doi=_BIORXIV_DOI), credentials=None) is None


# --- Elsevier OA ---------------------------------------------------------

_CROSSREF_PATH = '/works/10.1016/j.test.2024.01.001'
_ELS_LINK = 'https://api.elsevier.com/content/article/PII:S123?httpAccept=text/xml'
_ELS_FETCH_PATH = '/content/article/PII:S123'

_ELS_FULL_TEXT = (
    b'<full-text-retrieval-response><originalText><xocs:doc><article><body>'
    b'<ce:sections><ce:section><ce:para>Body text here.</ce:para>'
    b'</ce:section></ce:sections></body></article></xocs:doc></originalText>'
    b'</full-text-retrieval-response>'
)
_ELS_ABSTRACT_ONLY = (
    b'<full-text-retrieval-response><coredata>'
    b'<dc:description>Abstract only.</dc:description></coredata>'
    b'</full-text-retrieval-response>'
)


def _crossref_elsevier_link_resp() -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            'message': {'link': [{'URL': _ELS_LINK, 'content-type': 'text/xml', 'intended-application': 'text-mining'}]}
        },
    )


def test_elsevier_has_body_distinguishes_full_text_from_abstract() -> None:
    assert fetchers._elsevier_has_body(_ELS_FULL_TEXT) is True
    assert fetchers._elsevier_has_body(_ELS_ABSTRACT_ONLY) is False


async def test_elsevier_returns_none_without_caller_key() -> None:
    fetcher = fetchers.ElsevierFetcher()
    assert await _fetch(fetcher, ids.ArticleIds(doi=_DOI), credentials=None) is None
    assert await _fetch(fetcher, ids.ArticleIds(doi=_DOI), credentials={'wiley_tdm_token': 'w'}) is None


async def test_elsevier_returns_none_without_doi() -> None:
    assert await _fetch(fetchers.ElsevierFetcher(), ids.ArticleIds(pmid='1'), credentials=_ELS_CREDS) is None


async def test_elsevier_fetches_elsevier_xml_artifact(patch_transport: conftest.InstallTransport) -> None:
    transport = patch_transport(
        {
            f'GET {_CROSSREF_PATH}': [_crossref_elsevier_link_resp()],
            f'GET {_ELS_FETCH_PATH}': [httpx2.Response(200, content=_ELS_FULL_TEXT)],
        }
    )
    blob = await _fetch(fetchers.ElsevierFetcher(), ids.ArticleIds(doi=_DOI), credentials=_ELS_CREDS)
    assert blob is not None
    assert blob.file.source == 'elsevier_oa'
    assert blob.file.media_type == artifacts.ELSEVIER_XML
    assert blob.content == _ELS_FULL_TEXT
    assert [c[0] for c in transport.calls] == [f'GET {_CROSSREF_PATH}', f'GET {_ELS_FETCH_PATH}']


async def test_elsevier_returns_none_for_non_elsevier_doi(patch_transport: conftest.InstallTransport) -> None:
    transport = patch_transport(
        {
            f'GET {_CROSSREF_PATH}': [
                httpx2.Response(
                    200,
                    json={
                        'message': {'link': [{'URL': 'https://example.com/a.pdf', 'content-type': 'application/pdf'}]}
                    },
                ),
            ],
        }
    )
    assert await _fetch(fetchers.ElsevierFetcher(), ids.ArticleIds(doi=_DOI), credentials=_ELS_CREDS) is None
    assert [c[0] for c in transport.calls] == [f'GET {_CROSSREF_PATH}']


async def test_elsevier_returns_none_on_abstract_only(patch_transport: conftest.InstallTransport) -> None:
    patch_transport(
        {
            f'GET {_CROSSREF_PATH}': [_crossref_elsevier_link_resp()],
            f'GET {_ELS_FETCH_PATH}': [httpx2.Response(200, content=_ELS_ABSTRACT_ONLY)],
        }
    )
    assert await _fetch(fetchers.ElsevierFetcher(), ids.ArticleIds(doi=_DOI), credentials=_ELS_CREDS) is None


# --- Springer OA ---------------------------------------------------------

_SPRINGER_PATH = '/openaccess/jats'
_SPRINGER_CREDS = {'springer_api_key': 'sk'}

# The real OpenAccess response wraps the JATS in a <response> envelope behind a
# DOCTYPE that declares parameter entities (which defusedxml refuses to parse).
_SPRINGER_ENVELOPE = (
    b"<?xml version='1.0'?>\n"
    b'<!DOCTYPE response [\n'
    b'<!ENTITY % article SYSTEM "http://jats.nlm.nih.gov/archiving/1.2/JATS-archivearticle1.dtd">\n]>'
    b'<response><apiMessage>from Springer Nature</apiMessage><records>'
    b'<article dtd-version="1.2" xmlns:xlink="http://www.w3.org/1999/xlink">'
    b'<front><article-meta><title-group><article-title>T</article-title></title-group></article-meta></front>'
    b'<body><sec><p>Full text.</p></sec></body>'
    b'</article></records></response>'
)


async def test_springer_returns_none_without_key() -> None:
    assert await _fetch(fetchers.SpringerFetcher(), ids.ArticleIds(doi=_DOI), credentials=None) is None


async def test_springer_returns_none_without_doi() -> None:
    assert await _fetch(fetchers.SpringerFetcher(), ids.ArticleIds(pmid='1'), credentials=_SPRINGER_CREDS) is None


async def test_springer_fetches_jats_body(patch_transport: conftest.InstallTransport) -> None:
    transport = patch_transport({f'GET {_SPRINGER_PATH}': [httpx2.Response(200, content=_SPRINGER_ENVELOPE)]})
    blob = await _fetch(fetchers.SpringerFetcher(), ids.ArticleIds(doi=_DOI), credentials=_SPRINGER_CREDS)
    assert blob is not None
    assert blob.file.source == 'springer_oa'
    assert blob.file.media_type == artifacts.JATS_XML
    # The envelope and its entity-declaring DOCTYPE are stripped; clean JATS remains.
    assert blob.content.lstrip().startswith(b'<?xml')
    assert b'<article' in blob.content
    assert b'<body' in blob.content
    assert b'<response' not in blob.content
    assert b'<!DOCTYPE' not in blob.content
    # The stored uri must not carry the secret api_key; the key travels only on the request.
    assert 'sk' not in (blob.file.uri or '')
    assert 'api_key' not in (blob.file.uri or '')
    assert 'api_key=sk' in transport.calls[0][1]


async def test_springer_returns_none_without_article_body(patch_transport: conftest.InstallTransport) -> None:
    # A response with no OA article (e.g. non-OA DOI) carries no <body>.
    patch_transport({f'GET {_SPRINGER_PATH}': [httpx2.Response(200, content=b'<response><records/></response>')]})
    assert await _fetch(fetchers.SpringerFetcher(), ids.ArticleIds(doi=_DOI), credentials=_SPRINGER_CREDS) is None


def test_extract_jats_article_skips_wrapper_elements() -> None:
    # The anchor must land on the real <article> root, not a `<article-set>`/
    # `<article-meta>` wrapper that shares its prefix.
    content = (
        b'<response><records><article-set>'
        b'<article dtd-version="1.2"><front><article-meta/></front>'
        b'<body><sec><p>x</p></sec></body></article>'
        b'</article-set></records></response>'
    )
    extracted = fetchers._extract_jats_article(content)
    assert extracted is not None
    assert b'<article-set' not in extracted
    assert b'<article ' in extracted
    assert b'<body' in extracted


# --- file-set listing + fetching -----------------------------------------

# The .xml/.pdf are stem renditions (BODY); figure1.jpg and data.csv are genuine
# SUPPLEMENTARY assets.
_S3_LIST_BODY = b"""<?xml version="1.0" encoding="UTF-8"?>
<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">
  <Name>pmc-oa-opendata</Name>
  <Prefix>PMC9.</Prefix>
  <IsTruncated>false</IsTruncated>
  <Contents><Key>PMC9.1/PMC9.1.xml</Key><Size>1234</Size></Contents>
  <Contents><Key>PMC9.1/PMC9.1.pdf</Key><Size>99999</Size></Contents>
  <Contents><Key>PMC9.1/figure1.jpg</Key><Size>5678</Size></Contents>
  <Contents><Key>PMC9.1/data.csv</Key><Size>42</Size></Contents>
</ListBucketResult>
"""


async def test_list_files_supplementary_excludes_renditions(patch_transport: conftest.InstallTransport) -> None:
    patch_transport({'GET /': [httpx2.Response(200, content=_S3_LIST_BODY)]})
    files = await sessions.list_files(
        ids.ArticleIds(pmcid='PMC9'), sources=(fetchers.PmcOaFetcher(),), kind=artifacts.FileKind.SUPPLEMENTARY
    )
    # The .xml and .pdf renditions are BODY; only true supplementary remain.
    assert [f.filename for f in files] == ['figure1.jpg', 'data.csv']
    by_name = {f.filename: f for f in files}
    assert by_name['figure1.jpg'].media_type == 'image/jpeg'
    assert by_name['data.csv'].media_type == 'text/csv'
    assert by_name['data.csv'].size_bytes == 42
    assert all(f.source == 'pmc_oa_s3' and f.credential_key is None for f in files)
    assert by_name['data.csv'].uri == 'https://pmc-oa-opendata.s3.amazonaws.com/PMC9.1/data.csv'


async def test_list_files_noop_without_pmcid() -> None:
    assert (
        await sessions.list_files(
            ids.ArticleIds(doi=_DOI), sources=(fetchers.PmcOaFetcher(),), kind=artifacts.FileKind.SUPPLEMENTARY
        )
        == ()
    )


async def test_list_files_body_returns_renditions(patch_transport: conftest.InstallTransport) -> None:
    patch_transport({'GET /': [httpx2.Response(200, content=_S3_LIST_BODY)]})
    reps = await sessions.list_files(
        ids.ArticleIds(pmcid='PMC9'), sources=(fetchers.PmcOaFetcher(),), kind=artifacts.FileKind.BODY
    )
    # Only the stem renditions, not the supplementary assets.
    assert [r.filename for r in reps] == ['PMC9.1.xml', 'PMC9.1.pdf']
    by_name = {r.filename: r for r in reps}
    assert by_name['PMC9.1.pdf'].media_type == 'application/pdf'
    assert by_name['PMC9.1.pdf'].size_bytes == 99999
    assert all(r.source == 'pmc_oa_s3' and r.uri is not None for r in reps)


async def test_list_files_unfiltered_returns_both_kinds(patch_transport: conftest.InstallTransport) -> None:
    patch_transport({'GET /': [httpx2.Response(200, content=_S3_LIST_BODY)]})
    files = await sessions.list_files(ids.ArticleIds(pmcid='PMC9'), sources=(fetchers.PmcOaFetcher(),))
    kinds = {f.filename: f.kind for f in files}
    assert kinds['PMC9.1.xml'] is artifacts.FileKind.BODY
    assert kinds['data.csv'] is artifacts.FileKind.SUPPLEMENTARY


def _s3_page(
    keys: Sequence[str], *, truncated: str = 'false', continuation: str | None = None, size: str = '7'
) -> httpx2.Response:
    """A ListObjectsV2 page holding ``keys``, each of ``size``, as the PMC OA bucket answers it."""
    contents = ''.join(f'<Contents><Key>{key}</Key><Size>{size}</Size></Contents>' for key in keys)
    token = f'<NextContinuationToken>{continuation}</NextContinuationToken>' if continuation else ''
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        f'<Name>pmc-oa-opendata</Name><Prefix>PMC9.</Prefix><IsTruncated>{truncated}</IsTruncated>'
        f'{token}{contents}</ListBucketResult>'
    )
    return httpx2.Response(200, content=body.encode())


_PAGE_1 = _s3_page(['PMC9.1/PMC9.1.xml', 'PMC9.1/fig1.jpg'], truncated='true', continuation='page-2-token')


def _paged_bucket(pages: Mapping[str | None, httpx2.Response | type[httpx2.TransportError]]) -> sessions.Session:
    """A Session on a bucket answering each continuation token (``None``: the first page); no retries."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        answer = pages[request.url.params.get('continuation-token')]
        if isinstance(answer, httpx2.Response):
            return answer
        raise answer('listing failed', request=request)

    transport = httpx2.MockTransport(handler)
    return sessions.Session(
        client_factory=lambda: httpx2.AsyncClient(transport=transport), retry=_http.RetryPolicy(max_attempts=1)
    )


async def test_list_files_returns_every_page_of_a_paged_listing() -> None:
    page_2 = _s3_page(['PMC9.1/fig2.jpg', 'PMC9.1/data.csv'])
    async with _paged_bucket({None: _PAGE_1, 'page-2-token': page_2}) as s:
        files = await s.list_files(ids.ArticleIds(pmcid='PMC9'), sources=(fetchers.PmcOaFetcher(),))
    assert [f.filename for f in files] == ['PMC9.1.xml', 'fig1.jpg', 'fig2.jpg', 'data.csv']


async def test_list_files_chains_the_transport_error_that_failed_the_listing() -> None:
    async with _paged_bucket({None: httpx2.ConnectError}) as s:
        with pytest.raises(fetchers.ListingError) as raised:
            await s.list_files(ids.ArticleIds(pmcid='PMC9'), sources=(fetchers.PmcOaFetcher(),))
    assert isinstance(raised.value.__cause__, httpx2.ConnectError)


async def test_list_files_error_carries_the_status_the_bucket_answered() -> None:
    async with _paged_bucket({None: httpx2.Response(403)}) as s:
        with pytest.raises(fetchers.ListingError) as raised:
            await s.list_files(ids.ArticleIds(pmcid='PMC9'), sources=(fetchers.PmcOaFetcher(),))
    assert raised.value.status == 403


async def test_list_files_returns_nothing_for_an_empty_prefix() -> None:
    async with _paged_bucket({None: _s3_page([])}) as s:
        files = await s.list_files(ids.ArticleIds(pmcid='PMC9'), sources=(fetchers.PmcOaFetcher(),))
    assert files == ()


async def test_list_files_raises_when_the_continuation_token_repeats() -> None:
    async with _paged_bucket({None: _PAGE_1, 'page-2-token': _PAGE_1}) as s:
        with pytest.raises(fetchers.ListingError, match='PMC9'):
            await s.list_files(ids.ArticleIds(pmcid='PMC9'), sources=(fetchers.PmcOaFetcher(),))


async def test_list_files_reads_a_blank_size_as_unknown() -> None:
    async with _paged_bucket({None: _s3_page(['PMC9.1/data.csv'], size=' ')}) as s:
        files = await s.list_files(ids.ArticleIds(pmcid='PMC9'), sources=(fetchers.PmcOaFetcher(),))
    assert [(f.filename, f.size_bytes) for f in files] == [('data.csv', None)]


@pytest.mark.parametrize(
    'failure',
    [httpx2.Response(500), httpx2.Response(403), httpx2.ConnectError],
    ids=['server-error', 'refused', 'transport-error'],
)
async def test_list_files_raises_when_the_first_page_fails(
    failure: httpx2.Response | type[httpx2.TransportError],
) -> None:
    async with _paged_bucket({None: failure}) as s:
        with pytest.raises(fetchers.ListingError, match='PMC9'):
            await s.list_files(ids.ArticleIds(pmcid='PMC9'), sources=(fetchers.PmcOaFetcher(),))


@pytest.mark.parametrize(
    'failure',
    [httpx2.Response(500), httpx2.ConnectError],
    ids=['server-error', 'transport-error'],
)
async def test_list_files_raises_when_a_later_page_fails(
    failure: httpx2.Response | type[httpx2.TransportError],
) -> None:
    async with _paged_bucket({None: _PAGE_1, 'page-2-token': failure}) as s:
        with pytest.raises(fetchers.ListingError, match='PMC9'):
            await s.list_files(ids.ArticleIds(pmcid='PMC9'), sources=(fetchers.PmcOaFetcher(),))


@pytest.mark.parametrize(
    'page',
    [
        httpx2.Response(200, content=b'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><Contents>'),
        httpx2.Response(200, content=b'<html><body>Service Unavailable</body></html>'),
        _s3_page(['PMC9.1/PMC9.1.xml'], truncated='true'),
        _s3_page(['PMC9.1/PMC9.1.xml'], truncated=''),
        httpx2.Response(
            200,
            content=b'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            b'<IsTruncated>false</IsTruncated><Contents><Size>7</Size></Contents></ListBucketResult>',
        ),
        _s3_page(['PMC9.1/data.csv'], size='7 bytes'),
    ],
    ids=[
        'malformed-xml',
        'not-a-listing',
        'truncated-without-token',
        'no-truncation-flag',
        'entry-without-key',
        'entry-with-non-integer-size',
    ],
)
async def test_list_files_raises_on_a_page_it_cannot_read_in_full(page: httpx2.Response) -> None:
    async with _paged_bucket({None: page}) as s:
        with pytest.raises(fetchers.ListingError, match='PMC9'):
            await s.list_files(ids.ArticleIds(pmcid='PMC9'), sources=(fetchers.PmcOaFetcher(),))


class _OneFileSource:
    """A file source that always lists one PDF."""

    name = 'one_file'
    kinds = frozenset({artifacts.FileKind.BODY})

    async def list_files(
        self,
        article_ids: ids.ArticleIds,
        *,
        credentials: Mapping[str, object] | None = None,
        http: _http.Http,
    ) -> tuple[artifacts.File, ...]:
        del article_ids, credentials, http
        return (artifacts.File(kind=artifacts.FileKind.BODY, source=self.name, uri='https://e/x.pdf'),)

    async def fetch_file(
        self,
        file: artifacts.File,
        *,
        credentials: Mapping[str, object] | None = None,
        http: _http.Http,
    ) -> artifacts.Blob | None:
        del file, credentials, http
        raise AssertionError('not fetched in these tests')


async def test_session_list_files_raises_rather_than_return_a_partial_union() -> None:
    async with _paged_bucket({None: _PAGE_1, 'page-2-token': httpx2.Response(503)}) as s:
        with pytest.raises(fetchers.ListingError):
            await s.list_files(ids.ArticleIds(pmcid='PMC9'), sources=(_OneFileSource(), fetchers.PmcOaFetcher()))


async def test_fetch_file_routes_to_named_source(patch_transport: conftest.InstallTransport) -> None:
    patch_transport({'GET /PMC9.1/data.csv': [httpx2.Response(200, content=b'a,b\n1,2\n')]})
    ref = artifacts.File(
        kind=artifacts.FileKind.SUPPLEMENTARY,
        source='pmc_oa_s3',
        filename='data.csv',
        uri='https://pmc-oa-opendata.s3.amazonaws.com/PMC9.1/data.csv',
        media_type='text/csv',
    )
    blob = await sessions.fetch_file(ref)
    assert blob is not None
    assert blob.content == b'a,b\n1,2\n'
    assert blob.file is ref


async def test_fetch_file_returns_none_for_unknown_source() -> None:
    ref = artifacts.File(kind=artifacts.FileKind.SUPPLEMENTARY, filename='x', uri='https://e/x', source='nope')
    assert await sessions.fetch_file(ref) is None


async def test_fetch_file_downloads_rendition_bytes(patch_transport: conftest.InstallTransport) -> None:
    patch_transport({'GET /PMC9.1/PMC9.1.pdf': [httpx2.Response(200, content=b'%PDF-1.7 body')]})
    rep = artifacts.File(
        kind=artifacts.FileKind.BODY,
        media_type=artifacts.PDF,
        source='pmc_oa_s3',
        uri='https://pmc-oa-opendata.s3.amazonaws.com/PMC9.1/PMC9.1.pdf',
        filename='PMC9.1.pdf',
    )
    blob = await sessions.fetch_file(rep)
    assert blob is not None
    assert blob.file.media_type == artifacts.PDF
    assert blob.content == b'%PDF-1.7 body'


# --- Unpaywall file source -----------------------------------------------

_UNPAYWALL_PATH = f'/v2/{_DOI}'
_OA_PDF = 'https://oa.example/paper.pdf'


def _unpaywall_record(pdf_url: str | None) -> httpx2.Response:
    best: dict[str, str] = {'license': 'cc-by'}
    if pdf_url is not None:
        best['url_for_pdf'] = pdf_url
    return httpx2.Response(200, json={'oa_status': 'gold', 'best_oa_location': best})


async def test_unpaywall_lists_best_oa_pdf_as_body(patch_transport: conftest.InstallTransport) -> None:
    patch_transport({f'GET {_UNPAYWALL_PATH}': [_unpaywall_record(_OA_PDF)]})
    files = await sessions.list_files(ids.ArticleIds(doi=_DOI), sources=(fetchers.UnpaywallFileSource(email=_EMAIL),))
    assert len(files) == 1
    assert files[0].kind is artifacts.FileKind.BODY
    assert files[0].source == 'unpaywall'
    assert files[0].media_type == artifacts.PDF
    assert files[0].uri == _OA_PDF


async def test_unpaywall_lists_nothing_without_pdf(patch_transport: conftest.InstallTransport) -> None:
    patch_transport({f'GET {_UNPAYWALL_PATH}': [_unpaywall_record(None)]})
    sources = (fetchers.UnpaywallFileSource(email=_EMAIL),)
    assert await sessions.list_files(ids.ArticleIds(doi=_DOI), sources=sources) == ()


async def test_unpaywall_noop_without_doi() -> None:
    sources = (fetchers.UnpaywallFileSource(email=_EMAIL),)
    assert await sessions.list_files(ids.ArticleIds(pmid='1'), sources=sources) == ()


async def test_unpaywall_declines_without_contact(patch_transport: conftest.InstallTransport) -> None:
    # No email/contact: Unpaywall can't be queried, so the source declines with no request.
    transport = patch_transport({f'GET {_UNPAYWALL_PATH}': [_unpaywall_record(_OA_PDF)]})
    assert await sessions.list_files(ids.ArticleIds(doi=_DOI), sources=(fetchers.UnpaywallFileSource(),)) == ()
    assert transport.calls == []


async def test_unpaywall_fetches_pdf_bytes(patch_transport: conftest.InstallTransport) -> None:
    patch_transport({'GET /paper.pdf': [httpx2.Response(200, content=b'%PDF-1.7 oa')]})
    ref = artifacts.File(kind=artifacts.FileKind.BODY, source='unpaywall', media_type=artifacts.PDF, uri=_OA_PDF)
    blob = await sessions.fetch_file(ref, sources=(fetchers.UnpaywallFileSource(),))
    assert blob is not None
    assert blob.content == b'%PDF-1.7 oa'


def test_default_file_sources_names() -> None:
    assert [s.name for s in fetchers.default_file_sources()] == [
        'pmc_oa_s3',
        'unpaywall',
        'semantic_scholar',
        'crossref_tdm',
        'springer',
    ]


async def test_unpaywall_record_shared_within_scope(patch_transport: conftest.InstallTransport) -> None:
    # list_files and resolve_access both hit Unpaywall; a scope serves the second from cache.
    transport = patch_transport({f'GET {_UNPAYWALL_PATH}': [_unpaywall_record(_OA_PDF)]})
    # The session contact flows to both the file source and resolve_access (no per-call email).
    async with sessions.Session(contact=_EMAIL) as session, session.scope() as s:
        files = await s.list_files(ids.ArticleIds(doi=_DOI), sources=(fetchers.UnpaywallFileSource(),))
        meta = await s.resolve_access(ids.ArticleIds(doi=_DOI))
    assert len(files) == 1
    assert meta.basis == 'unpaywall'
    assert len(transport.calls) == 1  # one Unpaywall GET, the second deduped by the scope cache


# --- Semantic Scholar file source ----------------------------------------

_S2_PAPER_PATH = f'/graph/v1/paper/DOI:{_DOI}'


async def test_s2_lists_open_access_pdf_as_body(patch_transport: conftest.InstallTransport) -> None:
    patch_transport({f'GET {_S2_PAPER_PATH}': [httpx2.Response(200, json={'openAccessPdf': {'url': _OA_PDF}})]})
    files = await sessions.list_files(ids.ArticleIds(doi=_DOI), sources=(fetchers.SemanticScholarFileSource(),))
    assert len(files) == 1
    assert files[0].kind is artifacts.FileKind.BODY
    assert files[0].source == 'semantic_scholar'
    assert files[0].media_type == artifacts.PDF
    assert files[0].uri == _OA_PDF


async def test_s2_lists_nothing_without_pdf(patch_transport: conftest.InstallTransport) -> None:
    patch_transport({f'GET {_S2_PAPER_PATH}': [httpx2.Response(200, json={'openAccessPdf': None})]})
    assert await sessions.list_files(ids.ArticleIds(doi=_DOI), sources=(fetchers.SemanticScholarFileSource(),)) == ()


async def test_s2_file_source_noop_without_any_id() -> None:
    assert await sessions.list_files(ids.ArticleIds(), sources=(fetchers.SemanticScholarFileSource(),)) == ()


async def test_s2_fetches_pdf_bytes(patch_transport: conftest.InstallTransport) -> None:
    patch_transport({'GET /paper.pdf': [httpx2.Response(200, content=b'%PDF-1.7 s2')]})
    ref = artifacts.File(kind=artifacts.FileKind.BODY, source='semantic_scholar', media_type=artifacts.PDF, uri=_OA_PDF)
    blob = await sessions.fetch_file(ref, sources=(fetchers.SemanticScholarFileSource(),))
    assert blob is not None
    assert blob.content == b'%PDF-1.7 s2'


# --- Crossref TDM file source --------------------------------------------

_TDM_PDF = 'https://publisher.example/article.pdf'
_TDM_XML = 'https://publisher.example/article.xml'


def _crossref_tdm_links() -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            'message': {
                'link': [
                    {'URL': _TDM_PDF, 'content-type': 'application/pdf', 'intended-application': 'text-mining'},
                    {'URL': _TDM_XML, 'content-type': 'text/xml', 'intended-application': 'text-mining'},
                    {'URL': 'https://x/landing', 'content-type': 'text/html', 'intended-application': 'similarity'},
                ]
            }
        },
    )


async def test_crossref_lists_text_mining_links_as_body(patch_transport: conftest.InstallTransport) -> None:
    patch_transport({f'GET {_CROSSREF_PATH}': [_crossref_tdm_links()]})
    files = await sessions.list_files(ids.ArticleIds(doi=_DOI), sources=(fetchers.CrossrefFileSource(),))
    # Only the two text-mining links; the similarity landing page is excluded.
    assert [(f.media_type, f.uri) for f in files] == [
        (artifacts.PDF, _TDM_PDF),
        ('text/xml', _TDM_XML),
    ]
    assert all(f.kind is artifacts.FileKind.BODY and f.source == 'crossref_tdm' for f in files)


async def test_crossref_noop_without_doi() -> None:
    assert await sessions.list_files(ids.ArticleIds(pmid='1'), sources=(fetchers.CrossrefFileSource(),)) == ()


async def test_crossref_fetches_tdm_bytes(patch_transport: conftest.InstallTransport) -> None:
    patch_transport({'GET /article.pdf': [httpx2.Response(200, content=b'%PDF-1.7 tdm')]})
    ref = artifacts.File(kind=artifacts.FileKind.BODY, source='crossref_tdm', media_type=artifacts.PDF, uri=_TDM_PDF)
    blob = await sessions.fetch_file(ref, sources=(fetchers.CrossrefFileSource(),))
    assert blob is not None
    assert blob.content == b'%PDF-1.7 tdm'


# --- Springer file source (Meta-backed PDF) ------------------------------

_META_PATH = '/meta/v2/json'
_SPRINGER_META_CREDS = {'springer_meta_api_key': 'mk'}
_SPRINGER_PDF = f'https://link.springer.com/openurl/pdf?id=doi:{_DOI}'


def _springer_meta(pdf_url: str | None, *, oa: bool) -> httpx2.Response:
    url = [{'format': 'html', 'value': 'http://link.springer.com/openurl/fulltext'}]
    if pdf_url:
        url.append({'format': 'pdf', 'value': pdf_url})
    return httpx2.Response(200, json={'records': [{'openaccess': 'true' if oa else 'false', 'url': url}]})


async def test_springer_filesource_lists_oa_pdf(patch_transport: conftest.InstallTransport) -> None:
    patch_transport({f'GET {_META_PATH}': [_springer_meta(_SPRINGER_PDF, oa=True)]})
    files = await sessions.list_files(
        ids.ArticleIds(doi=_DOI), sources=(fetchers.SpringerFileSource(),), credentials=_SPRINGER_META_CREDS
    )
    assert len(files) == 1
    assert files[0].kind is artifacts.FileKind.BODY
    assert files[0].source == 'springer'
    assert files[0].media_type == artifacts.PDF
    assert files[0].uri == _SPRINGER_PDF
    assert files[0].credential_key is None  # OA: openly fetchable


async def test_springer_filesource_marks_subscription_entitled(patch_transport: conftest.InstallTransport) -> None:
    patch_transport({f'GET {_META_PATH}': [_springer_meta(_SPRINGER_PDF, oa=False)]})
    files = await sessions.list_files(
        ids.ArticleIds(doi=_DOI), sources=(fetchers.SpringerFileSource(),), credentials=_SPRINGER_META_CREDS
    )
    assert files[0].credential_key == artifacts.INSTITUTIONAL


async def test_springer_filesource_noop_without_key() -> None:
    assert await sessions.list_files(ids.ArticleIds(doi=_DOI), sources=(fetchers.SpringerFileSource(),)) == ()


async def test_springer_filesource_noop_without_pdf(patch_transport: conftest.InstallTransport) -> None:
    patch_transport({f'GET {_META_PATH}': [_springer_meta(None, oa=True)]})
    files = await sessions.list_files(
        ids.ArticleIds(doi=_DOI), sources=(fetchers.SpringerFileSource(),), credentials=_SPRINGER_META_CREDS
    )
    assert files == ()


async def test_springer_filesource_fetch_follows_openurl_redirect() -> None:
    # openURL 301 -> content/pdf -> 200 pdf; _download follows the redirect.
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == '/openurl/pdf':
            location = f'https://link.springer.com/content/pdf/{_DOI}?pdf=openurl'
            return httpx2.Response(301, headers={'Location': location})
        return httpx2.Response(200, content=b'%PDF-1.7 springer')

    factory = lambda: httpx2.AsyncClient(transport=httpx2.MockTransport(handler))  # noqa: E731
    ref = artifacts.File(kind=artifacts.FileKind.BODY, source='springer', media_type=artifacts.PDF, uri=_SPRINGER_PDF)
    async with sessions.Session(client_factory=factory) as s:
        blob = await fetchers.SpringerFileSource().fetch_file(ref, http=s)
    assert blob is not None
    assert blob.content == b'%PDF-1.7 springer'


# --- Lookup-backed file sources: a failed lookup against no record ---------

_LOOKUP_SOURCES = [
    pytest.param(fetchers.UnpaywallFileSource, 'unpaywall', id='unpaywall'),
    pytest.param(fetchers.SemanticScholarFileSource, 'semantic_scholar', id='semantic_scholar'),
    pytest.param(fetchers.CrossrefFileSource, 'crossref_tdm', id='crossref_tdm'),
    pytest.param(fetchers.SpringerFileSource, 'springer', id='springer'),
]
_LOOKUP_SOURCE_TYPES = [source.values[0] for source in _LOOKUP_SOURCES]
_SourceType = type[fetchers.FileSource]


async def _list_from(
    source: fetchers.FileSource,
    answer: httpx2.Response | type[httpx2.TransportError],
    *,
    kind: artifacts.FileKind | None = None,
) -> tuple[artifacts.File, ...]:
    """List ``_DOI``'s files from ``source`` alone, every request it makes getting ``answer``."""
    async with conftest.answering_session(answer, contact=_EMAIL) as s:
        return await s.list_files(
            ids.ArticleIds(doi=_DOI), sources=(source,), kind=kind, credentials=_SPRINGER_META_CREDS
        )


@pytest.mark.parametrize(('source_type', 'name'), _LOOKUP_SOURCES)
async def test_lookup_source_raises_on_a_transport_failure(source_type: _SourceType, name: str) -> None:
    with pytest.raises(fetchers.ListingError) as raised:
        await _list_from(source_type(), httpx2.ConnectError)
    assert raised.value.source == name
    assert isinstance(raised.value.__cause__, httpx2.ConnectError)


@pytest.mark.parametrize(('source_type', 'name'), _LOOKUP_SOURCES)
@pytest.mark.parametrize('status', [401, 422, 429, 503])
async def test_lookup_source_raises_on_an_error_status(source_type: _SourceType, name: str, status: int) -> None:
    with pytest.raises(fetchers.ListingError) as raised:
        await _list_from(source_type(), httpx2.Response(status, json={'error': 'refused'}))
    assert raised.value.source == name
    assert raised.value.status == status


@pytest.mark.parametrize(('source_type', 'name'), _LOOKUP_SOURCES)
async def test_lookup_source_raises_on_a_200_that_is_not_json(source_type: _SourceType, name: str) -> None:
    with pytest.raises(fetchers.ListingError) as raised:
        await _list_from(source_type(), httpx2.Response(200, content=b'<html>gateway page</html>'))
    assert raised.value.source == name
    assert isinstance(raised.value.__cause__, ValueError)


@pytest.mark.parametrize('source_type', _LOOKUP_SOURCE_TYPES)
async def test_lookup_source_raises_on_json_nested_too_deep_to_parse(source_type: _SourceType) -> None:
    with pytest.raises(fetchers.ListingError):
        await _list_from(source_type(), httpx2.Response(200, content=b'[' * 100_000))


@pytest.mark.parametrize(
    ('source_type', 'record'),
    [
        pytest.param(fetchers.UnpaywallFileSource, ['a', 'list'], id='unpaywall-body'),
        pytest.param(fetchers.UnpaywallFileSource, {'best_oa_location': 'none'}, id='unpaywall-location'),
        pytest.param(fetchers.UnpaywallFileSource, {'best_oa_location': {'url_for_pdf': 7}}, id='unpaywall-url'),
        pytest.param(fetchers.SemanticScholarFileSource, ['a', 'list'], id='semantic_scholar-body'),
        pytest.param(fetchers.SemanticScholarFileSource, {'openAccessPdf': 'none'}, id='semantic_scholar-pdf'),
        pytest.param(fetchers.SemanticScholarFileSource, {'openAccessPdf': {'url': 7}}, id='semantic_scholar-url'),
        pytest.param(fetchers.CrossrefFileSource, ['a', 'list'], id='crossref-body'),
        pytest.param(fetchers.CrossrefFileSource, {'status': 'ok'}, id='crossref-no-message'),
        pytest.param(fetchers.CrossrefFileSource, {'message': {'link': 'none'}}, id='crossref-links'),
        pytest.param(fetchers.CrossrefFileSource, {'message': {'link': ['none']}}, id='crossref-link-entry'),
        pytest.param(
            fetchers.CrossrefFileSource,
            {'message': {'link': [{'intended-application': 'text-mining', 'URL': {}}]}},
            id='crossref-link-url',
        ),
        pytest.param(fetchers.SpringerFileSource, ['a', 'list'], id='springer-body'),
        pytest.param(fetchers.SpringerFileSource, {'records': 'none'}, id='springer-records'),
        pytest.param(fetchers.SpringerFileSource, {'records': ['none']}, id='springer-record'),
        pytest.param(fetchers.SpringerFileSource, {'records': [{'url': 'none'}]}, id='springer-urls'),
        pytest.param(
            fetchers.SpringerFileSource,
            {'records': [{'openaccess': True, 'url': [{'format': 'pdf', 'value': 'https://e/x.pdf'}]}]},
            id='springer-openaccess',
        ),
    ],
)
async def test_lookup_source_raises_on_a_record_of_another_shape(
    source_type: _SourceType, record: dict[str, object] | list[str]
) -> None:
    with pytest.raises(fetchers.ListingError):
        await _list_from(source_type(), httpx2.Response(200, json=record))


@pytest.mark.parametrize(
    ('source_type', 'record'),
    [
        pytest.param(
            fetchers.UnpaywallFileSource, {'best_oa_location': {'url_for_pdf': 'https://e/x.pdf'}}, id='unpaywall'
        ),
        pytest.param(
            fetchers.SemanticScholarFileSource, {'openAccessPdf': {'url': 'https://e/x.pdf'}}, id='semantic_scholar'
        ),
        pytest.param(
            fetchers.SpringerFileSource,
            {'records': [{'openaccess': 'true', 'url': [{'format': 'pdf', 'value': 'https://e/x.pdf'}]}]},
            id='springer',
        ),
    ],
)
async def test_lookup_source_raises_on_a_redirect_rather_than_follow_it(
    source_type: _SourceType, record: dict[str, object]
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == 'moved.example':
            return httpx2.Response(200, json=record)
        return httpx2.Response(301, headers={'Location': 'https://moved.example/record'})

    factory = lambda: httpx2.AsyncClient(transport=httpx2.MockTransport(handler))  # noqa: E731
    async with sessions.Session(client_factory=factory, contact=_EMAIL) as s:
        with pytest.raises(fetchers.ListingError) as raised:
            await s.list_files(ids.ArticleIds(doi=_DOI), sources=(source_type(),), credentials=_SPRINGER_META_CREDS)
    assert raised.value.status == 301


@pytest.mark.parametrize(
    'source_type', [fetchers.UnpaywallFileSource, fetchers.SemanticScholarFileSource, fetchers.CrossrefFileSource]
)
async def test_lookup_source_lists_nothing_when_the_upstream_has_no_record(source_type: _SourceType) -> None:
    assert await _list_from(source_type(), httpx2.Response(404, json={'error': 'not found'})) == ()


async def test_springer_filesource_lists_nothing_when_no_record_matches() -> None:
    answer = httpx2.Response(200, json={'result': [{'total': '0'}], 'records': []})
    assert await _list_from(fetchers.SpringerFileSource(), answer) == ()


@pytest.mark.parametrize(
    'body',
    [
        pytest.param({'status': 'Fail', 'message': 'quota exceeded'}, id='no-records'),
        pytest.param({'result': [{'total': '0'}], 'records': None}, id='null-records'),
    ],
)
async def test_springer_filesource_raises_on_an_answer_without_records(body: dict[str, object]) -> None:
    with pytest.raises(fetchers.ListingError, match='records'):
        await _list_from(fetchers.SpringerFileSource(), httpx2.Response(200, json=body))


async def test_semantic_scholar_filesource_asks_for_a_pmcid_by_its_number() -> None:
    paths = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        paths.append(request.url.path)
        return httpx2.Response(200, json={'openAccessPdf': {'url': 'https://host.example/paper.pdf'}})

    factory = lambda: httpx2.AsyncClient(transport=httpx2.MockTransport(handler))  # noqa: E731
    async with sessions.Session(client_factory=factory) as s:
        files = await s.list_files(ids.ArticleIds(pmcid='PMC5334499'), sources=(fetchers.SemanticScholarFileSource(),))
    assert paths == ['/graph/v1/paper/PMCID:5334499']
    assert [f.uri for f in files] == ['https://host.example/paper.pdf']


async def test_springer_filesource_raises_on_a_404() -> None:
    # The Meta endpoint is a query: no match is a 200 with no records, so a 404 is not "no record".
    with pytest.raises(fetchers.ListingError):
        await _list_from(fetchers.SpringerFileSource(), httpx2.Response(404))


async def test_springer_filesource_ignores_the_shape_of_a_url_entry_that_is_not_the_pdf() -> None:
    record = {
        'openaccess': 'true',
        'url': [{'format': 'html', 'value': {'not': 'a string'}}, {'format': 'pdf', 'value': _SPRINGER_PDF}],
    }
    files = await _list_from(fetchers.SpringerFileSource(), httpx2.Response(200, json={'records': [record]}))
    assert [f.uri for f in files] == [_SPRINGER_PDF]


async def test_crossref_ignores_the_shape_of_a_link_that_is_not_for_text_mining() -> None:
    links = [
        {'intended-application': 'similarity-checking', 'URL': {'not': 'a string'}},
        {'intended-application': 'text-mining', 'URL': _TDM_PDF, 'content-type': 'application/pdf'},
    ]
    files = await _list_from(fetchers.CrossrefFileSource(), httpx2.Response(200, json={'message': {'link': links}}))
    assert [f.uri for f in files] == [_TDM_PDF]


async def test_s2_file_source_raises_on_a_failed_lookup_made_with_a_key() -> None:
    async with conftest.answering_session(httpx2.Response(429)) as s:
        with pytest.raises(fetchers.ListingError):
            await s.list_files(
                ids.ArticleIds(doi=_DOI),
                sources=(fetchers.SemanticScholarFileSource(),),
                credentials={'semantic_scholar_api_key': 'k'},
            )


# --- Crossref: an aliased DOI redirects to its primary record ---------------

_PRIMARY_PATH = '/works/10.1016/j.test.2024.01.002'


def _crossref_session(answers: Mapping[tuple[str, str], httpx2.Response], seen: list[str]) -> sessions.Session:
    """A Session answering each ``(host, path)`` in ``answers`` and recording every URL requested in ``seen``."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(str(request.url))
        return answers[(request.url.host, request.url.path)]

    transport = httpx2.MockTransport(handler)
    return sessions.Session(client_factory=lambda: httpx2.AsyncClient(transport=transport), contact=_EMAIL)


async def test_crossref_follows_an_aliased_doi_to_its_primary_record() -> None:
    seen: list[str] = []
    answers = {
        ('api.crossref.org', _CROSSREF_PATH): httpx2.Response(301, headers={'Location': _PRIMARY_PATH}),
        ('api.crossref.org', _PRIMARY_PATH): _crossref_tdm_links(),
    }
    async with _crossref_session(answers, seen) as s:
        files = await s.list_files(ids.ArticleIds(doi=_DOI), sources=(fetchers.CrossrefFileSource(),))
    assert [f.uri for f in files] == [_TDM_PDF, _TDM_XML]
    assert seen == [
        f'https://api.crossref.org{_CROSSREF_PATH}?mailto=test%40example.org',
        f'https://api.crossref.org{_PRIMARY_PATH}?mailto=test%40example.org',
    ]


async def test_crossref_lists_nothing_when_an_alias_leads_to_no_record() -> None:
    answers = {
        ('api.crossref.org', _CROSSREF_PATH): httpx2.Response(301, headers={'Location': _PRIMARY_PATH}),
        ('api.crossref.org', _PRIMARY_PATH): httpx2.Response(404),
    }
    async with _crossref_session(answers, []) as s:
        assert await s.list_files(ids.ArticleIds(doi=_DOI), sources=(fetchers.CrossrefFileSource(),)) == ()


@pytest.mark.parametrize(
    'location',
    [
        pytest.param('https://elsewhere.example/works/10.1016/j.test.2024.01.002', id='another-host'),
        pytest.param('http://api.crossref.org/works/10.1016/j.test.2024.01.002', id='plain-http'),
        pytest.param('/members/78', id='outside-works'),
        pytest.param('https://api.crossref.org/works/../members/78', id='dot-segment'),
        pytest.param('https://api.crossref.org/works/%2e%2e/members/78', id='encoded-dot-segment'),
        pytest.param('/works/', id='the-works-list'),
    ],
)
async def test_crossref_raises_on_a_redirect_that_leaves_the_works_api(location: str) -> None:
    seen: list[str] = []
    answers = {('api.crossref.org', _CROSSREF_PATH): httpx2.Response(301, headers={'Location': location})}
    async with _crossref_session(answers, seen) as s:
        with pytest.raises(fetchers.ListingError):
            await s.list_files(ids.ArticleIds(doi=_DOI), sources=(fetchers.CrossrefFileSource(),))
    assert seen == [f'https://api.crossref.org{_CROSSREF_PATH}?mailto=test%40example.org']


async def test_crossref_raises_on_a_record_that_is_not_a_work() -> None:
    answer = httpx2.Response(200, json={'message-type': 'work-list', 'message': {'items': []}})
    with pytest.raises(fetchers.ListingError):
        await _list_from(fetchers.CrossrefFileSource(), answer)


async def test_crossref_raises_on_a_second_redirect() -> None:
    answers = {
        ('api.crossref.org', _CROSSREF_PATH): httpx2.Response(301, headers={'Location': _PRIMARY_PATH}),
        ('api.crossref.org', _PRIMARY_PATH): httpx2.Response(301, headers={'Location': _CROSSREF_PATH}),
    }
    async with _crossref_session(answers, []) as s:
        with pytest.raises(fetchers.ListingError):
            await s.list_files(ids.ArticleIds(doi=_DOI), sources=(fetchers.CrossrefFileSource(),))


@pytest.mark.parametrize(
    'answer',
    [
        pytest.param(httpx2.Response(503), id='503'),
        pytest.param(httpx2.ConnectError, id='transport'),
        pytest.param(httpx2.Response(200, json={'message': {'link': ['none']}}), id='another-shape'),
    ],
)
async def test_elsevier_declines_when_the_crossref_lookup_fails(
    answer: httpx2.Response | type[httpx2.TransportError],
) -> None:
    async with conftest.answering_session(answer) as s:
        blob = await fetchers.ElsevierFetcher().fetch(ids.ArticleIds(doi=_DOI), credentials=_ELS_CREDS, http=s)
    assert blob is None


async def test_elsevier_passes_over_a_text_xml_link_on_another_host(
    patch_transport: conftest.InstallTransport,
) -> None:
    links = [
        {'URL': 'https://publisher.example/article.xml', 'content-type': 'text/xml'},
        {'URL': _ELS_LINK, 'content-type': 'text/xml'},
    ]
    transport = patch_transport(
        {
            f'GET {_CROSSREF_PATH}': [httpx2.Response(200, json={'message-type': 'work', 'message': {'link': links}})],
            f'GET {_ELS_FETCH_PATH}': [httpx2.Response(200, content=_ELS_FULL_TEXT)],
        }
    )
    blob = await _fetch(fetchers.ElsevierFetcher(), ids.ArticleIds(doi=_DOI), credentials=_ELS_CREDS)
    assert blob is not None
    assert [c[0] for c in transport.calls] == [f'GET {_CROSSREF_PATH}', f'GET {_ELS_FETCH_PATH}']


# --- ListingError.source ----------------------------------------------------


async def test_a_failed_listing_is_caught_as_an_upstream_error() -> None:
    with pytest.raises(litfetch.UpstreamError):
        await _list_from(fetchers.CrossrefFileSource(), httpx2.Response(503))


async def test_session_list_files_names_the_source_that_failed() -> None:
    async with _paged_bucket({None: _PAGE_1, 'page-2-token': httpx2.Response(503)}) as s:
        with pytest.raises(fetchers.ListingError) as raised:
            await s.list_files(ids.ArticleIds(pmcid='PMC9'), sources=(_OneFileSource(), fetchers.PmcOaFetcher()))
    assert raised.value.source == 'pmc_oa_s3'


async def test_one_shot_list_files_names_the_source_that_failed(patch_transport: conftest.InstallTransport) -> None:
    patch_transport({f'GET {_CROSSREF_PATH}': [httpx2.Response(403)]})
    with pytest.raises(fetchers.ListingError) as raised:
        await sessions.list_files(ids.ArticleIds(doi=_DOI), sources=(fetchers.CrossrefFileSource(),))
    assert raised.value.source == 'crossref_tdm'


async def test_a_source_called_directly_raises_without_a_source_name() -> None:
    async with conftest.answering_session(httpx2.Response(503)) as s:
        with pytest.raises(fetchers.ListingError) as raised:
            await fetchers.CrossrefFileSource().list_files(ids.ArticleIds(doi=_DOI), http=s)
    assert raised.value.source is None


async def test_relisting_in_a_scope_without_the_failed_source_reuses_the_answers_already_given() -> None:
    seen: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.url.host)
        if request.url.host == 'api.crossref.org':
            return _crossref_tdm_links()
        return httpx2.Response(429)

    transport = httpx2.MockTransport(handler)
    chosen = (fetchers.CrossrefFileSource(), fetchers.SemanticScholarFileSource())
    session = sessions.Session(
        client_factory=lambda: httpx2.AsyncClient(transport=transport), retry=_http.RetryPolicy(max_attempts=1)
    )
    async with session, session.scope() as s:
        with pytest.raises(fetchers.ListingError) as raised:
            await s.list_files(ids.ArticleIds(doi=_DOI), sources=chosen)
        remaining = [source for source in chosen if source.name != raised.value.source]
        files = await s.list_files(ids.ArticleIds(doi=_DOI), sources=remaining)
    assert raised.value.source == 'semantic_scholar'
    assert [f.uri for f in files] == [_TDM_PDF, _TDM_XML]
    assert seen == ['api.crossref.org', 'api.semanticscholar.org']


# --- kind: only the sources that can list it are asked ---------------------


@pytest.mark.parametrize('source_type', _LOOKUP_SOURCE_TYPES)
async def test_supplementary_listing_does_not_ask_a_body_only_source(source_type: _SourceType) -> None:
    files = await _list_from(source_type(), httpx2.Response(503), kind=artifacts.FileKind.SUPPLEMENTARY)
    assert files == ()


async def test_supplementary_listing_with_default_sources_asks_the_pmc_bucket_alone() -> None:
    hosts = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        hosts.append(request.url.host)
        if request.url.host == 'pmc-oa-opendata.s3.amazonaws.com':
            return _s3_page(['PMC9.1/PMC9.1.xml', 'PMC9.1/data.csv'])
        return httpx2.Response(503)

    factory = lambda: httpx2.AsyncClient(transport=httpx2.MockTransport(handler))  # noqa: E731
    async with sessions.Session(client_factory=factory, retry=_http.RetryPolicy(max_attempts=1), contact=_EMAIL) as s:
        files = await s.list_files(
            ids.ArticleIds(pmcid='PMC9', doi=_DOI),
            kind=artifacts.FileKind.SUPPLEMENTARY,
            credentials=_SPRINGER_META_CREDS,
        )
    assert [f.filename for f in files] == ['data.csv']
    assert hosts == ['pmc-oa-opendata.s3.amazonaws.com']


async def test_body_listing_fails_when_a_body_source_fails() -> None:
    chosen = (_OneFileSource(), fetchers.SemanticScholarFileSource())
    async with conftest.answering_session(httpx2.Response(429)) as s:
        with pytest.raises(fetchers.ListingError) as raised:
            await s.list_files(ids.ArticleIds(doi=_DOI), sources=chosen, kind=artifacts.FileKind.BODY)
    assert raised.value.source == 'semantic_scholar'


class _FailingSupplementarySource(_OneFileSource):
    """A file source that declares supplementary files only, and cannot complete a listing."""

    name = 'failing_supplementary'
    kinds = frozenset({artifacts.FileKind.SUPPLEMENTARY})

    async def list_files(
        self,
        article_ids: ids.ArticleIds,
        *,
        credentials: Mapping[str, object] | None = None,
        http: _http.Http,
    ) -> tuple[artifacts.File, ...]:
        del article_ids, credentials, http
        raise fetchers.ListingError('the supplementary listing failed')


class _BareFailingSource(_OneFileSource):
    """A third-party file source that raises ``ListingError`` with no message, as ``Exception`` allows."""

    name = 'bare_failing'

    async def list_files(
        self,
        article_ids: ids.ArticleIds,
        *,
        credentials: Mapping[str, object] | None = None,
        http: _http.Http,
    ) -> tuple[artifacts.File, ...]:
        del article_ids, credentials, http
        raise fetchers.ListingError


async def test_list_files_names_a_source_that_raises_a_listing_error_with_no_message() -> None:
    with pytest.raises(fetchers.ListingError) as raised:
        await sessions.list_files(ids.ArticleIds(doi=_DOI), sources=(_BareFailingSource(),))
    assert raised.value.source == 'bare_failing'
    assert raised.value.status is None


async def test_body_listing_does_not_ask_a_supplementary_only_source() -> None:
    chosen = (_OneFileSource(), _FailingSupplementarySource())
    files = await sessions.list_files(ids.ArticleIds(doi=_DOI), sources=chosen, kind=artifacts.FileKind.BODY)
    assert [f.source for f in files] == ['one_file']


class _UndeclaredKindSource(_OneFileSource):
    """A file source that declares supplementary files only, and lists a body file."""

    name = 'undeclared_kind'
    kinds = frozenset({artifacts.FileKind.SUPPLEMENTARY})


async def test_list_files_rejects_a_file_of_a_kind_its_source_does_not_declare() -> None:
    with pytest.raises(ValueError, match='undeclared_kind'):
        await sessions.list_files(ids.ArticleIds(doi=_DOI), sources=(_UndeclaredKindSource(),))


class _KindsAsTupleSource(_OneFileSource):
    name = 'kinds_as_tuple'
    kinds = (artifacts.FileKind.BODY,)  # type: ignore[assignment]


class _KindsAsStringsSource(_OneFileSource):
    name = 'kinds_as_strings'
    kinds = frozenset({'body'})  # type: ignore[assignment]


class _NoKindsSource:
    name = 'no_kinds'


@pytest.mark.parametrize(
    'source',
    [
        pytest.param(_KindsAsTupleSource(), id='a-tuple'),
        pytest.param(_KindsAsStringsSource(), id='strings'),
        pytest.param(_NoKindsSource(), id='absent'),
    ],
)
@pytest.mark.parametrize('kind', [None, artifacts.FileKind.BODY])
async def test_list_files_rejects_a_source_whose_kinds_is_not_a_frozenset_of_file_kinds(
    source: fetchers.FileSource, kind: artifacts.FileKind | None
) -> None:
    with pytest.raises(TypeError, match=source.name):
        await sessions.list_files(ids.ArticleIds(doi=_DOI), sources=(source,), kind=kind)


async def test_list_files_rejects_a_kind_that_is_not_a_file_kind() -> None:
    with pytest.raises(TypeError):
        await sessions.list_files(ids.ArticleIds(doi=_DOI), sources=(_OneFileSource(),), kind='body')  # type: ignore[arg-type]


# --- The shared lookups: a failure is an UpstreamError ----------------------


async def test_a_failed_crossref_work_lookup_is_an_upstream_error() -> None:
    async with conftest.answering_session(httpx2.Response(503)) as s:
        with pytest.raises(litfetch.UpstreamError):
            await crossref.fetch_work(_DOI, http=s)


async def test_a_failed_unpaywall_record_lookup_is_an_upstream_error() -> None:
    async with conftest.answering_session(httpx2.Response(503)) as s:
        with pytest.raises(litfetch.UpstreamError):
            await unpaywall.fetch_record(ids.ArticleIds(doi=_DOI), http=s, email=_EMAIL)


async def test_a_failed_semantic_scholar_paper_lookup_is_an_upstream_error() -> None:
    async with conftest.answering_session(httpx2.Response(503)) as s:
        with pytest.raises(litfetch.UpstreamError):
            await semantic_scholar.fetch_paper(ids.ArticleIds(doi=_DOI), http=s, fields='externalIds')
