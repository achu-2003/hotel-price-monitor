"""From "where does our rate sit" to "what should it be", for one night.

The comparison page answers the first question. This module answers the
second, room by room, and hands the answer to the RMS driver to type in.

WHAT THE MARKET IS
==================
Every competitor on the comparison page, not a chosen three. For each of the
owner's rooms the tier is read off its name (``room_category.classify``, the
same grouping the comparison page uses, so the two pages cannot disagree
about who is being compared with whom), and the market is every other
hotel's ENTRY price in that tier -- their cheapest bookable room of that
kind, one figure per hotel, exactly the cell the comparison page shows.

THE RULE: KEEP OUR USUAL GAP, FOLLOW THE MARKET'S MOVES
=======================================================
:func:`market_figure` turns those prices into one number: the MEDIAN, since
with ten hotels on a hill one of them at a silly price on a given morning is
normal, and a mean follows the silly price while a median does not.

The median is NOT where our rate belongs. The market is every hotel on the
page, budget chains and resorts together, and the owner's room has sold
well above that mixture for as long as there is history -- that premium is
the product, not an error. A rule that aimed at the median would read the
premium as a mistake and cut, and in automatic mode cut again every run.
So :func:`usual_gaps` measures, per room, where our price has sat against
the median over the last :data:`HISTORY_NIGHTS` nights (the median of
those nightly ratios), and :func:`aim` puts tonight's rate at the same
place against tonight's median. The market moves 10% down, we move 10%
down; it moves up, we move up; it stands still, so do we. A room without
:data:`MIN_HISTORY_NIGHTS` of history gets no proposal: there is nothing to
say what "our place" is.

On top of that, two demand signals (:func:`demand`): the share of the
tier's competitors SOLD OUT tonight, which the median cannot see -- a sold
out hotel drops out of it, so a busy night can even lower the median -- and
an optional weekend lift. ``position_pct`` is the owner's standing lean:
0 keeps the usual gap, -5 sits five per cent cheaper than usual.

ONE PRICE PER ROOM, SO ONE DECISION PER ROOM
============================================
The sites publish one price for a room -- the cheapest plan it is sold on,
usually room only -- so that is what is compared and that is what the target
is: the ENTRY (EP, room-only) rate. The CP and MAP rates are not decided
separately, because nothing on the market speaks to them; they move with the
EP rate, keeping the meal supplement RMS already has between the plans
(today CLASSIC's CP is EP + 500 and MAP is EP + 3,500, and after a move they
still are). See :func:`to_rms`.

GUEST PRICE IS NOT THE RMS RATE
===============================
The figure the sites show is what a guest pays before tax; the figure typed
into RMS is the base rate, which the channel then discounts (Booking.com
shows the owner's 7,500 as 5,610 under a 25% deal). The two are related by
a ratio the system does not know in advance and does not need to: it reads
the RMS grid and the site on the same morning and takes the ratio between
them, so a target guest price becomes an RMS rate by the same factor the
channel is applying today. If the deal changes, the ratio changes with it.

THE LIMITS ARE NOT ADVICE
=========================
A proposal outside the floor or ceiling is HELD -- shown, with the reason,
and not written, in either mode. A proposal further than ``max_step_pct``
from today's price is capped at that step and written capped, with a note
saying so: a competitor's bad reading then costs one bounded step, not a
cliff. Fewer than ``min_competitors`` and there is no proposal at all.

ONE MOVE PER ROOM PER NIGHT -- UNDER THE MEDIAN RULE ONLY. Once a room's
rate has been written for a night the median rule holds that room until the
next night, so the step cap bounds a whole day rather than one run of the
half-hourly schedule. That is right for an AIM at a figure that wobbles: a
room free to chase the median all evening would walk on noise.

A BENCHMARK FOLLOW IS NOT HELD, because it is not an aim. "A hundred under
Sterling" is an instruction about one named hotel, and if they move at four
o'clock a rule that answers "tomorrow" is not the rule the owner set -- it
leaves us hundreds of rupees off their price for the rest of the day. The
runaway that the lock was imagined to prevent is prevented by the things
that were always doing it: the step cap bounds any one move, the floor and
ceiling hold a number outside them, the room's rupee bounds are checked on
the RMS rate, and a rate equal to the cell's is recorded unchanged rather
than written -- so a run half an hour later does nothing at all unless
their price actually moved.

A price the owner types is held by none of it (:func:`override`).

PURE
====
No database and no browser: rows in, proposals out. The queries and the
grid are the caller's business (``tasks_repricing``).
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from statistics import median

from app.services.price_display import displayed_price
from app.services.room_matching import normalize_room_name
from app.services.room_category import OTHER, classify, label_for


@dataclass(frozen=True, slots=True)
class Competitor:
    hotel: str
    room: str
    price: Decimal
    #: The tax-basis marker from price_display, where the site published the
    #: other component and this one was derived. Carried so the audit row
    #: can say the market figure leaned on an approximate price.
    note: str | None = None
    #: No room of the tier is on sale at this hotel tonight; ``price`` is
    #: the last one it showed. See :func:`_night`.
    sold_out: bool = False
    #: WHICH SITE said so. A hotel can be tracked on more than one (Sterling
    #: is on Booking.com and on its own booking engine, and the two differ by
    #: hundreds of rupees), and a comparison that takes whichever is cheaper
    #: is comparing our Booking.com rate against their direct rate. The
    #: median does not care -- it is the market's level either way -- but
    #: :class:`Benchmark` does, because that is the whole of its input.
    source_id: int | None = None
    #: When the site last read this price. Only a reading taken from ANOTHER
    #: site than ours needs it (see :func:`_elsewhere`): the lane's own site
    #: is already checked for age by the worker's stale guard.
    read_at: datetime | None = None

    def as_json(self) -> dict:
        return {"hotel": self.hotel, "room": self.room, "price": str(self.price), "note": self.note,
                "sold_out": self.sold_out, "source_id": self.source_id}


@dataclass(frozen=True, slots=True)
class Proposal:
    """One of the owner's rooms, and what the rule makes of its position."""

    room_type_id: int
    room_name: str
    tier: str
    tier_label: str
    #: What the owner's room sells for today on the channel (guest price,
    #: before tax), and the marker if that had to be derived.
    our_price: Decimal | None
    our_note: str | None
    competitors: tuple[Competitor, ...]
    market: Decimal | None
    #: Where the rule wants the guest price, after the limits. ``None`` when
    #: there is nothing to say (no price of ours, too few competitors).
    target: Decimal | None
    #: Why nothing may be written, when that is the case.
    held: str | None = None
    #: A limit that changed the number without holding it (the step cap).
    capped: str | None = None
    #: What the rule aimed at before any limit -- ``target`` differs from it
    #: when the step cap moved it.
    wanted: Decimal | None = None
    #: Our usual price over the median (1.45 = 45% above it), or ``None``
    #: when there was not enough history to say.
    usual_gap: Decimal | None = None
    #: The demand lift applied, in percent, and what it was made of.
    demand_pct: Decimal = Decimal("0")
    demand_note: str | None = None
    #: Competitor hotels of the tier with no room on sale tonight.
    sold_out: tuple[str, ...] = ()
    #: The one hotel this proposal was priced against, when the owner prices
    #: off a single competitor rather than the median. ``market`` is then
    #: THAT hotel's entry price, not a median, and the page says so. Set
    #: even when the benchmark had nothing to price against, so the held
    #: reason can name it.
    benchmark: str | None = None
    #: The exact competitor row the target was computed from -- their room,
    #: their price, the site it came from. Kept so that everything else
    #: which needs to know what we priced against (the page, the advisor's
    #: prompt) reads the rule's own choice instead of repeating the
    #: selection and risking a different answer.
    benchmark_entry: Competitor | None = None
    #: The board THEIR price was read on, when it is not the lane's: a pair
    #: with a board of its own (:attr:`Benchmark.room_boards`).
    their_board: str | None = None
    #: The site THEIR price was read on, when it is not ours: the hotel this
    #: room follows is not on sale on our site tonight, so the same room is
    #: followed where it still is (see :func:`_elsewhere`). ``None`` when
    #: both prices come from the same site, which is the normal case.
    their_site_id: int | None = None
    #: The board ``our_price`` is quoted on. Normally the one the rule was
    #: told to use, but a room the site sells only room-only falls back to
    #: what it does sell, and then this is what says so -- and what the page
    #: reads to pick the RMS row a typed price would be written to.
    board: str | None = None
    #: ``target`` IS THE NUMBER, not an aim at it. True for the benchmark
    #: follow, where the target is a hundred rupees under a named hotel, and
    #: for a price the owner typed. Both are instructions, and the rounding
    #: that makes a median's approximate aim read nicely is, on an
    #: instruction, an error: see :func:`to_rms`, which is the last place
    #: the number can be lost.
    exact: bool = False
    #: ``our_price`` and ``target`` include tax, so the RMS rate is worked
    #: out on the pre-tax figures (see :func:`to_rms`).
    with_tax: bool = False
    #: SHOWN ON A HELD ROW ONLY: who this room follows, and their price
    #: tonight if they have one (:func:`their_side`). A room of ours that is
    #: not on sale used to read "—" in every column, so the page said
    #: nothing about which room it is paired with or what that room costs.
    #: Never read by the run: a held row writes nothing.
    their_side: "TheirSide | None" = None

    @property
    def change_pct(self) -> float | None:
        if self.target is None or not self.our_price:
            return None
        return float((self.target - self.our_price) / self.our_price * 100)

    @property
    def short_by(self) -> Decimal | None:
        """How far a capped proposal falls SHORT of the gap it was set to keep.

        A CAPPED FOLLOW CAN LAND ON THE WRONG SIDE OF THE HOTEL IT FOLLOWS,
        and when it does the page must not call it well.

        Tonight's Standard Double: ours 9,913, Sterling 4,636, so the rule
        wants 4,536 and the 50% step allows 4,960. That move is worth making
        -- it is 5,000 rupees in the right direction -- but 4,960 is 324
        ABOVE the hotel we exist to sit a hundred below, and the row said
        "will apply" in green with the cap noted in grey beside it. The one
        fact the owner needs, that tonight the rule does not achieve its
        gap, was the one thing not on the row.

        ``None`` when the gap is kept, so the caller can simply test it.
        Only meaningful for a benchmark follow: the median rule has no fixed
        gap to fall short of.
        """
        if self.benchmark is None or self.target is None or self.wanted is None:
            return None
        return self.target - self.wanted if self.target > self.wanted else None

    @property
    def actionable(self) -> bool:
        return self.target is not None and self.held is None


@dataclass(frozen=True, slots=True)
class Rule:
    """The settings the rule reads, detached from the ORM row."""

    position_pct: Decimal = Decimal("0")
    max_step_pct: Decimal = Decimal("10")
    floor_pct: Decimal = Decimal("30")
    ceiling_pct: Decimal = Decimal("50")
    min_competitors: int = 2
    round_to: int = 10
    #: Lift on Friday and Saturday nights. 0 by default: following the
    #: market already carries the weekend, since the competitors raise too.
    weekend_pct: Decimal = Decimal("0")
    #: Lift when EVERY competitor of the tier is sold out; scaled by the
    #: share that is (half sold out, half this).
    sold_out_pct: Decimal = Decimal("10")

    @classmethod
    def from_row(cls, row) -> "Rule":
        return cls(
            position_pct=Decimal(row.position_pct),
            max_step_pct=Decimal(row.max_step_pct),
            floor_pct=Decimal(row.floor_pct),
            ceiling_pct=Decimal(row.ceiling_pct),
            min_competitors=int(row.min_competitors),
            round_to=int(row.round_to),
            weekend_pct=Decimal(row.weekend_pct),
            sold_out_pct=Decimal(row.sold_out_pct),
        )


@dataclass(frozen=True, slots=True)
class Benchmark:
    """Price off ONE named competitor, a fixed number of rupees under them.

    The owner's actual rule, in their words: "we have set the price hundred
    rupees less". Sterling moves 1,000 to 1,300 and we set 1,200; they drop
    to 1,200 and we set 1,100. It is a FOLLOW, not an aim -- which is why
    none of the median machinery applies to it (see :func:`propose`).

    ``undercut`` is rupees, not a percentage, and that is the point: a
    percentage of a moving price is a gap that changes every time they move,
    and the owner's gap does not.

    ``with_tax`` says WHICH price the gap is measured on, and it is not a
    presentation choice. Booking.com published 361 of tax on our 6,358 and
    163 on Sterling's 3,256 -- 5.68% against 5.01% -- so a hundred rupees
    under them before tax is NOT a hundred rupees under them on the line the
    guest reads. The owner competes on the figure the guest compares, so
    that is the figure the gap is taken on, and the rate we write is worked
    back from it.
    """

    hotel_id: int
    hotel: str
    undercut: Decimal = Decimal("100")
    with_tax: bool = True
    #: The board both sides are quoted on -- one of ``services.meal_plan``'s
    #: plans, or None to take whatever each room's cheapest rate includes.
    #:
    #: It matters more than it looks. Booking.com sells the same room on two
    #: or three plans, and the supplements are not alike: on 24 Sep adding
    #: breakfast cost ASG 374 and Sterling 1,350. Comparing our room-only
    #: rate against their breakfast one reported us 1,269 dearer than we
    #: were, and comparing like with like closed a gap of 2,015 to 346.
    meal_plan: str | None = None
    #: The board to use for a room the chosen one does not reach. Booking.com
    #: sells ASG's Standard Double room-only and nothing else, so pinning
    #: breakfast left that room with no comparison at all -- and a room the
    #: owner competes with every night is not a room to leave unpriced.
    #:
    #: EACH SIDE DROPS ON ITS OWN. Ours drops when our room is not sold on
    #: ``meal_plan``; theirs drops only when THEIR room is not. So both on
    #: breakfast compare breakfast, neither compares room-only, and a mixed
    #: pair is compared as it is -- ASG's room-only Standard Double still
    #: faces Sterling's Mountain View breakfast rate while Sterling sells
    #: one. (Owner's rule, 12 Nov 2026; see :func:`propose`.)
    fallback_board: str | None = None
    #: WHICH room of theirs each room of ours competes with:
    #: ``{our room_type_id: their room name}``. Empty keeps the tier
    #: matching the median rule uses.
    #:
    #: NAMED, because no classifier will ever pair these. The owner's rooms
    #: are "Deluxe Double Room" and "Standard Double Room"; the rooms they
    #: actually lose guests to are Sterling's "Classic room" and "Mountain
    #: View Classic Room". The tier reader puts those four in three
    #: different tiers and is right to -- it reads names, and these names
    #: disagree about which rooms compete. Only the owner knows.
    #:
    #: A room of ours that is not a key gets no proposal: it was not paired,
    #: so nothing has been said about what it competes with, and inventing a
    #: comparison is how a rate moves for a reason nobody chose.
    room_pairs: Mapping[int, str] = field(default_factory=dict)
    #: The rooms of ours that follow ANOTHER hotel than this one:
    #: ``{our room_type_id: (hotel_id, hotel name)}``. Every other paired
    #: room follows :attr:`hotel`.
    #:
    #: Because one hotel cannot be the match for every room. Sterling sells
    #: only Classic rooms; ASG's Family Suite (two bedrooms, two bathrooms, a
    #: kitchen) has nothing there to compete with, and the owner chose
    #: Ananthyam's Family Room for it on 3 Nov 2026 while the doubles stayed
    #: on Sterling. The gap, board and limits stay the lane's: only WHO is
    #: followed changes per room.
    room_hotels: Mapping[int, tuple[int, str]] = field(default_factory=dict)
    #: The rooms of ours compared on ANOTHER board than :attr:`meal_plan`,
    #: both sides: ``{our room_type_id: board}``.
    #:
    #: Because the hotel a room follows may not sell the lane's board.
    #: Booking.com's rule compares breakfast against Sterling, but Ananthyam
    #: sells its Family Room there room-only, with breakfast as an add-on, so
    #: on breakfast the Family Suite had nothing to follow at all. The owner
    #: chose room-only against room-only for that one room (3 Nov 2026).
    room_boards: Mapping[int, str] = field(default_factory=dict)
    #: Their price at the reading BEFORE the latest, per offer key, on the
    #: same basis as the run (``with_tax``). Each of their rooms is read at
    #: the lower of that and the latest.
    #:
    #: Booking.com shows Sterling about 11% dearer for a single reading every
    #: so often and then goes straight back: Classic Breakfast read 5,063,
    #: 5,625, 5,063 on 22 Sep at 13:14 and twice more on 23 Sep. Taken at the
    #: latest reading, the rule followed each spike up and back down half an
    #: hour later, and on 24 Sep ASG sat 499 ABOVE Sterling for that half
    #: hour. The lower of two ignores a one-reading spike, follows a real rise
    #: one reading late, and follows a drop at once -- so we are never priced
    #: off a figure Sterling showed only once.
    previous: Mapping[str, Decimal] = field(default_factory=dict)
    #: The rooms of ours this website does not price from its own RMS rows:
    #: it shows the main channel's price, because RMS maps the site's room
    #: to the main channel's rows. ``main_channel`` names that channel.
    #:
    #: Proven for ASG on Agoda on 26 Oct 2026: every Agoda price equalled
    #: the Booking.com one to the paisa while the Agoda rows sat untouched.
    #: Writing the Agoda row then moves nothing a guest sees, and the page
    #: waited "for Agoda to show the new price" for ever. Such a room is
    #: held here with that reason, so nothing is written to the row the site
    #: ignores; the main rule is what moves it. The owner says which rooms,
    #: because only RMS's channel mapping knows and the app cannot read it
    #: off a price.
    copies_main: frozenset[int] = frozenset()
    main_channel: str | None = None
    #: Followed hotels a reading of tonight, at most :data:`STALE_AFTER` old,
    #: says are SOLD OUT: ``{hotel_id: site name}``. A site that is full
    #: lists no rooms at all, so tonight's rows cannot say it; the check run
    #: can (``CheckRun.sold_out``). See :func:`_sold_out_lift`.
    full: Mapping[int, str] = field(default_factory=dict)
    #: Their last ON-SALE price of each room, from the most recent night
    #: within :data:`LAST_SOLD_NIGHTS` that had one:
    #: ``{(hotel_id, normalized room name, board): Competitor}``, on the
    #: run's tax basis. What a sold-out lift is anchored on.
    last_sold: Mapping[tuple[int, str, str | None], "Competitor"] = field(default_factory=dict)

    def followed(self, room_type_id: int) -> tuple[int, str]:
        """``(hotel_id, name)`` of the hotel this room of ours follows."""
        return self.room_hotels.get(room_type_id) or (self.hotel_id, self.hotel)

    @property
    def hotel_ids(self) -> tuple[int, ...]:
        """Every hotel this benchmark reads: its own and each room's own."""
        return tuple(dict.fromkeys([self.hotel_id, *(h for h, _ in self.room_hotels.values())]))


#: How far back :func:`usual_gaps` looks, and how many of those nights must
#: have both our price and a market before the gap is trusted.
HISTORY_NIGHTS = 14
MIN_HISTORY_NIGHTS = 5


# ---------------------------------------------------------------------------
# THE RULE. See the module docstring: keep our usual gap, follow the market.
# ---------------------------------------------------------------------------


def market_figure(prices: list[Decimal]) -> Decimal:
    """One number for "what the market asks", from every competitor's entry price.

    The median: the middle price when they are lined up. It ignores one
    hotel's outlier the way a mean cannot, and with an even count it is the
    midpoint of the middle two.
    """
    return Decimal(median(prices))


def aim(market: Decimal, rule: Rule, *, gap: Decimal = Decimal("1"),
        demand_pct: Decimal = Decimal("0")) -> Decimal:
    """Where to put our rate, before any limit.

    Tonight's median, times where we usually sit against it (``gap``), leaned
    by the owner's standing position and lifted by tonight's demand.
    """
    wanted = market * gap * (1 + rule.position_pct / 100) * (1 + demand_pct / 100)
    return _round_to(wanted, rule.round_to)


def demand(night: date | None, sold_out: int, total: int, rule: Rule) -> tuple[Decimal, str | None]:
    """The lift for tonight's demand, in percent, and a line saying why.

    ``sold_out`` and ``total`` count the tier's competitor HOTELS: a hotel
    with a room of the tier listed and none of them bookable is sold out.
    """
    lift = Decimal("0")
    why = []
    if sold_out and total and rule.sold_out_pct:
        part = (rule.sold_out_pct * Decimal(sold_out) / total).quantize(Decimal("0.1"))
        lift += part
        why.append(f"{sold_out} of {total} competitors sold out (+{_pct(part)}%)")
    if night is not None and night.weekday() in (4, 5) and rule.weekend_pct:
        lift += rule.weekend_pct
        why.append(f"{night.strftime('%A')} night (+{_pct(rule.weekend_pct)}%)")
    return lift, "; ".join(why) or None


# ---------------------------------------------------------------------------


def _pct(value: Decimal) -> str:
    """A percentage as a person writes it: 10, not 10.00 (the column is Numeric(6, 2))."""
    return f"{Decimal(value).normalize():f}"


def _round_to(amount: Decimal, step: int) -> Decimal:
    if step <= 1:
        return amount.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return (amount / step).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * step


def _round_within(amount: Decimal, step: int, toward: Decimal) -> Decimal:
    """Round ``amount`` to a multiple of ``step``, never further from ``toward``.

    THE NEAREST MULTIPLE CAN OVERSHOOT THE LIMIT THAT PRODUCED IT. A room at
    6,719 with a 30% cap may go to 4,703.3; rounded to the nearest ten that
    is 4,700, which is three rupees past the cap -- and where the floor is
    the same 30%, three rupees is the difference between a move and a
    refusal. The rate was held for being "below the floor of 4,703" while
    showing 4,700, which reads as arithmetic nobody can argue with and is
    really just a rounding artefact.

    So a capped move rounds back towards today's price. It gives up at most
    ``step`` rupees of the move and can never breach the bound it was
    measured against.
    """
    if step <= 1:
        return amount.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    rounding = ROUND_CEILING if amount < toward else ROUND_FLOOR
    return (amount / step).quantize(Decimal("1"), rounding=rounding) * step


def guard(our: Decimal, wanted: Decimal, rule: Rule) -> tuple[Decimal, str | None, str | None]:
    """Apply the percentage limits. Returns ``(target, held_reason, capped_note)``.

    The step cap moves the number; the floor and ceiling hold it. A number
    that is capped AND then found outside the bounds is held, because the
    bounds are the outer wall and the step is only how fast one may walk
    towards it. These are the limits on the GUEST price; the per-room
    rupee bounds are on the RMS rate and are checked by :func:`rms_bounds`
    once that number is known.
    """
    target = wanted
    capped = None
    step = our * rule.max_step_pct / 100
    if target > our + step:
        target = _round_within(our + step, rule.round_to, our)
        capped = f"capped at +{_pct(rule.max_step_pct)}% per step (wanted {wanted:,.0f})"
    elif target < our - step:
        target = _round_within(our - step, rule.round_to, our)
        capped = f"capped at -{_pct(rule.max_step_pct)}% per step (wanted {wanted:,.0f})"

    low = our * (1 - rule.floor_pct / 100)
    high = our * (1 + rule.ceiling_pct / 100)
    if target < low:
        return target, f"below the floor of {low:,.0f}", capped
    if target > high:
        return target, f"above the ceiling of {high:,.0f}", capped
    return target, None, capped


def _night(rows, own_hotel_id: int, with_tax: bool = False, meal_plan: str | None = None,
           previous: Mapping[str, Decimal] | None = None):
    """One night's rows, sorted into ours and theirs.

    Returns ``(ours, theirs, sold_out)``: ours is ``room_type_id -> [(series,
    room_name, shown)]``; theirs is ``tier -> hotel_id -> [Competitor]``;
    sold_out is ``tier -> {hotel_id: name}`` for hotels that list the tier
    and have none of it on sale.

    A SOLD-OUT HOTEL STAYS IN THE MARKET, at the last price it showed for
    the night. Dropping it would make a busy night look cheap: when the
    dearest hotel of a tier sells out, the median of the rest FALLS, and a
    rule reading that median cuts on exactly the night it should hold (on
    18 Sep, Thanga Kottai's Deluxe at 8,995 sold out and the median went
    from 3,100 to 2,800). Its price is kept, marked ``sold_out``, and the
    sell-out is counted separately as demand.

    ``previous`` is :attr:`Benchmark.previous`: a competitor offer found in
    it is read at the lower of its latest price and that one.
    """
    ours: dict[int, list] = {}
    theirs: dict[str, dict[int, list[Competitor]]] = {}
    last_known: dict[str, dict[int, list[Competitor]]] = {}
    listed: dict[str, dict[int, str]] = {}

    for series, hotel, room_name in rows:
        # BOTH SIDES ON ONE BOARD. Dropped here rather than after the entry
        # price is chosen, because the cheapest rate of a room is usually the
        # room-only one and picking it first would mean the filter never saw
        # the breakfast rate it was asked for.
        #
        # A rate whose board could not be read is dropped too. It is not
        # evidence of being the board wanted, and letting it through is how a
        # room-only rate gets compared against a rival's breakfast one.
        if meal_plan is not None and series.meal_plan != meal_plan:
            continue
        shown = displayed_price(series, with_tax)
        if hotel.id == own_hotel_id:
            ours.setdefault(series.room_type_id, []).append((series, room_name, shown))
            continue
        tier = classify(room_name)
        listed.setdefault(tier, {})[hotel.id] = hotel.name
        if shown.amount is None:
            continue
        before = previous.get(series.offer_key) if previous else None
        if before is not None and before < shown.amount:
            shown = replace(shown, amount=before)
        read_at = getattr(series, "last_checked_at", None)
        if not series.is_available:
            last_known.setdefault(tier, {}).setdefault(hotel.id, []).append(
                Competitor(hotel=hotel.name, room=room_name, price=shown.amount, note=shown.note,
                           sold_out=True, source_id=series.source_id, read_at=read_at)
            )
            continue
        theirs.setdefault(tier, {}).setdefault(hotel.id, []).append(
            Competitor(hotel=hotel.name, room=room_name, price=shown.amount, note=shown.note,
                       source_id=series.source_id, read_at=read_at)
        )
    sold_out = {
        tier: {hid: name for hid, name in hotels.items() if hid not in theirs.get(tier, {})}
        for tier, hotels in listed.items()
    }
    for tier, hotels in sold_out.items():
        for hid in hotels:
            if hid in last_known.get(tier, {}):
                theirs.setdefault(tier, {})[hid] = last_known[tier][hid]
    return ours, theirs, sold_out


def _our_entry(entries) -> tuple[Decimal | None, str | None, int | None]:
    """Our entry price for the room, the tax marker, and the site it came from.

    The source travels with it because :class:`Benchmark` compares like for
    like: the competitor's price on the SAME site as ours, not their cheapest
    across every site they are listed on.
    """
    on_sale = [(s, n, p) for s, n, p in entries if s.is_available and p.amount is not None]
    price = min((p.amount for _, _, p in on_sale), default=None)
    note = next((p.note for _, _, p in on_sale if p.amount == price), None)
    source_id = next((s.source_id for s, _, p in on_sale if p.amount == price), None)
    return price, note, source_id


def _entry_prices(theirs_in_tier: dict[int, list[Competitor]]) -> tuple[Competitor, ...]:
    """Each hotel's entry price for the tier: its cheapest room of it on sale."""
    return tuple(sorted((min(rooms, key=lambda c: c.price) for rooms in theirs_in_tier.values()),
                        key=lambda c: c.price))


def usual_gaps(rows, *, own_hotel_id: int, min_competitors: int = 2) -> dict[int, tuple[Decimal, int]]:
    """Where each of our rooms usually sits against the median: ``room -> (gap, nights)``.

    ``rows`` are the matrix query's ``(series, hotel, room_name)`` over past
    nights (one-night stays), any number of nights mixed; they are grouped
    by ``series.check_in`` here. For every night with our price on sale and
    at least ``min_competitors`` in the tier, the ratio of our price to the
    median; the gap is the median of those ratios, so one odd night does not
    move it. Rooms with fewer than :data:`MIN_HISTORY_NIGHTS` such nights
    are left out.
    """
    by_night: dict[object, list] = {}
    for row in rows:
        by_night.setdefault(row[0].check_in, []).append(row)

    ratios: dict[int, list[Decimal]] = {}
    for night_rows in by_night.values():
        ours, theirs, _ = _night(night_rows, own_hotel_id)
        for room_type_id, entries in ours.items():
            tier = classify(entries[0][1])
            if tier == OTHER:
                continue
            our_price, _, _ = _our_entry(entries)
            competitors = _entry_prices(theirs.get(tier, {}))
            if our_price is None or len(competitors) < min_competitors:
                continue
            market = market_figure([c.price for c in competitors])
            if market:
                ratios.setdefault(room_type_id, []).append(our_price / market)

    return {
        room_type_id: (Decimal(median(values)).quantize(Decimal("0.0001")), len(values))
        for room_type_id, values in ratios.items()
        if len(values) >= MIN_HISTORY_NIGHTS
    }


def _benchmark_entry(theirs_in_tier: dict[int, list[Competitor]], hotel_id: int,
                     source_id: int | None) -> Competitor | None:
    """The benchmark's cheapest BOOKABLE room of the tier ON OUR SITE, or nothing.

    THE SITE MATTERS HERE AND NOWHERE ELSE. Sterling is tracked twice --
    Booking.com and its own booking engine -- and on one night those read
    2,931 and 2,460 for the same room. To the median that is a competitor
    priced somewhere around 2,700 and either figure would do. To a rule that
    sets our rate a fixed sum under theirs it is the entire input, and taking
    whichever happens to be cheaper prices our Booking.com room against their
    direct-booking discount. So the comparison is pinned to the site our own
    price came from, and a night that site did not report theirs produces no
    proposal rather than a cross-site one.

    Sold-out rooms are excluded, which is a departure from the median: that
    deliberately keeps a full hotel in at its last price so a busy night does
    not read as a cheap one. Here it would be the whole input, and the rate
    we wrote would sit under a price that has stopped existing.
    """
    return _cheapest_of(theirs_in_tier.get(hotel_id) or [], source_id)


def _cheapest_of(rooms: list[Competitor], source_id: int | None) -> Competitor | None:
    on_sale = [c for c in rooms
               if not c.sold_out and (source_id is None or c.source_id == source_id)]
    if not on_sale:
        return None
    return min(on_sale, key=lambda c: c.price)


def _fallback_rate(rows, own_hotel_id: int, room_type_id: int,
                   with_tax: bool) -> tuple[Decimal | None, str | None, str | None]:
    """Our cheapest bookable rate for one room, on whatever board sells it.

    Only for rooms the chosen board does not reach. It is deliberately NOT
    fed to the comparison -- a room-only rate set against a rival's
    breakfast one is the mistake this whole board business exists to stop.
    It is the ratio a typed price needs, and the label that says which rate
    is on screen.
    """
    best: tuple[Decimal | None, str | None, str | None] = (None, None, None)
    for series, hotel, _name in rows:
        if hotel.id != own_hotel_id or series.room_type_id != room_type_id:
            continue
        if not series.is_available:
            continue
        shown = displayed_price(series, with_tax)
        if shown.amount is None:
            continue
        if best[0] is None or shown.amount < best[0]:
            best = (shown.amount, shown.note, series.meal_plan)
    return best


def _benchmark_room(theirs: dict, hotel_id: int, source_id: int | None,
                    room_name: str) -> Competitor | None:
    """The benchmark's NAMED room, on our site, bookable tonight.

    Matched through ``normalize_room_name`` rather than on the string, for
    the same reason the alias table is: the owner picks the name off a list
    that came from the site, and the site then writes "Classic room" one
    week and "Classic Room" the next. Token order is normalised away too, so
    a rename to "Mountain View Classic" still finds it.

    Searched across every tier, because the tier is exactly what this
    pairing exists to overrule -- their "Classic room" and our "Deluxe
    Double Room" are competitors whatever the classifier makes of the two
    names.

    ``None`` when that room is not on sale tonight, on our site, on the
    chosen board. The caller holds the proposal and says so; it does not
    slide across to whichever other room of theirs happens to be cheapest,
    because the owner named this one.
    """
    key = normalize_room_name(room_name)
    if not key:
        return None
    rooms = [c for by_hotel in theirs.values()
             for c in (by_hotel.get(hotel_id) or [])
             if normalize_room_name(c.room) == key]
    return _cheapest_of(rooms, source_id)


def _elsewhere(theirs: dict, hotel_id: int, our_source: int | None, room_name: str,
               now: datetime, max_age: timedelta) -> Competitor | None:
    """The followed hotel's NAMED room on ANOTHER site, bookable and read lately.

    The owner's rule for a followed room that is not on sale on our site
    (7 Dec 2026): follow the same room where it still is. Since 2 Dec
    Ananthyam takes no bookings on Booking.com and shows sold out on Agoda,
    so every room following it there was held, every night, while Goibibo
    went on selling the very rooms they are paired with.

    The same room and nothing else -- the owner named it, and sliding to
    whichever other room is cheapest is the guess :func:`_benchmark_room`
    refuses. Only a reading at most ``max_age`` old: the lane's stale guard
    checks the lane's own site, so a price from another site has to answer
    for its own age here, or a two-day-old Goibibo figure would be followed
    as tonight's. The cheapest such reading when several sites have one.
    """
    key = normalize_room_name(room_name)
    if not key:
        return None
    rooms = [c for by_hotel in theirs.values()
             for c in (by_hotel.get(hotel_id) or [])
             if normalize_room_name(c.room) == key and not c.sold_out
             and c.source_id is not None and c.source_id != our_source
             and c.read_at is not None and now - c.read_at <= max_age]
    return min(rooms, key=lambda c: c.price, default=None)


#: How far back a sold-out lift looks for the followed room's last on-sale
#: price. Past this the price is too old to say what they charge.
LAST_SOLD_NIGHTS = 14


def _sold_out_lift(nights: dict, boards: list, benchmark: "Benchmark", hotel_id: int,
                   room_name: str, now: datetime) -> tuple[Competitor, str | None, str] | None:
    """``(anchor, its board, where it was seen full)`` when the followed room is sold out.

    The owner's rule for a followed hotel that sells the room nowhere (7 Dec
    2026): that is a full night, so lift -- by ``Rule.sold_out_pct`` -- off
    THEIR last price for the room, less the gap. Ananthyam showed sold out
    on Goibibo and took no bookings on Booking.com or Agoda, and the three
    rooms following it sat held at whatever rate they had.

    ANCHORED ON THEIR PRICE, NEVER OURS. A lift taken off our own rate is
    a ratchet: each run would find the rate it wrote and add the lift again,
    night after night while they stay full, which is exactly how stale
    Goibibo readings walked RMS to 23k in November. Their last price does
    not move while they are full, so neither does the target.

    Only on EVIDENCE of a sell-out, read in the last :data:`STALE_AFTER`:
    the named room shown unavailable tonight, or a check of the hotel that
    said it is full (:attr:`Benchmark.full`). A room merely missing from
    the page is not sold out -- it may be renamed, or the read may be bad.
    The anchor is tonight's last shown price of the room when the site kept
    it on the page, else its last on-sale price within
    :data:`LAST_SOLD_NIGHTS` (:attr:`Benchmark.last_sold`). Neither: ``None``,
    and the room is held as before.
    """
    key = normalize_room_name(room_name)
    if not key:
        return None
    for board in boards:
        shown_full = [c for by_hotel in nights[board][1].values()
                      for c in (by_hotel.get(hotel_id) or [])
                      if normalize_room_name(c.room) == key and c.sold_out
                      and c.read_at is not None and now - c.read_at <= STALE_AFTER]
        site = benchmark.full.get(hotel_id)
        if not shown_full and site is None:
            continue
        anchor = (min(shown_full, key=lambda c: c.price) if shown_full
                  else benchmark.last_sold.get((hotel_id, key, board)))
        if anchor is None:
            continue
        where = "the room shows sold out" if shown_full else f"full on {site}"
        return anchor, board, where
    return None


def usual_gaps_against(rows, *, own_hotel_id: int,
                       benchmark_hotel_id: int) -> dict[int, tuple[Decimal, int]]:
    """Where each of our rooms usually sits against ONE named hotel.

    The same measurement :func:`usual_gaps` makes, with the market narrowed
    to a single competitor: the median of one price is that price, so the
    ratio it produces is our price over theirs, night by night.

    ``min_competitors=1`` here is not the guard being waived. That guard
    exists to refuse a market of one hotel that nobody chose; this is a
    market of one hotel the owner chose on purpose, and refusing it would
    mean the setting could be set and never take effect.
    :data:`MIN_HISTORY_NIGHTS` still applies, so a benchmark added this week
    has no gap yet and says so rather than inventing one.

    NOT INTERCHANGEABLE WITH :func:`usual_gaps`. Our premium over a budget
    chain and our premium over the median are different numbers for the same
    room, and only the advisor's prompt reads this one -- the rule's
    arithmetic keeps using the median's.
    """
    return usual_gaps(
        [row for row in rows if row[1].id in (own_hotel_id, benchmark_hotel_id)],
        own_hotel_id=own_hotel_id,
        min_competitors=1,
    )


def benchmark_history(rows, *, own_hotel_id: int, benchmark_hotel_id: int, tier: str,
                      nights: int = 8) -> tuple[tuple[date, Decimal], ...]:
    """One hotel's entry price for one tier, night by night, oldest first.

    With a single competitor, its LEVEL is already accounted for by the
    usual gap, so what is left to reason from is its MOVEMENT -- which the
    advisor cannot see in one night's figure. The last ``nights`` nights of
    it, taken from the history rows the caller already loaded.

    A NIGHT IT WAS FULL IS A GAP IN THE LINE, not a repeated price.
    :func:`_night` deliberately keeps a sold-out hotel in the market at the
    last figure it showed, which is right for a median and wrong here: in a
    series of one hotel, that stale number reads as "they held their price"
    on precisely the night they had nothing to sell. Dropped, so a gap in
    the dates is visible as a gap. That the benchmark is full TONIGHT is
    said in the prompt's notes instead, where it is a fact and not a price.
    """
    by_night: dict[date, list] = {}
    for row in rows:
        by_night.setdefault(row[0].check_in, []).append(row)

    out: list[tuple[date, Decimal]] = []
    for night in sorted(by_night):
        _ours, theirs, _sold_out = _night(by_night[night], own_hotel_id)
        entries = [
            c for c in _entry_prices({
                hid: rooms for hid, rooms in theirs.get(tier, {}).items()
                if hid == benchmark_hotel_id
            })
            if not c.sold_out
        ]
        if entries:
            out.append((night, entries[0].price))
    return tuple(out[-nights:])


def propose(rows, *, own_hotel_id: int, rule: Rule,
            room_type_ids: set[int] | None = None,
            usual: dict[int, tuple[Decimal, int]] | None = None,
            night: date | None = None,
            benchmark: Benchmark | None = None,
            moved_today: set[int] | frozenset[int] = frozenset(),
            now: datetime | None = None) -> list[Proposal]:
    """Rows from the matrix query in, one proposal per room of the owner's out.

    ``rows`` are ``(series, hotel, room_name)`` for one night and occupancy,
    every hotel of the account. ``room_type_ids`` restricts which of the
    owner's rooms get a proposal (the mapped ones). ``usual`` is
    :func:`usual_gaps` over the nights before; ``None`` means "no history
    was looked up" and aims at the median itself (gap 1), which only a test
    wants -- a room missing from a dict that WAS passed is held. ``night``
    is the date, for the weekend lift. ``moved_today`` is the rooms already
    written for this night, held until the next. ``now`` lets a paired room
    whose followed room is not on sale on our site follow that room on
    another site (:func:`_elsewhere`); without it such a room is held.

    ``benchmark`` REPLACES all of that for the rooms it can reach. See
    :class:`Benchmark`: the target is that one hotel's entry price for the
    tier, less a fixed number of rupees, and nothing else touches it --
    not the median, not the usual gap, not the weekend or sold-out lift,
    not ``position_pct``, and not ``min_competitors``.

    Each of those is skipped for the same reason rather than as a
    shortcut. The owner's rule names an exact figure, and every one of
    them would move the rate off it: a lift of 10% on a night the other
    hotels are full does not make their gap 100 rupees any more, and
    ``min_competitors`` exists to refuse a market of one hotel that nobody
    chose -- this is a market of one hotel chosen on purpose.

    What still applies is every LIMIT: the step cap, the floor, the
    ceiling, the rounding, and one move per room per night. Those are not
    part of the pricing idea, they are the guard rail around a number
    arriving from outside, and an unbookable benchmark reading is exactly
    what they are for.
    """
    # ONE basis for the whole run. The benchmark decides it, because the
    # benchmark is the only rule here with an opinion: the median compares
    # like with like whichever basis it is on, and this one has a fixed
    # rupee gap that means different things on each.
    with_tax = bool(benchmark and benchmark.with_tax)
    board = benchmark.meal_plan if benchmark else None
    spare_board = benchmark.fallback_board if benchmark else None

    # ONE READING PER BOARD, and each of our rooms takes the first that sells
    # it. The benchmark's side does not move: it is always read on ``board``.
    previous = benchmark.previous if benchmark else None
    nights = {board: _night(rows, own_hotel_id, with_tax=with_tax, meal_plan=board,
                            previous=previous)}
    if board and spare_board and spare_board != board:
        nights[spare_board] = _night(rows, own_hotel_id, with_tax=with_tax,
                                     meal_plan=spare_board, previous=previous)
    room_boards = benchmark.room_boards if benchmark else {}
    for a_board in dict.fromkeys(room_boards.values()):
        if a_board not in nights:
            nights[a_board] = _night(rows, own_hotel_id, with_tax=with_tax,
                                     meal_plan=a_board, previous=previous)

    order: dict[int, str | None] = {}
    # A room with a board of its own is read on it, and only on it: falling
    # back to the lane's board would compare it on two different boards.
    for room_type_id, a_board in room_boards.items():
        if room_type_id in nights[a_board][0]:
            order[room_type_id] = a_board
    # Otherwise the first board it is ON SALE on, then the first it is listed
    # on: a breakfast rate that sold out tonight while room-only is still
    # bookable is a room without breakfast tonight, not a room with no price.
    for on_sale_only in (True, False):
        for a_board in nights:
            for room_type_id, entries in nights[a_board][0].items():
                if room_type_id in room_boards or room_type_id in order:
                    continue
                if on_sale_only and _our_entry(entries)[0] is None:
                    continue
                order[room_type_id] = a_board

    proposals = []
    for room_type_id, used_board in order.items():
        if room_type_ids is not None and room_type_id not in room_type_ids:
            continue
        ours, theirs, sold_out = nights[used_board]
        entries = ours[room_type_id]
        room_name = entries[0][1]
        tier = classify(room_name)
        our_price, our_note, our_source = _our_entry(entries)
        competitors = _entry_prices(theirs.get(tier, {}))
        gone = tuple(sorted(sold_out.get(tier, {}).values()))

        base = dict(
            room_type_id=room_type_id, room_name=room_name, tier=tier,
            tier_label=label_for(tier), our_price=our_price, our_note=our_note,
            competitors=competitors, sold_out=gone, board=used_board, with_tax=with_tax,
        )
        if benchmark is not None and room_type_id in benchmark.copies_main:
            proposals.append(Proposal(**base, market=None, target=None,
                                      held=copies_main_reason(benchmark.main_channel)))
            continue
        if tier == OTHER:
            proposals.append(Proposal(**base, market=None, target=None,
                                      held="the room's name states no tier, so it has no market"))
            continue
        if our_price is None:
            proposals.append(Proposal(
                **base, market=None, target=None,
                held="no price of ours on sale tonight to move from",
                their_side=their_side(rows, own_hotel_id, benchmark, room_type_id, room_name,
                                      entries[0][0].source_id),
            ))
            continue

        # PRICED OFF ONE HOTEL. Before the min_competitors gate on purpose:
        # that gate counts a market the owner did not choose, and would
        # refuse this one for having exactly the single hotel it is meant
        # to have.
        if benchmark is not None:
            # PAIRED ROOMS PRICE ALONE. A room nobody paired is left to
            # whoever sets it by hand rather than quietly given a rate from
            # a comparison the owner never chose.
            their_room = None
            hotel_id, hotel = benchmark.followed(room_type_id)
            if benchmark.room_pairs:
                their_room = benchmark.room_pairs.get(room_type_id)
                if their_room is None:
                    proposals.append(Proposal(
                        **base, market=None, target=None, benchmark=hotel,
                        held=f"not paired with a room of {hotel}'s",
                        their_side=TheirSide(hotel=hotel, room=None),
                    ))
                    continue

            # EACH SIDE ON BREAKFAST IF IT HAS IT, ROOM-ONLY IF IT DOES NOT,
            # and compared as they are (the owner's rule, 12 Nov 2026):
            #
            #   both sell breakfast     -> breakfast against breakfast
            #   neither does            -> room-only against room-only
            #   only one of the two does -> that one's breakfast against
            #                               the other's room-only
            #
            # Our side already took the first board it sells (``order``).
            # Theirs does the same here: the pinned board first, then the
            # fallback. It used to stay on the pinned board and hold the
            # room when that was gone, which left Standard Double unpriced
            # on every night Sterling's Mountain View had no breakfast rate.
            #
            # A room with a board of its own (``room_boards``) is the owner
            # saying "compare THIS room on THAT board", so it does not drop.
            def _their(on_board):
                rates = nights[on_board][1]
                return (_benchmark_room(rates, hotel_id, our_source, their_room)
                        if their_room is not None
                        else _benchmark_entry(rates.get(tier, {}), hotel_id, our_source))

            their_board = room_boards.get(room_type_id, board)
            entry = _their(their_board)
            tried_both = False
            if (entry is None and room_type_id not in room_boards
                    and spare_board and spare_board != their_board and spare_board in nights):
                tried_both = True
                entry = _their(spare_board)
                if entry is not None:
                    their_board = spare_board
            # NOT ON SALE HERE: THE SAME ROOM WHERE IT STILL IS (owner, 7 Dec
            # 2026). Boards in the same order as above, so a room compared on
            # breakfast still is when the breakfast rate exists elsewhere.
            their_site = None
            boards_to_try = [their_board]
            if (room_type_id not in room_boards and spare_board
                    and spare_board != their_board and spare_board in nights):
                boards_to_try.append(spare_board)
            if entry is None and their_room is not None and now is not None:
                for a_board in boards_to_try:
                    entry = _elsewhere(nights[a_board][1], hotel_id, our_source, their_room,
                                       now, STALE_AFTER)
                    if entry is not None:
                        their_board, their_site = a_board, entry.source_id
                        break
            # SOLD OUT EVERYWHERE: LIFT, ANCHORED ON THEIR LAST PRICE (owner,
            # 7 Dec 2026). See :func:`_sold_out_lift`.
            lift = (_sold_out_lift(nights, boards_to_try, benchmark, hotel_id, their_room, now)
                    if entry is None and their_room is not None and now is not None
                    and rule.sold_out_pct else None)
            if lift is not None:
                anchor, anchor_board, where = lift
                pct = rule.sold_out_pct
                wanted = ((anchor.price - benchmark.undercut) * (1 + pct / 100)).quantize(Decimal("0.01"))
                target, held, capped = guard(our_price, wanted, rule)
                proposals.append(Proposal(
                    **{**base, "sold_out": (hotel,)}, market=anchor.price, target=target,
                    held=held, capped=capped, wanted=wanted, benchmark=hotel,
                    benchmark_entry=anchor, exact=True, demand_pct=pct,
                    demand_note=(f"{hotel} is sold out tonight ({where}): their last "
                                 f"\"{their_room}\" price, less the gap, +{_pct(pct)}%"),
                    their_board=anchor_board if anchor_board != board else None,
                    their_site_id=(anchor.source_id if anchor.source_id != our_source else None),
                ))
                continue
            if entry is None:
                # Deliberately one reason and not two. "No room of that tier"
                # and "no room of that tier on the site we are priced on" are
                # different facts, but the answer to both is the same and the
                # owner reads the sentence, not the branch.
                #
                # Said as the owner would say it. "Sterling has no 'Mountain
                # View Classic Room' on sale" read as a pairing gone wrong;
                # what it means is that their room is not bookable tonight
                # -- usually sold out, since sites drop a full room from the
                # list -- and so nothing moves. Not "sold out" outright: the
                # same room on sale without breakfast lands here too.
                on_board = ("" if tried_both
                            else f" {their_board.lower()}" if (their_board or "").lower() == "room only"
                            else f" with {their_board.lower()}" if their_board else "")
                gone = (f"{hotel}'s \"{their_room}\" is not on sale tonight{on_board}"
                        if their_room else
                        f"{hotel} has no {label_for(tier)} room on sale tonight{on_board}")
                nowhere = (", nor on any other site read in the last two hours"
                           if their_room is not None and now is not None else "")
                proposals.append(Proposal(
                    **base, market=None, target=None, benchmark=hotel,
                    held=f"{gone} on the site our own price comes from{nowhere}, so there is "
                         f"nothing to follow: the rate stays as it is",
                ))
                continue
            # NOT rounded to ``round_to``. That setting exists because the
            # median rule's aim is approximate anyway and a rate reads better
            # as 5,720 than 5,718. Here the gap IS the instruction -- "a
            # hundred less than Sterling" -- and rounding a 2,936 benchmark
            # to the nearest ten makes it ninety-six less, which is not what
            # anybody set. The limits below still round what they change.
            # ONE OF THEM DID NOT PUBLISH ITS TAX. ``displayed_price`` then
            # falls back to the component it does have and marks it, which
            # is right for a matrix cell and wrong for this: subtracting a
            # hundred from an all-in price to set a pre-tax one is a gap of
            # several hundred wearing the number the owner typed. The marker
            # is the only warning there is, so it stops the proposal.
            if benchmark.with_tax and (entry.note or our_note):
                whose = hotel if entry.note else "our own listing"
                proposals.append(Proposal(
                    **base, market=entry.price, target=None, benchmark=hotel,
                    benchmark_entry=entry,
                    held=f"{whose} did not publish its tax tonight, so the two prices "
                         f"are not on the same footing to take {benchmark.undercut:,.0f} off",
                ))
                continue

            wanted = entry.price - benchmark.undercut
            target, held, capped = guard(our_price, wanted, rule)
            # NO ONCE-A-NIGHT LOCK ON A FOLLOW, and the difference is not a
            # relaxation of the same idea.
            #
            # Under the median rule the lock earns its place: the target is an
            # AIM at a figure that wobbles, so a room allowed to chase it all
            # evening would walk on noise. A benchmark is an INSTRUCTION about
            # one named hotel -- "a hundred under Sterling" -- and if Sterling
            # moves at four o'clock, a rule that answers "tomorrow" is simply
            # not the rule the owner set. Holding here left us sitting five
            # hundred rupees off their price for the rest of the day.
            #
            # What still stops a runaway is everything that was ever really
            # stopping one: the step cap bounds any single move, the floor and
            # ceiling hold a number outside them, the room's own RMS floor and
            # ceiling are checked after the conversion, and a rate that comes
            # out equal to the cell's is recorded unchanged rather than
            # written. A second run half an hour later therefore does nothing
            # at all unless THEIR price actually moved.
            proposals.append(Proposal(**base, market=entry.price, target=target, held=held,
                                      capped=capped, wanted=wanted, benchmark=hotel,
                                      benchmark_entry=entry, exact=True,
                                      their_board=their_board if their_board != board else None,
                                      their_site_id=their_site))
            continue

        if len(competitors) < rule.min_competitors:
            proposals.append(Proposal(**base, market=None, target=None,
                                      held=f"only {len(competitors)} competitor(s) price this tier; "
                                           f"the rule needs {rule.min_competitors}"))
            continue

        market = market_figure([c.price for c in competitors])
        if usual is None:
            gap = Decimal("1")
        elif room_type_id in usual:
            gap = usual[room_type_id][0]
        else:
            proposals.append(Proposal(**base, market=market, target=None,
                                      held=f"fewer than {MIN_HISTORY_NIGHTS} nights of history, "
                                           f"so there is no usual gap to keep"))
            continue
        lift, why = demand(night, len(gone), len({c.hotel for c in competitors} | set(gone)), rule)
        wanted = aim(market, rule, gap=gap, demand_pct=lift)
        target, held, capped = guard(our_price, wanted, rule)
        if held is None and room_type_id in moved_today:
            held = "already moved once tonight; the next move is tomorrow"
        proposals.append(Proposal(**base, market=market, target=target, held=held, capped=capped,
                                  wanted=wanted, usual_gap=gap if usual is not None else None,
                                  demand_pct=lift, demand_note=why))

    # OUR ROOMS THAT HAVE NO RATE ON THE CHOSEN BOARD. They never reach the
    # loop above, because the board filter drops their rows before the rooms
    # are grouped -- so without this they do not appear on the page at all.
    #
    # A room that is simply absent is the one outcome this system refuses
    # everywhere else: the comparison page keeps a category nobody prices so
    # that "nobody sells this" stays visible, and a sold-out room keeps its
    # row. A rate the owner cannot see is a rate the owner cannot fix, and
    # "Booking.com sells this one room-only" is exactly the fact they need in
    # order to go and add a breakfast rate to it.
    if benchmark is not None and board:
        priced = {p.room_type_id for p in proposals}
        theirs_named = benchmark.room_pairs.get if benchmark.room_pairs else lambda _: None
        for series, hotel, room_name in rows:
            room_type_id = series.room_type_id
            if hotel.id != own_hotel_id or room_type_id in priced:
                continue
            if room_type_ids is not None and room_type_id not in room_type_ids:
                continue
            priced.add(room_type_id)
            tier = classify(room_name)
            paired = theirs_named(room_type_id)
            # ITS CHEAPEST RATE ON WHATEVER BOARD IT DOES SELL. The rule will
            # not price this room -- there is nothing on the chosen board to
            # compare -- but the owner still wants to type a figure at it,
            # and a typed guest price is only convertible to an RMS rate
            # while there is a price of ours to take the ratio from. Carried
            # with the board it belongs to, so the RMS row written is the one
            # that actually sells it.
            fallback = _fallback_rate(rows, own_hotel_id, room_type_id, with_tax)
            proposals.append(Proposal(
                room_type_id=room_type_id, room_name=room_name, tier=tier,
                tier_label=label_for(tier),
                our_price=fallback[0], our_note=fallback[1], board=fallback[2],
                competitors=(), sold_out=(), market=None, target=None, with_tax=with_tax,
                benchmark=benchmark.followed(room_type_id)[1] if paired else None,
                held=f"we sell this room on neither {board.lower()} nor "
                     f"{(spare_board or '').lower() or 'any other board'} tonight"
                     + (f", so there is nothing to compare with {benchmark.followed(room_type_id)[1]}'s "
                        f'"{paired}"' if paired else "")
                     + (f" (showing our {fallback[2].lower()} rate)" if fallback[2] else ""),
            ))

    # THE PAIRED ROOMS FIRST. They are the ones the rule has something to
    # say about, and the owner opens this page to act on them; the rest are
    # there to be typed at. Within each group the old order is kept.
    pairs = benchmark.room_pairs if benchmark else {}
    proposals.sort(key=lambda p: (0 if p.room_type_id in pairs else 1,
                                  p.tier_label, p.room_name))
    return proposals


def copies_main_reason(main_channel: str | None) -> str:
    """Why a room that copies the main channel's price is not written here."""
    main = main_channel or "the main website"
    return (f"this website shows the {main} price for this room (RMS gives it the {main} "
            f"rows), so the {main} rule above moves it; nothing is written to this row")


@dataclass(frozen=True)
class TheirSide:
    """The room a held row of ours follows, for the page: see :func:`their_side`."""
    hotel: str
    #: Their room's name: the pair's, or the tier match's when the lane pairs
    #: nothing. ``None`` when the lane pairs rooms and not this one.
    room: str | None
    #: Their price tonight on our site, or ``None`` when they show none.
    entry: Competitor | None = None
    board: str | None = None


def their_side(rows, own_hotel_id: int, benchmark: "Benchmark | None", room_type_id: int,
               room_name: str, source_id: int | None) -> TheirSide | None:
    """Who one room of ours follows and what they ask tonight, for a held row.

    The same pairing and the same lookups as :func:`propose` (the pair, else
    the tier; the lane's board, then its fallback; on our site only), so the
    page names the room the rule WOULD compare with once ours is on sale.
    Display only: nothing is proposed from it.
    """
    if benchmark is None or room_type_id in benchmark.copies_main:
        return None
    hotel_id, hotel = benchmark.followed(room_type_id)
    their_room = benchmark.room_pairs.get(room_type_id) if benchmark.room_pairs else None
    if benchmark.room_pairs and their_room is None:
        return TheirSide(hotel=hotel, room=None)
    boards = [benchmark.room_boards.get(room_type_id, benchmark.meal_plan)]
    if (room_type_id not in benchmark.room_boards and benchmark.fallback_board
            and benchmark.fallback_board not in boards):
        boards.append(benchmark.fallback_board)
    tier = classify(room_name)
    for board in boards:
        theirs = _night(rows, own_hotel_id, with_tax=benchmark.with_tax, meal_plan=board,
                        previous=benchmark.previous)[1]
        entry = (_benchmark_room(theirs, hotel_id, source_id, their_room) if their_room
                 else _benchmark_entry(theirs.get(tier, {}), hotel_id, source_id))
        if entry is not None:
            return TheirSide(hotel=hotel, room=their_room or entry.room, entry=entry, board=board)
    return TheirSide(hotel=hotel, room=their_room)


def with_unread_rooms(proposals: list[Proposal], rooms: Mapping[int, str],
                      site: str | None = None,
                      copies_main: frozenset[int] | set[int] = frozenset(),
                      main_channel: str | None = None, *,
                      rows=(), own_hotel_id: int | None = None,
                      benchmark: "Benchmark | None" = None,
                      source_id: int | None = None) -> list[Proposal]:
    """``proposals`` plus a held row for each of ``rooms`` that has none.

    propose() only sees rooms the site showed tonight, so a mapped room the
    site did not show (sold out, or listed under another name) used to
    vanish from its section. Goibibo listing three of five mapped rooms read
    as the repricer having forgotten two. ``rooms`` is the mapped, enabled
    rooms by id; the page shows them all, held with the reason.

    Shown, never written: a held proposal is skipped by the run, and the
    worker does not call this.

    Given tonight's ``rows`` and the lane's ``benchmark`` and ``source_id``,
    each held row also carries who the room follows and their price
    (:func:`their_side`), so a sold-out room of ours still shows its pair.
    """
    have = {p.room_type_id for p in proposals}
    where = f" on {site}" if site else ""
    extra = []
    for room_type_id, name in rooms.items():
        if room_type_id in have:
            continue
        tier = classify(name)
        extra.append(Proposal(
            room_type_id=room_type_id, room_name=name, tier=tier, tier_label=label_for(tier),
            our_price=None, our_note=None, competitors=(), market=None, target=None,
            held=(copies_main_reason(main_channel) if room_type_id in copies_main
                  else f"not on sale tonight{where}: the site showed no price for this room"),
            their_side=(their_side(rows, own_hotel_id, benchmark, room_type_id, name, source_id)
                        if own_hotel_id is not None and room_type_id not in copies_main else None),
        ))
    return proposals + sorted(extra, key=lambda p: (p.tier_label, p.room_name))


def override(proposal: Proposal, price: Decimal) -> Proposal:
    """The proposal with the owner's own guest price in place of the rule's.

    The owner typed the number, so the rule's step cap and percentage limits
    do not move or hold it -- they guard against a bad market reading, and
    this is not one. A hold the rule placed for lack of a market is lifted
    for the same reason. What stays is everything the number still has to
    pass on its way into RMS: a price of ours to take the ratio from, and
    the per-room rupee floor and ceiling (:func:`rms_bounds`), checked by
    the caller once the RMS rate is known.
    """
    if proposal.our_price is None:
        return replace(proposal, held="no price of ours on sale tonight to scale your price from")
    was = f"the rule proposed {proposal.target:,.0f}" if proposal.target is not None else "the rule had no proposal"
    return replace(proposal, target=price, held=None, capped=f"your price ({was})", exact=True)


def to_rms(target_guest: Decimal, our_guest: Decimal, current_rms: Decimal, *,
           round_to: int, exact: bool = False, with_tax: bool = False) -> Decimal:
    """The RMS rate that would make the channel show ``target_guest``.

    By the ratio the channel is applying today: RMS shows 7,500 where the
    site shows 5,610, so a target of 6,000 on the site is 6,000 × 7,500/5,610
    in RMS. Read both on the same morning, so the deal in force is the deal
    in the ratio.

    ``with_tax``: both guest prices include GST, and the ratio is taken on
    them BEFORE it. The tax is not proportional -- 5% up to a 7,500 tariff,
    18% above (see :func:`before_gst`) -- so scaling with-tax prices is right
    only while both stay in one slab. On 16 Oct they would not have: our
    5,623 (5%) was to follow Sterling's 9,511 (18%), and the with-tax ratio
    wrote 14,226 into RMS, which Booking.com shows at 10,576 -- a thousand
    over Sterling, not a hundred under. Before tax it is 12,659, shown 9,411.

    ``round_to`` IS COSMETIC AND THIS IS THE ONE PLACE IT CANNOT AFFORD TO BE.
    The setting exists because the median rule's aim is approximate anyway and
    a rate reads better as 5,720 than 5,718. But the ratio here is about 0.56,
    so ten rupees of tidiness on the RMS rate comes back out as six on the
    line the guest reads -- and where the target was an instruction rather
    than an aim, those six rupees are the instruction being disobeyed. A gap
    the owner set at a hundred under Sterling was applied as ninety-eight:
    5,216 became RMS 9,290 and came back out at 5,218. The target had already
    refused to round itself for exactly this reason (see :func:`propose`); it
    was rounded here instead, one step further down the pipe.

    So ``exact`` -- a benchmark follow, or a price the owner typed -- takes
    the whole rupee BELOW the ratio's answer. Never above: the gap the owner
    set is a promise about how far under the other hotel we sit, and landing
    a rupee further under keeps it where landing a rupee over breaks it.
    """
    if not our_guest:
        raise ValueError("our guest price is zero; no ratio to scale by")
    if with_tax:
        # The channel's deal is a ratio between PRE-TAX figures. Taken over
        # with-tax ones it holds only while both sit in the same GST slab.
        target_guest, our_guest = before_gst(target_guest), before_gst(our_guest)
    wanted = target_guest * current_rms / our_guest
    if exact:
        rate = wanted.quantize(Decimal("1"), rounding=ROUND_FLOOR)
    else:
        rate = _round_to(wanted, round_to)
    if with_tax and target_guest <= GST_SLAB_LIMIT:
        # Rounding UP must not carry the tariff over the slab: one rupee past
        # 7,500 is thirteen per cent more on the line the guest reads.
        most = (GST_SLAB_LIMIT * current_rms / our_guest).quantize(Decimal("1"), rounding=ROUND_FLOOR)
        if rate > most:
            rate = most if exact or round_to <= 1 else (most // round_to) * round_to
    return rate


def guest_sees(rms_rate: Decimal, our_guest: Decimal, current_rms: Decimal, *,
               with_tax: bool = False) -> Decimal:
    """The guest price ``rms_rate`` comes out at -- :func:`to_rms` run backwards.

    What the page shows under "guest will see", so it has to cross the GST
    slab the same way the channel does rather than scale a with-tax price.
    """
    if not current_rms:
        raise ValueError("the RMS rate is zero; no ratio to scale by")
    if not with_tax:
        return rms_rate * our_guest / current_rms
    pre_tax = rms_rate * before_gst(our_guest) / current_rms
    return pre_tax * (1 + gst_rate(pre_tax))


#: India's GST on a hotel night, by its pre-tax tariff: 5% up to 7,500 and
#: 18% above it. Booking.com applies it exactly so -- on 16 Oct our Deluxe
#: Double read 5,600 + 280 and its MAP 7,700 + 1,386; Sterling's Mountain View
#: 8,060 + 1,451.
GST_SLAB_LIMIT = Decimal("7500")
GST_LOW = Decimal("0.05")
GST_HIGH = Decimal("0.18")


def gst_rate(pre_tax: Decimal) -> Decimal:
    return GST_LOW if pre_tax <= GST_SLAB_LIMIT else GST_HIGH


def before_gst(guest: Decimal) -> Decimal:
    """The pre-tax tariff behind a with-tax guest price.

    THE SLAB LEAVES A GAP. 7,500 is 7,875 with tax and 7,501 is 8,851, so no
    tariff shows a guest anything in between. A target in the gap gets the
    top of the lower slab: the highest price at or under it that a guest can
    actually be shown, which keeps a follow under the hotel it follows.
    """
    if guest <= GST_SLAB_LIMIT * (1 + GST_LOW):
        return guest / (1 + GST_LOW)
    return max(guest / (1 + GST_HIGH), GST_SLAB_LIMIT)


def same_share(current: Decimal, before: Decimal, after: Decimal, *, round_to: int) -> Decimal:
    """Another channel's rate moved by the share the main channel's moved.

    Booking.com 8,500 -> 7,650 is -10%; a Goibibo 9,000 becomes 8,100. Each
    channel keeps the difference the owner set between them, in proportion.
    This is only the SUGGESTION the page fills in -- another channel is
    written only when the owner ticks it, and then with the number the box
    shows.
    """
    if not before:
        raise ValueError("the main channel's rate is zero; no share to move by")
    return _round_to(current * after / before, round_to)


def follow(proposed_ep: Decimal, current_ep: Decimal, current_plan: Decimal, *, round_to: int) -> Decimal:
    """A CP or MAP rate after the EP moved: the same supplement over the new EP.

    EXACTLY the same supplement, not rounded. The anchor is often written to
    the rupee (a benchmark follow is never rounded, see :func:`to_rms`), and
    rounding anchor + supplement then ate into the supplement the owner set:
    on 12 Nov 2026 the Villa's EP went to 12,093 and its CP to 13,590, a
    breakfast of 1,497 where RMS held 1,500. ``round_to`` is kept for the
    callers and ignored: an anchor that was rounded stays rounded anyway.
    """
    return proposed_ep + (current_plan - current_ep)


def settled(current: Decimal | None, proposed: Decimal | None, *, round_to: int) -> bool:
    """True when the proposal would not really move the price.

    ASK IT OF THE PRICES, NOT OF A REMEMBERED RATE. The page used to test
    the RMS cell against the proposed rate, and the cell is a MEMORY -- the
    last number this app wrote or read, not what the grid holds now. When
    the owner put tonight's rates back by hand, Booking.com returned to the
    price our last write had replaced, the remembered rate still said 5,082,
    and the row announced "no change needed, already 100 under Sterling"
    while sitting 2,950 ABOVE them.

    Our own guest price and theirs are both freshly fetched, and the gap
    between them is the whole of what the rule is about, so that is the
    comparison: are we already where the rule wants us? Nothing remembered
    takes part in it, so nothing stale can make it lie.

    (The RUN still compares the live cell against the rate it is about to
    write -- that reading is seconds old and is the right question there.)

    A FOLLOW THAT HAS CAUGHT UP HAS NOTHING TO SAY, and the page should say
    nothing rather than offer a price. Once we sit a hundred under them, the
    rule recomputes the same number every half hour: the box kept showing a
    "proposed price" identical to today's, at +0.0%, with a green "will
    apply" beside it -- three pieces of furniture for a decision nobody has
    to make. Worse, it invites the owner to press Apply and sign into RMS to
    write the number already there.

    THE THRESHOLD IS ``round_to``, not zero, and not a constant picked here.
    The trip from a guest price to an RMS rate and back rounds twice, so a
    settled room lands a rupee or two off its own last answer -- 5,844
    becomes 5,845 -- and an exact test would call that a move and write it.
    ``round_to`` is the owner's own statement of the smallest step a rate
    should take; anything under it is arithmetic noise, not a decision. An
    owner who wants finer control lowers it and gets it.
    """
    if current is None or proposed is None:
        return False
    return abs(int(current) - int(proposed)) < max(int(round_to), 1)


def nothing_to_write(cur: Decimal | None, base: Decimal | None, rms_new: Decimal | None, *,
                     round_to: int) -> str | None:
    """Why a row the rule still disagrees with has no rate to write, or ``None``.

    "WILL APPLY" OVER A RATE ALREADY IN THE CELL. The prices say we are not
    where the rule wants us (so :func:`settled` is false), yet the rate the
    sum lands on is the one RMS already holds. The run reads the live cell,
    finds it there and writes nothing -- and the row kept a green "will
    apply" through every automatic run, as though the switch were not on.
    Two ways to get there:

    ``"written"`` -- our own last write. The cell holds the new rate and the
    site still shows the price the old one made (``base`` is the old rate,
    see ratio_base in the route), so the sum comes out at what is already
    there. Nothing to do but wait for the site to catch up.

    ``"stuck"`` -- no write of ours behind it: the rate that would carry the
    target is the rate in the cell. The GST slab does this (see
    :func:`in_gst_gap`), and so does a room already sitting on its floor.
    """
    if cur is None or rms_new is None or not settled(cur, rms_new, round_to=round_to):
        return None
    return "written" if base is not None and base != cur else "stuck"


#: Why an automatic run left a room alone that its own button switched off.
ROOM_AUTO_OFF_REASON = "automatic is off for this room; Apply this room still works"


def room_auto_off(settings, channel: str) -> frozenset[int]:
    """The rooms whose automatic repricing is switched off on ``channel``.

    Read from ``RepricingSettings.auto_off_rooms`` (``{channel: [ids]}``);
    anything unreadable counts as on, the way the room was before.
    """
    stored = getattr(settings, "auto_off_rooms", None) or {}
    ids = stored.get(channel) or []
    out = set()
    for i in ids:
        try:
            out.add(int(i))
        except (TypeError, ValueError):
            continue
    return frozenset(out)


#: How old a site's reading may be for an AUTOMATIC run to write from it.
#: Readings come every 30 minutes; three missed ones is "gone quiet" on
#: Attention, and by two hours something is plainly wrong with the reading.
STALE_AFTER = timedelta(hours=2)


def stale_reason(read_at: Mapping[str, datetime | None], now: datetime, site: str,
                 max_age: timedelta = STALE_AFTER) -> str | None:
    """Why an automatic run must not write from these readings, or ``None``.

    ``read_at`` is each hotel the run compares (ours and the ones followed)
    by name, with the last time ``site`` was read for it tonight.

    12 Nov 2026: Goibibo stopped answering at 12:15 (no room list, the way it
    throttles a visitor) and every Goibibo price stayed the one read at noon.
    The repricer went on writing from them twice an hour until 16:39. A
    price four hours old is not tonight's market, and our own price four
    hours old cannot say whether the site took the last write -- so nothing
    is written until the site is read again.
    """
    old = [(name, at) for name, at in read_at.items() if at is None or now - at > max_age]
    if not old:
        return None
    parts = [f"{name} never" if at is None else f"{name} since {at:%d %b %H:%M} UTC"
             for name, at in sorted(old, key=lambda x: x[0])]
    return (f"{site} has not been read for {', '.join(parts)}; an automatic run does not "
            f"write from prices that old. It writes again once {site} is read.")


def ratio_base(actions, our_price: Decimal | None) -> Decimal | None:
    """The RMS rate the site's price was actually made from, or ``None``.

    ``actions`` is one RMS row's actions tonight on one channel, NEWEST FIRST.
    A target becomes an RMS rate by ``rate * target / our_price``, so ``rate``
    must be the rate the site was showing ``our_price`` for. Right after a
    write it is not the cell: the cell holds our new rate and the site still
    shows the price the old one made.

    WALKED BACK TO THE FIRST WRITE THE SITE NEVER SHOWED, not only the last.
    On 12 Nov Goibibo showed ASG's Deluxe Double at 4,473 all afternoon while
    every run wrote the CLASSIC CP row again. Looking back one write, the
    second run took the first run's NEW rate as the site's -- the site had
    never shown it -- and scaled it by the same 23 % again: 7,242, 8,945,
    11,048, 13,646, 16,855 ... 17,230, and DELUXE CP to 23,066, for rooms
    the rule wanted at 7,403 and 8,245. Every applied write since the site
    last moved carries the same ``our_price``; the oldest of them holds the
    rate before any of them, and that is the one the price came from. So a
    site that never takes the rate gets ONE write per target, however many
    runs see it unmoved.
    """
    if our_price is None:
        return None
    base = None
    for action in actions:
        if action.status != "applied" or action.current_rms is None:
            continue
        if action.our_price != our_price:
            break
        base = action.current_rms
    return base


def in_gst_gap(guest: Decimal | None) -> bool:
    """A with-tax price no tariff can show a guest (see :func:`before_gst`)."""
    return (guest is not None
            and GST_SLAB_LIMIT * (1 + GST_LOW) < guest < (GST_SLAB_LIMIT + 1) * (1 + GST_HIGH))


def rms_bounds(amount: Decimal, *, floor: Decimal | None, ceiling: Decimal | None) -> str | None:
    """Why an RMS rate may not be written, or ``None`` when it may.

    The owner's per-room floor and ceiling are in the numbers they see on
    the RMS grid, so they are checked on the RMS rate, after the conversion
    -- a floor of 7,500 means the CLASSIC EP cell never reads below 7,500.
    """
    if floor is not None and amount < floor:
        return f"below this room's RMS floor of {floor:,.0f}"
    if ceiling is not None and amount > ceiling:
        return f"above this room's RMS ceiling of {ceiling:,.0f}"
    return None


def within_rms_bounds(amount: Decimal, *, floor: Decimal | None,
                      ceiling: Decimal | None) -> tuple[Decimal, str | None]:
    """The RULE's RMS rate, moved onto the owner's floor or ceiling when past it.

    Returns ``(amount, note)``; ``note`` is ``None`` when nothing moved.

    A FLOOR IS "NEVER BELOW", NOT "NEVER MOVE". Holding instead left the cell
    where it was: on 23 Oct the rule wanted Goibibo's CLASSIC EP at 5,369
    against a floor of 5,700, and the hold kept it at 7,500 -- further from
    the market than the owner allows, on account of a limit meant to stop it
    going too far the other way. The nearest rate the owner permits is the
    floor itself.

    Only for the rule's own number. A price the owner TYPES past their own
    bound is more likely a slip than an instruction, so that one is still
    held through :func:`rms_bounds` and they are told.
    """
    if floor is not None and amount < floor:
        return floor, f"raised to this room's RMS floor of {floor:,.0f} (the rule wanted {amount:,.0f})"
    if ceiling is not None and amount > ceiling:
        return ceiling, f"lowered to this room's RMS ceiling of {ceiling:,.0f} (the rule wanted {amount:,.0f})"
    return amount, None
