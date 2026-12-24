"""The base of the errors litfetch raises when an upstream gives no usable answer."""

from __future__ import annotations


class UpstreamError(Exception):
    """An upstream gave no answer litfetch can act on.

    The base of :class:`~litfetch.fetchers.ListingError`,
    :class:`~litfetch.source_metadata.AccessLookupError` and the error the
    record lookups raise (:func:`litfetch.crossref.fetch_work`,
    :func:`litfetch.unpaywall.fetch_record`,
    :func:`litfetch.semantic_scholar.fetch_paper`): a transport failure, a status
    the operation does not take as an answer (after the session's retries), or a
    response it cannot read, so nothing is known about what was asked.  The
    underlying transport or parse error, if any, is chained as ``__cause__``.

    Attributes:
        status: The HTTP status the upstream answered with, when that status is
            the failure (a 3xx is a redirect the lookup did not follow);
            ``None`` for a transport failure or a response that could not be
            read.
    """

    status: int | None = None

    def __init__(self, *args: object, status: int | None = None) -> None:
        """Take the arguments of ``Exception`` and, when a status is the failure, that ``status``."""
        super().__init__(*args)
        self.status = status
