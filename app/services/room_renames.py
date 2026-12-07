"""Rooms of ours a site may have renamed, for Attention to ask about.

WHY THIS IS ASKED AND NOT DONE
==============================
A site that renames a room does not say so. Ingest meets a name it has not
seen, and -- rightly, see ``ingest._resolve_room`` -- files it as a new room
rather than guess which room it is. The price keeps arriving, under the new
room. The room we have an RMS row for simply stops being listed.

Around 13 Nov 2026 Agoda began printing ASG's Standard Double as "Classic
Hotel Room" and its Superior King as "Honeymoon Suite - Non-Smoking". Both new
rooms were priced every half hour; both mapped rooms were held on Repricing
as "not on sale tonight on Agoda" for three weeks, and nothing anywhere said
the two facts were one fact.

The signature is the two together, on one site: a mapped room the site has
stopped showing while it still reads the hotel, AND a room of ours with no
RMS row that the site started showing at about the same time. Either alone
is ordinary -- a room sells out, a site adds a room -- so neither alone is
listed. Which new name is which old room is the owner's to say: a wrong
merge corrupts a price series silently, which is the mistake ingest refuses
to make on its own. So the page asks, once, and the answer is a MANUAL alias
on that site -- the decision ingest already obeys before anything else.

"A different room" is a manual alias too, of the name to its own room: the
decision is recorded where the matcher reads it, and the question does not
come back.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

#: A mapped room unseen on a site for this long, while the site has read the
#: hotel since, has stopped being listed there. A day, so one sold-out night
#: does not raise it.
GONE_AFTER = timedelta(days=1)
#: A new name counts as the replacement when it first appeared no earlier
#: than this before the mapped room was last seen. Renames are rarely the
#: same minute: the old listing can linger a reading or two.
SLACK = timedelta(days=3)
#: How far back the readings are looked at. Older renames than this have
#: long since shown up as something else, or been settled.
LOOKBACK = timedelta(days=60)


@dataclass(frozen=True, slots=True)
class Gone:
    room_type_id: int
    name: str
    last_seen: datetime


@dataclass(frozen=True, slots=True)
class Appeared:
    room_type_id: int
    name: str
    first_seen: datetime
    #: Its cheapest price on the site tonight, to help say which room it is.
    price: Decimal | None = None


@dataclass(frozen=True, slots=True)
class RenameSuspect:
    hotel_id: int
    hotel_name: str
    source_id: int
    source_name: str
    gone: tuple[Gone, ...]
    appeared: tuple[Appeared, ...]


def suspects_on_site(
    stats: Mapping[int, tuple[datetime, datetime]],
    *,
    names: Mapping[int, str],
    canonical: Mapping[int, str],
    mapped: set[int] | frozenset[int],
    read_as: Mapping[int, set[int]] | None = None,
    decided: set[str] | frozenset[str] = frozenset(),
    prices: Mapping[int, Decimal] | None = None,
) -> tuple[tuple[Gone, ...], tuple[Appeared, ...]]:
    """What one site stopped showing and started showing, for one hotel.

    ``stats`` is ``{room_type_id: (first seen, last seen)}`` on this site.
    ``mapped`` is the rooms with an RMS row. ``read_as`` is a repricing
    lane's own naming on this site (``Lane.ours``): ``{mapped room: {the
    room it is read as}}`` -- already settled, so neither side of it is a
    question. ``decided`` is the canonical names a person has mapped by hand
    on this site. ``prices`` is tonight's price by room, for the page.

    Returns ``((), ())`` unless both sides have something: one without the
    other is a sell-out or a new room, not a rename.
    """
    if not stats:
        return (), ()
    site_last = max(last for _, last in stats.values())
    read_as = read_as or {}

    gone: list[Gone] = []
    for room_type_id in mapped:
        ids = read_as.get(room_type_id) or {room_type_id}
        seen = [stats[i][1] for i in ids if i in stats]
        if not seen:
            # Never listed here: a room this site does not sell is not gone.
            continue
        last = max(seen)
        if site_last - last > GONE_AFTER:
            gone.append(Gone(room_type_id, names.get(room_type_id, f"room {room_type_id}"), last))
    if not gone:
        return (), ()

    claimed = set(mapped) | {i for ids in read_as.values() for i in ids}
    earliest_gone = min(g.last_seen for g in gone)
    appeared: list[Appeared] = []
    for room_type_id, (first, last) in stats.items():
        if room_type_id in claimed or canonical.get(room_type_id) in decided:
            continue
        if site_last - last > GONE_AFTER:
            continue  # not listed now either
        if first < earliest_gone - SLACK:
            continue  # was there all along, beside the room that went
        appeared.append(Appeared(room_type_id, names.get(room_type_id, f"room {room_type_id}"),
                                 first, (prices or {}).get(room_type_id)))
    if not appeared:
        return (), ()
    return (tuple(sorted(gone, key=lambda g: g.name)),
            tuple(sorted(appeared, key=lambda a: a.name)))
