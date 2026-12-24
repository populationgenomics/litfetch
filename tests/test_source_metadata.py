"""Tests for licence extraction from bytes and resolution via Unpaywall."""

from __future__ import annotations

import httpx2
import pytest

import litfetch
from litfetch import artifacts, ids, serde, sessions, source_metadata
from tests import conftest

_JATS_WITH_LICENCE = b"""<?xml version='1.0'?>
<article xmlns:xlink="http://www.w3.org/1999/xlink">
  <front><article-meta>
    <permissions>
      <license license-type="open-access" xlink:href="https://creativecommons.org/licenses/by/4.0/">
        <license-p>Open access under the CC BY license.</license-p>
      </license>
    </permissions>
  </article-meta></front>
  <body><sec><p>Body.</p></sec></body>
</article>
"""

_JATS_NO_HREF = b"""<?xml version='1.0'?>
<article>
  <front><article-meta><permissions>
    <license license-type="open-access"><license-p>Open access.</license-p></license>
  </permissions></article-meta></front>
</article>
"""

_ELSEVIER_WITH_LICENCE = (
    b'<full-text-retrieval-response><coredata>'
    b'<openaccess>1</openaccess>'
    b'<openaccessUserLicense>http://creativecommons.org/licenses/by/4.0/</openaccessUserLicense>'
    b'</coredata></full-text-retrieval-response>'
)

_MINIMAL_JATS = b'<article><front><article-meta/></front><body/></article>'


def _blob(content: bytes, media_type: str) -> artifacts.Blob:
    return artifacts.Blob(
        file=artifacts.File(kind=artifacts.FileKind.BODY, source='x', media_type=media_type, uri='u'),
        content=content,
    )


def test_jats_licence_prefers_xlink_href() -> None:
    meta = source_metadata.extract_source_metadata(_blob(_JATS_WITH_LICENCE, artifacts.JATS_XML))
    assert meta.licence == 'https://creativecommons.org/licenses/by/4.0/'
    assert meta.access == 'open-access'
    assert meta.basis == 'artifact'


def test_jats_licence_falls_back_to_license_type() -> None:
    meta = source_metadata.extract_source_metadata(_blob(_JATS_NO_HREF, artifacts.JATS_XML))
    assert meta.licence == 'open-access'
    assert meta.access == 'open-access'
    assert meta.basis == 'artifact'


_READING_URL = 'https://creativecommons.org/licenses/by-nc/4.0/'
_TEXT_MINING_URL = 'https://publisher.example/tdm-terms'


def _jats_permissions(licences: str) -> bytes:
    """A synthetic JATS article whose ``<permissions>`` holds ``licences``."""
    return f"""<?xml version='1.0'?>
<article xmlns:xlink="http://www.w3.org/1999/xlink" xmlns:ali="http://www.niso.org/schemas/ali/1.0/">
  <front><article-meta><permissions>
    {licences}
  </permissions></article-meta></front>
</article>
""".encode()


def _jats_licence(body: str, *, license_type: str | None = None) -> bytes:
    """A synthetic JATS article whose only ``<license>`` has ``body`` and, optionally, a ``license-type``."""
    attrs = f' license-type="{license_type}"' if license_type else ''
    return _jats_permissions(f'<license{attrs}>{body}</license>')


def test_jats_licence_from_ali_license_ref_over_license_type() -> None:
    content = _jats_licence(
        f'<ali:license_ref>{_READING_URL}</ali:license_ref><license-p>Read it freely.</license-p>',
        license_type='OpenAccess',
    )
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta == artifacts.SourceMetadata(licence=_READING_URL, access='open-access', basis='artifact')


def test_jats_licence_from_ext_link_in_licence_paragraph() -> None:
    content = _jats_licence(
        f'<license-p>Published under <ext-link ext-link-type="uri" xlink:href="{_READING_URL}">CC BY-NC</ext-link>,'
        ' which permits reuse.</license-p>'
    )
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta.licence == _READING_URL


def test_jats_licence_from_ext_link_with_an_upper_case_scheme() -> None:
    content = _jats_licence(
        '<license-p>Published under <ext-link xlink:href="HTTPS://CreativeCommons.org/licenses/BY-NC/4.0/">these'
        ' terms</ext-link>.</license-p>'
    )
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta.licence == 'HTTPS://CreativeCommons.org/licenses/BY-NC/4.0/'


def test_jats_licence_from_ext_links_that_all_name_one_target() -> None:
    content = _jats_licence(
        f'<license-p>Published under <ext-link xlink:href="{_READING_URL}">CC BY-NC</ext-link>; the'
        f' <ext-link xlink:href="{_READING_URL}">deed</ext-link> states the terms.</license-p>',
        license_type='open-access',
    )
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta.licence == _READING_URL


def test_jats_licence_from_the_deed_linked_beside_a_publisher_terms_page() -> None:
    content = _jats_licence(
        '<license-p>Published under <ext-link xlink:href="https://publisher.example/terms">our terms</ext-link>,'
        f' which incorporate <ext-link xlink:href="{_READING_URL}">CC BY-NC</ext-link>.</license-p>',
        license_type='open-access',
    )
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta.licence == _READING_URL


def test_jats_ext_link_to_a_permissions_desk_states_no_licence_url() -> None:
    content = _jats_licence(
        '<license-p>For reuse, ask the <ext-link xlink:href="https://permissions.example/request">permissions'
        ' desk</ext-link>.</license-p>',
        license_type='open-access',
    )
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta.licence == 'open-access'


def test_jats_ext_links_naming_two_deeds_state_no_licence_url() -> None:
    content = _jats_licence(
        f'<license-p>Text under <ext-link xlink:href="{_READING_URL}">CC BY-NC</ext-link>; data under'
        ' <ext-link xlink:href="https://creativecommons.org/publicdomain/zero/1.0/">CC0</ext-link>.</license-p>',
        license_type='open-access',
    )
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta.licence == 'open-access'


@pytest.mark.parametrize(
    'second_link',
    [
        pytest.param(_READING_URL, id='https-and-a-trailing-slash'),
        pytest.param('https://creativecommons.org/licenses/by-nc/4.0/legalcode', id='legal-code'),
        pytest.param('https://creativecommons.org/licenses/by-nc/4.0/deed.en', id='deed-in-a-language'),
    ],
)
def test_jats_ext_links_spelling_one_deed_two_ways_state_it_as_first_printed(second_link: str) -> None:
    content = _jats_licence(
        '<license-p>Published under <ext-link xlink:href="http://creativecommons.org/licenses/by-nc/4.0">CC'
        f' BY-NC</ext-link> (<ext-link xlink:href="{second_link}">deed</ext-link>).</license-p>',
        license_type='open-access',
    )
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta.licence == 'http://creativecommons.org/licenses/by-nc/4.0'


def test_jats_licence_ref_is_read_under_a_variant_of_the_ali_namespace() -> None:
    content = _jats_licence(
        f'<ali:license_ref>{_READING_URL}</ali:license_ref><license-p>Read it freely.</license-p>'
    ).replace(b'http://www.niso.org/schemas/ali/1.0/', b'https://www.niso.org/schemas/ali/1.0')
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta.licence == _READING_URL


def test_jats_licence_ignores_ext_link_that_is_not_a_url() -> None:
    content = _jats_licence(
        '<license-p>Ask <ext-link xlink:href="mailto:rights@publisher.example">us</ext-link>.</license-p>'
    )
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta.licence is not None
    assert meta.licence.startswith('Ask')


@pytest.mark.parametrize('specific_use', ['textmining', 'TextMining', 'tdm', 'TDM'])
def test_jats_licence_prefers_reading_licence_ref_over_text_mining_one(specific_use: str) -> None:
    content = _jats_licence(
        f'<ali:license_ref specific-use="{specific_use}">{_TEXT_MINING_URL}</ali:license_ref>'
        f'<ali:license_ref>{_READING_URL}</ali:license_ref>'
    )
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta.licence == _READING_URL


def test_jats_licence_ref_is_read_as_stated_whatever_its_start_date() -> None:
    content = _jats_licence(f'<ali:license_ref start_date="9999-12-31">{_READING_URL}</ali:license_ref>')
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta.licence == _READING_URL


_FIGURE_WITH_LICENCE = (
    b'<body><fig><permissions><license license-type="open-access">'
    b'<license-p>Reproduced with permission of the invented society.</license-p>'
    b'</license></permissions></fig></body>'
)


@pytest.mark.parametrize(
    'article_permissions',
    [
        pytest.param('<license></license>', id='a-licence-that-states-nothing'),
        pytest.param('<copyright-year>2026</copyright-year>', id='no-licence'),
    ],
)
def test_jats_figure_licence_is_not_read_as_the_article_licence(article_permissions: str) -> None:
    content = _jats_permissions(article_permissions).replace(b'</front>', b'</front>' + _FIGURE_WITH_LICENCE)
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta == artifacts.SourceMetadata(basis='artifact')


def test_jats_licence_placed_directly_in_article_meta_is_read() -> None:
    content = (
        b'<article xmlns:xlink="http://www.w3.org/1999/xlink"><front><article-meta>'
        b'<license xlink:href="https://creativecommons.org/licenses/by-nc/4.0/"/>'
        b'</article-meta></front></article>'
    )
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta.licence == _READING_URL


def test_jats_article_inside_a_wrapping_root_is_read_from_its_article_meta() -> None:
    content = _JATS_WITH_LICENCE.replace(b"<?xml version='1.0'?>\n", b'')
    wrapped = b'<pmc-articleset>' + content + b'</pmc-articleset>'
    meta = source_metadata.extract_source_metadata(_blob(wrapped, artifacts.JATS_XML))
    assert meta.licence == 'https://creativecommons.org/licenses/by/4.0/'


def test_jats_root_without_article_meta_is_searched_whole() -> None:
    content = (
        b'<book xmlns:xlink="http://www.w3.org/1999/xlink"><book-meta><permissions>'
        b'<license xlink:href="https://creativecommons.org/licenses/by-nc/4.0/"/>'
        b'</permissions></book-meta></book>'
    )
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta.licence == _READING_URL


def test_jats_figure_licence_is_not_read_for_an_article_without_permissions() -> None:
    content = _MINIMAL_JATS.replace(b'<body/>', _FIGURE_WITH_LICENCE)
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta == artifacts.SourceMetadata(basis='artifact')


def test_jats_article_licence_holding_only_a_text_mining_ref_is_not_replaced_by_a_figure_licence() -> None:
    content = _jats_permissions(
        f'<license><ali:license_ref specific-use="textmining">{_TEXT_MINING_URL}</ali:license_ref></license>'
    ).replace(b'</front>', b'</front>' + _FIGURE_WITH_LICENCE)
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta == artifacts.SourceMetadata(licence=_TEXT_MINING_URL, access=None, basis='artifact')


def test_jats_licence_holding_only_a_text_mining_ref_is_passed_over_for_a_later_licence() -> None:
    content = _jats_permissions(
        f'<license><ali:license_ref specific-use="tdm">{_TEXT_MINING_URL}</ali:license_ref></license>'
        f'<license license-type="open-access"><ali:license_ref>{_READING_URL}</ali:license_ref></license>'
    )
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta == artifacts.SourceMetadata(licence=_READING_URL, access='open-access', basis='artifact')


def test_jats_blank_licence_link_is_read_as_absent() -> None:
    content = _jats_licence('<license-p>Open access.</license-p>', license_type='open-access').replace(
        b'<license ', b'<license xlink:href=" " '
    )
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta.licence == 'open-access'


def test_jats_text_mining_licence_ref_alone_is_the_licence_without_its_prose() -> None:
    content = _jats_licence(
        f'<ali:license_ref specific-use="textmining">{_TEXT_MINING_URL}</ali:license_ref>'
        '<license-p>Available for text mining.</license-p>'
    )
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta == artifacts.SourceMetadata(licence=_TEXT_MINING_URL, access=None, basis='artifact')


def test_jats_text_mining_licence_ref_wins_over_license_type() -> None:
    content = _jats_licence(
        f'<ali:license_ref specific-use="TDM">{_TEXT_MINING_URL}</ali:license_ref>', license_type='open-access'
    )
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta == artifacts.SourceMetadata(licence=_TEXT_MINING_URL, access='open-access', basis='artifact')


def test_jats_creative_commons_deed_link_wins_over_text_mining_licence_ref() -> None:
    content = _jats_licence(
        f'<ali:license_ref specific-use="textmining">{_TEXT_MINING_URL}</ali:license_ref>'
        f'<license-p>See <ext-link xlink:href="{_READING_URL}">the terms</ext-link>.</license-p>'
    )
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta.licence == _READING_URL


def test_jats_text_mining_licence_ref_wins_over_a_link_that_is_not_a_deed() -> None:
    content = _jats_licence(
        f'<ali:license_ref specific-use="textmining">{_TEXT_MINING_URL}</ali:license_ref>'
        '<license-p>See <ext-link xlink:href="https://publisher.example/terms">the terms</ext-link>.</license-p>'
    )
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta.licence == _TEXT_MINING_URL


def test_jats_licence_linking_a_deed_beside_a_text_mining_ref_is_not_passed_over_for_a_later_licence() -> None:
    content = _jats_permissions(
        f'<license><ali:license_ref specific-use="tdm">{_TEXT_MINING_URL}</ali:license_ref>'
        f'<license-p>Under <ext-link xlink:href="{_READING_URL}">CC BY-NC</ext-link>.</license-p></license>'
        '<license><ali:license_ref>https://publisher.example/author-manuscript-terms</ali:license_ref></license>'
    )
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta.licence == _READING_URL


def test_jats_licence_link_wins_over_text_mining_licence_ref() -> None:
    content = _jats_licence(f'<ali:license_ref specific-use="textmining">{_TEXT_MINING_URL}</ali:license_ref>').replace(
        b'<license>', f'<license xlink:href="{_READING_URL}">'.encode()
    )
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta.licence == _READING_URL


def test_jats_licence_paragraph_alone_is_reported_as_text() -> None:
    content = _jats_licence('<license-p>All rights reserved by the invented publisher.</license-p>')
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta.licence == 'All rights reserved by the invented publisher.'


def test_jats_without_permissions_is_read_as_stating_no_licence() -> None:
    meta = source_metadata.extract_source_metadata(_blob(_MINIMAL_JATS, artifacts.JATS_XML))
    assert meta == artifacts.SourceMetadata(licence=None, access=None, basis='artifact')


def test_jats_that_does_not_parse_yields_empty() -> None:
    meta = source_metadata.extract_source_metadata(_blob(b'<article><front>', artifacts.JATS_XML))
    assert meta == artifacts.SourceMetadata()


def test_elsevier_without_licence_is_read_as_stating_no_licence() -> None:
    content = b'<full-text-retrieval-response><coredata/></full-text-retrieval-response>'
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.ELSEVIER_XML))
    assert meta == artifacts.SourceMetadata(licence=None, access=None, basis='artifact')


def test_elsevier_that_does_not_parse_yields_empty() -> None:
    meta = source_metadata.extract_source_metadata(_blob(b'<full-text-retrieval-response>', artifacts.ELSEVIER_XML))
    assert meta == artifacts.SourceMetadata()


def test_elsevier_licence_from_user_license() -> None:
    meta = source_metadata.extract_source_metadata(_blob(_ELSEVIER_WITH_LICENCE, artifacts.ELSEVIER_XML))
    assert meta.licence == 'http://creativecommons.org/licenses/by/4.0/'
    assert meta.access == 'open-access'
    assert meta.basis == 'artifact'


def test_pdf_carries_no_extractable_licence() -> None:
    # A PDF ships no licence in its bytes -- an authority (Unpaywall) is the basis there.
    meta = source_metadata.extract_source_metadata(_blob(b'%PDF-1.7 ...', artifacts.PDF))
    assert meta == artifacts.SourceMetadata()


# --- BITS book parts (Bookshelf) -----------------------------------------

_BOOK_TERMS = 'https://publisher.example/book-terms'
_PART_TERMS = 'https://publisher.example/part-terms'
_FIGURE_TERMS = 'https://publisher.example/figure-terms'
_COPYRIGHT_ONLY = '<permissions><copyright-statement>Copyright 2024 A Publisher.</copyright-statement></permissions>'


def _licence(href: str, *, license_type: str | None = None) -> str:
    attrs = f' license-type="{license_type}"' if license_type else ''
    return f'<permissions><license{attrs} xlink:href="{href}"><license-p>Terms.</license-p></license></permissions>'


def _bits(*, book_meta: str = '', book_part_meta: str = '', body: str = '<p>Body.</p>') -> bytes:
    """A synthetic BITS book part: the book's metadata, then the part with its own metadata and body."""
    return f"""<?xml version='1.0'?>
<book-part-wrapper xmlns:xlink="http://www.w3.org/1999/xlink">
  <book-meta>{book_meta}</book-meta>
  <book-part book-part-type="chapter">
    <book-part-meta>{book_part_meta}</book-part-meta>
    <body><sec>{body}</sec></body>
  </book-part>
</book-part-wrapper>
""".encode()


def test_bits_part_terms_win_over_book_terms() -> None:
    content = _bits(
        book_meta=_licence(_BOOK_TERMS, license_type='open-access'),
        book_part_meta=_licence(_PART_TERMS),
    )
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    # The part's own licence is reported whole: nothing (not even `access`) is blended in from the book's.
    assert meta == artifacts.SourceMetadata(licence=_PART_TERMS, access=None, basis='artifact')


def test_bits_falls_back_to_book_terms() -> None:
    content = _bits(book_meta=_licence(_BOOK_TERMS, license_type='open-access'), book_part_meta=_COPYRIGHT_ONLY)
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta == artifacts.SourceMetadata(licence=_BOOK_TERMS, access='open-access', basis='artifact')


def test_bits_without_licence_is_read_as_stating_no_licence() -> None:
    content = _bits(book_meta=_COPYRIGHT_ONLY)
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta == artifacts.SourceMetadata(licence=None, access=None, basis='artifact')


def test_bits_ignores_licence_outside_the_metadata_blocks() -> None:
    # A figure's own permissions are not the part's terms.
    content = _bits(body=f'<fig>{_licence(_FIGURE_TERMS)}<graphic xlink:href="f1.png"/></fig>')
    meta = source_metadata.extract_source_metadata(_blob(content, artifacts.JATS_XML))
    assert meta == artifacts.SourceMetadata(licence=None, access=None, basis='artifact')


def test_source_metadata_round_trips_through_serde() -> None:
    meta = artifacts.SourceMetadata(licence='CC-BY-4.0', access='open-access', basis='unpaywall')
    assert serde.source_metadata_from_dict(serde.source_metadata_to_dict(meta)) == meta


# --- Unpaywall access resolution -----------------------------------------

_DOI = '10.1/x'
_UNPAYWALL_PATH = f'/v2/{_DOI}'
_EMAIL = 'test@example.org'  # Unpaywall requires an email; litfetch ships none


async def test_resolve_access_returns_licence_and_oa_status(patch_transport: conftest.InstallTransport) -> None:
    patch_transport(
        {
            f'GET {_UNPAYWALL_PATH}': [
                httpx2.Response(
                    200,
                    json={'is_oa': True, 'oa_status': 'gold', 'best_oa_location': {'license': 'cc-by'}},
                )
            ]
        }
    )
    meta = await sessions.resolve_access(ids.ArticleIds(doi=_DOI), email=_EMAIL)
    assert meta.licence == 'cc-by'
    assert meta.access == 'gold'
    assert meta.basis == 'unpaywall'


async def test_resolve_access_handles_closed_record(patch_transport: conftest.InstallTransport) -> None:
    patch_transport(
        {
            f'GET {_UNPAYWALL_PATH}': [
                httpx2.Response(200, json={'is_oa': False, 'oa_status': 'closed', 'best_oa_location': None})
            ]
        }
    )
    meta = await sessions.resolve_access(ids.ArticleIds(doi=_DOI), email=_EMAIL)
    assert meta.licence is None
    assert meta.access == 'closed'
    assert meta.basis == 'unpaywall'


async def test_resolve_access_noop_without_doi() -> None:
    # No DOI: returns empty without any network call (no transport scripted).
    assert await sessions.resolve_access(ids.ArticleIds(pmid='1'), email=_EMAIL) == artifacts.SourceMetadata()


async def test_resolve_access_empty_on_not_found(patch_transport: conftest.InstallTransport) -> None:
    patch_transport({f'GET {_UNPAYWALL_PATH}': [httpx2.Response(404)]})
    assert await sessions.resolve_access(ids.ArticleIds(doi=_DOI), email=_EMAIL) == artifacts.SourceMetadata()


@pytest.mark.parametrize('status', [403, 422, 429, 503])
async def test_resolve_access_raises_on_an_error_status(status: int) -> None:
    async with conftest.answering_session(httpx2.Response(status)) as s:
        with pytest.raises(litfetch.AccessLookupError) as raised:
            await s.resolve_access(ids.ArticleIds(doi=_DOI), email=_EMAIL)
    assert raised.value.status == status


async def test_resolve_access_raises_on_a_transport_failure() -> None:
    async with conftest.answering_session(httpx2.ConnectError) as s:
        with pytest.raises(litfetch.AccessLookupError) as raised:
            await s.resolve_access(ids.ArticleIds(doi=_DOI), email=_EMAIL)
    assert isinstance(raised.value.__cause__, httpx2.ConnectError)
    assert raised.value.status is None


async def test_resolve_access_raises_on_a_200_that_is_not_json() -> None:
    async with conftest.answering_session(httpx2.Response(200, content=b'<html>gateway page</html>')) as s:
        with pytest.raises(litfetch.AccessLookupError) as raised:
            await s.resolve_access(ids.ArticleIds(doi=_DOI), email=_EMAIL)
    assert isinstance(raised.value.__cause__, ValueError)
    assert raised.value.status is None


@pytest.mark.parametrize(
    'record',
    [
        pytest.param(['a', 'list'], id='body'),
        pytest.param({'oa_status': 'gold', 'best_oa_location': ['none']}, id='location'),
        pytest.param({'oa_status': 'gold', 'best_oa_location': {'license': 7}}, id='licence'),
        pytest.param({'oa_status': 7}, id='status'),
    ],
)
async def test_resolve_access_raises_on_a_record_of_another_shape(record: dict[str, object] | list[str]) -> None:
    async with conftest.answering_session(httpx2.Response(200, json=record)) as s:
        with pytest.raises(litfetch.AccessLookupError) as raised:
            await s.resolve_access(ids.ArticleIds(doi=_DOI), email=_EMAIL)
    assert raised.value.status is None


async def test_one_shot_resolve_access_raises_when_the_lookup_fails(patch_transport: conftest.InstallTransport) -> None:
    patch_transport({f'GET {_UNPAYWALL_PATH}': [httpx2.Response(403)]})
    with pytest.raises(litfetch.AccessLookupError):
        await sessions.resolve_access(ids.ArticleIds(doi=_DOI), email=_EMAIL)


@pytest.mark.parametrize(
    'article_ids',
    [
        pytest.param(ids.ArticleIds(doi=_DOI), id='with-a-doi'),
        pytest.param(ids.ArticleIds(pmid='1'), id='without-a-doi'),
    ],
)
@pytest.mark.parametrize(
    'email',
    [pytest.param(None, id='no-email'), pytest.param('', id='empty-email'), pytest.param(' ', id='blank-email')],
)
async def test_resolve_access_raises_without_an_email_or_a_contact(
    article_ids: ids.ArticleIds, email: str | None
) -> None:
    requests = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(200, json={'oa_status': 'gold', 'best_oa_location': {'license': 'cc-by'}})

    factory = lambda: httpx2.AsyncClient(transport=httpx2.MockTransport(handler))  # noqa: E731
    async with sessions.Session(client_factory=factory) as s:
        with pytest.raises(ValueError, match='email'):
            await s.resolve_access(article_ids, email=email)
    assert requests == []


async def test_one_shot_resolve_access_raises_without_an_email() -> None:
    with pytest.raises(ValueError, match='email'):
        await sessions.resolve_access(ids.ArticleIds(doi=_DOI))


@pytest.mark.parametrize('contact', [_EMAIL, f' {_EMAIL} '], ids=['as-given', 'padded'])
async def test_resolve_access_asks_with_the_session_contact_when_no_email_is_passed(contact: str) -> None:
    emails = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        emails.append(request.url.params.get('email'))
        return httpx2.Response(200, json={'oa_status': 'gold', 'best_oa_location': {'license': 'cc-by'}})

    factory = lambda: httpx2.AsyncClient(transport=httpx2.MockTransport(handler))  # noqa: E731
    async with sessions.Session(client_factory=factory, contact=contact) as s:
        meta = await s.resolve_access(ids.ArticleIds(doi=_DOI))
    assert emails == [_EMAIL]
    assert meta == artifacts.SourceMetadata(licence='cc-by', access='gold', basis='unpaywall')


@pytest.mark.parametrize(
    'record',
    [
        pytest.param({'is_oa': False, 'best_oa_location': None}, id='absent'),
        pytest.param({'oa_status': '', 'best_oa_location': {'license': ''}}, id='empty-strings'),
    ],
)
async def test_resolve_access_empty_when_the_record_states_no_licence_or_status(record: dict[str, object]) -> None:
    answer = httpx2.Response(200, json=record)
    async with conftest.answering_session(answer) as s:
        assert await s.resolve_access(ids.ArticleIds(doi=_DOI), email=_EMAIL) == artifacts.SourceMetadata()


async def test_a_failed_access_lookup_is_caught_as_an_upstream_error() -> None:
    async with conftest.answering_session(httpx2.Response(503)) as s:
        with pytest.raises(litfetch.UpstreamError):
            await s.resolve_access(ids.ArticleIds(doi=_DOI), email=_EMAIL)
