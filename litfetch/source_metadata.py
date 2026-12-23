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
import xml.etree.ElementTree as ET
from collections.abc import Iterable

import defusedxml.ElementTree

from litfetch import _http, _records, artifacts, errors, ids, unpaywall

logger = logging.getLogger(__name__)

# Child paths from a <book-part-wrapper> root to each <permissions>, most specific first.
_BOOK_PART_PERMISSIONS = (('book-part', 'book-part-meta', 'permissions'), ('book-meta', 'permissions'))

# `specific-use` values marking an `<ali:license_ref>` as the text-and-data-mining licence.
_TEXT_MINING_USES = frozenset({'textmining', 'tdm'})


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

    Reports the licence URL the ``<license>`` states (see :func:`_licence_url`);
    when it states none, its ``license-type`` word, then its text.  ``access`` is flagged open only when the
    ``license-type`` itself says so -- OA status proper comes from an authority.

    A BITS ``<book-part-wrapper>`` (an NCBI Bookshelf book part) is read from
    the part's own ``<book-part-meta>`` first, then the enclosing
    ``<book-meta>``, so the part's terms win over the book's; a
    ``<permissions>`` anywhere else in the part (a figure's, say) states no
    terms for the part itself.  Any other root is searched whole, in document
    order.
    """
    try:
        root = defusedxml.ElementTree.fromstring(content)
    except Exception:
        logger.exception('JATS source-metadata parse failed')
        return artifacts.SourceMetadata()
    for scope in _licence_scopes(root):
        meta = _first_licence(scope)
        if meta is not None:
            return meta
    return artifacts.SourceMetadata(basis='artifact')


def _licence_scopes(root: ET.Element) -> list[ET.Element]:
    """Return the subtrees whose ``<license>`` states the article's own terms, most specific first."""
    if _localname(root.tag) != 'book-part-wrapper':
        return [root]
    scopes = (_child_path(root, path) for path in _BOOK_PART_PERMISSIONS)
    return [scope for scope in scopes if scope is not None]


def _child_path(el: ET.Element, names: Iterable[str]) -> ET.Element | None:
    """Descend from ``el`` through the direct children named in ``names``; ``None`` when a step is absent."""
    for name in names:
        found = next((child for child in el if _localname(child.tag) == name), None)
        if found is None:
            return None
        el = found
    return el


def _first_licence(scope: ET.Element) -> artifacts.SourceMetadata | None:
    """Return the terms of the first ``<license>`` under ``scope`` that states any, else ``None``."""
    for el in scope.iter():
        if _localname(el.tag) != 'license':
            continue
        license_type = el.attrib.get('license-type')
        licence = _licence_url(el) or license_type or ' '.join(el.itertext()).strip() or None
        access = 'open-access' if license_type and 'open' in license_type.lower() else None
        if licence or access:
            return artifacts.SourceMetadata(licence=licence, access=access, basis='artifact')
    return None


def _licence_url(license_el: ET.Element) -> str | None:
    """Return the licence URL a JATS ``<license>`` states, else ``None``.

    Read from, in order: the element's own ``xlink:href``; the first
    ``<ali:license_ref>`` not marked ``specific-use="textmining"`` (or
    ``"tdm"``); the first ``<ali:license_ref>`` whatever its ``specific-use``;
    the http(s) target of its ``<ext-link>`` elements, when they all name one.
    An ``<ext-link>`` is a link in the licence's prose, not a statement of the
    licence, so several targets (a publisher's terms page beside the deed, say)
    state no single URL.
    """
    href = _href(license_el)
    if href:
        return href
    refs = [
        (ref.attrib.get('specific-use') or '', (ref.text or '').strip())
        for ref in license_el.iter()
        if _localname(ref.tag) == 'license_ref'
    ]
    url = next((url for use, url in refs if url and use.lower() not in _TEXT_MINING_USES), None)
    url = url or next((url for _, url in refs if url), None)
    if url:
        return url
    targets = {
        target
        for link in license_el.iter()
        if _localname(link.tag) == 'ext-link'
        and (target := _href(link))
        and target.lower().startswith(('http://', 'https://'))
    }
    return targets.pop() if len(targets) == 1 else None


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
    refuses fails every lookup until the caller corrects it.  The underlying
    transport or parse error, if any, is chained as ``__cause__``.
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
    if not (email or http.contact):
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
        raise AccessLookupError(str(e)) from e.__cause__
    if licence is None and access is None:
        return artifacts.SourceMetadata()
    return artifacts.SourceMetadata(licence=licence, access=access, basis='unpaywall')
