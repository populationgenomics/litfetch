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

import datetime
import logging
import re
import urllib.parse
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Iterator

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

_ISO_DATE = re.compile(r'(\d{4})-(\d{2})-(\d{2})(?:T.*)?')


def _localname(tag: str) -> str:
    """Return an XML tag/attribute name without its namespace."""
    return tag.rsplit('}', 1)[-1]


def extract_source_metadata(blob: artifacts.Blob, *, as_of: datetime.date | None = None) -> artifacts.SourceMetadata:
    """Read access terms from a body ``blob``, dispatched on its media type.

    Returns a :class:`~litfetch.artifacts.SourceMetadata` with ``basis='artifact'``
    whenever the bytes were read: with the licence they state, or with ``licence``
    and ``access`` ``None`` when a document that parses states none.  An empty one
    (all ``None``) means the bytes were not read: a media type that carries no
    licence (e.g. PDF), or a body that does not parse.

    Args:
        blob: The fetched body.
        as_of: The date the terms are read for.  A JATS ``<ali:license_ref>``
            states the date its licence takes effect (``start_date``); one that
            starts after ``as_of`` is not yet in force and is passed over.
            Defaults to today (UTC).
    """
    media_type = blob.file.media_type
    if media_type == artifacts.JATS_XML:
        today = datetime.datetime.now(datetime.timezone.utc).date()
        return _from_jats(blob.content, as_of or today)
    if media_type == artifacts.ELSEVIER_XML:
        return _from_elsevier(blob.content)
    return artifacts.SourceMetadata()


def _from_jats(content: bytes, as_of: datetime.date) -> artifacts.SourceMetadata:
    """Extract the licence from a JATS ``<permissions>/<license>``, as in force on ``as_of``.

    Reports the licence URL the ``<license>`` states (see :func:`_first_licence`);
    when it states none, its ``license-type`` word, then its text.  ``access`` is
    flagged open only when the ``license-type`` itself says so -- OA status
    proper comes from an authority.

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
        meta = _first_licence(scope, as_of)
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


def _first_licence(scope: ET.Element, as_of: datetime.date) -> artifacts.SourceMetadata | None:
    """Return the terms of the first sibling ``<license>`` elements under ``scope`` to state any, else ``None``.

    The ``<license>`` elements of one parent (a ``<permissions>``) are read
    together: the first that states terms, in document order -- except that one
    whose only URL is a text-mining ``<ali:license_ref>`` is passed over when a
    sibling states terms.  A ``<license>`` elsewhere in the document (a
    figure's, say) is no sibling and never replaces it.
    """
    for parent in scope.iter():
        text_mining: artifacts.SourceMetadata | None = None
        for el in parent:
            if _localname(el.tag) != 'license':
                continue
            meta, is_text_mining = _licence_terms(el, as_of)
            if meta is None:
                continue
            if not is_text_mining:
                return meta
            text_mining = text_mining or meta
        if text_mining is not None:
            return text_mining
    return None


def _licence_terms(license_el: ET.Element, as_of: datetime.date) -> tuple[artifacts.SourceMetadata | None, bool]:
    """Return the terms one ``<license>`` states on ``as_of``, and whether its URL is a text-mining one.

    It states, in order: its own ``xlink:href``; the ``<ali:license_ref>`` in
    force that is not marked ``specific-use="textmining"`` (or ``"tdm"``); the
    one in force that is; the Creative Commons deed its ``<ext-link>`` elements
    name; its ``license-type`` word; its prose.  A ``<license>`` that holds
    ``<ali:license_ref>`` elements states its URL through them alone: when
    none is in force its links are not read, so a licence that has not started
    is not reported from the prose that announces it.
    """
    license_type = license_el.attrib.get('license-type')
    refs = _license_refs(license_el)
    reading_url = _href(license_el) or _in_force(refs, as_of, text_mining=False)
    text_mining_url = None if reading_url else _in_force(refs, as_of, text_mining=True)
    deed = None if refs else _creative_commons_deed(license_el)
    licence = reading_url or text_mining_url or deed or license_type or ' '.join(_prose(license_el)).strip() or None
    access = 'open-access' if license_type and 'open' in license_type.lower() else None
    if not (licence or access):
        return None, False
    return artifacts.SourceMetadata(licence=licence, access=access, basis='artifact'), text_mining_url is not None


def _license_refs(license_el: ET.Element) -> list[tuple[datetime.date, bool, str]]:
    """Return ``(start date, marked text mining, URL)`` for each ``<ali:license_ref>`` that holds a URL."""
    refs = []
    for ref in license_el.iter():
        url = (ref.text or '').strip()
        if _localname(ref.tag) == 'license_ref' and url:
            text_mining = (ref.attrib.get('specific-use') or '').lower() in _TEXT_MINING_USES
            refs.append((_start_date(ref), text_mining, url))
    return refs


def _in_force(
    refs: Iterable[tuple[datetime.date, bool, str]], as_of: datetime.date, *, text_mining: bool
) -> str | None:
    """Return the URL of the ref in force on ``as_of``, among the text-mining ones or the others.

    Of the refs that have started, the latest to start is the current one;
    among refs that start together, the first in document order.
    """
    current: tuple[datetime.date, str] | None = None
    for start, marked, url in refs:
        if marked == text_mining and start <= as_of and (current is None or start > current[0]):
            current = (start, url)
    return current[1] if current else None


def _start_date(ref: ET.Element) -> datetime.date:
    """Return the date an ``<ali:license_ref>`` takes effect.

    Its ``start_date``; ``date.min`` without one (in force from publication).
    A ``start_date`` that is not an ISO date gives ``date.max``, with a
    warning: a ref whose start cannot be read is never taken to have started.
    """
    text = next((v.strip() for k, v in ref.attrib.items() if _localname(k) == 'start_date'), '')
    if not text:
        return datetime.date.min
    match = _ISO_DATE.fullmatch(text)
    try:
        if match:
            return datetime.date(*(int(part) for part in match.groups()))
    except ValueError:
        pass
    logger.warning('license_ref start_date %r is not an ISO date; the ref is passed over', text)
    return datetime.date.max


def _prose(el: ET.Element) -> Iterator[str]:
    """Yield the text of ``el`` without that of its ``<ali:license_ref>`` elements, whose URLs are read by date."""
    if el.text:
        yield el.text
    for child in el:
        if _localname(child.tag) != 'license_ref':
            yield from _prose(child)
        if child.tail:
            yield child.tail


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
    email = (email or '').strip() or None
    if not (email or (http.contact or '').strip()):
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
