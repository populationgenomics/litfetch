"""Access terms (licence / OA status) for a fetched artifact.

litfetch owns access terms (see ``CONTEXT.md``): the licence under which the
bytes it fetched may be used.  Two paths, distinguished by
:attr:`~litfetch.artifacts.SourceMetadata.basis`:

* :func:`extract_source_metadata` reads the licence *from the artifact itself* --
  the JATS ``<permissions>/<license>`` or the Elsevier ``<openaccessUserLicense>``
  -- with ``basis='artifact'`` (authoritative for exactly those bytes).
* :func:`resolve_access` asserts the licence / OA status from **Unpaywall**,
  keyed on the DOI, with ``basis='unpaywall'`` -- for a paper whose bytes carry
  none (a PDF).

Both return the licence *raw*; mapping to an SPDX id is the consumer's.
"""

from __future__ import annotations

import logging
import re
import urllib.parse
import xml.etree.ElementTree as ET
from collections.abc import Iterable

import defusedxml.ElementTree

from litfetch import _http, _records, artifacts, errors, ids, unpaywall

logger = logging.getLogger(__name__)

# Child paths from a <book-part-wrapper> root to each <permissions>, most specific first.
_BOOK_PART_PERMISSIONS = (('book-part', 'book-part-meta', 'permissions'), ('book-meta', 'permissions'))

# `specific-use` values marking an `<ali:license_ref>` as the text-and-data-mining licence.
_TEXT_MINING_USES = frozenset({'textmining', 'tdm'})

_CREATIVE_COMMONS_HOSTS = frozenset({'creativecommons.org', 'www.creativecommons.org'})
_CREATIVE_COMMONS_DEED_PATHS = ('/licenses/', '/publicdomain/')
# The pages of one licence: its deed and its legal code, in any language.
_CREATIVE_COMMONS_PAGE = re.compile(r'/(?:deed|legalcode)(?:\.[a-z_-]+)?/?$')


def _localname(tag: str) -> str:
    """Return an XML tag/attribute name without its namespace."""
    return tag.rsplit('}', 1)[-1]


def extract_source_metadata(blob: artifacts.Blob) -> artifacts.SourceMetadata:
    """Read access terms from a body ``blob``, dispatched on its media type.

    Returns a :class:`~litfetch.artifacts.SourceMetadata` with ``basis='artifact'``
    whenever the bytes were read: with the licence they state, or with ``licence``
    and ``access`` ``None`` when a document that parses states none.  An empty one
    (all ``None``) means the bytes were not read: a media type that carries no
    licence (e.g. PDF), or a body that does not parse.
    """
    media_type = blob.file.media_type
    if media_type == artifacts.JATS_XML:
        return _from_jats(blob.content)
    if media_type == artifacts.ELSEVIER_XML:
        return _from_elsevier(blob.content)
    return artifacts.SourceMetadata()


def _from_jats(content: bytes) -> artifacts.SourceMetadata:
    """Extract the licence from a JATS ``<permissions>/<license>``.

    Reports the licence URL the ``<license>`` states (see :func:`_licence_terms`);
    when it states none, its ``license-type`` word, then its text.  ``access`` is
    flagged open only when the ``license-type`` itself says so -- OA status
    proper comes from an authority.

    An article is read from the ``<permissions>`` of its ``<article-meta>``
    (then a ``<license>`` placed directly in it, as older NLM files do), and a
    BITS ``<book-part-wrapper>`` (an NCBI Bookshelf book part) from the part's
    own ``<book-part-meta>`` first, then the enclosing ``<book-meta>``, so the
    part's terms win over the book's.  A ``<permissions>`` anywhere else in
    such a document (a figure's, say) states no terms for the article or part
    itself.  Any other root (no ``<article-meta>``, not a
    ``<book-part-wrapper>``) is searched whole: its elements are tried in
    document order, and the first whose child ``<license>`` elements state
    terms is read.
    """
    try:
        root = defusedxml.ElementTree.fromstring(content)
    except Exception:
        logger.exception('JATS source-metadata parse failed')
        return artifacts.SourceMetadata()
    for parent in _licence_parents(root):
        meta = _sibling_licences(parent)
        if meta is not None:
            return meta
    return artifacts.SourceMetadata(basis='artifact')


def _licence_parents(root: ET.Element) -> list[ET.Element]:
    """Return the elements whose child ``<license>`` elements state the document's own terms, most specific first."""
    if _localname(root.tag) == 'book-part-wrapper':
        blocks = (_child_path(root, path) for path in _BOOK_PART_PERMISSIONS)
        return [block for block in blocks if block is not None]
    article_meta = next((el for el in root.iter() if _localname(el.tag) == 'article-meta'), None)
    if article_meta is None:
        return list(root.iter())
    permissions = _child_path(article_meta, ('permissions',))
    return [article_meta] if permissions is None else [permissions, article_meta]


def _child_path(el: ET.Element, names: Iterable[str]) -> ET.Element | None:
    """Descend from ``el`` through the direct children named in ``names``; ``None`` when a step is absent."""
    for name in names:
        found = next((child for child in el if _localname(child.tag) == name), None)
        if found is None:
            return None
        el = found
    return el


def _sibling_licences(parent: ET.Element) -> artifacts.SourceMetadata | None:
    """Return the terms the child ``<license>`` elements of ``parent`` state, else ``None``.

    The first that states terms, in document order -- except that one whose
    URL is a text-mining ``<ali:license_ref>`` is passed over when a sibling
    states terms of any kind (a word or text included).
    """
    text_mining: artifacts.SourceMetadata | None = None
    for el in parent:
        if _localname(el.tag) != 'license':
            continue
        meta, is_text_mining = _licence_terms(el)
        if meta is None:
            continue
        if not is_text_mining:
            return meta
        text_mining = text_mining or meta
    return text_mining


def _licence_terms(license_el: ET.Element) -> tuple[artifacts.SourceMetadata | None, bool]:
    """Return the terms one ``<license>`` states, and whether its URL is a text-mining one.

    It states, in order: its own ``xlink:href``; its first ``<ali:license_ref>``
    not marked ``specific-use="textmining"`` (or ``"tdm"``); the Creative
    Commons licence its ``<ext-link>`` elements name; its first text-mining
    ``<ali:license_ref>``; its ``license-type`` word; its text.  An
    ``<ali:license_ref>`` is read as stated: its ``start_date`` is not
    consulted.
    """
    license_type = license_el.attrib.get('license-type')
    refs = [
        ((ref.attrib.get('specific-use') or '').lower() in _TEXT_MINING_USES, (ref.text or '').strip())
        for ref in license_el.iter()
        if _localname(ref.tag) == 'license_ref'
    ]
    reading_url = (
        _href(license_el)
        or next((url for text_mining, url in refs if url and not text_mining), None)
        or _creative_commons_deed(license_el)
    )
    text_mining_url = None if reading_url else next((url for text_mining, url in refs if url and text_mining), None)
    licence = reading_url or text_mining_url or license_type or ' '.join(license_el.itertext()).strip() or None
    access = 'open-access' if license_type and 'open' in license_type.lower() else None
    if not (licence or access):
        return None, False
    return artifacts.SourceMetadata(licence=licence, access=access, basis='artifact'), text_mining_url is not None


def _creative_commons_deed(license_el: ET.Element) -> str | None:
    """Return the Creative Commons deed the ``<ext-link>`` elements of a ``<license>`` name, as printed, else ``None``.

    An ``<ext-link>`` is a link in the licence's prose, not a statement of the
    licence: one to a permissions desk or a publisher's terms page names no
    licence.  Only a deed under ``creativecommons.org/licenses/`` or
    ``/publicdomain/`` is taken, and only when every such link names the same
    licence -- scheme, letter case, a trailing slash and the page (deed or
    legal code, in any language) aside.
    """
    deeds: dict[str, str] = {}
    for link in license_el.iter():
        target = _href(link) if _localname(link.tag) == 'ext-link' else None
        if not target:
            continue
        try:
            parts = urllib.parse.urlsplit(target)
            host = parts.hostname
        except ValueError:
            continue
        path = _CREATIVE_COMMONS_PAGE.sub('', parts.path.lower()).rstrip('/') + '/'
        is_deed = host in _CREATIVE_COMMONS_HOSTS and path.startswith(_CREATIVE_COMMONS_DEED_PATHS)
        if parts.scheme.lower() in ('http', 'https') and is_deed and path not in _CREATIVE_COMMONS_DEED_PATHS:
            deeds.setdefault(path, target)
    return next(iter(deeds.values())) if len(deeds) == 1 else None


def _href(el: ET.Element) -> str | None:
    """Return the ``xlink:href`` (any namespace) of ``el``, stripped; ``None`` when absent or blank."""
    href = next((v for k, v in el.attrib.items() if _localname(k) == 'href'), None)
    if href is None:
        return None
    return href.strip() or None


def _from_elsevier(content: bytes) -> artifacts.SourceMetadata:
    """Extract the licence from an Elsevier ``<openaccessUserLicense>`` + ``<openaccess>``."""
    try:
        root = defusedxml.ElementTree.fromstring(content)
    except Exception:
        logger.exception('Elsevier source-metadata parse failed')
        return artifacts.SourceMetadata()
    licence: str | None = None
    access: str | None = None
    for el in root.iter():
        name = _localname(el.tag)
        if name == 'openaccessUserLicense' and el.text and el.text.strip():
            licence = el.text.strip()
        elif name == 'openaccess' and el.text and el.text.strip() in ('1', 'true'):
            access = 'open-access'
    return artifacts.SourceMetadata(licence=licence, access=access, basis='artifact')


class AccessLookupError(errors.UpstreamError):
    """The access authority gave no answer about a paper.

    The Unpaywall lookup failed -- a transport failure, a status other than 200
    or 404 (after the session's retries), or a record it cannot read -- so
    nothing is known about the paper's licence or OA status.  An empty
    :class:`~litfetch.artifacts.SourceMetadata` states something else: there was
    no DOI to ask about, or Unpaywall answered and holds no record or no terms.
    A throttled or unavailable Unpaywall may answer a later retry; an email it
    refuses fails every lookup until the caller corrects it.  ``status`` holds
    the HTTP status when a status is the failure, which tells those apart except
    for a 422: Unpaywall sends it both for an email it refuses and for one over
    its rate limit.  The underlying transport or parse error, if any, is chained
    as ``__cause__``.
    """


async def resolve_access(
    article_ids: ids.ArticleIds,
    *,
    http: _http.Http,
    email: str | None = None,
) -> artifacts.SourceMetadata:
    """Resolve a paper's licence / OA status from Unpaywall, keyed on its DOI.

    For papers whose bytes carry no licence (a PDF), this asserts one from an
    external authority.  Returns :class:`~litfetch.artifacts.SourceMetadata` with
    ``basis='unpaywall'`` -- ``licence`` from the best OA location's raw
    ``license``, ``access`` from the raw ``oa_status`` -- or an empty one when
    there is no DOI, Unpaywall has no record of it, or the record states neither.
    ``http`` is the :class:`~litfetch._http.Http` to issue the request on;
    ``email`` identifies the caller per Unpaywall's policy, which requires it,
    and defaults to the session ``contact``.

    Raises:
        AccessLookupError: If the Unpaywall lookup fails.
        ValueError: If there is neither an ``email`` nor a session ``contact``
            (whatever ``article_ids`` holds), or ``article_ids.doi`` is not a
            valid DOI.
    """
    if unpaywall.contact_email(http, email) is None:
        raise ValueError('resolve_access needs an email for Unpaywall: pass email= or set the session contact')
    context = f'Unpaywall record for {article_ids.doi}'
    try:
        data = await unpaywall.fetch_record(article_ids, http=http, email=email)
        if data is None:
            return artifacts.SourceMetadata()
        best = _records.field(data, 'best_oa_location', dict, context)
        licence = (_records.field(best, 'license', str, context) if best else None) or None
        access = _records.field(data, 'oa_status', str, context) or None
    except _records.RecordLookupError as e:
        raise AccessLookupError(str(e), status=e.status) from e.__cause__
    if licence is None and access is None:
        return artifacts.SourceMetadata()
    return artifacts.SourceMetadata(licence=licence, access=access, basis='unpaywall')
