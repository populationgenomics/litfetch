"""Record lookups against JSON APIs, and typed reads of the records they return.

An upstream that holds a record per key answers three ways litfetch must keep
apart: the record, "no record under that key", and no usable answer at all.
:func:`get_record` and :func:`get_json_object` return the first, give ``None``
for the second where the upstream has such an answer, and raise
:class:`RecordLookupError` for the third.  :func:`field` and :func:`objects`
read a record's members and raise the same error for a value of a type the
upstream does not document: a record of another shape is a failed lookup, and a
caller handles one error for the whole of it.
"""

from __future__ import annotations

import urllib.parse
from collections.abc import Mapping
from typing import TypeVar

import httpx2

from litfetch import _http, errors

_T = TypeVar('_T')

_REDIRECT_STATUS = frozenset({301, 302, 303, 307, 308})


class RecordLookupError(errors.UpstreamError):
    """A record lookup got no answer it can use.

    A transport failure, an error status (after the session's retries), or a
    200 that is not the JSON the upstream documents.  Distinct from "the
    upstream has no record", which :func:`get_record` returns as ``None``.  A
    transport error or a parse error is chained as ``__cause__``.
    """


async def _response(
    http: _http.Http,
    url: str,
    *,
    params: Mapping[str, str | int] | None,
    headers: Mapping[str, str] | None,
    rate: _http.Rate,
    context: str,
) -> httpx2.Response:
    """GET ``url`` on ``http``, raising :class:`RecordLookupError` on a transport failure."""
    try:
        return await http.get(url, params=params, headers=headers, rate=rate)
    except httpx2.HTTPError as e:
        raise RecordLookupError(f'{context}: transport failure') from e


def _json_object(response: httpx2.Response, context: str) -> dict:
    """Return a 200 response's JSON object, raising :class:`RecordLookupError` for anything else."""
    if response.status_code != 200:
        raise RecordLookupError(f'{context}: HTTP {response.status_code}', status=response.status_code)
    try:
        data = response.json()
    except (ValueError, RecursionError) as e:  # RecursionError: JSON nested past the parser's depth
        raise RecordLookupError(f'{context}: response is not JSON the parser can read') from e
    if not isinstance(data, dict):
        raise RecordLookupError(f'{context}: response is a JSON {type(data).__name__}, not an object')
    return data


def _redirect_target(url: str, response: httpx2.Response, under: str, context: str) -> str:
    """Return the URL a redirect from ``url`` names, without its query, if it names a record under ``under``."""
    location = response.headers.get('Location')
    if not location:
        raise RecordLookupError(
            f'{context}: HTTP {response.status_code} without a Location', status=response.status_code
        )
    parts = urllib.parse.urlsplit(urllib.parse.urljoin(url, location))
    target = urllib.parse.urlunsplit(parts._replace(query='', fragment=''))
    # A dot segment would resolve to a path outside the prefix the string still starts with.
    dot_segment = any(urllib.parse.unquote(segment) in ('.', '..') for segment in parts.path.split('/'))
    if not target.startswith(under) or target == under or dot_segment:
        raise RecordLookupError(
            f'{context}: HTTP {response.status_code} to a URL that is not a record under {under}',
            status=response.status_code,
        )
    return target


async def get_json_object(
    http: _http.Http,
    url: str,
    *,
    params: Mapping[str, str | int] | None = None,
    headers: Mapping[str, str] | None = None,
    rate: _http.Rate = _http.Rate.DEFAULT,
    context: str,
) -> dict:
    """GET ``url`` and return the JSON object a 200 carries.

    For an endpoint that answers every completed lookup with a 200 (a query
    whose "no match" is an empty result).  ``context`` names the lookup in the
    error message.

    Raises:
        RecordLookupError: On a transport failure, a status other than 200, or a
            body that is not a JSON object.
    """
    response = await _response(http, url, params=params, headers=headers, rate=rate, context=context)
    return _json_object(response, context)


async def get_record(
    http: _http.Http,
    url: str,
    *,
    params: Mapping[str, str | int] | None = None,
    headers: Mapping[str, str] | None = None,
    rate: _http.Rate = _http.Rate.DEFAULT,
    follow_under: str | None = None,
    context: str,
) -> dict | None:
    """GET a record keyed by its URL: its JSON object, or ``None`` when the upstream has none.

    For an endpoint that answers an unknown key with a 404.  ``context`` names
    the lookup in the error message.  With ``follow_under``, one redirect is
    followed when its target lies under that URL prefix, sending ``params``
    again; any other redirect is a failure.

    Returns:
        The JSON object a 200 carries, or ``None`` on a 404.

    Raises:
        RecordLookupError: On a transport failure, a status other than 200 or
            404, or a 200 whose body is not a JSON object.
    """
    response = await _response(http, url, params=params, headers=headers, rate=rate, context=context)
    if follow_under is not None and response.status_code in _REDIRECT_STATUS:
        target = _redirect_target(url, response, follow_under, context)
        response = await _response(http, target, params=params, headers=headers, rate=rate, context=context)
    if response.status_code == 404:
        return None
    return _json_object(response, context)


def field(record: Mapping[str, object], key: str, kind: type[_T] | tuple[type[_T], ...], context: str) -> _T | None:
    """Return ``record[key]`` when it is a ``kind`` (or one of several); ``None`` when it is absent or null.

    Raises:
        RecordLookupError: If the value is of any other type.
    """
    value = record.get(key)
    kinds = _kinds(kind)
    wanted = ' or '.join(k.__name__ for k in kinds)
    if value is None or isinstance(value, kind):
        if isinstance(value, bool) and bool not in kinds:  # bool subclasses int: a JSON true is not a number
            raise RecordLookupError(f'{context}: {key} is a bool, not a {wanted}')
        return value
    raise RecordLookupError(f'{context}: {key} is a {type(value).__name__}, not a {wanted}')


def _kinds(kind: type | tuple[type, ...]) -> tuple[type, ...]:
    """Return the type or types a field may be, as a tuple."""
    return kind if isinstance(kind, tuple) else (kind,)


def objects(record: Mapping[str, object], key: str, context: str) -> list[dict]:
    """Return ``record[key]`` as a list of JSON objects; empty when it is absent or null.

    Raises:
        RecordLookupError: If the value is not a list, or an entry is not an object.
    """
    values = field(record, key, list, context)
    if values is None:
        return []
    for value in values:
        if not isinstance(value, dict):
            raise RecordLookupError(f'{context}: an entry of {key} is a {type(value).__name__}, not an object')
    return values
