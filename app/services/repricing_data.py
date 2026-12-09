"""The two queries the repricing rule needs beyond tonight's prices.

Statements, not results, so the dashboard (async session) and the worker
(sync session) run the SAME query and cannot disagree about what "our usual
gap" or "already moved tonight" means. Both callers go through here.
"""
from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from sqlalchemy import Select, func, or_, select

from app.db.models import (
    CheckRun, CheckRunStatus, Hotel, HotelSource, MonitorTarget, PriceObservation, PriceSeries,
    RepricingAction, RoomType, Source,
)
from app.db.models.repricing import RepricingChannelRule, RepricingSettings
from app.services.meal_plan import ROOM_ONLY
from app.services.price_display import displayed_price
from app.services.repricing import (
    HISTORY_NIGHTS, LAST_SOLD_NIGHTS, STALE_AFTER, Benchmark, Competitor,
)
from app.services.room_matching import normalize_room_name


def history_stmt(owner_user_id: int, night: date, adults: int = 2) -> Select:
    """The matrix rows for the :data:`HISTORY_NIGHTS` nights before ``night``.

    Same filters as tonight's query -- the owner's active hotels and rooms --
    so the usual gap is measured against the same market it is applied to.
    Rows for stays longer than one night come back too; :func:`one_night`
    drops them.
    """
    return (
        select(PriceSeries, Hotel, RoomType.name)
        .join(Hotel, PriceSeries.hotel_id == Hotel.id)
        .join(RoomType, PriceSeries.room_type_id == RoomType.id)
        .where(
            PriceSeries.check_in >= night - timedelta(days=HISTORY_NIGHTS),
            PriceSeries.check_in < night,
            PriceSeries.adults == adults,
            Hotel.is_active.is_(True),
            RoomType.is_active.is_(True),
            Hotel.owner_user_id == owner_user_id,
        )
    )


def one_night(rows) -> list:
    return [r for r in rows if r[0].check_out == r[0].check_in + timedelta(days=1)]


def pinned_board_stmt(owner_user_id: int) -> Select:
    """The meal plan this owner's comparison is pinned to, if any.

    Here beside the other two for the same reason they are: the Changes page
    reads it on an async session and the dispatcher on a sync one, and a
    screen that collapsed a room's boards differently from the alert about
    that room would be two answers to "how many rooms moved tonight".

    ``None`` -- no repricing row, or no board pinned -- means room-only wins,
    which is what :func:`app.services.room_moves.one_per_room` does with it.
    """
    return select(RepricingSettings.benchmark_meal_plan).where(
        RepricingSettings.owner_user_id == owner_user_id
    )


def previous_readings_stmt(hotel_ids, check_in: date, check_out: date) -> Select:
    """The benchmark's last two readings of every offer for the night.

    ``hotel_ids`` is one id or several -- :attr:`Benchmark.hotel_ids`, when
    some rooms follow a hotel of their own. Offer keys are per hotel, so the
    readings of several never collide.

    Ranked newest first per offer key; :func:`with_previous` keeps the second.
    One night of one hotel is a few dozen rows, so this reads them whole
    rather than asking the database for exactly one row per offer.
    """
    ranked = (
        select(
            PriceObservation.offer_key,
            PriceObservation.price_exclusive,
            PriceObservation.taxes_fees,
            PriceObservation.price_inclusive,
            PriceObservation.is_available,
            func.row_number().over(
                partition_by=PriceObservation.offer_key,
                order_by=PriceObservation.checked_at.desc(),
            ).label("rank"),
        )
        .join(PriceSeries, PriceSeries.offer_key == PriceObservation.offer_key)
        .where(
            PriceSeries.hotel_id.in_(_ids(hotel_ids)),
            PriceSeries.check_in == check_in,
            PriceSeries.check_out == check_out,
        )
        .subquery()
    )
    return select(ranked).where(ranked.c.rank == 2)


def with_previous(benchmark: Benchmark | None, rows) -> Benchmark | None:
    """``benchmark`` carrying the readings from :func:`previous_readings_stmt`.

    Priced on the run's own basis, so the lower of the two is a like-for-like
    comparison. A reading of a room that was not on sale is left out: a
    sold-out price is not a price Sterling was selling at.
    """
    if benchmark is None:
        return None
    previous = {}
    for row in rows:
        if not row.is_available:
            continue
        shown = displayed_price(SimpleNamespace(
            last_price_exclusive=row.price_exclusive,
            last_price_inclusive=row.price_inclusive,
            last_taxes_fees=row.taxes_fees,
            current_price=None,
        ), benchmark.with_tax)
        if shown.amount is not None:
            previous[row.offer_key] = shown.amount
    return replace(benchmark, previous=previous)


def full_hotels_stmt(hotel_ids, check_in: date, now: datetime) -> Select:
    """Each followed hotel's latest read of the night per site, if it said "sold out".

    Only reads finished in the last :data:`STALE_AFTER`, and only the LATEST
    per listing: a site that was full at noon and has rooms again at one is
    not full. ``(hotel_id, site name)`` rows; see :func:`with_sold_out`.
    """
    ranked = (
        select(
            HotelSource.hotel_id,
            Source.display_name.label("site"),
            CheckRun.sold_out,
            func.row_number().over(
                partition_by=MonitorTarget.hotel_source_id,
                order_by=CheckRun.finished_at.desc(),
            ).label("rank"),
        )
        .join(MonitorTarget, CheckRun.monitor_target_id == MonitorTarget.id)
        .join(HotelSource, MonitorTarget.hotel_source_id == HotelSource.id)
        .join(Source, HotelSource.source_id == Source.id)
        .where(
            HotelSource.hotel_id.in_(_ids(hotel_ids)),
            CheckRun.check_in == check_in,
            CheckRun.status == CheckRunStatus.SUCCESS,
            CheckRun.finished_at >= now - STALE_AFTER,
        )
        .subquery()
    )
    return select(ranked.c.hotel_id, ranked.c.site).where(
        ranked.c.rank == 1, ranked.c.sold_out.is_(True)
    )


def last_sold_stmt(hotel_ids, check_in: date, adults: int = 2) -> Select:
    """Every on-sale price of the followed hotels over the last nights.

    The night itself and the :data:`LAST_SOLD_NIGHTS` before it, newest night
    first; :func:`with_sold_out` keeps the first per room and board.
    """
    return (
        select(PriceSeries, Hotel.name, RoomType.name)
        .join(Hotel, PriceSeries.hotel_id == Hotel.id)
        .join(RoomType, PriceSeries.room_type_id == RoomType.id)
        .where(
            PriceSeries.hotel_id.in_(_ids(hotel_ids)),
            PriceSeries.check_in <= check_in,
            PriceSeries.check_in >= check_in - timedelta(days=LAST_SOLD_NIGHTS),
            PriceSeries.adults == adults,
            PriceSeries.is_available.is_(True),
        )
        .order_by(PriceSeries.check_in.desc())
    )


def with_sold_out(benchmark: Benchmark | None, full_rows, last_rows) -> Benchmark | None:
    """``benchmark`` carrying who is full tonight and each room's last on-sale price.

    ``full_rows`` from :func:`full_hotels_stmt`, ``last_rows`` from
    :func:`last_sold_stmt`. Each room's price is kept per board AND under
    ``None`` (the lane that compares the cheapest of each room), from the
    newest night that sold it, the cheapest site of that night.
    """
    if benchmark is None:
        return None
    full = {row.hotel_id: row.site for row in full_rows}
    last: dict = {}
    night_of: dict = {}
    for series, hotel_name, room_name in last_rows:
        shown = displayed_price(series, benchmark.with_tax)
        key = normalize_room_name(room_name)
        if shown.amount is None or not key:
            continue
        entry = Competitor(hotel=hotel_name, room=room_name, price=shown.amount, note=shown.note,
                           source_id=series.source_id, read_at=series.last_checked_at)
        for board in {series.meal_plan, None}:
            k = (series.hotel_id, key, board)
            seen = night_of.get(k)
            if seen is not None and (seen > series.check_in or (
                    seen == series.check_in and entry.price >= last[k].price)):
                continue
            last[k], night_of[k] = entry, series.check_in
    return replace(benchmark, full=full, last_sold=last)


def _ids(hotel_ids) -> list[int]:
    return [hotel_ids] if isinstance(hotel_ids, int) else list(hotel_ids)


def pair_parts(value) -> tuple[str | None, int | None]:
    """One stored pair as ``(their room name, hotel id or None)``.

    A pair is stored either as the name alone -- every pair before rooms
    could follow a hotel of their own, and still the usual case -- or as
    ``{"theirs": name, "hotel_id": id, "board": plan}`` for a room that
    follows another hotel than the lane's benchmark, or is compared on
    another board than the lane's (both optional). See :func:`pair_board`.
    """
    if isinstance(value, str):
        return (value.strip() or None), None
    if isinstance(value, dict):
        name = (value.get("theirs") or "").strip() or None
        hotel_id = value.get("hotel_id")
        return name, (int(hotel_id) if hotel_id else None)
    return None, None


def pair_board(value) -> str | None:
    """The board one stored pair is compared on, when it is not the lane's."""
    return ((value.get("board") or "").strip() or None) if isinstance(value, dict) else None


def pair_hotels_stmt(owner_user_id: int, hotel_ids) -> Select:
    """The hotels named by single rooms, if this owner may still price against them.

    The same re-check as :func:`benchmark_stmt`, for the same reasons: an id
    stored in a pair was valid when it was written and proves nothing now.
    """
    return select(Hotel.id, Hotel.name).where(
        Hotel.id.in_(_ids(hotel_ids) or [0]),
        Hotel.owner_user_id == owner_user_id,
        Hotel.is_active.is_(True),
        Hotel.is_own_property.is_(False),
    )


def with_pair_hotels(benchmark: Benchmark | None, hotels: Mapping[int, int],
                     rows) -> Benchmark | None:
    """``benchmark`` with each room's own hotel, from :func:`pair_hotels_stmt` rows.

    A room whose hotel no longer passes the re-check LOSES ITS PAIR rather
    than falling back to the lane's hotel: the owner paired it with a room of
    that hotel, and the same name at another hotel is not what they chose.
    Unpaired, the rule holds it and says so.
    """
    if benchmark is None or not hotels:
        return benchmark
    names = {row.id: row.name for row in rows}
    room_hotels, pairs = {}, dict(benchmark.room_pairs)
    for room_type_id, hotel_id in hotels.items():
        if hotel_id == benchmark.hotel_id:
            continue
        if hotel_id in names:
            room_hotels[room_type_id] = (hotel_id, names[hotel_id])
        else:
            pairs.pop(room_type_id, None)
    return replace(benchmark, room_hotels=room_hotels, room_pairs=pairs,
                   room_boards={k: v for k, v in benchmark.room_boards.items() if k in pairs})


def benchmark_stmt(owner_user_id: int, hotel_id: int | None) -> Select:
    """The benchmarked hotel, if it is still one this owner may price against.

    RE-CHECKED, never taken from the settings row alone. The id was written
    when somebody picked it from a list, and a hotel can be deactivated,
    marked as the owner's own property, or handed to another account after
    that. Every one of those turns a stored id into a rate written against
    a hotel this owner is not competing with -- and the last one writes it
    against another account's data.
    """
    return select(Hotel.id, Hotel.name).where(
        Hotel.id == hotel_id,
        Hotel.owner_user_id == owner_user_id,
        Hotel.is_active.is_(True),
        Hotel.is_own_property.is_(False),
    )


def benchmark_for(row, settings) -> Benchmark | None:
    """The row from :func:`benchmark_stmt` plus the settings, as the rule wants it."""
    if row is None:
        return None
    return Benchmark(hotel_id=row.id, hotel=row.name,
                     undercut=Decimal(settings.benchmark_undercut),
                     with_tax=bool(settings.benchmark_with_tax),
                     meal_plan=settings.benchmark_meal_plan or None,
                     # A room of ours the chosen board does not sell drops
                     # to room-only; its rival stays on the chosen board. Implicit
                     # rather than another switch: an owner who pins a board
                     # wants the rooms that have it compared on it, not the
                     # rooms that do not left unpriced.
                     fallback_board=(ROOM_ONLY if settings.benchmark_meal_plan else None),
                     room_pairs=main_lane(settings).pairs,
                     room_boards=main_lane(settings).boards)


def on_channel(channel: str, *, main: bool = True):
    """The log rows that belong to ``channel``.

    Rows from before channels were recorded carry NULL, and every one of
    them was the main channel's -- so NULL counts for the main channel and
    for no other. Counting it for Agoda would hand Agoda's ratio guard a
    Booking.com write to pair against.
    """
    if main:
        return or_(RepricingAction.channel == channel, RepricingAction.channel.is_(None))
    return RepricingAction.channel == channel


def moved_stmt(owner_user_id: int, night: date, channel: str, *, main: bool = True) -> Select:
    """Rooms whose rate on ``channel`` was written for ``night`` already -- by the rule or by hand.

    Only ``channel`` counts (and, for the main channel, rows from before
    channels were recorded, which were all it): a Goibibo rate the owner
    ticked is not the rule's one move of the night, and must not hold the
    main channel's.
    """
    return select(RepricingAction.room_type_id).where(
        RepricingAction.owner_user_id == owner_user_id,
        RepricingAction.check_in == night,
        RepricingAction.status == "applied",
        RepricingAction.room_type_id.isnot(None),
        on_channel(channel, main=main),
    ).distinct()


# -- one channel's rule: which site, how far under, which rooms ------------
@dataclass(frozen=True, slots=True)
class Lane:
    """One RMS channel and everything that decides its rate.

    The main channel (Booking.com) is a lane built from
    :class:`RepricingSettings`; every extra channel is one built from a
    :class:`RepricingChannelRule`. The rule itself (``services.repricing``)
    does not know the difference -- it is handed the lane's rows and the
    lane's benchmark -- so Agoda is priced by exactly the arithmetic that
    has been pricing Booking.com.
    """

    channel: str
    #: The site our price and the benchmark's are read from. ``None`` keeps
    #: the old behaviour (our cheapest on any site), only for a main channel
    #: nobody has pinned.
    source_id: int | None
    main: bool
    auto: bool
    undercut: Decimal = Decimal("100")
    with_tax: bool = True
    meal_plan: str | None = None
    #: ``{our room_type_id: their room name}``, as :class:`Benchmark` wants.
    pairs: Mapping[int, str] = field(default_factory=dict)
    #: ``{our room_type_id: hotel id}`` for the paired rooms that follow
    #: another hotel than the benchmark. See :attr:`Benchmark.room_hotels`.
    hotels: Mapping[int, int] = field(default_factory=dict)
    #: ``{our room_type_id: board}`` for the pairs compared on another board
    #: than :attr:`meal_plan`. See :attr:`Benchmark.room_boards`.
    boards: Mapping[int, str] = field(default_factory=dict)
    #: ``{our room_type_id: our room's name on this site}``, where it is not
    #: the room's own name. See :func:`lane_rows`.
    ours: Mapping[int, str] = field(default_factory=dict)
    #: The rooms this site prices from the main channel's RMS rows, not its
    #: own: stored as ``"copies_main": true`` on the room's pair. See
    #: :attr:`Benchmark.copies_main`.
    copies_main: frozenset[int] = frozenset()


def _split_pairs(stored) -> tuple[dict[int, str], dict[int, int], dict[int, str]]:
    pairs: dict[int, str] = {}
    hotels: dict[int, int] = {}
    boards: dict[int, str] = {}
    for key, value in (stored or {}).items():
        name, hotel_id = pair_parts(value)
        if name:
            pairs[int(key)] = name
            if hotel_id:
                hotels[int(key)] = hotel_id
            if pair_board(value):
                boards[int(key)] = pair_board(value)
    return pairs, hotels, boards


def pair_hotel_ids(stored) -> list[int]:
    """The hotels single rooms follow, from one stored pairs map."""
    return list(_split_pairs(stored)[1].values())


def main_lane(settings) -> Lane:
    pairs, hotels, boards = _split_pairs(settings.benchmark_room_pairs)
    return Lane(
        channel=settings.channel, source_id=getattr(settings, "source_id", None), main=True,
        auto=bool(getattr(settings, "auto_enabled", False)),
        undercut=Decimal(settings.benchmark_undercut),
        with_tax=bool(settings.benchmark_with_tax),
        meal_plan=settings.benchmark_meal_plan or None,
        pairs=pairs, hotels=hotels, boards=boards,
    )


def extra_lane(rule_row) -> Lane:
    stored = {k: v for k, v in (rule_row.room_pairs or {}).items() if isinstance(v, dict)}
    pairs, hotels, boards = _split_pairs(stored)
    ours: dict[int, str] = {}
    for key, pair in stored.items():
        if (pair.get("ours") or "").strip():
            ours[int(key)] = pair["ours"].strip()
    # A room that copies the main channel follows no one here, so any name
    # of theirs left on it is dropped rather than half-applied.
    copies = frozenset(int(k) for k, pair in stored.items() if pair.get("copies_main"))
    for key in copies:
        pairs.pop(key, None); hotels.pop(key, None); boards.pop(key, None)
    return Lane(
        channel=rule_row.channel, source_id=rule_row.source_id, main=False,
        auto=bool(rule_row.auto_enabled),
        undercut=Decimal(rule_row.benchmark_undercut),
        with_tax=bool(rule_row.benchmark_with_tax),
        meal_plan=rule_row.benchmark_meal_plan or None,
        pairs=pairs, hotels=hotels, boards=boards, ours=ours, copies_main=copies,
    )


def channel_rules_stmt(owner_user_id: int) -> Select:
    return (select(RepricingChannelRule)
            .where(RepricingChannelRule.owner_user_id == owner_user_id)
            .order_by(RepricingChannelRule.channel))


class _AsRoom:
    """A price series read as one of OUR rooms, without touching the row.

    The series is a live ORM object; setting its ``room_type_id`` would be a
    write the next commit carries to the database. Everything is read
    through, except the one field this lane says otherwise about.
    """

    __slots__ = ("_series", "room_type_id")

    def __init__(self, series, room_type_id: int):
        self._series = series
        self.room_type_id = room_type_id

    def __getattr__(self, name):
        return getattr(self._series, name)


def lane_rows(rows, own_hotel_id: int, lane: Lane,
              room_names: Mapping[int, str] | None = None) -> list:
    """Tonight's rows as ``lane`` sees them.

    OUR SIDE COMES FROM THE LANE'S SITE AND NO OTHER. The rule takes our
    cheapest price, and our cheapest across two sites is a price on whichever
    is cheaper tonight -- after which the Booking.com row in RMS would be
    scaled by Agoda's discount. The competitors are left alone: the
    benchmark is already read on the site our price came from, and the
    median rule wants the whole market.

    OUR ROOM UNDER THE SITE'S NAME. Agoda calls ASG's "Deluxe Double Room"
    "Deluxe Room", which this system files as a room of its own, with no RMS
    row. ``lane.ours`` says which of the site's rooms each mapped room is,
    and those rows are read as the mapped room. A mapped room whose site
    name is given takes ONLY that name: another room that happens to share
    its id is not what the owner pointed at.

    AND UNDER OUR NAME, given ``room_names``. Goibibo calls ASG's "Deluxe
    Double Room" (CLASSIC) "Classic Room"; read as the mapped room but left
    under Goibibo's name, the row was headed "Classic Room" where Booking.com
    and Agoda say "Deluxe Double Room" -- and its tier was taken from that
    name too, so the one room sat in a different tier on each site.
    """
    wanted = {normalize_room_name(name): room_type_id for room_type_id, name in lane.ours.items()}
    out = []
    for series, hotel, room_name in rows:
        if hotel.id != own_hotel_id:
            out.append((series, hotel, room_name))
            continue
        if lane.source_id is not None and series.source_id != lane.source_id:
            continue
        as_room = wanted.get(normalize_room_name(room_name))
        if as_room is not None:
            if as_room != series.room_type_id:
                series = _AsRoom(series, as_room)
                room_name = (room_names or {}).get(as_room, room_name)
        elif series.room_type_id in lane.ours:
            continue
        out.append((series, hotel, room_name))
    return out


def listed_stmt(hotel_id: int) -> Select:
    """Every ``(source_id, room_type_id)`` a site has ever shown a row for."""
    return (select(PriceSeries.source_id, PriceSeries.room_type_id)
            .where(PriceSeries.hotel_id == hotel_id).distinct())


def split_never_listed(rooms: Mapping[int, str], lane: Lane, listed: set[tuple[int, int]],
                       names: Mapping[int, str]) -> tuple[dict[int, str], list[str]]:
    """``rooms`` this lane's site has shown at least once, and the names of the rest.

    Every mapped room gets a row in every website's section, held when the
    site showed no price for it tonight. That is right for a room that sold
    out and wrong for one the site has NEVER sold: "Luxury villa" is a Goibibo
    room, and on Booking.com and Agoda its row said "not on sale tonight"
    every night, which reads as something to wait for or to fix.

    A room is the lane's when the site has a series under the room itself or
    under the name the lane reads it by (``lane.ours``: Agoda's "Suite Room"
    is our Family Suite). A room that copies the main channel stays: its row
    says so, and has nothing to do with being listed. With no site chosen
    (``source_id`` None) nothing can be ruled out, so nothing is.

    The names come back so the page can say which rooms it left out: a room
    that is simply absent is the outcome this page refuses everywhere else.
    """
    if lane.source_id is None:
        return dict(rooms), []
    seen = {room_type_id for source_id, room_type_id in listed if source_id == lane.source_id}
    by_name: dict[str, set[int]] = {}
    for room_type_id, name in names.items():
        by_name.setdefault(normalize_room_name(name), set()).add(room_type_id)

    kept: dict[int, str] = {}
    never: list[str] = []
    for room_type_id, name in rooms.items():
        read_as = lane.ours.get(room_type_id)
        ids = by_name.get(normalize_room_name(read_as), set()) if read_as else {room_type_id}
        if room_type_id in lane.copies_main or ids & seen:
            kept[room_type_id] = name
        else:
            never.append(name)
    return kept, sorted(never)


def lane_benchmark(row, lane: Lane, main_channel: str | None = None) -> Benchmark | None:
    """:func:`benchmark_for`, with the gap, board and pairs of one lane."""
    if row is None:
        return None
    return Benchmark(hotel_id=row.id, hotel=row.name, undercut=lane.undercut,
                     with_tax=lane.with_tax, meal_plan=lane.meal_plan,
                     fallback_board=(ROOM_ONLY if lane.meal_plan else None),
                     room_pairs=dict(lane.pairs), room_boards=dict(lane.boards),
                     copies_main=lane.copies_main, main_channel=main_channel)


# -- the repricer's log, as the pages read it -------------------------
#: A rate written to RMS and read back. The one status that moved anything.
APPLIED = "applied"
#: What "changes only" shows: the writes, and the writes RMS refused. A
#: refused write is the one change an owner most needs to see, and hiding it
#: behind "All decisions" would make a failing repricer look like a quiet one.
WRITES = (APPLIED, "failed")


def local_day_bounds(day: date, tz: str) -> tuple[datetime, datetime]:
    """``day`` in the deployment's zone, as the UTC range it covers.

    The log is stored in UTC and read in Tamil Nadu: a change at 00:58 IST
    belongs to the 25th although it is 19:28 on the 24th in UTC.
    """
    start = datetime.combine(day, time.min, tzinfo=ZoneInfo(tz))
    return start.astimezone(UTC), (start + timedelta(days=1)).astimezone(UTC)


def log_stmt(owner_user_id: int, *, changes_only: bool, day: date | None = None,
             tz: str = "Asia/Kolkata", limit: int = 60) -> Select:
    """The "What the repricer did" rows, newest first.

    ``changes_only`` keeps the rows that wrote a rate, or tried to and were
    refused (:data:`WRITES`). The full log is every
    30-minute decision, and the handful that wrote something were lost among
    the "unchanged" and "held" rows around them. Plain readings are never
    shown either way: they are figures a Preview took, not decisions.
    """
    stmt = select(RepricingAction).where(
        RepricingAction.owner_user_id == owner_user_id,
        RepricingAction.status.in_(WRITES) if changes_only else (RepricingAction.status != "read"),
    )
    if day is not None:
        start, end = local_day_bounds(day, tz)
        stmt = stmt.where(RepricingAction.created_at >= start, RepricingAction.created_at < end)
    return stmt.order_by(RepricingAction.created_at.desc(), RepricingAction.id.desc()).limit(limit)


def last_auto_change_stmt(owner_user_id: int) -> Select:
    """The newest rate the automatic mode wrote. A manual Apply is not one."""
    return (
        select(RepricingAction)
        .where(RepricingAction.owner_user_id == owner_user_id,
               RepricingAction.mode == "auto", RepricingAction.status == APPLIED)
        .order_by(RepricingAction.created_at.desc(), RepricingAction.id.desc())
        .limit(1)
    )


def auto_changes_on_stmt(owner_user_id: int, day: date, tz: str = "Asia/Kolkata") -> Select:
    """How many rates the automatic mode wrote on ``day``, local time."""
    start, end = local_day_bounds(day, tz)
    return select(func.count()).select_from(RepricingAction).where(
        RepricingAction.owner_user_id == owner_user_id,
        RepricingAction.mode == "auto", RepricingAction.status == APPLIED,
        RepricingAction.created_at >= start, RepricingAction.created_at < end,
    )


def pairing_overview(rooms, mappings: Mapping, lanes, hotel_names: Mapping[int, str],
                     benchmark_name: str | None, main_channel: str) -> list[SimpleNamespace]:
    """Every room of ours, and on each website the room it follows: one grid.

    The pairs live in each website's settings, folded away and one site at a
    time, so "which of Sterling's rooms does our Family Suite follow on
    Goibibo?" took opening three panels. This reads them all into rows of
    ``room``, ``rms_room`` and ``sites`` -- one cell per lane, in ``lanes``
    order -- for a page that only shows them.

    ``lanes`` are :class:`Lane` objects, the main one first. A cell is
    ``SimpleNamespace(theirs, hotel, board, read_as, copies_main)``;
    ``theirs`` None means not paired: that room is left alone on that site,
    unless the lane pairs no room at all, when the rule takes the benchmark's
    room of the same tier (``by_tier``, see :func:`repricing.propose`).
    A pair naming a hotel no longer offered still shows, with ``hotel``
    None, rather than being reported as the benchmark.
    """
    out = []
    for room in rooms:
        mapping = mappings.get(room.id)
        if mapping is None:
            continue
        cells = []
        for lane in lanes:
            hotel_id = lane.hotels.get(room.id)
            cells.append(SimpleNamespace(
                channel=lane.channel,
                theirs=lane.pairs.get(room.id),
                hotel=hotel_names.get(hotel_id) if hotel_id else benchmark_name,
                other_hotel=bool(hotel_id),
                board=lane.boards.get(room.id),
                read_as=lane.ours.get(room.id),
                copies_main=room.id in lane.copies_main,
                by_tier=not lane.pairs,
                main_channel=main_channel,
            ))
        out.append(SimpleNamespace(room_id=room.id, room=room.name, rms_room=mapping.rms_room,
                                   enabled=bool(mapping.is_enabled), sites=cells))
    return out
