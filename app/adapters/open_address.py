"""Moving a listing to an address its site still lets us read.

WHY THIS EXISTS
===============
On 28 Nov 2026, at about 21:00 IST, Agoda added this to robots.txt for every
visitor:

    User-agent: *
    Disallow: /accom/property

That is the ``/accom/property?propertyId=`` form, the one Agoda's own "copy
link" button gives out, so it was the address of every Agoda listing here.
From the next check onwards all three were refused before a page was opened,
paused by the circuit breaker, and stayed paused. The refusal was right: a
site that says no gets no request. Being stuck was not. The same property's
own page, ``/<slug>/hotel/<city>.html``, is still open to everyone, and it
loads the same room feed the adapter reads.

So a refused address is not the end of the story when the site has another,
open address for the same thing. This module finds it.

HOW THE NEW ADDRESS IS FOUND, AND WHY NOT BY ASKING THE OLD ONE
===============================================================
The obvious lookup is to load the closed address and see where it redirects.
That loads the page robots.txt just closed, so it is not done. Agoda's room
feed, ``/api/cronos/property/BelowFoldParams/GetSecondaryData?hotel_id=``, is
open, takes only the property id, and names the property's page in
``defaultSearchURL``. Read on 30 Nov 2026:

    18518106  /ags-holiday-resorts/hotel/yelagiri-in.html
    463100    /sterling-yelagiri_2/hotel/yelagiri-in.html   (not guessable)
    59460797  /ananthyam-resort-by-anukulas/hotel/yelagiri-in.html

Sterling's ``_2`` is why the page is asked for, not built from the name.

WHAT IS KEPT
============
Only the path changes. The query (the ``{check_in}`` and ``{adults}``
placeholders, currency, price view) and the locale prefix stay as they were:
they are what the old address was asking for, and the page takes the same
query. Nothing is saved unless robots.txt allows the new address, so this can
never move a listing from one closed address to another.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from urllib.parse import parse_qsl, urlparse, urlunparse

import httpx

from app.adapters.robots import RobotsChecker
from app.core.logging import get_logger

log = get_logger(__name__)

_TIMEOUT_SECONDS = 20.0

#: ``/accom/property?propertyId=N``, with or without a locale (``/en-in``).
_AGODA_CLOSED = re.compile(r"^(?P<locale>/[a-z]{2}-[a-z]{2})?/accom/property/?$", re.I)
#: What a property page path looks like. Anything else in the feed's answer
#: is not trusted to be one.
_AGODA_PAGE = re.compile(r"^/[a-z0-9][a-z0-9_-]*/hotel/[a-z0-9_-]+\.html$", re.I)

Fetch = Callable[[str, dict[str, str]], str]


def _http_get(url: str, headers: dict[str, str]) -> str:
    response = httpx.get(url, headers=headers, timeout=_TIMEOUT_SECONDS, follow_redirects=False)
    response.raise_for_status()
    return response.text


def agoda_property_page(property_id: str, *, fetch: Fetch, user_agent: str,
                        host: str = "www.agoda.com") -> str | None:
    """The property's own page path, as Agoda's room feed names it.

    ``None`` when the feed does not answer, names no page, or names something
    that is not a property page.
    """
    feed = (f"https://{host}/api/cronos/property/BelowFoldParams/GetSecondaryData"
            f"?hotel_id={property_id}&all=false")
    try:
        text = fetch(feed, {"User-Agent": user_agent, "Accept": "application/json"})
    except Exception as exc:  # noqa: BLE001 - no answer is "no other address"
        log.warning("agoda_page_lookup_failed", property_id=property_id, error=str(exc)[:200])
        return None
    match = re.search(r'"defaultSearchURL"\s*:\s*"([^"?]*)', text)
    path = match.group(1) if match else ""
    if not _AGODA_PAGE.match(path):
        log.warning("agoda_page_not_named", property_id=property_id, named=path[:120])
        return None
    return path


def open_address(url: str, *, user_agent: str, robots: RobotsChecker | None = None,
                 fetch: Fetch | None = None) -> str | None:
    """An address for the same listing that robots.txt allows, or ``None``.

    ``url`` may be a stored template; its placeholders are carried across
    untouched. ``None`` means this site has no other address we know of, or
    the one found is closed too.
    """
    parts = urlparse(url)
    host = (parts.hostname or "").lower()
    if not host.endswith("agoda.com"):
        return None
    closed = _AGODA_CLOSED.match(parts.path)
    if not closed:
        return None
    property_id = dict(parse_qsl(parts.query)).get("propertyId", "")
    if not property_id.isdigit():
        return None

    page = agoda_property_page(property_id, fetch=fetch or _http_get,
                               user_agent=user_agent, host=parts.netloc)
    if page is None:
        return None
    replacement = urlunparse(parts._replace(path=(closed.group("locale") or "") + page))

    if robots is not None and not robots.check(replacement).allowed:
        log.warning("open_address_also_closed", url=replacement[:160])
        return None
    log.info("open_address_found", old=url[:160], new=replacement[:160])
    return replacement


def open_address_if_closed(url: str) -> str | None:
    """With this deployment's settings: an open address, only if ``url`` is closed.

    ``None`` when ``url`` may be read as it is (nothing to move), when robots
    checking is off, or when no open address exists.
    """
    from app.adapters.http_json import _cache_or_none
    from app.adapters.playwright_base import build_user_agent
    from app.config import get_settings

    settings = get_settings()
    if not settings.respect_robots_txt:
        return None
    user_agent = build_user_agent(settings.browser_user_agent_suffix)
    robots = RobotsChecker(user_agent, cache=_cache_or_none(), enabled=True)
    if robots.check(url).allowed:
        return None
    return open_address(url, user_agent=user_agent, robots=robots)
