"""The board's run links: a run GitHub listed with no ``html_url`` is named in a row's value, never linked as text.

A measurement keeps a stand-in (``<what> (GitHub listed no html_url)``) where the link would be, so the run can
still be named. :func:`links` keeps every stand-in out of a row's evidence and :func:`link_note` says it in the
row's value, so every row that links a run follows one rule (hstack#5044, hstack#5047, hstack#5048).
"""

from __future__ import annotations

import sys
from urllib.parse import urlsplit

from check_platform.rows import MeasureError

#: What stands in for a run's link when GitHub listed no ``html_url`` for it.
NO_URL = "(GitHub listed no html_url)"
#: The schemes a web address starts with; the rule before hstack#5051 accepted any text so prefixed.
PREFIXES = ("https://", "http://")


def is_link(value: str) -> bool:
    """A real web address (:func:`is_web_url`), or a stand-in this module wrote (so it is never wrapped twice)."""
    return value.endswith(NO_URL) or is_web_url(value)


def is_web_url(value: str) -> bool:
    """An ``http(s)://`` address with a host and, when one is given, a valid port: ``https://`` alone is no link
    (hstack#5051), nor is text with a space or a control character in it."""
    if any(char.isspace() or ord(char) < 32 for char in value):
        return False
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        return False  # the caller names the value: link_or_stand_in on stderr, cached_pairs by refusing the cache
    return url.scheme in {"http", "https"} and bool(url.hostname) and (port is None or port > 0)


def link_or_stand_in(url: object, what: str) -> str:
    """``url`` when it is a real link (an ``http(s)://`` address), else the stand-in for ``what``, the offending
    value named on stderr. Any other text is no link: an earlier writer cached a missing ``html_url`` as ``None``,
    and arbitrary text in a cache must not reach a row's evidence either (hstack#5048).
    """
    if isinstance(url, str) and is_link(url):
        return url
    print(f"check-platform: quality reading: {what} lists html_url {url!r}; it is named without a link",
          file=sys.stderr)
    return f"{what} {NO_URL}"


def links(*urls: str) -> tuple[str, ...]:
    """The evidence links among ``urls``: only real web addresses, every stand-in left out."""
    return tuple(url for url in urls if is_web_url(url))


def link_note(*urls: str) -> str:
    """The value's words for the stand-ins among ``urls``; empty when every one is a real link."""
    return "".join(f"; {url}" for url in urls if url.endswith(NO_URL))


def cached_pairs(measured: dict[object, object], command: str, key: str) -> tuple[tuple[str, str], ...]:
    """A cached list of runs a row names (``tip_rejected``, ``tip_unclocked``...) as ``(url, why)``; a measurement
    cached before the key existed has none, while a present key that is not a list (a ``null`` included) refuses the
    cache (hstack#5044).

    An entry exists only to be named on the row, so one that is not two non-empty strings, or links the text ``None``
    (#5042's writer cached a missing ``html_url`` that way), refuses the cached measurement (hstack#5043, #5044). An
    address the earlier prefix rule cached (``https://`` with no host) is named by a stand-in instead (hstack#5051).
    """
    if key not in measured:
        return ()
    raw = measured[key]
    if not isinstance(raw, list):
        raise MeasureError(command, f"the cached {key} is {raw!r}, not a list; delete the board's cache.json")
    pairs: list[tuple[str, str]] = []
    for index, item in enumerate(raw, start=1):
        if not (isinstance(item, list) and len(item) == 2 and all(isinstance(part, str) and part for part in item)
                and (is_link(item[0]) or item[0].startswith(PREFIXES))):
            raise MeasureError(command, f"the cached {key} entry {item!r} is not [url, why] strings with a link or a "
                                        "stand-in; delete the board's cache.json")
        pairs.append((link_or_stand_in(item[0], f"the cached {key} entry {index}"), str(item[1])))
    return tuple(pairs)
