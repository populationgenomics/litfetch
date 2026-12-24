"""Unpaywall record fetch, shared by access resolution and the file-set.

One DOI-keyed GET returns a record that yields two things litfetch wants: the
licence / OA status (:mod:`litfetch.source_metadata`) and the best OA location's
PDF URL (a ``BODY`` file-set rendition, via
:class:`~litfetch.fetchers.UnpaywallFileSource`).  Both callers go through
:func:`fetch_record`; inside a :meth:`~litfetch.sessions.Session.scope` the
duplicate GET is served from cache rather than hitting Unpaywall twice.
"""

from __future__ import annotations

from litfetch import _doi, _http, _records, ids

_UNPAYWALL_BASE = 'https://api.unpaywall.org/v2'


def contact_email(http: _http.Http, email: str | None) -> str | None:
    """Return the caller's email: ``email``, else the session contact; ``None`` when both are blank."""
    return (email or '').strip() or (http.contact or '').strip() or None


async def fetch_record(
    article_ids: ids.ArticleIds,
    *,
    http: _http.Http,
    email: str | None = None,
) -> dict | None:
    """Return the parsed Unpaywall record for ``article_ids.doi``.

    Args:
        article_ids: The identifiers; only the DOI is used.
        http: The :class:`~litfetch._http.Http` to issue the request on.
        email: Identifies the caller per Unpaywall's policy; defaults to
            ``http.contact``. Unpaywall requires it, so the request is skipped
            when neither is set.

    Returns:
        The parsed JSON record, or ``None`` when there is no DOI, no email, or
        Unpaywall has no record for the DOI (a 404).

    Raises:
        litfetch.UpstreamError: If the lookup fails: a transport error, any
            other status (Unpaywall answers a missing or refused email, and an
            email over its rate limit, with a 422), or an unreadable body.
    """
    email = contact_email(http, email)
    if not article_ids.doi or not email:
        return None
    url = f'{_UNPAYWALL_BASE}/{_doi.encode_doi_path(article_ids.doi)}'
    return await _records.get_record(
        http, url, params={'email': email}, context=f'Unpaywall lookup for {article_ids.doi}'
    )
