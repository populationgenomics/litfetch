"""Crossref works fetch, shared by the Elsevier link locator, relations, and TDM.

One DOI-keyed GET against the Crossref works API returns a ``message`` that
several callers read differently: the Elsevier full-text fetcher for its
``text/xml`` text-mining link, :mod:`litfetch.relations` for ``relation``
entries, and :class:`~litfetch.fetchers.CrossrefFileSource` for the
text-mining ``link[]`` renditions.  All go through :func:`fetch_work`; inside a
:meth:`~litfetch.sessions.Session.scope` the duplicate GET is served from cache.
"""

from __future__ import annotations

from litfetch import _doi, _http, _records

_CROSSREF_BASE = 'https://api.crossref.org/works'


async def fetch_work(doi: str, *, http: _http.Http, mailto: str | None = None) -> dict | None:
    """Return the Crossref ``message`` object for ``doi``, or ``None`` when Crossref has no such work.

    Args:
        doi: The DOI to look up.
        http: The :class:`~litfetch._http.Http` to issue the request on.
        mailto: Identifies the caller for Crossref's polite pool; defaults to
            ``http.contact``. Omitted (Crossref still answers, just not in the
            polite pool) when neither is set.

    Returns:
        The parsed ``message`` object, or ``None`` when Crossref has no work
        under the DOI (a 404).

    Raises:
        _records.RecordLookupError: If the lookup fails: a transport error, any
            other status, or a body that is not a JSON object holding a
            ``message`` object.
    """
    mailto = mailto or http.contact
    params = {'mailto': mailto} if mailto else {}
    context = f'Crossref lookup for {doi}'
    envelope = await _records.get_record(
        http,
        f'{_CROSSREF_BASE}/{_doi.encode_doi_path(doi)}',
        params=params,
        follow_under=f'{_CROSSREF_BASE}/',  # an aliased DOI answers 301 to its primary record
        context=context,
    )
    if envelope is None:
        return None
    message_type = _records.field(envelope, 'message-type', str, context)
    if message_type not in (None, 'work'):
        raise _records.RecordLookupError(f'{context}: response is a {message_type}, not a work')
    message = _records.field(envelope, 'message', dict, context)
    if message is None:
        raise _records.RecordLookupError(f'{context}: response has no message object')
    return message
