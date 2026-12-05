"""A Goibibo refusal on one way out is followed by one look through the other.

On 30 Nov 2026 the page Goibibo served the server through WARP carried
``"bot_detected":true, "client_ip_address":"104.28.193.169"`` -- the WARP
address -- and no Goibibo price had arrived since WARP went in on 28 Nov, while
the server's own address had been served now and then before it. The two are
scored separately, so each check tries both, the one last served first.
"""
from __future__ import annotations

from datetime import date

import pytest
from pydantic import SecretStr

from app.adapters import goibibo
from app.adapters.base import FetchContext, FetchResult
from app.config import get_settings
from app.core.errors import ProxyUnreachableError, RateLimitedError
from app.services.dates import StayWindow

URL = "https://www.goibibo.com/hotels/hotel-details/?checkin={check_in:%Y%m%d}&giHotelId=1"


class Cache(dict):
    def get(self, key):
        return super().get(key)

    def setex(self, key, ttl, value):
        self[key] = value


@pytest.fixture
def setup(monkeypatch):
    cache = Cache()
    monkeypatch.setattr(goibibo, "_cache_or_none", lambda: cache)
    monkeypatch.setattr(goibibo.RobotsChecker, "assert_allowed", lambda self, url: None)

    def with_proxy(value):
        settings = get_settings().model_copy(
            update={"browser_visitor_proxy": SecretStr(value) if value else None})
        monkeypatch.setattr(goibibo, "get_settings", lambda: settings)

    tried: list[bool] = []

    def serve(served_routes, proxy_down=False):
        def _read(self, context, url, config, *, direct):
            tried.append(direct)
            if not direct and proxy_down:
                raise ProxyUnreachableError("warp did not carry the page")
            if direct in served_routes:
                return FetchResult(offers=[], sold_out_detected=False, duration_ms=1, source_url=url)
            raise RateLimitedError("refused", retry_after_seconds=900)
        monkeypatch.setattr(goibibo.GoibiboAdapter, "_read", _read)

    return cache, with_proxy, serve, tried


def _context():
    return FetchContext(hotel_source_id=25, hotel_name="Sterling", url=URL, external_id="1",
                        stay=StayWindow(check_in=date(2026, 11, 30), check_out=date(2026, 12, 1)),
                        adults=2, children=0, rooms=1, currency="INR", config={})


def test_refused_through_the_proxy_it_tries_the_own_address(setup):
    cache, with_proxy, serve, tried = setup
    with_proxy("socks5://warp:40000")
    serve({True})
    goibibo.GoibiboAdapter().fetch(_context())
    assert tried == [False, True]
    assert cache[goibibo._ROUTE_KEY] == "direct"


def test_the_route_last_served_goes_first(setup):
    cache, with_proxy, serve, tried = setup
    with_proxy("socks5://warp:40000")
    cache[goibibo._ROUTE_KEY] = "direct"
    serve({True, False})
    goibibo.GoibiboAdapter().fetch(_context())
    assert tried == [True]


def test_refused_both_ways_is_still_a_refusal(setup):
    _, with_proxy, serve, tried = setup
    with_proxy("socks5://warp:40000")
    serve(set())
    with pytest.raises(RateLimitedError):
        goibibo.GoibiboAdapter().fetch(_context())
    assert tried == [False, True]


def test_with_no_proxy_there_is_one_route_and_one_load(setup):
    cache, with_proxy, serve, tried = setup
    with_proxy(None)
    serve(set())
    with pytest.raises(RateLimitedError):
        goibibo.GoibiboAdapter().fetch(_context())
    assert tried == [False]
    assert goibibo._ROUTE_KEY not in cache


# -- the proxy itself is down (5 Dec 2026, ERR_SOCKS_CONNECTION_FAILED) --

def test_a_dead_proxy_falls_back_to_the_own_address(setup):
    cache, with_proxy, serve, tried = setup
    with_proxy("socks5://warp:40000")
    serve({True}, proxy_down=True)
    goibibo.GoibiboAdapter().fetch(_context())
    assert tried == [False, True]
    assert cache[goibibo._ROUTE_KEY] == "direct"


def test_a_dead_proxy_and_a_refusal_is_a_refusal(setup):
    _, with_proxy, serve, tried = setup
    with_proxy("socks5://warp:40000")
    serve(set(), proxy_down=True)
    with pytest.raises(RateLimitedError):
        goibibo.GoibiboAdapter().fetch(_context())
    assert tried == [False, True]


def test_refused_directly_then_a_dead_proxy_is_still_a_refusal(setup):
    cache, with_proxy, serve, tried = setup
    with_proxy("socks5://warp:40000")
    cache[goibibo._ROUTE_KEY] = "direct"
    serve(set(), proxy_down=True)
    with pytest.raises(RateLimitedError):
        goibibo.GoibiboAdapter().fetch(_context())
    assert tried == [True, False]
