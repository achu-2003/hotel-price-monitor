"""The primary adapter: a competitor's own booking engine, driven by Chromium.

This is where most of the project's value comes from. A hotel's own site names
its rooms the way the hotel names them, states the meal plan, and says whether
a rate is refundable — the three things an aggregator flattens away.

Two extraction strategies, tried in this order:

1. **The booking engine's own JSON**, captured from the network while the page
   loads. Configure ``json_url_contains`` and the adapter uses the response the
   page itself fetched. This is the outcome to aim for: it survives redesigns.
2. **The DOM**, via per-hotel selectors. Works everywhere, breaks whenever the
   site is restyled — which is why a break raises ``SchemaDriftError`` with a
   screenshot rather than writing a guessed number.

All of it is configuration on ``hotel_sources.adapter_config``:

.. code-block:: yaml

    url_template: "https://book.example.com/search?in={check_in}&out={check_out}&ad={adults}"
    json_url_contains: ["/api/availability"]     # strategy 1
    rooms_path: "data.rooms"
    fields: {room_name: "name", price_inclusive: "rate.total"}

    wait_for: ".room-card"                        # strategy 2
    room_card: ".room-card"
    selectors:
      room_name: ".room-card__title"
      price: ".room-card__price"
      meal_plan: ".room-card__board"
      sold_out: ".room-card--unavailable"
    sold_out_markers: ["No rooms available for these dates"]
"""
from __future__ import annotations

import re
import time
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeout

from app.adapters.base import FetchContext, FetchResult, NormalizedOffer
from app.adapters.mapping import (
    booking_conditions,
    dedupe_offers,
    dig,
    filter_rooms,
    offer_from_mapping,
    render_template,
)
from app.adapters.parsing import (
    card_looks_sold_out,
    declared_tax_basis,
    detect_currency,
    looks_sold_out,
    parse_added_taxes,
    parse_price,
    parse_price_or_none,
    parse_rooms_left,
)
from app.adapters.playwright_base import BrowserFetch, build_user_agent, open_page
from app.adapters.robots import RobotsChecker
from app.config import get_settings
from app.core.errors import (
    AdapterConfigError,
    HttpStatusError,
    PageNotFoundError,
    SchemaDriftError,
)
from app.core.logging import get_logger
from app.core.ratelimit import get_redis
from app.services import meal_plan

log = get_logger("adapter.direct_site")

#: How long to wait for the room list after the page reports domcontentloaded.
#: Booking engines fetch availability after first paint, so waiting for the
#: rooms selector is what actually decides whether we saw the prices.
_ROOMS_WAIT_MS = 25_000

#: How long to keep waiting AFTER the room container appears, for a price to
#: render inside it. Separate from the container budget on purpose: the two
#: waits answer different questions, and a sold-out page pays this one in full
#: only when it publishes no sold-out marker to short-circuit it.
_PRICE_WAIT_MS = 15_000

#: How long to keep looking for a sold-out banner when NOTHING was waited for.
#:
#: Reached only where adapter_config gives the DOM strategy no selector to wait
#: on -- most often a JSON-configured source whose rooms_path missed, which is
#: precisely what a sold-out payload looks like. The alternative to waiting is
#: judging a still-rendering page on its header alone and filing a config alert
#: against a hotel that is merely full.
#:
#: Paid in full only when the page really is neither sold out nor configured,
#: which is a state that needs a human anyway.
_SOLD_OUT_WAIT_MS = 10_000


class PlaywrightDirectSiteAdapter:
    """Reads prices from a hotel's own booking engine."""

    adapter_key = "playwright_direct_site"
    queue = "browser"

    def fetch(self, context: FetchContext) -> FetchResult:
        settings = get_settings()
        config = context.config or {}

        url = self._resolve_url(context, config)

        RobotsChecker(
            build_user_agent(settings.browser_user_agent_suffix),
            cache=_cache_or_none(),
            enabled=settings.respect_robots_txt,
        ).assert_allowed(url)

        started = time.monotonic()
        label = f"hs{context.hotel_source_id}"

        with open_page(
            url,
            locale=context.locale,
            timezone=context.timezone,
            artifact_label=label,
        ) as fetch:
            self._wait_for_rooms(fetch, config)

            offers, sold_out = self._extract_json(fetch, config, context)
            if offers is None:
                offers, sold_out = self._extract_dom(fetch, config, context)

        return FetchResult(
            offers=offers,
            sold_out_detected=sold_out,
            duration_ms=int((time.monotonic() - started) * 1000),
            source_url=url,
        )

    # -- setup -------------------------------------------------------
    def _resolve_url(self, context: FetchContext, config: dict) -> str:
        template = config.get("url_template") or context.url
        if not template:
            raise AdapterConfigError(
                "playwright_direct_site needs a url on the hotel_source row or "
                "a url_template in adapter_config."
            )
        url = render_template(
            template,
            check_in=context.check_in,
            check_out=context.check_out,
            nights=context.stay.nights,
            adults=context.adults,
            children=context.children,
            rooms=context.rooms,
            currency=context.currency,
            external_id=context.external_id or "",
        )
        # UNLESS SOMEBODY ASKED FOR THE LINK'S OWN PRICE. ``keep_link_deal`` is
        # set from the hotel page, per site, for a competitor whose price the
        # owner wants read exactly as the link they pasted shows it -- a
        # Google Hotels deal included. Never on your own property: the API
        # refuses it there, because the repricing rule turns our price into
        # an RMS rate and a deal price writes that rate high.
        # See KEEP_LINK_DEAL and _public_rate_url.
        return url if config.get(KEEP_LINK_DEAL) else _public_rate_url(url)

    def _wait_for_rooms(self, fetch: BrowserFetch, config: dict) -> None:
        """Wait for whatever this source actually delivers the prices in.

        A timeout is NOT raised here: the page may legitimately be showing "no
        rooms available", which the extraction step is better placed to judge.
        Raising would report a sold-out weekend as a broken adapter.
        """
        timeout_ms = int(config.get("wait_timeout_ms", _ROOMS_WAIT_MS))

        # When the prices come from an XHR, wait for THAT, not for a DOM node.
        # Booking engines fetch availability after first paint, so returning as
        # soon as the document is parsed would look at an empty page and report
        # drift on a site that was working perfectly.
        fragments = config.get("json_url_contains")
        if fragments:
            deadline = time.monotonic() + timeout_ms / 1000
            while time.monotonic() < deadline:
                if fetch.find_json(*fragments) is not None:
                    return
                fetch.page.wait_for_timeout(250)
            log.info("availability_json_never_arrived", fragments=fragments)
            return

        selector = config.get("wait_for") or config.get("room_card")
        if not selector:
            return
        try:
            fetch.page.wait_for_selector(selector, timeout=timeout_ms)
        except PlaywrightTimeout:
            log.info("rooms_selector_never_appeared", selector=selector)
            return

        self._wait_for_a_price(fetch, config)

    def _wait_for_a_price(self, fetch: BrowserFetch, config: dict) -> None:
        """Wait for the rooms to be PRICED, not merely present.

        The room container and the prices inside it do not arrive together. One
        real source waits on ``#t-roomTypes`` — a section that exists as soon as
        the page renders, while its rates come from an XHR a second or two
        later. Reading the moment the container appeared found the card, found
        no price in it, and raised SchemaDriftError: "1 room cards matched but
        none yielded a price. The price selector is stale."

        The selector was not stale. It read the price perfectly on the next
        check, and on eight of the eleven around it. What the alert actually
        reported was that we looked too early — and it reported it as a site
        redesign, which is the one thing that makes a person go and rewrite a
        working config.

        Waiting for EITHER a price or a sold-out marker, rather than just a
        price, is what keeps this cheap. A genuinely sold-out night never
        renders a price, and blocking the full budget on every one of those
        would trade a false alarm for a slow check.

        Never raises. A page that shows neither is left to the extraction step,
        which is better placed to tell "sold out" from "redesigned" and already
        does.

        A PRICE INSIDE A CARD, BESIDE ITS NAME
        ======================================
        This used to ask the whole page for a price, and Treebo answered it
        early: the booking panel beside the room list paints "₹1,636" before
        the card under #t-roomTypes has painted "Deluxe Room (Maple)". The read
        that followed found the card, found no name in it, and raised "the
        room_name selector is stale" -- on a selector that read the same page
        correctly on the next three loads.

        That false alarm is worse than a slow check, because it is what sends
        a working config to rediscovery: on 3 Sep it swapped Treebo
        Midvalley's stable engine profile for hashed styled-components
        classes, which Treebo's next deploy renamed. So the wait now asks the
        question extraction will ask -- is there a card carrying both a name
        and a price -- and asks it of the cards, not the page.
        """
        selectors = config.get("selectors") or {}
        price_selector = selectors.get("price")
        if not price_selector:
            return
        name_selector = selectors.get("room_name")
        card_selector = config.get("room_card")

        def ready() -> bool:
            if not card_selector:
                return fetch.page.query_selector(price_selector) is not None
            for card in fetch.page.query_selector_all(card_selector):
                if card.query_selector(price_selector) is None:
                    continue
                if name_selector and card.query_selector(name_selector) is None:
                    continue
                return True
            return False

        budget_ms = int(config.get("price_wait_ms", _PRICE_WAIT_MS))
        markers = [m.lower() for m in (config.get("sold_out_markers") or [])]
        deadline = time.monotonic() + budget_ms / 1000
        checked_body_at = 0.0

        while time.monotonic() < deadline:
            try:
                if ready():
                    return
            except PlaywrightError:
                # A selector the page cannot evaluate is drift, not a timing
                # problem, and saying so is the extraction step's job.
                return

            # Reading the whole body is far dearer than a selector lookup, so
            # the sold-out check runs about once a second rather than on every
            # poll.
            now = time.monotonic()
            if markers and now - checked_body_at >= 1.0:
                checked_body_at = now
                body = _safe_text(fetch.page, "body").lower()
                if any(marker in body for marker in markers):
                    return

            fetch.page.wait_for_timeout(250)

        log.info("price_never_rendered", selector=price_selector, waited_ms=budget_ms)

    # -- strategy 1: the page's own JSON -----------------------------
    def _extract_json(
        self, fetch: BrowserFetch, config: dict, context: FetchContext
    ) -> tuple[list[NormalizedOffer] | None, bool]:
        """Returns ``(None, False)`` when this strategy is not configured or the
        response was not seen, so the caller falls through to the DOM."""
        fragments = config.get("json_url_contains")
        if not fragments:
            return None, False

        payload = fetch.find_json(*fragments)
        if payload is None:
            log.info("availability_json_not_seen", fragments=fragments)
            return None, False

        mapping = config.get("fields") or {}
        if not mapping.get("room_name"):
            raise AdapterConfigError(
                "json_url_contains is set but fields.room_name is missing; the "
                "captured payload cannot be mapped to offers."
            )

        nodes = dig(payload, config.get("rooms_path"), None)
        if isinstance(nodes, dict):
            nodes = list(nodes.values())
        if not isinstance(nodes, list):
            log.info("json_rooms_path_missed", path=config.get("rooms_path"))
            return None, False
        if not nodes:
            return ([], True) if config.get("sold_out_when_empty") else (None, False)

        # Rows for an occupancy nobody asked for are dropped BEFORE they are
        # mapped, so they cannot collide with the row that was asked for.
        nodes = filter_rooms(nodes, config.get("rooms_filter"),
                             params=booking_conditions(context))

        offers = [
            offer_from_mapping(node, mapping, default_currency=context.currency,
                               params=booking_conditions(context))
            for node in nodes
        ]
        # A marketplace lists the same room once per supplier. Collapsing those
        # here, on a stated rule, keeps the pipeline from collapsing them on an
        # accident of ordering.
        offers = dedupe_offers(offers, config.get("rooms_dedupe"))
        log.info("offers_from_json", count=len(offers), hotel=context.hotel_name)
        return offers, bool(offers) and not any(o.is_available for o in offers)

    # -- strategy 2: the DOM -----------------------------------------
    def _extract_dom(
        self, fetch: BrowserFetch, config: dict, context: FetchContext
    ) -> tuple[list[NormalizedOffer], bool]:
        selectors = config.get("selectors") or {}
        card_selector = config.get("room_card")
        page = fetch.page

        if not card_selector or not selectors.get("room_name") or not selectors.get("price"):
            # ASK WHETHER THE HOTEL IS SIMPLY FULL BEFORE BLAMING THE CONFIG.
            #
            # A sold-out page and an unconfigured one look identical from
            # here: neither has a price on it. Raising first turned a full
            # hotel into a config alert, and worse, into a self-sustaining
            # one:
            #
            #   the hotel sells out -> the page renders no prices -> discovery
            #   finds nothing to learn and records the source unlearnable ->
            #   the config stays empty -> the next fetch arrives here with no
            #   selectors and reports "run probe_site.py"
            #
            # Every half hour, for as long as the hotel stayed full, against a
            # site that had not changed at all -- and probe_site.py, run
            # against that same sold-out page, would have found nothing
            # either. Meanwhile the night itself went unrecorded, when "this
            # hotel was full" is exactly the fact worth keeping.
            #
            # Sold out is the answer here even though nothing is configured:
            # on a night with no rooms there is genuinely nothing to learn,
            # and the selectors can be discovered on a night that has some.
            # With no selectors there was nothing for _wait_for_rooms to wait
            # on, so this is the first look at the page and the banner may not
            # have rendered yet. A JSON-configured source reaches here the
            # moment its rooms_path misses -- which is exactly what a sold-out
            # payload does, since a hotel with nothing to sell has no room grid.
            sold_out, body = _page_says_sold_out(
                page, config, wait_ms=int(config.get("sold_out_wait_ms", _SOLD_OUT_WAIT_MS))
            )
            if sold_out:
                log.info(
                    "sold_out_without_selectors",
                    hotel=context.hotel_name,
                    page_text_chars=len(body),
                )
                return [], True
            # A JSON-configured source lands here whenever its payload was not
            # seen -- and a "page not found" screen sends no payload. Asked
            # before blaming the config, like the sold-out phrase above.
            _raise_if_not_found(fetch, body, context)

            raise AdapterConfigError(
                "DOM extraction needs room_card plus selectors.room_name and "
                "selectors.price in adapter_config, and no sold-out phrase "
                f"appears anywhere in the {len(body):,} characters of text "
                "the page rendered. Run scripts/probe_site.py against this "
                "hotel to find them."
            )

        cards = _innermost_cards(page, card_selector, context)

        if not cards:
            # Nothing found. The page either says "sold out" or it has been
            # redesigned, and the difference decides whether we write a
            # business event or raise an alert. We never guess between them.
            #
            # ASKED OF THE WHOLE PAGE, because where a site puts its
            # availability notice is not a decision it makes with us in mind.
            # This read the first 4,000 characters. Treebo puts a header, a
            # search bar, breadcrumbs, the hotel name, ratings, amenities and
            # the policy list ahead of the booking panel, so "SOLD OUT for
            # the selected dates" sat at character 8,319 of 10,780 and the
            # cut fell four thousand short of it. A hotel that was simply
            # full was reported as "almost certainly a redesign", every half
            # hour, for as long as it stayed full -- an alert a human has to
            # close and a repair attempt spent on a page with nothing to
            # teach, while the night itself went unrecorded.
            #
            # _wait_for_price, eleven lines above, had already found that
            # very phrase -- it searches the whole body -- and returned early
            # on it. The answer was known and then discarded by a slice.
            sold_out, body = _page_says_sold_out(page, config)
            if sold_out:
                log.info("sold_out_detected", hotel=context.hotel_name,
                         page_text_chars=len(body))
                return [], True
            # ASKED BEFORE DRIFT IS ALLEGED, for the same reason the sold-out
            # phrase is: a page the site never rendered cannot testify about
            # our selectors. Both of these raise TRANSIENT classes, which is
            # what keeps them out of rediscovery.REPAIRABLE and stops a bad
            # minute at the source from spending a repair attempt.
            _raise_if_not_found(fetch, body, context, selector=card_selector)
            status = _served_an_error_page(body)
            if status is not None:
                log.info("error_page_served", hotel=context.hotel_name,
                         status_code=status, page_text_chars=len(body))
                raise HttpStatusError(
                    f"The site served its own error page, not the hotel's: "
                    f"{len(body):,} characters of text naming error code "
                    f"{status}. Nothing was read, so {card_selector!r} "
                    f"matching nothing says nothing about the selector.",
                    status_code=status,
                    context={"selector": card_selector, "hotel": context.hotel_name,
                             "page_text_chars": len(body)},
                )
            # What was searched, and how much of it. The old message asserted
            # a redesign and offered nothing to check that claim against, so
            # a marker this list is simply missing looks identical, on the
            # screen where someone has to act, to a site that really did move
            # its markup.
            raise SchemaDriftError(
                f"No elements matched room_card selector {card_selector!r}, and "
                f"no sold-out phrase appears anywhere in the "
                f"{len(body):,} characters of text the page rendered. This is "
                f"almost certainly a redesign — see the saved screenshot.",
                context={"selector": card_selector, "hotel": context.hotel_name,
                         "page_text_chars": len(body)},
            )

        offers: list[NormalizedOffer] = []
        reasons: list[str] = []
        # THE NAME CARRIES DOWN THE ROWSPAN. Booking.com lists one <tr> per
        # RATE, not per room, and puts the room's name in a cell that spans
        # them -- so only the first row of each room has a name and the rest
        # are the other plans. Skipping them threw away every
        # breakfast-included and half-board rate on the page: for ASG's
        # Deluxe Double on 24 Sep that was 5,984 and 8,228, kept only 5,610,
        # and left the owner comparing a room-only rate against a rival's
        # breakfast one.
        #
        # ONLY EVER FROM A CARD THAT ALREADY PARSED, which is what keeps the
        # drift check intact. The failure this guard was written for is a
        # stale selector matching layout elements that hold no room at all
        # (Treebo's styled-component classes: eight matches, no names). There
        # is no first name in that run, nothing is inherited, and every card
        # still fails exactly as before.
        inherited: str | None = None
        for card in cards:
            try:
                offer = self._offer_from_card(card, selectors, context, inherited=inherited)
            except SchemaDriftError as exc:
                # One malformed card must not discard the other four rooms that
                # parsed cleanly. The gap is visible; a lost page load is not.
                reasons.append(str(exc))
                log.warning("room_card_skipped", reason=str(exc), hotel=context.hotel_name)
            else:
                inherited = offer.raw_room_name
                offers.append(offer)

        if not offers:
            # ASK WHETHER THE HOTEL IS FULL, HERE TOO.
            #
            # This is the third and last way DOM extraction can end with no
            # prices, and it was the only one that never asked. The other two
            # -- nothing configured, and nothing matched -- both stop and read
            # the page before they accuse anybody, for reasons written out
            # above them at length. This one went straight to the accusation.
            #
            # A sold-out night is exactly where it fires. Treebo replaced
            # '#t-roomTypes' with styled-component class names, so the stored
            # room_card stopped matching, a repair re-derived it from a night
            # that had rooms, and the selectors it learned -- 'div.jaYzsn' and
            # its siblings -- still match LAYOUT divs on a night that has
            # none. Eight of them matched. None held a room name, because
            # there were no rooms:
            #
            #   8 room cards matched but none could be read. The price
            #   selector 'div.jaYzsn' is stale: Room card carried no name.
            #
            # while the page said "SOLD OUT for the selected dates" in the
            # panel a guest reads first. Every half hour: an alert a person
            # has to close, an auto-repair attempt spent on a page with
            # nothing to teach, and no sold-out row for the night -- until
            # the failures piled up and the circuit breaker opened the source
            # altogether, which is how a hotel stops being monitored at all.
            #
            # Safe for the same reason it is safe two branches up. A night
            # the hotel is not selling has no price to miss, so recording
            # "full" costs nothing even if the selectors really are stale --
            # and the next night with rooms puts a page in front of us that
            # does NOT say sold out, where drift raises and repair runs
            # against markup that can actually be learned.
            sold_out, body = _page_says_sold_out(page, config)
            if sold_out:
                log.info(
                    "sold_out_with_unreadable_cards",
                    hotel=context.hotel_name,
                    cards=len(cards),
                    page_text_chars=len(body),
                )
                return [], True

            # Report the selector that ACTUALLY failed.
            #
            # This message used to blame the price selector unconditionally.
            # When every card had failed on its NAME instead -- which is what
            # happens when the name selector cannot resolve inside a card at
            # all -- it accused a price selector that was reading the page
            # perfectly, and sent whoever read the alert to the one part of the
            # config that was not broken.
            nameless = [r for r in reasons if "carried no name" in r]
            blamed = "room_name" if reasons and len(nameless) == len(reasons) else "price"

            # Quote a reason that is ABOUT the selector being blamed. The
            # message used to quote reasons[0] whatever it said, so a page
            # where three cards lost their name and five lost their price
            # printed "The price selector 'div.jaYzsn' is stale: Room card
            # carried no name" -- one sentence naming one selector and
            # describing the other, which tells a reader nothing except that
            # the alert cannot be trusted.
            priced = [r for r in reasons if "carried no name" not in r]
            candidates = nameless if blamed == "room_name" else priced
            detail = (candidates or reasons or ["no card produced a usable offer"])[0]

            raise SchemaDriftError(
                f"{len(cards)} room cards matched but none could be read. "
                f"The {blamed} selector {selectors.get(blamed)!r} is stale: "
                f"{detail}. No sold-out phrase appears anywhere in the "
                f"{len(body):,} characters of text the page rendered.",
                context={
                    "cards": len(cards),
                    "hotel": context.hotel_name,
                    "failing_selector": blamed,
                    "reasons": reasons[:3],
                    "page_text_chars": len(body),
                },
            )

        log.info("offers_from_dom", count=len(offers), hotel=context.hotel_name)
        return offers, not any(o.is_available for o in offers)

    def _offer_from_card(self, card, selectors: dict, context: FetchContext,
                         inherited: str | None = None) -> NormalizedOffer:
        name = _text_in(card, selectors["room_name"]) or inherited
        if not name:
            raise SchemaDriftError("Room card carried no name")

        sold_out_selector = selectors.get("sold_out")
        card_text = _element_text(card)
        sold_out = bool(
            (sold_out_selector and card.query_selector(sold_out_selector) is not None)
            or looks_sold_out(card_text)
        )

        price_text = _price_text_in(card, selectors["price"])
        price = None
        if not sold_out:
            # A room with no readable price is one of two things, and the
            # difference is the difference between a business fact and a bug.
            #
            # Until now it was always read as the bug. A hotel with all three
            # of its rooms showing "Not Available" -- no price on the page
            # anywhere, nothing to read and nothing wrong -- reported "none
            # yielded a price, the price selector is stale", which is a false
            # accusation against a selector that was working, and it repeated
            # every half hour for as long as the hotel stayed full.
            #
            # The card gets asked before it is condemned. Only a card that
            # produced no price is asked, so a room that says "Breakfast not
            # available" beside a rate is unaffected -- see
            # card_looks_sold_out for why that ordering is the safeguard.
            #
            # parse_price, not parse_price_or_none: the non-raising variant
            # drops the lower bound to zero, which would turn the "1" out of
            # "1 extra-large double bed" into a one-rupee room instead of the
            # out-of-range refusal that catches a selector on the wrong
            # element.
            try:
                price = parse_price(price_text, field_name=f"price of {name[:40]!r}")
            except SchemaDriftError:
                if not card_looks_sold_out(card_text):
                    # A listed room with an unreadable price and no
                    # explanation is drift, and a guessed number is worse
                    # than a gap.
                    raise
                sold_out = True

        is_available = not sold_out

        exclusive_text = _price_text_in(card, selectors.get("price_exclusive"))
        taxes_text = _price_text_in(card, selectors.get("taxes_fees"))
        exclusive = parse_price_or_none(exclusive_text, field_name="price_exclusive")
        taxes = parse_price_or_none(taxes_text, field_name="taxes_fees")

        # No tax selector configured, but the card may still state the figure
        # in words beside the rate: "Rs 9,995 + Rs 1,836 taxes & fees". Reading
        # it costs nothing and is the difference between a row that says what a
        # night costs and one that shows a pre-tax number as if it were the
        # bill. Only ever a fallback -- a selector aimed at the tax element is
        # a better answer than a sentence, and keeps precedence.
        if taxes is None:
            taxes = parse_added_taxes(card_text)

        # One scraped number has to be filed as one component or the other, and
        # the card usually says which: "Room Rates Exclusive of Tax Rs 3,200".
        # Filing a stated pre-tax rate as the all-in price is harmless while it
        # is the only figure we hold -- the offer falls back to whichever
        # exists -- but it stops being harmless the moment a tax line is also
        # captured, because the pre-tax rate then gets the tax subtracted from
        # it a second time. Believing the page costs nothing and closes that.
        inclusive = price
        if price is not None and exclusive is None:
            if declared_tax_basis(card_text) == "exclusive":
                exclusive, inclusive = price, None

        return NormalizedOffer(
            raw_room_name=name,
            price_inclusive=inclusive,
            price_exclusive=exclusive,
            taxes_fees=taxes,
            currency=detect_currency(price_text or "", default=context.currency),
            meal_plan=_meal_plan(card, selectors, card_text),
            refundable=_refundable(card, selectors),
            is_available=is_available,
            rooms_left=parse_rooms_left(_text_in(card, selectors.get("rooms_left"))),
            site_room_id=_site_room_id(card),
            raw_payload={"card_text": card_text[:1000]},
        )


#: Booking.com stamps every rate row ``data-block-id="<room>_<plan>_..."``;
#: the first number is the ROOM's id, the same on every plan of that room.
_BLOCK_ID_ROOM = re.compile(r"^(\d{6,})_\d+_")


def _site_room_id(card) -> str | None:
    """The site's own id for the room on this row, where the row carries one.

    WHY NOT JUST THE NAME. On some fetches Booking.com prints a room's name
    as a category -- "Double", "Family", "Single", "Suite Room" -- over the
    very same rooms and prices (ASG, Sterling and Peters Park all showed it
    overnight on 19 Dec). Ingest filed each such name as a new room, so the
    hotel grew rooms nobody sells, the real ones looked "gone", and Attention
    asked whether a mapped room had been renamed. The id never changes with
    the wording, and ingest already prefers an id it has seen
    (``ingest._resolve_by_site_id``), so passing it on is the whole fix.
    """
    try:
        block = card.get_attribute("data-block-id")
    except PlaywrightError:
        return None
    match = _BLOCK_ID_ROOM.match(block or "")
    return match.group(1) if match else None


def _meal_plan(card, selectors: dict, card_text: str) -> str | None:
    """Which board this rate includes, as a plan rather than as a sentence.

    NO SELECTOR REQUIRED, and that is deliberate. A ``meal_plan`` selector is
    honoured when a config has one, but the fallback reads the row's own text
    -- so every site that prints "breakfast included" beside a rate starts
    reporting board without anybody configuring anything, and without a
    selector that can go stale and take the plan with it.

    ``services.meal_plan`` does the deciding, and returns None for text it
    cannot place. That None is stored as it always was: a rate whose board we
    could not read is not a rate we may claim is room-only.
    """
    configured = _text_in(card, selectors.get("meal_plan"))
    return meal_plan.classify(configured) or meal_plan.classify(card_text)


#: Returns the indices of the matched elements that contain no other match.
#: Runs in the page because "does this element contain that one" is a DOM
#: question, and asking it once for the whole set beats a round trip per pair.
_INNERMOST_JS = """
els => els
    .map((el, i) => els.some((other, j) => j !== i && el.contains(other)) ? -1 : i)
    .filter(i => i >= 0)
"""


def _innermost_cards(page, card_selector: str, context: FetchContext) -> list:
    """The matched cards that do not contain another matched card.

    A room_card selector built from generic layout classes -- "div.row",
    "div.col-md-12", anything a CSS framework repeats -- matches the card AND
    the container holding all of them. Every room is then read twice: once from
    its own card, once from an ancestor that happens to answer to the same
    name.

    Discovery already knows this. It keeps only the innermost matches when it
    scores a candidate signature, precisely so a five-room page is not ranked
    as eleven cards. But it writes the bare signature to adapter_config, and
    the fetch then re-runs that selector against the whole document with no
    such filter -- so the duplication discovery took care to avoid came back at
    collection time.

    The visible symptom was not lost prices. The duplicates carry the same room
    and the same rate, so ingest's identity check dropped them and the stored
    series stayed correct. What it produced was a parse_schema_drift row every
    half hour saying the hotel was "monitored as 5 rooms instead of 11" -- when
    5 was the true count -- naming a room_name selector that was working. An
    alert that fires forever and names the wrong cause is worse than no alert,
    because it teaches people to ignore the screen it appears on.

    Applied to every DOM hotel rather than the ones seen to be affected: the
    selector that triggers it is the ordinary output of discovery on any
    Bootstrap-derived page, so the next hotel added has the same odds as these.
    """
    cards = page.query_selector_all(card_selector)
    if len(cards) < 2:
        return cards

    try:
        keep = page.eval_on_selector_all(card_selector, _INNERMOST_JS)
    except Exception as exc:  # noqa: BLE001 - a filter must never lose the fetch
        # Better to read a page twice than not at all. The duplicates are
        # dropped downstream on identity; a raised exception here would discard
        # rooms that parsed perfectly well.
        log.warning("innermost_filter_failed", reason=str(exc), hotel=context.hotel_name)
        return cards

    # query_selector_all and eval_on_selector_all both return document order,
    # so the indices line up. Guarded anyway: a mismatch means that assumption
    # has stopped holding, and silently keeping the wrong subset would file one
    # room's price under another's name.
    if not keep or max(keep) >= len(cards):
        return cards

    innermost = [cards[i] for i in keep]
    if len(innermost) != len(cards):
        log.info(
            "nested_cards_dropped",
            hotel=context.hotel_name,
            selector=card_selector,
            matched=len(cards),
            kept=len(innermost),
        )
    return innermost


def _refundable(card, selectors: dict) -> bool | None:
    """Tri-state on purpose.

    "Unknown refundability" and "non-refundable" are different offers and must
    not collide in the offer key, so an absent selector stays ``None``.
    """
    selector = selectors.get("refundable")
    if not selector:
        return None
    text = _text_in(card, selector)
    if text is None:
        return None
    lowered = text.lower()
    if "non-refundable" in lowered or "non refundable" in lowered:
        return False
    if "refundable" in lowered or "free cancel" in lowered:
        return True
    return None


#: Walks up a few levels because the decoration is frequently set on a wrapper
#: and merely painted through the leaf holding the digits. Mirrors the isStruck
#: used by dom_discovery when it SCORES candidates -- the same rule has to apply
#: when the chosen selector is READ, or the scoring was for nothing.
_IS_STRUCK_JS = """el => {
  let node = el;
  for (let i = 0; i < 4 && node && node.nodeType === 1; i++) {
    const tag = node.tagName.toLowerCase();
    if (tag === "s" || tag === "del" || tag === "strike") return true;
    try {
      const d = getComputedStyle(node).textDecorationLine
             || getComputedStyle(node).textDecoration || "";
      if (d.indexOf("line-through") !== -1) return true;
    } catch (e) { /* detached node: nothing to read */ }
    node = node.parentElement;
  }
  return false;
}"""



#: adapter_config key: read this site at the price its saved link shows,
#: campaign and all, instead of the public rate. A person's choice, so
#: rediscovery's merge_config carries it through a repair untouched.
KEEP_LINK_DEAL = "keep_link_deal"


#: Query parameters that tell a booking site WHERE A VISITOR CAME FROM, which
#: on Booking.com decides WHAT THEY ARE CHARGED. ``aid`` is the partner id and
#: ``label`` the campaign; a metasearch deep link carries both.
_AFFILIATE_PARAMS = {"aid", "label"}


def _public_rate_url(url: str) -> str:
    """The same page, asked for as an ordinary visitor rather than as traffic.

    WHY A URL PARAMETER CHANGES THE PRICE
    =====================================
    A hotel's link is often captured from wherever it was found, and a link
    found through Google Hotel Ads carries the metasearch campaign that sent
    it: ``aid=1288252&label=metagha-link-…``. Booking.com reads those and
    serves that channel's deal. On 22 Sep 2026 the same room, the same night,
    the same minute, read two ways:

        as captured   Standard Double  6,358 + 361   "25% off"
        cleaned       Standard Double  7,225 + 361   "15% off"

    Only the second is the price a guest sees, and only the second is what the
    owner is compared against -- their competitor's link was captured without
    a campaign on it, so it was already being read on the public channel. The
    comparison was therefore between two different rate channels, and the
    repricing rule inherited the error: it divides the target by our own price
    to reach an RMS rate, so a price read 12% low writes a rate 12% high, and
    a rule set to sit a hundred rupees UNDER a competitor put us five hundred
    OVER them on the live site.

    Stripped here rather than at discovery because this is the one place a
    stored URL becomes a request: every hotel already saved is fixed without a
    migration, and no future capture can reintroduce it. The stored row keeps
    whatever it was found with -- it is a record of where the hotel was found,
    and it is still the link to open when a human wants to look.

    Everything else is left exactly as it is. The stay, the occupancy, the
    currency and the room block all live in this query string too, and a
    general "tidy the URL" would take the page somewhere else entirely.
    """
    parts = urlparse(url)
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    kept = [(k, v) for k, v in pairs if k.lower() not in _AFFILIATE_PARAMS]
    if len(kept) == len(pairs):
        return url
    dropped = sorted({k for k, _ in pairs} - {k for k, _ in kept})
    log.info("affiliate_params_stripped", dropped=dropped, host=parts.netloc)
    # ``safe`` keeps a template's own braces readable in logs and artefacts;
    # by this point they are already filled, so it only matters when one was
    # left unrendered.
    return urlunparse(parts._replace(query=urlencode(kept, safe="{}")))

def _price_text_in(element, selector: str | None) -> str | None:
    """The first price under ``selector`` that is NOT crossed out.

    WHY THIS IS NOT JUST query_selector
    ===================================
    A discounted room renders both numbers, and the struck one comes first::

        <span class="discountpirce">INR 3,000.00</span>   <- rack, line-through
        <span id="price">INR 2,550.00</span>              <- what a guest pays

    ``query_selector`` returns the first match, so MGM Whispering Meadows was
    recorded at 3,000 on a night it was selling at 2,550 -- every room, every
    reading, 15% high.

    Discovery already scores struck candidates down hard when it CHOOSES a
    selector. That intelligence was applied once, at discovery time, and then
    thrown away: a selector broad enough to match both numbers -- which the
    generic ``text=/.../`` price pattern always is -- reintroduces the whole
    problem at read time. Excluding it here means it cannot come back, whatever
    the selector says, and repairs configurations already written.

    Falls back to the first match when every candidate is struck: a page that
    crosses out its only price is doing something we do not understand, and a
    price is still better evidence than silence.
    """
    if not selector:
        return None
    try:
        matches = element.query_selector_all(selector)
    except PlaywrightError:
        return None
    if not matches:
        return None

    for match in matches:
        try:
            if match.evaluate(_IS_STRUCK_JS):
                continue
        except PlaywrightError:
            pass  # unreadable style is not evidence of being struck
        if text := _element_text(match):
            return text

    return _element_text(matches[0]) or None


def _text_in(element, selector: str | None) -> str | None:
    if not selector:
        return None
    try:
        child = element.query_selector(selector)
    except PlaywrightError:
        return None
    if child is None:
        return None
    return _element_text(child) or None


def _element_text(element) -> str:
    try:
        return " ".join((element.inner_text() or "").split())
    except PlaywrightError:
        return ""


#: "Oops! Something went wrong on our end ... Error code: 502. Try again."
_ERROR_CODE = re.compile(r"error\s*code:?\s*(5\d\d)", re.IGNORECASE)


def _served_an_error_page(body: str) -> int | None:
    """Did the site hand back its own error page instead of the hotel's?

    THE PAGE WAS NEVER READ, AND THAT IS A DIFFERENT FAULT. A selector that
    matches nothing on a page the site never rendered says nothing whatever
    about the selector, and reporting it as drift costs three things at once:
    an alert somebody has to close, a rediscovery attempt spent on a page with
    nothing to teach -- ``rediscovery.REPAIRABLE`` admits schema drift exactly
    because it is supposed to mean "the page no longer matches what we stored"
    -- and, if that repair writes anything, the evidence that the site was
    merely having a bad minute.

    Seen in production on three of sixty-one runs for one hotel in a day, and
    two or three in ~380 over ten days for two others: the same 2,894-byte
    page each time. A redesign does not fail three runs in sixty-one, and the
    shape of the mistake is what makes it expensive -- a site that is down for
    a minute is indistinguishable, on the screen where somebody has to act,
    from one that has moved its markup.

    This is the sold-out check's twin. Both stand between "nothing matched"
    and "the markup moved", and both exist because that inference was being
    drawn from a page that could not support it.

    ASKS ONLY WHAT THE PAGE SAYS OF ITSELF. A short page is suggestive and
    nothing more, and "too short to be real" is a judgement that collides with
    a decision already made and tested here: an empty page still raises drift,
    because the alert has to fire for a site that really did move its markup
    and silence is the one outcome that cannot be recovered from. So this
    returns a code only when the page names one, and says nothing otherwise.
    """
    found = _ERROR_CODE.search(body)
    return int(found.group(1)) if found else None


#: How a "no such page" screen titles itself when the status code does not say
#: so. Agoda's reads "404"; anchored, so a hotel page that merely mentions an
#: error somewhere cannot match.
_NOT_FOUND_TITLE = re.compile(r"^\s*(?:404\b|410\b|page not found)", re.IGNORECASE)


def _page_not_found(fetch: BrowserFetch) -> int | None:
    """The 404/410 the site gave instead of the hotel's page, or None.

    Read from the response status first, and from the document title when a
    site serves its not-found screen with a 200. Only ever asked once nothing
    has been read off the page, so a real hotel page is never second-guessed.
    """
    status = getattr(fetch, "status", None)
    if status in (404, 410):
        return status
    try:
        title = fetch.page.title() or ""
    except (PlaywrightError, AttributeError):
        return None
    match = _NOT_FOUND_TITLE.match(title)
    if not match:
        return None
    return 410 if match.group(0).strip().startswith("410") else 404


def _raise_if_not_found(fetch: BrowserFetch, body: str, context: FetchContext,
                        *, selector: str | None = None) -> None:
    """Raise PageNotFoundError when the site said this page does not exist."""
    status = _page_not_found(fetch)
    if status is None:
        return
    log.info("page_not_found_served", hotel=context.hotel_name, status_code=status,
             page_text_chars=len(body))
    raise PageNotFoundError(
        f"The site answered {status} (page not found) instead of the hotel's "
        f"page. Nothing was read, so this says nothing about the selectors. "
        f"It clears on the next good read; if it does not, the hotel's address "
        f"on this site has changed.",
        status_code=status,
        context={"hotel": context.hotel_name, "page_text_chars": len(body),
                 **({"selector": selector} if selector else {})},
    )


def _page_says_sold_out(page, config: dict, wait_ms: int = 0) -> tuple[bool, str]:
    """Whether the page announces no availability, and the text that was read.

    ``wait_ms`` polls instead of reading once. ``inner_text`` returns only what
    is RENDERED, so an early read on a booking SPA sees the header and nothing
    else: one Agoda page answered with 3,844 characters at first look and
    25,719 once it had settled, and the sold-out banner was in the difference.
    Concluding "not sold out" from the first of those is how a full hotel gets
    reported as a broken configuration.

    Zero is right where the caller has already waited on something -- the price
    wait upstream polls this same body text -- and a budget is right where
    nothing has been waited for at all.

    ASKED OF THE WHOLE PAGE, because where a site puts its availability notice
    is not a decision it makes with us in mind: Treebo buries "SOLD OUT for the
    selected dates" past eight thousand characters of header, and Agoda puts
    "Sold out! Our last room is already booked" where the room list would be.

    The body text is handed back so callers can report how much was searched.
    A marker this list is simply missing otherwise looks identical, on the
    screen where somebody has to act, to a site that really did move its
    markup.

    Both callers share this so the two cannot drift: one decides whether a
    page with no selectors is full or unconfigured, the other whether a page
    whose selectors matched nothing is full or redesigned. Those are the same
    question asked at different points.
    """
    markers = [m.lower() for m in (config.get("sold_out_markers") or [])]

    def _read() -> tuple[bool, str]:
        body = _safe_text(page, "body")
        lowered = body.lower()
        return (
            any(marker in lowered for marker in markers) or looks_sold_out(body),
            body,
        )

    said, body = _read()
    if said or wait_ms <= 0:
        return said, body

    # Polled about once a second: reading the whole body is far dearer than a
    # selector lookup, and the thing being waited for takes seconds, not
    # milliseconds.
    deadline = time.monotonic() + wait_ms / 1000
    while time.monotonic() < deadline:
        page.wait_for_timeout(1000)
        said, body = _read()
        if said:
            return True, body
    return False, body


def _safe_text(page, selector: str) -> str:
    try:
        return page.inner_text(selector, timeout=2_000) or ""
    except PlaywrightError:
        return ""


def _cache_or_none():
    try:
        return get_redis()
    except Exception as exc:  # noqa: BLE001
        log.warning("robots_cache_unavailable", error=str(exc))
        return None
