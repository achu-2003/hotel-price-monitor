"""A room of ours with no pair on a website gets one: the owner's ask, 9 Dec 2026.

Pairs were only ever set by hand, one website at a time, and a room nobody
paired was held on that website for good. Superior King had a pair on
Booking.com and Agoda and none on Goibibo; Luxury villa had one on Goibibo
and none on Agoda. The owner: "we have several hotels as competitors --
choose one room which matches ours and pair it".

HOW ONE ROOM IS CHOSEN, in this order:

    the same room it already follows elsewhere
        the owner chose it once, for this room; if that hotel lists the
        same room on this website too, that is the match, and the room
        is now priced against one room everywhere

    the competitor room nearest our price on this website
        among every competitor's rooms this website has shown on sale in
        the last fortnight, the one whose usual price is closest to our
        room's usual price there, same tier first on a near tie. Price,
        because the name tiers disagree about which rooms compete (see
        Benchmark.room_pairs) and price is what a guest compares

A room is left unpaired when this website has never shown our room (there
is nothing to price), or shows no price of ours to compare by. A website
whose rule pairs no room at all is left alone: it matches by tier.

Suggestions are shown on the page; nothing is saved until the owner presses
"Pair the unpaired rooms", which writes them as ordinary pairs they can
change like any other.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from statistics import median

from sqlalchemy import select

from app.db.models import Hotel, PriceSeries, RmsRoomMapping, RoomType
from app.services import repricing_data
from app.services.repricing_data import Lane
from app.services.room_category import classify
from app.services.room_matching import normalize_room_name

#: How far back a website's rooms and prices are read.
LOOKBACK_DAYS = 14


@dataclass(frozen=True)
class Candidate:
    """One competitor room a website has shown on sale lately."""
    hotel_id: int
    hotel: str
    room: str
    #: Its usual price there: the median of its on-sale readings.
    price: Decimal


@dataclass(frozen=True)
class Suggestion:
    channel: str
    room_type_id: int
    room: str
    hotel_id: int
    hotel: str
    their_room: str
    price: Decimal
    #: "same room as on Agoda", or "nearest price".
    why: str


def suggest(room_type_id: int, room_name: str, our_price: Decimal | None,
            followed_elsewhere: Iterable[tuple[str, int, str]],
            candidates: Iterable[Candidate], channel: str) -> Suggestion | None:
    """The room one unpaired room of ours should follow on one website.

    ``followed_elsewhere`` is ``(channel, hotel_id, their room)`` for each
    other website this room is paired on, the main one first.
    """
    candidates = list(candidates)
    by_key = {(c.hotel_id, normalize_room_name(c.room)): c for c in candidates}
    for other_channel, hotel_id, their_room in followed_elsewhere:
        hit = by_key.get((hotel_id, normalize_room_name(their_room)))
        if hit is not None:
            return Suggestion(channel, room_type_id, room_name, hit.hotel_id, hit.hotel, hit.room,
                              hit.price, f"same room as on {other_channel}")
    if our_price is None or not candidates:
        return None
    tier = classify(room_name)

    def distance(c: Candidate):
        # Relative, so 1,000 off a 15,000 villa is nearer than 1,000 off a
        # 3,000 double; then the same tier; then the name, for a stable pick.
        return (abs(c.price - our_price) / our_price, classify(c.room) != tier, c.hotel, c.room)

    best = min(candidates, key=distance)
    return Suggestion(channel, room_type_id, room_name, best.hotel_id, best.hotel, best.room,
                      best.price, "nearest price")


def _usual(prices: Iterable[Decimal]) -> Decimal | None:
    prices = [p for p in prices if p is not None and p > 0]
    return Decimal(median(prices)).quantize(Decimal("1")) if prices else None


async def suggestions(session, owner_user_id: int, own_hotel_id: int, rooms, mappings: Mapping,
                      lanes: list[Lane], benchmark_id: int | None, today: date) -> list[Suggestion]:
    """A :class:`Suggestion` for every unpaired, mapped, enabled room on every website.

    ``lanes`` are the main lane first, then each website's. A lane with no
    pairs at all matches by tier and is skipped, as is a lane with no site.
    """
    since = today - timedelta(days=LOOKBACK_DAYS)
    competitors = {h.id: h.name for h in (await session.scalars(select(Hotel).where(
        Hotel.owner_user_id == owner_user_id, Hotel.is_active.is_(True),
        Hotel.is_own_property.is_(False),
    ))).all()}
    hotel_ids = [own_hotel_id, *competitors]
    room_names = {r.id: r.name for r in (await session.scalars(
        select(RoomType).where(RoomType.hotel_id.in_(hotel_ids))
    )).all()}

    out: list[Suggestion] = []
    for lane in lanes:
        if lane.source_id is None or not lane.pairs:
            continue
        readings = (await session.execute(
            select(PriceSeries.hotel_id, PriceSeries.room_type_id, PriceSeries.current_price)
            .where(PriceSeries.hotel_id.in_(hotel_ids), PriceSeries.source_id == lane.source_id,
                   PriceSeries.check_in >= since, PriceSeries.is_available.is_(True),
                   PriceSeries.current_price.is_not(None))
        )).all()
        prices: dict[tuple[int, str], list[Decimal]] = {}
        shown: dict[tuple[int, str], str] = {}
        for hotel_id, room_type_id, price in readings:
            name = room_names.get(room_type_id)
            if not name:
                continue
            key = (hotel_id, normalize_room_name(name))
            prices.setdefault(key, []).append(price)
            shown.setdefault(key, name)
        candidates = [Candidate(h, competitors[h], shown[(h, n)], _usual(p))
                      for (h, n), p in prices.items() if h in competitors and _usual(p)]

        for room in rooms:
            m = mappings.get(room.id)
            if (m is None or not m.is_enabled or room.id in lane.pairs
                    or room.id in lane.copies_main):
                continue
            ours = prices.get((own_hotel_id, normalize_room_name(lane.ours.get(room.id) or room.name)))
            if ours is None:
                continue  # this website has not shown our room lately: nothing to price
            elsewhere = [(other.channel, other.hotels.get(room.id) or benchmark_id,
                          other.pairs[room.id])
                         for other in lanes
                         if other is not lane and room.id in other.pairs
                         and (other.hotels.get(room.id) or benchmark_id)]
            hit = suggest(room.id, room.name, _usual(ours), elsewhere, candidates, lane.channel)
            if hit is not None:
                out.append(hit)
    return out


async def for_owner(session, owner_user_id: int, settings, rules, today: date) -> list[Suggestion]:
    """:func:`suggestions` for one owner, from their settings row and website rules."""
    own = await session.scalar(select(Hotel).where(
        Hotel.owner_user_id == owner_user_id, Hotel.is_own_property.is_(True),
        Hotel.is_active.is_(True)).order_by(Hotel.name))
    if own is None or settings is None:
        return []
    rooms = (await session.scalars(select(RoomType).where(
        RoomType.hotel_id == own.id, RoomType.is_active.is_(True)))).all()
    mappings = {m.room_type_id: m for m in (await session.scalars(select(RmsRoomMapping).where(
        RmsRoomMapping.owner_user_id == owner_user_id))).all()}
    lanes = [repricing_data.main_lane(settings), *(repricing_data.extra_lane(r) for r in rules)]
    return await suggestions(session, owner_user_id, own.id, rooms, mappings, lanes,
                             settings.benchmark_hotel_id, today)


def save(settings, rules, picks: Iterable[Suggestion]) -> int:
    """Write ``picks`` as ordinary pairs on ``settings`` and ``rules``; how many.

    The benchmark's own rooms are stored by name alone, as the page stores
    them; another hotel's carry its id. A website's existing entry for the
    room keeps its other fields (``ours``, the name our room goes by there).
    """
    by_channel = {r.channel: r for r in rules}
    saved = 0
    for pick in picks:
        other_hotel = pick.hotel_id != settings.benchmark_hotel_id
        if pick.channel == settings.channel:
            pairs = dict(settings.benchmark_room_pairs or {})
            pairs[str(pick.room_type_id)] = ({"theirs": pick.their_room, "hotel_id": pick.hotel_id}
                                             if other_hotel else pick.their_room)
            settings.benchmark_room_pairs = pairs
        elif (rule := by_channel.get(pick.channel)) is not None:
            pairs = dict(rule.room_pairs or {})
            entry = dict(pairs.get(str(pick.room_type_id)) or {})
            entry.update(theirs=pick.their_room, hotel_id=pick.hotel_id if other_hotel else None)
            pairs[str(pick.room_type_id)] = entry
            rule.room_pairs = pairs
        else:
            continue
        saved += 1
    return saved
