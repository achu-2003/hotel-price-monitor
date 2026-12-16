"""Decide tonight's rates from the market and set them in RMS.

Two entry points. ``repricing.run`` does one owner's rooms once, in one of
three modes -- ``manual`` (the Apply button), ``auto`` (the scheduler), or
``dry_run`` (compute, log in, read the grid, write nothing) -- and
``repricing.auto_tick`` is the scheduler's call, which runs ``auto`` for
every owner whose switch is on.

ONE LOGIN, EVERY ROOM. The browser is opened once, walks to the grid once,
and reads and writes every mapped room on that visit. A login per room
would be five logins where one does.

THE GRID IS READ BEFORE IT IS WRITTEN, for two reasons that are the whole
of why this task is not a one-liner. The ratio between the RMS base rate
and the guest price on the site (``repricing.to_rms``) has to be taken on
the day, from the EP cell as it is now. And CP and MAP follow EP by the
supplement RMS holds between them today, which is only known by reading
them. So each room costs four reads and up to three writes.

EVERY DECISION IS A ROW in ``repricing_actions``, including the ones that
did nothing: a rate that moved by itself has to be able to say why, and a
rate that did NOT move when the page suggested it should has to be able to
say that too (held: below the floor; held: too few competitors; unchanged:
the grid already said so).

On the browser queue, like the login test, because it opens a browser.
"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

from celery import shared_task
from sqlalchemy import exists, func, or_, select

from app.config import get_settings
from app.core.crypto import decrypt, encrypt
from app.core.logging import get_logger
from app.core.ratelimit import get_redis
from app.db.models import (
    PLANS, Hotel, PriceSeries, RateApplication, RepricingAction, RepricingAdvice, RepricingChannelRule,
    RepricingSettings, RmsRoomMapping, RoomType,
)
from app.db.session import sync_session
from app.services import rate_app_test_state as state
from app.services import repricing as rule
from app.services import repricing_data as data
from app.services import repricing_advisor as advisor
from app.services.repricing_advisor_openai import completer_from_settings
from app.services.dates import local_today
from app.services.rate_app_login import _screenshot, attempt_login
from app.services.rate_app_rms import (
    GridError, RateTypeMissing, channel_names, day_heading, expand_channel, open_grid, read_rate,
    write_rate,
)

log = get_logger("tasks.repricing")

KIND = "repricing"
#: A run finishing inside this many minutes of the last one is a redelivery,
#: not a request. Shorter than the automatic cadence (30 minutes), longer
#: than a run takes (about four).
REPEAT_GUARD_MINUTES = 10


def priced_rows(session, owner_user_id: int, check_in, check_out, adults: int = 2):
    """The matrix query, synchronously: ``(series, hotel, room_name)`` for one night.

    The same filters as the dashboard's ``_priced_rows`` -- active hotels,
    active rooms, the owner's account -- so the repricer sees exactly the
    rows the comparison page shows and cannot decide on a room the page
    would not show.
    """
    return session.execute(
        select(PriceSeries, Hotel, RoomType.name)
        .join(Hotel, PriceSeries.hotel_id == Hotel.id)
        .join(RoomType, PriceSeries.room_type_id == RoomType.id)
        .where(
            PriceSeries.check_in == check_in,
            PriceSeries.check_out == check_out,
            PriceSeries.adults == adults,
            Hotel.is_active.is_(True),
            RoomType.is_active.is_(True),
            Hotel.owner_user_id == owner_user_id,
        )
        .order_by(Hotel.name, RoomType.sort_order)
    ).all()


def settings_for(session, owner_user_id: int) -> RepricingSettings:
    row = session.scalar(select(RepricingSettings).where(RepricingSettings.owner_user_id == owner_user_id))
    if row is None:
        row = RepricingSettings(owner_user_id=owner_user_id)
        session.add(row)
        session.flush()
    return row


def mappings_for(session, owner_user_id: int) -> list[RmsRoomMapping]:
    return list(session.scalars(
        select(RmsRoomMapping)
        .where(RmsRoomMapping.owner_user_id == owner_user_id, RmsRoomMapping.is_enabled.is_(True))
        .order_by(RmsRoomMapping.id)
    ))


def benchmark_for(session, owner_user_id: int, settings, check_in, check_out) -> rule.Benchmark | None:
    """The one competitor this owner prices against, or None for the median rule."""
    if not settings.benchmark_hotel_id:
        return None
    row = session.execute(
        data.benchmark_stmt(owner_user_id, settings.benchmark_hotel_id)
    ).first()
    return _complete(session, owner_user_id, data.benchmark_for(row, settings),
                     data.main_lane(settings), check_in, check_out)


def _complete(session, owner_user_id: int, benchmark, lane: data.Lane,
              check_in, check_out) -> rule.Benchmark | None:
    """``benchmark`` with each room's own hotel and every followed hotel's previous reading."""
    if benchmark is None:
        return None
    benchmark = data.with_pair_hotels(benchmark, lane.hotels, session.execute(
        data.pair_hotels_stmt(owner_user_id, lane.hotels.values())
    ).all() if lane.hotels else [])
    benchmark = data.with_previous(benchmark, session.execute(
        data.previous_readings_stmt(benchmark.hotel_ids, check_in, check_out)
    ).all())
    return data.with_sold_out(
        benchmark,
        session.execute(data.full_hotels_stmt(benchmark.hotel_ids, check_in, datetime.now(UTC))).all(),
        session.execute(data.last_sold_stmt(benchmark.hotel_ids, check_in)).all(),
    )


def own_hotel_id(session, owner_user_id: int) -> int | None:
    return session.scalar(
        select(Hotel.id).where(
            Hotel.owner_user_id == owner_user_id, Hotel.is_own_property.is_(True), Hotel.is_active.is_(True)
        ).order_by(Hotel.name)
    )


def lane_benchmark_for(session, owner_user_id: int, settings, lane: data.Lane,
                       check_in, check_out) -> rule.Benchmark | None:
    """The benchmark as an extra channel prices against it: the same hotel,
    that channel's gap, board and room pairs."""
    if not settings.benchmark_hotel_id:
        return None
    row = session.execute(data.benchmark_stmt(owner_user_id, settings.benchmark_hotel_id)).first()
    return _complete(session, owner_user_id, data.lane_benchmark(row, lane, settings.channel), lane,
                     check_in, check_out)


def stale_for(session, owner_user_id: int, settings, lane: data.Lane | None, check_in,
              now: datetime | None = None) -> str | None:
    """:func:`rule.stale_reason` for one lane (``None``: the main one): when
    its site last read our hotel and every hotel it follows, for tonight."""
    lane = lane or data.main_lane(settings)
    if lane.source_id is None:
        return None
    own = own_hotel_id(session, owner_user_id)
    hotel_ids = {h for h in (own, settings.benchmark_hotel_id, *lane.hotels.values()) if h}
    if not hotel_ids:
        return None
    names = dict(session.execute(select(Hotel.id, Hotel.name).where(Hotel.id.in_(hotel_ids))).all())
    last = dict(session.execute(
        select(RoomType.hotel_id, func.max(PriceSeries.last_checked_at))
        .join(PriceSeries, PriceSeries.room_type_id == RoomType.id)
        .where(RoomType.hotel_id.in_(hotel_ids), PriceSeries.source_id == lane.source_id,
               PriceSeries.check_in == check_in)
        .group_by(RoomType.hotel_id)
    ).all())
    site = lane.channel or "the site"
    return rule.stale_reason({names.get(h, f"hotel {h}"): last.get(h) for h in hotel_ids},
                             now or datetime.now(UTC), site)


def extra_lanes(session, owner_user_id: int) -> list[data.Lane]:
    """Every channel the owner has a rule for beyond the main one."""
    return [data.extra_lane(r) for r in session.scalars(data.channel_rules_stmt(owner_user_id))]


def compute(session, owner_user_id: int, check_in, check_out,
            lane: data.Lane | None = None) -> tuple[list[rule.Proposal], RepricingSettings, dict[int, RmsRoomMapping]]:
    """Tonight's proposals for the owner, with the settings and mapping they used.

    ``lane`` is an extra channel's rule; omitted, the main channel's. An
    extra channel only ever follows the named hotel -- it has no median rule
    of its own -- so without one it proposes nothing.
    """
    settings = settings_for(session, owner_user_id)
    mappings = {m.room_type_id: m for m in mappings_for(session, owner_user_id)}
    own = own_hotel_id(session, owner_user_id)
    if own is None:
        return [], settings, mappings
    if lane is None:
        lane = data.main_lane(settings)
    names = dict(session.execute(
        select(RoomType.id, RoomType.name).where(RoomType.hotel_id == own)
    ).all()) if lane.ours else None
    rows = data.lane_rows(priced_rows(session, owner_user_id, check_in, check_out), own, lane, names)
    own_rule = rule.Rule.from_row(settings)
    if lane.main:
        benchmark = benchmark_for(session, owner_user_id, settings, check_in, check_out)
    else:
        benchmark = lane_benchmark_for(session, owner_user_id, settings, lane, check_in, check_out)
        if benchmark is None:
            return [], settings, mappings

    # The usual gap is the median rule's input and costs a 14-night read.
    # A benchmarked owner never reaches the line that uses it, so it is not
    # loaded: following one hotel by a fixed sum has no use for where we
    # historically sat against ten.
    history = [] if benchmark else data.one_night(
        session.execute(data.history_stmt(owner_user_id, check_in)).all()
    )
    proposals = rule.propose(
        rows, own_hotel_id=own, rule=own_rule,
        room_type_ids=set(mappings) or None,
        usual=None if benchmark else rule.usual_gaps(
            history, own_hotel_id=own, min_competitors=own_rule.min_competitors),
        night=check_in,
        benchmark=benchmark,
        moved_today=set(session.scalars(data.moved_stmt(owner_user_id, check_in, lane.channel,
                                                         main=lane.main))),
        now=datetime.now(UTC),
    )
    return proposals, settings, mappings


def _record(session, owner_user_id: int, proposal: rule.Proposal, mapping: RmsRoomMapping | None,
            *, check_in, mode: str, status: str, channel: str | None = None,
            plan: str | None = None, rate_type: str | None = None,
            current_rms=None, proposed_rms=None, applied_rms=None, reason: str | None = None,
            screenshot: str | None = None) -> RepricingAction:
    row = RepricingAction(
        owner_user_id=owner_user_id, room_type_id=proposal.room_type_id, room_name=proposal.room_name,
        channel=channel, rms_room=mapping.rms_room if mapping else None, rms_rate_type=rate_type, plan=plan,
        check_in=check_in, mode=mode, status=status,
        our_price=proposal.our_price, market_price=proposal.market, target_price=proposal.target,
        competitors=[c.as_json() for c in proposal.competitors],
        current_rms=current_rms, proposed_rms=proposed_rms, applied_rms=applied_rms,
        reason=reason, screenshot_path=screenshot,
    )
    session.add(row)
    return row


def _recent_prices(session, room_type_id: int, limit: int = 8) -> tuple:
    """Our own price for this room over the last few nights, oldest first.

    Context the median cannot supply: a room the owner has already cut twice
    this week is a different decision from one that has not moved. Cheap --
    one indexed read per room, and an empty result is fine.
    """
    rows = session.execute(
        select(PriceSeries.check_in, PriceSeries.current_price)
        .where(
            PriceSeries.room_type_id == room_type_id,
            PriceSeries.current_price.isnot(None),
        )
        .order_by(PriceSeries.check_in.desc())
        .limit(limit)
    ).all()
    return tuple(price for _, price in reversed(rows))


def _notes(proposal, theirs, benchmark: str | None) -> tuple[str, ...]:
    """The caveats on the prices the model is actually being shown.

    A note about a hotel it cannot see is worse than no note: it invites a
    rationale that names a competitor the owner never gave it. So the
    approximate-price caveats follow ``theirs``, and the sold-out line
    narrows too.

    A SOLD-OUT BENCHMARK IS NOT A MISSING ONE. ``_night`` keeps a full hotel
    in the market at the last price it showed, which is right for a median
    and dangerous for a set of one: read plainly, that stale figure is the
    only evidence there is. So it is said out loud.
    """
    notes = tuple(
        f"{c.hotel}'s price is approximate ({c.note})" for c in theirs if c.note
    )
    if benchmark is None:
        if proposal.sold_out:
            notes += (f"Sold out tonight in this tier: {', '.join(proposal.sold_out)}",)
    elif benchmark in proposal.sold_out:
        notes += (
            f"{benchmark} has no room of this tier on sale tonight. The price "
            f"above is the last one it showed, not a rate a guest can book.",
        )
    return notes


def shadow_advice(session, owner_user_id: int, proposals, settings, *, check_in, mode: str) -> int:
    """Record what a model would have proposed, beside what the rule did.

    SHADOW ONLY. This reads ``proposals`` and writes ``repricing_advice``
    rows; it returns nothing to the caller and mutates nothing it was given,
    so no rate can move because of anything here. That is enforced by the
    signature as much as by the body -- there is no value to misuse.

    Every failure is swallowed. The advisor is an experiment running beside
    a system that sets real rates, and an experiment must not be able to stop
    a rate run. A night with no advice is a blank in the comparison, which is
    the correct record of what happened.
    """
    app_settings = get_settings()
    if not app_settings.advisor_enabled:
        return 0
    complete = completer_from_settings(app_settings)
    if complete is None:
        log.info("advisor_skipped_no_key", owner_user_id=owner_user_id)
        return 0

    own_rule = rule.Rule.from_row(settings)
    hotel_name = session.scalar(
        select(Hotel.name).join(RoomType, RoomType.hotel_id == Hotel.id)
        .where(RoomType.id == proposals[0].room_type_id)
    ) if proposals else None

    # THE ONE COMPETITOR THIS OWNER PRICES AGAINST, if they have named one.
    # The same resolver the proposal used, so the AI column and the price
    # beside it can never be about different hotels.
    own = own_hotel_id(session, owner_user_id) if settings.benchmark_hotel_id else None
    benchmark = (benchmark_for(session, owner_user_id, settings, check_in, check_in + timedelta(days=1))
                 if own is not None else None)

    # Loaded once for the whole run, not per room: the usual gap over the
    # benchmark, and how the benchmark has moved. Same rows the rule read.
    history: list = []
    gaps_by_hotel: dict[int, dict] = {}
    if benchmark is not None:
        history = data.one_night(session.execute(data.history_stmt(owner_user_id, check_in)).all())
        # One measurement per hotel followed: a room following Ananthyam has
        # its usual gap over Ananthyam, not over Sterling.
        gaps_by_hotel = {
            hid: rule.usual_gaps_against(history, own_hotel_id=own, benchmark_hotel_id=hid)
            for hid in benchmark.hotel_ids
        }

    written = 0
    for p in proposals:
        # A room with no price of ours has no question in it for anybody.
        if p.our_price is None:
            continue

        benchmark_gap = None
        benchmark_recent: tuple = ()
        followed_id, followed = benchmark.followed(p.room_type_id) if benchmark else (None, None)
        if benchmark is not None:
            # THE RULE'S OWN CHOICE, not a second narrowing of the competitor
            # list. propose() already picked the row -- cheapest bookable of
            # the tier, on the site our price comes from -- and picking again
            # here from the same list by hotel name alone would quietly hand
            # the model their direct-booking rate while the price beside it
            # was computed from their Booking.com one.
            if p.benchmark_entry is None:
                # Not a thin market -- NO market. Recorded rather than
                # skipped: a blank nobody can explain is the one thing a
                # shadow log must never produce, and the rule's own held
                # reason is already the sentence that explains it.
                session.add(RepricingAdvice(
                    owner_user_id=owner_user_id, room_type_id=p.room_type_id,
                    room_name=p.room_name, check_in=check_in, mode=mode,
                    our_price=p.our_price, market_price=p.market,
                    competitors=[c.as_json() for c in p.competitors],
                    rule_position_pct=own_rule.position_pct, rule_target=p.target,
                    error=p.held or f"{followed} has nothing to price against tonight",
                ))
                written += 1
                continue
            theirs = (p.benchmark_entry,)
            gap = gaps_by_hotel[followed_id].get(p.room_type_id)
            benchmark_gap = gap[0] if gap else None
            benchmark_recent = rule.benchmark_history(
                history, own_hotel_id=own, benchmark_hotel_id=followed_id, tier=p.tier,
            )
        else:
            # The median rule. A room it could not price has nothing for a
            # model to improve on either, and asking anyway spends a call to
            # learn what the rule already said.
            if p.market is None or not p.competitors:
                continue
            theirs = tuple(p.competitors)

        ask = advisor.Ask(
            hotel=hotel_name or "the owner's hotel",
            room_name=p.room_name,
            tier_label=p.tier_label,
            check_in=check_in,
            our_price=p.our_price,
            competitors=tuple((c.hotel, c.room, c.price) for c in theirs),
            rule_position_pct=own_rule.position_pct,
            usual_gap=p.usual_gap,
            our_recent=_recent_prices(session, p.room_type_id),
            notes=_notes(p, theirs, followed),
            benchmark=followed,
            benchmark_gap=benchmark_gap,
            benchmark_recent=benchmark_recent,
        )
        try:
            advice = advisor.advise(
                ask,
                complete=complete,
                model=app_settings.openai_model,
                max_position_pct=app_settings.advisor_max_position_pct,
            )
        except Exception as exc:  # noqa: BLE001 -- never fatal, see docstring
            log.warning("advisor_unexpected", room=p.room_name, error=str(exc)[:200])
            advice = advisor.Advice(error=f"unexpected: {type(exc).__name__}")

        # The advisor's position through the SAME arithmetic the rule's went
        # through -- aim, then every limit. This is the number the comparison
        # rests on, and computing it any other way would compare a bounded
        # proposal against an unbounded one.
        advisor_target = None
        if advice.usable:
            shadow_rule = replace(own_rule, position_pct=advice.position_pct)
            wanted = rule.aim(p.market, shadow_rule, gap=p.usual_gap or Decimal("1"),
                              demand_pct=p.demand_pct)
            advisor_target, _held, _capped = rule.guard(p.our_price, wanted, shadow_rule)

        session.add(RepricingAdvice(
            owner_user_id=owner_user_id,
            room_type_id=p.room_type_id,
            room_name=p.room_name,
            check_in=check_in,
            mode=mode,
            our_price=p.our_price,
            market_price=p.market,
            competitors=[c.as_json() for c in p.competitors],
            rule_position_pct=own_rule.position_pct,
            rule_target=p.target,
            advisor_position_pct=advice.position_pct,
            advisor_target=advisor_target,
            advisor_confidence=advice.confidence,
            rationale=advice.rationale,
            key_factors=list(advice.key_factors),
            clamped=advice.clamped,
            error=advice.error,
            model=advice.model,
            latency_ms=advice.latency_ms,
        ))
        written += 1

    log.info("advisor_shadow_recorded", owner_user_id=owner_user_id, rows=written)
    return written


#: Held by an automatic run for as long as it can possibly take (the task's
#: hard time limit), so two browser workers cannot drive RMS for one owner at
#: once. The server runs two, and a benchmark read on two sites a minute apart
#: queues two runs.
_LOCK_SECONDS = 660


def _lock_key(owner_user_id: int) -> str:
    return f"rate_app:repricing_lock:{owner_user_id}"


def _rerun_key(owner_user_id: int) -> str:
    return f"rate_app:repricing_rerun:{owner_user_id}"


def _take_lock(owner_user_id: int) -> bool:
    try:
        return bool(get_redis().set(_lock_key(owner_user_id), "1", nx=True, ex=_LOCK_SECONDS))
    except Exception as exc:  # noqa: BLE001 -- no Redis, no lock: run as before
        log.warning("repricing_lock_unavailable", error=str(exc)[:200])
        return True


def _release_lock(owner_user_id: int) -> None:
    try:
        get_redis().delete(_lock_key(owner_user_id))
    except Exception:  # noqa: BLE001 -- it expires on its own
        pass


def _quote_key(owner_user_id: int) -> str:
    return f"rate_app:quote_waiting:{owner_user_id}"


def quote_waiting(owner_user_id: int, seconds: int) -> None:
    """An RMS quote is queued behind the run that holds RMS: until it has had
    its turn, an automatic run defers (leaves its rerun note) instead of
    taking RMS again. Expires on its own if the quote task dies."""
    try:
        get_redis().set(_quote_key(owner_user_id), "1", ex=seconds)
    except Exception as exc:  # noqa: BLE001 -- the quote still retries
        log.warning("quote_waiting_unrecorded", error=str(exc)[:200])


def quote_done_waiting(owner_user_id: int) -> None:
    try:
        get_redis().delete(_quote_key(owner_user_id))
    except Exception:  # noqa: BLE001 -- it expires on its own
        pass


def _quote_is_waiting(owner_user_id: int) -> bool:
    try:
        return bool(get_redis().exists(_quote_key(owner_user_id)))
    except Exception:  # noqa: BLE001 -- no Redis: runs go as before
        return False


def _ask_rerun(owner_user_id: int) -> None:
    try:
        get_redis().set(_rerun_key(owner_user_id), "1", ex=_LOCK_SECONDS * 2)
    except Exception as exc:  # noqa: BLE001 -- the next tick still comes
        log.warning("repricing_rerun_unrecorded", error=str(exc)[:200])


def _take_rerun(owner_user_id: int) -> bool:
    try:
        r = get_redis()
        key = _rerun_key(owner_user_id)
        # GET then DELETE, not GETDEL: see rate_app_test_state.take_code.
        wanted = r.get(key)
        if wanted:
            r.delete(key)
        return bool(wanted)
    except Exception:  # noqa: BLE001
        return False


@shared_task(name="repricing.run", soft_time_limit=600, time_limit=660)
def run_repricing(owner_user_id: int, mode: str = "manual",
                  overrides: dict[str, str] | None = None,
                  only_room_type_id: int | None = None,
                  channels: dict[str, dict[str, str]] | None = None,
                  skip_primary: list[int] | None = None,
                  preview_channels: list[str] | None = None,
                  trigger: str | None = None,
                  trigger_id: str | None = None,
                  channel: str | None = None) -> dict[str, Any]:
    """:func:`_run`, one automatic run per owner at a time.

    ``channel`` names ONE extra channel (Agoda, Goibibo) for a Preview or
    Apply pressed on that channel's section; ``None`` is the main channel,
    as it always was. An automatic run takes no channel: it does every
    channel whose switch is on.

    ``trigger`` says why an automatic run started -- ``tick`` (the 30-minute
    schedule), ``benchmark`` (the benchmark's price just moved, see
    :func:`benchmark_moved`) or ``rerun`` -- and is kept on the run state so
    the page can say it. ``trigger_id`` is unique per requested run: it is
    what tells a redelivered message from a new run that happens to start a
    few minutes after the last one.

    NO PILE-UP. An automatic run that finds another run going does not queue
    a second browser behind it. It leaves a note, and whichever run is going
    starts one more pass when it finishes, on the prices as they are then.
    """
    if mode == "auto":
        busy = state.read(owner_user_id, KIND)
        if (busy and busy.get("status") == "running") or _quote_is_waiting(owner_user_id) \
                or not _take_lock(owner_user_id):
            _ask_rerun(owner_user_id)
            log.info("repricing_run_deferred", owner_user_id=owner_user_id, trigger=trigger)
            return {"status": "deferred", "trigger": trigger}
    log.info("repricing_run_started", owner_user_id=owner_user_id, mode=mode, trigger=trigger)
    try:
        result = _run(owner_user_id, mode, overrides, only_room_type_id, channels,
                      skip_primary, preview_channels, trigger_id=trigger_id, channel=channel)
        if trigger and result.get("status") == "done" and not result.get("repeat"):
            fields = {k: v for k, v in result.items() if k not in ("status", "updated_at")}
            result = state.write(owner_user_id, "done", KIND, **fields,
                                 trigger=trigger, trigger_id=trigger_id)
        return result
    finally:
        if mode == "auto":
            _release_lock(owner_user_id)
        if _take_rerun(owner_user_id):
            run_repricing.apply_async(
                args=[owner_user_id, "auto"],
                kwargs={"trigger": "rerun", "trigger_id": uuid4().hex},
                queue="browser",
            )


def _run(owner_user_id: int, mode: str = "manual",
         overrides: dict[str, str] | None = None,
         only_room_type_id: int | None = None,
         channels: dict[str, dict[str, str]] | None = None,
         skip_primary: list[int] | None = None,
         preview_channels: list[str] | None = None,
         *, trigger_id: str | None = None, channel: str | None = None) -> dict[str, Any]:
    """Compute tonight's proposals and, unless ``mode`` is ``dry_run``, set them in RMS.

    ``mode``: ``manual`` (Apply pressed), ``auto`` (scheduler), ``dry_run``
    (everything but the write: the grid is read and the proposed RMS rates
    are recorded as ``proposed``). ``overrides`` are guest prices the owner
    typed on the page, by room type id; the scheduler never sends any.

    ``only_room_type_id`` narrows the run to ONE of the owner's rooms and
    leaves every other rate exactly as it is. The scheduler never sends it --
    automatic mode is the whole property or nothing -- and the caller has
    already checked the room is the owner's and is mapped.

    OTHER CHANNELS ARE THE OWNER'S CALL. ``channels`` is ``{room_type_id:
    {channel: rms_rate}}`` -- the other RMS channels (Goibibo, Expedia, the
    Book Now button...) the owner ticked for a room, each with the RMS rate
    for the room's anchor plan that the page showed and they accepted. Only
    those are written, with exactly that number; the channel's other plans
    keep their supplement over it; the room's RMS floor and ceiling still
    hold. ``skip_primary`` lists rooms whose main channel was unticked. The
    scheduler sends neither: automatic mode never touches another channel.
    A Preview reads every channel the grid lists, writing nothing, so the
    page can show what each holds today.

    EXTRA CHANNELS WITH A RULE OF THEIR OWN (``RepricingChannelRule``) are
    different from the ticked ones above: they follow the benchmark on their
    own site, by the same arithmetic as the main channel. ``channel`` names
    one for a manual run or Preview; an automatic run does every channel
    whose switch is on, the main one only if ITS switch is on.
    """
    if mode == "auto":
        channel = None
    typed = {int(k): Decimal(v) for k, v in (overrides or {}).items()} if mode != "auto" else {}
    picks = ({int(k): {ch: Decimal(v) for ch, v in chans.items()} for k, chans in (channels or {}).items()}
             if mode == "manual" else {})
    skip = {int(k) for k in (skip_primary or [])} if mode == "manual" else set()
    if mode == "auto":
        only_room_type_id = None
    dry = mode == "dry_run"
    tz = get_settings().timezone
    check_in = local_today(tz)
    check_out = check_in + timedelta(days=1)

    # A REDELIVERED TASK IS NOT A SECOND RUN. The broker acks late, so a
    # worker stopped between finishing and acknowledging hands the same
    # message to the next worker, which would sign in and walk the grid
    # again -- and in a writing mode, move rates that were just moved. A
    # run for this owner that finished within the last few minutes is the
    # run this message was for; say so and stop.
    # ``scope`` is part of what makes a message a REPEAT. Without it, an
    # owner applying the Deluxe and then the Suite a minute later had the
    # second click silently swallowed as a redelivery of the first -- the
    # page said "done", and the Suite's rate had never been touched. A run
    # for a different room is a different run.
    scope = f"room:{only_room_type_id}" if only_room_type_id else "all"
    if channel:
        scope = f"channel:{channel}|{scope}"
    if picks or skip:
        chosen = sorted(f"{rid}:{ch}" for rid, chans in picks.items() for ch in chans)
        scope += "|" + ",".join(chosen) + "|skip:" + ",".join(map(str, sorted(skip)))
    #
    # A RUN WITH A TRIGGER ID IS RECOGNISED BY IT, not by the clock. The
    # benchmark moving is a reason to run five minutes after the last run,
    # and the time window would have swallowed it as a redelivery; the id is
    # exact -- a redelivery carries the same one, a new request never does.
    last = state.read(owner_user_id, KIND)
    if (last and last.get("status") == "done"
            and last.get("check_in") == check_in.isoformat()
            and last.get("scope", "all") == scope):
        try:
            finished = datetime.fromisoformat(last["updated_at"])
        except (KeyError, ValueError):
            finished = None
        if trigger_id:
            repeat = last.get("trigger_id") == trigger_id
        else:
            repeat = bool(finished and (datetime.now(UTC) - finished) < timedelta(minutes=REPEAT_GUARD_MINUTES))
        if repeat:
            log.info("repricing_run_skipped_recent", owner_user_id=owner_user_id, mode=mode)
            return {**last, "repeat": True}

    with sync_session() as session:
        proposals, settings, mappings = compute(session, owner_user_id, check_in, check_out)

        # WHICH CHANNELS THIS RUN DOES. A button pressed on an extra
        # channel's section does that channel and nothing else -- the main
        # channel's rates, typed prices and ticks are not its business. An
        # automatic run does every channel whose own switch is on.
        rules = extra_lanes(session, owner_user_id)
        if channel and channel != settings.channel:
            lane = next((r for r in rules if r.channel == channel), None)
            if lane is None:
                return state.write(owner_user_id, "done", KIND, scope=scope, ok=False,
                                   message=f"No rule is saved for {channel}.")
            run_main, run_lanes = False, [lane]
            typed, picks, skip = {}, {}, set()
        elif mode == "auto":
            run_main = bool(settings.auto_enabled)
            run_lanes = [r for r in rules if r.auto]
        else:
            run_main, run_lanes = True, []
        if not run_main:
            proposals = []

        # ONE ROOM, and narrowed BEFORE the advisor below, so applying a
        # single room costs a single call rather than one per room of a
        # property whose other rates this run will not touch. The shadow log
        # therefore records the rooms a run considered, not every room that
        # had a market that night -- the nightly automatic run is what fills
        # it in full.
        if only_room_type_id is not None:
            proposals = [p for p in proposals if p.room_type_id == only_room_type_id]
            mappings = {k: v for k, v in mappings.items() if k == only_room_type_id}
            typed = {k: v for k, v in typed.items() if k == only_room_type_id}
            picks = {k: v for k, v in picks.items() if k == only_room_type_id}
            skip = {k for k in skip if k == only_room_type_id}

        # Shadow only, and deliberately before the login: it must not be able
        # to delay or fail a run that is about to touch real rates, and a
        # failure here has to show up before the browser costs four minutes.
        try:
            shadow_advice(session, owner_user_id, proposals, settings,
                          check_in=check_in, mode=mode)
            session.commit()
        except Exception as exc:  # noqa: BLE001 -- the experiment never stops the rate run
            session.rollback()
            log.warning("advisor_shadow_failed", owner_user_id=owner_user_id, error=str(exc)[:200])

        # The owner's typed prices replace the rule's AFTER the shadow advice,
        # which compares a model with the rule and not with the owner.
        proposals = [rule.override(p, typed[p.room_type_id]) if p.room_type_id in typed else p
                     for p in proposals]

        channel = settings.channel  # the main channel from here on
        round_to = settings.round_to
        app = session.scalar(select(RateApplication).where(RateApplication.owner_user_id == owner_user_id))
        if app is None:
            return state.write(owner_user_id, "done", KIND, scope=scope, ok=False,
                               message="No rate application is saved for this account.")
        login_url, client_number, username = app.login_url, app.client_number, app.username
        try:
            password = decrypt(app.encrypted_password)
        except Exception:  # noqa: BLE001
            return state.write(owner_user_id, "done", KIND, scope=scope, ok=False,
                               message="The saved password could not be read. Save it again on the Rate app page.")
        storage_state = None
        if app.encrypted_session_state:
            try:
                storage_state = json.loads(decrypt(app.encrypted_session_state))
            except Exception:  # noqa: BLE001
                storage_state = None

        # One job per channel, each with its own proposals and the board its
        # site price is quoted on (which picks the RMS row it scales).
        jobs: list[dict[str, Any]] = []
        if run_main:
            jobs.append({"channel": settings.channel, "main": True, "board": settings.benchmark_meal_plan,
                         "proposals": proposals, "lane": None})
        for lane in run_lanes:
            lane_proposals, _, _ = compute(session, owner_user_id, check_in, check_out, lane)
            if only_room_type_id is not None:
                lane_proposals = [p for p in lane_proposals if p.room_type_id == only_room_type_id]
            jobs.append({"channel": lane.channel, "main": False, "board": lane.meal_plan,
                         "proposals": lane_proposals, "lane": lane})

        # NOT FROM OLD READINGS. An automatic run holds every room of a site
        # whose prices -- ours, or a hotel it follows -- were not read in the
        # last two hours. See rule.stale_reason (12 Nov, Goibibo).
        if mode == "auto":
            for job in jobs:
                why = stale_for(session, owner_user_id, settings, job["lane"], check_in)
                if why:
                    job["proposals"] = [replace(p, target=None, held=why) if p.actionable else p
                                        for p in job["proposals"]]
                    log.warning("repricing_readings_stale", owner_user_id=owner_user_id,
                                channel=job["channel"], reason=why)
            # ROOMS SWITCHED OFF ONE BY ONE (the room's own button). The
            # channel's other rooms keep moving; a manual Apply still writes.
            for job in jobs:
                off = rule.room_auto_off(settings, job["channel"])
                if off:
                    job["proposals"] = [
                        replace(p, target=None, held=rule.ROOM_AUTO_OFF_REASON)
                        if p.actionable and p.room_type_id in off else p
                        for p in job["proposals"]]

        # Nothing to write: say so without opening a browser, but leave the
        # held rows so the page can show why.
        for job in jobs:
            job["actionable"] = [p for p in job["proposals"] if p.actionable and p.room_type_id in mappings]
            for p in job["proposals"]:
                if not p.actionable:
                    _record(session, owner_user_id, p, mappings.get(p.room_type_id), channel=job["channel"],
                            check_in=check_in, mode=mode, status="held", reason=p.held)
        by_room = {p.room_type_id: p for p in proposals}
        picks = {rid: chans for rid, chans in picks.items() if rid in mappings and rid in by_room}
        session.commit()
        if not jobs or (not any(job["actionable"] for job in jobs) and not picks and not dry):
            considered = [p for job in jobs for p in job["proposals"]]
            why = ("no channel's automatic switch is on" if not jobs
                   else "no room has a proposal that clears the limits" if considered
                   else "no rooms are mapped, or no prices for tonight")
            return state.write(owner_user_id, "done", KIND, scope=scope, ok=True, applied=0,
                               message=f"Nothing to set: {why}.", check_in=check_in.isoformat())

    state.write(owner_user_id, "running", KIND, message="Signing in to the rate application…")
    outcome: dict[str, Any] = {"applied": 0, "failed": 0, "unchanged": 0, "lines": [], "shot": None}

    def on_grid(page, probe):
        state.write(owner_user_id, "running", KIND, message="Opening Room Rate Manager…")
        first = jobs[0]["channel"]
        try:
            open_grid(page, channel=first)
        except GridError as exc:
            outcome["error"] = f"could not open the {first} rates: {exc}"
            return probe
        day = day_heading(page, 0)
        listed = channel_names(page)
        with sync_session() as session:
            row = settings_for(session, owner_user_id)
            if listed and row.known_channels != listed:
                row.known_channels = listed
            session.commit()
        with sync_session() as session:
            for i, job in enumerate(jobs):
                ch, board = job["channel"], job["board"]
                # The main channel's lines read as they always have; another
                # channel's say which, or "CLASSIC EP" would be ambiguous.
                prefix = "" if job["main"] else f"{ch} "
                if i > 0:
                    try:
                        expand_channel(page, channel=ch)
                    except GridError as exc:
                        for p in job["actionable"]:
                            _record(session, owner_user_id, p, mappings.get(p.room_type_id), channel=ch,
                                    check_in=check_in, mode=mode, status="failed",
                                    reason=f"could not open {ch}: {exc}")
                            outcome["failed"] += 0 if dry else 1
                        outcome["lines"].append(f"{ch}: could not open it ({exc})")
                        continue
                for p in job["actionable"]:
                    # SAVED ROOM BY ROOM, because RMS is. A cell this loop
                    # wrote is changed the moment write_rate returns, and a run
                    # killed at the time limit used to roll back every row of
                    # it: on 10 Nov 2026, after two days of failed logins, each
                    # run did Booking.com, Agoda and Goibibo in one go, ran
                    # past ten minutes, and left the rates moved in RMS with no
                    # record -- "0 rates changed", no readings on the page, and
                    # no ``prior`` for the next run's ratio guard. Committing
                    # here keeps every room before the one in hand.
                    session.commit()
                    m = mappings[p.room_type_id]
                    # The row the site price belongs to. With the board pinned to
                    # breakfast the figure being scaled is the CP rate, and
                    # scaling the EP row by it writes a number that produces
                    # neither price.
                    # The row of the board OUR price was read on, as the
                    # Repricing page picks it. Not the lane's board: on Agoda
                    # the Family Suite is sold room-only and compared with
                    # Ananthyam's breakfast rate, and scaling the CP row by a
                    # room-only price writes a number that produces neither.
                    # For every room before it the two were the same row.
                    anchor = m.anchor_for(p.board or board)
                    if anchor is None:
                        _record(session, owner_user_id, p, m, channel=ch, check_in=check_in, mode=mode, status="held",
                                reason="no rate row is mapped for this room")
                        continue
                    state.write(owner_user_id, "running", KIND, message=f"Reading {prefix}{m.rms_room}…")
                    # A PLAN THIS CHANNEL DOES NOT SELL IS LEFT OUT, not a
                    # failure of the room. The mapping names the rows as
                    # Booking.com has them; under Agoda, CLASSIC has no EP
                    # row at all, and refusing the room for it left the one
                    # rate that mattered unpriced.
                    try:
                        current = {}
                        for plan in PLANS:
                            if not m.rate_type_for(plan):
                                continue
                            try:
                                current[plan] = read_rate(page, channel=ch, room=m.rms_room,
                                                          rate_type=m.rate_type_for(plan), day_index=0)
                            except RateTypeMissing:
                                continue
                    except GridError as exc:
                        _record(session, owner_user_id, p, m, channel=ch, check_in=check_in, mode=mode, status="failed",
                                reason=f"could not read the grid: {exc}")
                        outcome["failed"] += 1
                        continue
                    if anchor not in current:
                        # The site price then belongs to the entry plan this
                        # channel DOES sell, as anchor_plan picks it for a room
                        # mapped with no EP row.
                        anchor = next((plan for plan in PLANS if plan in current), None)
                        if anchor is None:
                            _record(session, owner_user_id, p, m, channel=ch, check_in=check_in, mode=mode,
                                    status="held", reason=f"none of this room's rate rows is under {ch}")
                            outcome["lines"].append(f"{prefix}{m.rms_room}: held, no mapped rate row under {ch}")
                            continue
                    anchor_row = m.rate_type_for(anchor)
                    if current.get(anchor) is None:
                        _record(session, owner_user_id, p, m, channel=ch, check_in=check_in, mode=mode, status="held",
                                plan=anchor, rate_type=anchor_row,
                                reason=f"the {anchor} cell shows N/A, so there is no rate to scale from")
                        continue
                    # THE RATIO IS TAKEN FROM A MATCHED PAIR. Right after an
                    # apply, RMS shows the new rate and the site still shows the
                    # old price (the channel takes a while), so grid-now over
                    # site-now is not the channel's deal any more, and scaling
                    # the same target by it would move the rate a second time.
                    # While the site still shows the price the last move was
                    # scaled from, that move's pre-move pair is the ratio.
                    # Walked back over EVERY write the site has not shown yet,
                    # not just the last: see rule.ratio_base (12 Nov, Goibibo).
                    applied_tonight = list(session.scalars(
                        select(RepricingAction).where(
                            RepricingAction.owner_user_id == owner_user_id,
                            RepricingAction.check_in == check_in,
                            RepricingAction.rms_room == m.rms_room,
                            RepricingAction.plan == anchor,
                            RepricingAction.status == "applied",
                            data.on_channel(ch, main=job["main"]),
                        ).order_by(RepricingAction.created_at.desc()).limit(200)
                    ))
                    prior = applied_tonight[0] if applied_tonight else None
                    rms_for_ratio = rule.ratio_base(applied_tonight, p.our_price) or current[anchor]

                    # THE CELL MUST STILL HOLD WHAT WE LAST PUT IN IT.
                    #
                    # The target becomes an RMS rate by the ratio between the grid
                    # and the site, and the two are read at different moments --
                    # the grid now, the site up to half an hour ago. That is safe
                    # only while the grid is where we left it. The guard above
                    # covers the site lagging OUR OWN write; this covers the other
                    # direction, which is the one that bit.
                    #
                    # On 22 Sep a run set DELUXE CP to 5,082 and Booking.com duly
                    # showed 4,536. Fourteen minutes later the grid read 8,500
                    # again -- something outside this app had put it back -- while
                    # the site still showed the 4,536 that 5,082 produced. The
                    # ratio was then 8,500 over a price that came from 5,082, and
                    # the next run wrote 8,001: a rule set to sit a hundred under
                    # a competitor proposing eighteen hundred over them.
                    #
                    # There is no arithmetic that survives two readings of
                    # different moments, so this does not try to be clever. It
                    # notices, refuses, and says so -- which is also the only way
                    # the owner learns their rates are being changed underneath
                    # them. A price they type is exempt: that is an instruction
                    # about a number, not a conclusion drawn from the pair.
                    #
                    # UNATTENDED WRITES ONLY. The danger is a rate moving with
                    # nobody watching off a pair that cannot be trusted; an owner
                    # pressing Apply has the page in front of them and a confirm
                    # box naming the numbers, and "Apply again to set it from
                    # where it is now" has to be an instruction they can actually
                    # carry out. So a manual run is told, in the log, and goes on.
                    if (mode == "auto"
                            and prior is not None and prior.applied_rms is not None
                            and current[anchor] is not None
                            and int(prior.applied_rms) != int(current[anchor])
                            and p.room_type_id not in typed):
                        reason = (
                            f"the {anchor} cell holds {current[anchor]:,.0f}, but this app set it to "
                            f"{prior.applied_rms:,.0f} at {prior.created_at:%H:%M}. Something changed it "
                            f"outside the app, so the site price and the grid are no longer a pair and "
                            f"the rate cannot be worked back from them. Apply again to set it from where "
                            f"it is now."
                        )
                        _record(session, owner_user_id, p, m, channel=ch, check_in=check_in,
                                mode=mode, status="held", plan=anchor, rate_type=anchor_row,
                                current_rms=current[anchor], reason=reason)
                        outcome["lines"].append(
                            f"{prefix}{m.rms_room} {anchor}: held, changed outside the app "
                            f"({prior.applied_rms:,.0f} → {current[anchor]:,.0f})")
                        log.warning("repricing_cell_changed_outside", owner_user_id=owner_user_id,
                                    room=m.rms_room, plan=anchor, ours=str(prior.applied_rms),
                                    found=str(current[anchor]))
                        continue
                    elif (prior is not None and prior.applied_rms is not None
                            and current[anchor] is not None
                            and int(prior.applied_rms) != int(current[anchor])):
                        outcome["lines"].append(
                            f"{prefix}{m.rms_room} {anchor}: changed outside the app since this run set it "
                            f"({prior.applied_rms:,.0f} → {current[anchor]:,.0f}); setting from where it is now")
                        log.warning("repricing_cell_changed_outside", owner_user_id=owner_user_id,
                                    room=m.rms_room, plan=anchor, ours=str(prior.applied_rms),
                                    found=str(current[anchor]), mode=mode)
                    try:
                        new_anchor = rule.to_rms(p.target, p.our_price, rms_for_ratio,
                                                 round_to=round_to, exact=p.exact, with_tax=p.with_tax)
                    except ValueError as exc:
                        _record(session, owner_user_id, p, m, channel=ch, check_in=check_in, mode=mode, status="held",
                                plan=anchor, rate_type=anchor_row, current_rms=current[anchor], reason=str(exc))
                        continue
                    # The owner's rupee floor and ceiling are RMS numbers: checked
                    # here, on the RMS number. The rule's number is moved onto
                    # the bound (see rule.within_rms_bounds); a typed one past
                    # it holds the whole room.
                    outside = None
                    if p.room_type_id in typed:
                        outside = rule.rms_bounds(new_anchor, floor=m.floor_amount, ceiling=m.ceiling_amount)
                    else:
                        new_anchor, bounded = rule.within_rms_bounds(
                            new_anchor, floor=m.floor_amount, ceiling=m.ceiling_amount)
                        if bounded:
                            p = replace(p, capped="; ".join(filter(None, (p.capped, bounded))))
                    if outside:
                        _record(session, owner_user_id, p, m, channel=ch, check_in=check_in, mode=mode, status="held",
                                plan=anchor, rate_type=anchor_row, current_rms=current[anchor],
                                proposed_rms=new_anchor, reason=outside)
                        outcome["lines"].append(f"{prefix}{m.rms_room} {anchor}: held, {outside}")
                        continue
                    # The anchor plan is scaled from the site price; the others
                    # keep their supplement over it (see repricing.follow).
                    wanted = {anchor: new_anchor}
                    for plan in PLANS:
                        if plan != anchor and current.get(plan) is not None:
                            wanted[plan] = rule.follow(new_anchor, current[anchor], current[plan], round_to=round_to)

                    if p.room_type_id in skip:
                        _record(session, owner_user_id, p, m, channel=ch, check_in=check_in, mode=mode,
                                status="held", plan=anchor, rate_type=anchor_row, current_rms=current[anchor],
                                proposed_rms=new_anchor, reason=f"{ch} was left unticked")
                        continue
                    for plan, amount in wanted.items():
                        rate_type = m.rate_type_for(plan)
                        note = p.capped
                        if dry:
                            _record(session, owner_user_id, p, m, channel=ch, check_in=check_in, mode=mode, status="proposed",
                                    plan=plan, rate_type=rate_type, current_rms=current[plan], proposed_rms=amount, reason=note)
                            outcome["lines"].append(f"{prefix}{m.rms_room} {plan}: {current[plan]:,.0f} → {amount:,.0f} (not written)")
                            continue
                        # A rate already where the rule wants it, give or take the
                        # rounding of the trip there and back. See rule.settled:
                        # writing 5,845 over 5,844 is a login and a browser to
                        # move a price by a rupee nobody asked to move.
                        if rule.settled(current[plan], amount, round_to=round_to):
                            _record(session, owner_user_id, p, m, channel=ch, check_in=check_in, mode=mode, status="unchanged",
                                    plan=plan, rate_type=rate_type, current_rms=current[plan], proposed_rms=amount, reason=note)
                            outcome["unchanged"] += 1
                            continue
                        state.write(owner_user_id, "running", KIND, message=f"Setting {prefix}{m.rms_room} {plan} to {amount:,.0f}…")
                        try:
                            now = write_rate(page, channel=ch, room=m.rms_room, rate_type=rate_type,
                                             day_index=0, amount=amount)
                        except GridError as exc:
                            _record(session, owner_user_id, p, m, channel=ch, check_in=check_in, mode=mode, status="failed",
                                    plan=plan, rate_type=rate_type, current_rms=current[plan], proposed_rms=amount,
                                    reason=str(exc))
                            outcome["failed"] += 1
                            outcome["lines"].append(f"{prefix}{m.rms_room} {plan}: {exc}")
                            continue
                        ok = now is not None and int(now) == int(amount)
                        _record(session, owner_user_id, p, m, channel=ch, check_in=check_in, mode=mode,
                                status="applied" if ok else "failed", plan=plan, rate_type=rate_type,
                                current_rms=current[plan], proposed_rms=amount, applied_rms=now,
                                reason=note if ok else f"saved {amount:,.0f} but the grid shows {now}")
                        session.commit()  # the cell has moved; its record must not wait for the room
                        outcome["applied" if ok else "failed"] += 1
                        outcome["lines"].append(f"{prefix}{m.rms_room} {plan}: {current[plan]:,.0f} → {amount:,.0f}" + ("" if ok else " (not confirmed)"))
            session.commit()

        # ── the other channels ──
        # A manual run writes only what the owner ticked, with the number they
        # accepted. A Preview reads them so the page can show what each holds.
        #
        # BUT NOT ALL OF THEM, NOT EVERY TIME. Reading every channel the grid
        # lists, for every mapped room, on every Preview is five rooms times
        # three plans times six channels -- ninety cells, each its own click
        # and settle, and it took twenty minutes. The owner presses Preview to
        # see what Apply is about to do, and Apply touches ONE channel: the
        # rule's. Ninety cells to answer a question about fifteen is why
        # nobody waited for it to finish.
        #
        # So a Preview reads the rule's channel (the loop above, already done)
        # and any channel the owner actually ticked. ``preview_channels`` in
        # the request asks for more by name -- that is how the page fills the
        # other channels' boxes when somebody wants them, one channel at a
        # time, instead of all six on every look.
        others = [c for c in listed if c != channel]
        if dry:
            wanted = {c for c in (preview_channels or []) if c in others}
            work = {ch: list(mappings) for ch in others if ch in wanted}
        else:
            work = {}
            for rid, chans in picks.items():
                for ch in chans:
                    if ch != channel:  # the main channel is the loop above, never twice
                        work.setdefault(ch, []).append(rid)
        with sync_session() as session:
            for ch, rooms in work.items():
                try:
                    expand_channel(page, channel=ch)
                except GridError as exc:
                    for rid in rooms:
                        _record(session, owner_user_id, by_room[rid], mappings[rid], channel=ch, check_in=check_in,
                                mode=mode, status="failed", reason=f"could not open {ch}: {exc}")
                    outcome["failed"] += 0 if dry else len(rooms)
                    continue
                for rid in rooms:
                    session.commit()  # room by room, as in the loop above
                    p, m = by_room.get(rid), mappings[rid]
                    anchor = m.anchor_for((p.board if p else None) or settings.benchmark_meal_plan)
                    if p is None or anchor is None:
                        continue
                    state.write(owner_user_id, "running", KIND, message=f"Reading {ch} / {m.rms_room}…")
                    try:
                        # A plan the channel does not sell is left out, as above.
                        current = {}
                        for plan in PLANS:
                            if not m.rate_type_for(plan):
                                continue
                            try:
                                current[plan] = read_rate(page, channel=ch, room=m.rms_room,
                                                          rate_type=m.rate_type_for(plan), day_index=0)
                            except RateTypeMissing:
                                continue
                    except GridError as exc:
                        _record(session, owner_user_id, p, m, channel=ch, check_in=check_in, mode=mode,
                                status="failed", reason=f"could not read {ch}: {exc}")
                        if not dry:
                            outcome["failed"] += 1
                            outcome["lines"].append(f"{ch} {m.rms_room}: {exc}")
                        continue
                    if dry:
                        for plan, value in current.items():
                            _record(session, owner_user_id, p, m, channel=ch, check_in=check_in, mode=mode,
                                    status="read", plan=plan, rate_type=m.rate_type_for(plan), current_rms=value)
                        continue
                    new_anchor = picks[rid][ch]
                    if current.get(anchor) is None:
                        _record(session, owner_user_id, p, m, channel=ch, check_in=check_in, mode=mode, status="held",
                                plan=anchor, rate_type=m.rate_type_for(anchor), proposed_rms=new_anchor,
                                reason=(f"the {ch} {anchor} cell shows N/A" if anchor in current
                                        else f"{ch} has no {anchor} row for {m.rms_room}"))
                        outcome["lines"].append(f"{ch} {m.rms_room}: held, "
                                                + ("the cell shows N/A" if anchor in current
                                                   else f"no {anchor} row under {ch}"))
                        continue
                    outside = rule.rms_bounds(new_anchor, floor=m.floor_amount, ceiling=m.ceiling_amount)
                    if outside:
                        _record(session, owner_user_id, p, m, channel=ch, check_in=check_in, mode=mode, status="held",
                                plan=anchor, rate_type=m.rate_type_for(anchor), current_rms=current[anchor],
                                proposed_rms=new_anchor, reason=outside)
                        outcome["lines"].append(f"{ch} {m.rms_room}: held, {outside}")
                        continue
                    wanted = {anchor: new_anchor}
                    for plan in PLANS:
                        if plan != anchor and current.get(plan) is not None:
                            wanted[plan] = rule.follow(new_anchor, current[anchor], current[plan], round_to=round_to)
                    for plan, amount in wanted.items():
                        rate_type = m.rate_type_for(plan)
                        if rule.settled(current[plan], amount, round_to=round_to):
                            _record(session, owner_user_id, p, m, channel=ch, check_in=check_in, mode=mode,
                                    status="unchanged", plan=plan, rate_type=rate_type,
                                    current_rms=current[plan], proposed_rms=amount, reason="ticked by you")
                            outcome["unchanged"] += 1
                            continue
                        state.write(owner_user_id, "running", KIND, message=f"Setting {ch} {m.rms_room} {plan} to {amount:,.0f}…")
                        try:
                            now = write_rate(page, channel=ch, room=m.rms_room, rate_type=rate_type,
                                             day_index=0, amount=amount)
                        except GridError as exc:
                            _record(session, owner_user_id, p, m, channel=ch, check_in=check_in, mode=mode,
                                    status="failed", plan=plan, rate_type=rate_type, current_rms=current[plan],
                                    proposed_rms=amount, reason=str(exc))
                            outcome["failed"] += 1
                            outcome["lines"].append(f"{ch} {m.rms_room} {plan}: {exc}")
                            continue
                        ok = now is not None and int(now) == int(amount)
                        _record(session, owner_user_id, p, m, channel=ch, check_in=check_in, mode=mode,
                                status="applied" if ok else "failed", plan=plan, rate_type=rate_type,
                                current_rms=current[plan], proposed_rms=amount, applied_rms=now,
                                reason="ticked by you" if ok else f"saved {amount:,.0f} but the grid shows {now}")
                        session.commit()  # as above: written, so recorded now
                        outcome["applied" if ok else "failed"] += 1
                        outcome["lines"].append(f"{ch} {m.rms_room} {plan}: {current[plan]:,.0f} → {amount:,.0f}"
                                                + ("" if ok else " (not confirmed)"))
            session.commit()
        outcome["shot"] = _screenshot(page, owner_user_id)
        outcome["day"] = day
        return probe

    probe = attempt_login(
        login_url=login_url, client_number=client_number, username=username, password=password,
        owner_user_id=owner_user_id, storage_state=storage_state, after_login=on_grid,
    )
    del password

    with sync_session() as session:
        # A run that logged in fresh may carry a new trusted-device cookie;
        # keep it the way the login test does.
        if probe.ok and probe.storage_state is not None:
            app = session.scalar(select(RateApplication).where(RateApplication.owner_user_id == owner_user_id))
            if app is not None:
                app.encrypted_session_state = encrypt(json.dumps(probe.storage_state))
                app.session_state_saved_at = datetime.now(UTC)
        if outcome.get("shot"):
            # The picture of the grid afterwards, on every row of this run.
            since = datetime.now(UTC) - timedelta(minutes=15)
            for row in session.scalars(select(RepricingAction).where(
                RepricingAction.owner_user_id == owner_user_id, RepricingAction.mode == mode,
                RepricingAction.check_in == check_in, RepricingAction.created_at >= since,
                RepricingAction.screenshot_path.is_(None),
            )):
                row.screenshot_path = outcome["shot"]
        session.commit()

    if not probe.ok:
        return state.write(owner_user_id, "done", KIND, scope=scope, ok=False, message=f"Could not sign in: {probe.message}")
    if outcome.get("error"):
        return state.write(owner_user_id, "done", KIND, scope=scope, ok=False, message=outcome["error"])
    # on_grid sets "day" only once it has walked every job. Without it the
    # step raised part-way, and the login reported that in its message while
    # still counting as a good login -- which read here as "Would set 0
    # rate(s)", a clean run that had in fact never reached a cell.
    if "day" not in outcome:
        log.warning("repricing_grid_step_failed", owner_user_id=owner_user_id, mode=mode, message=probe.message)
        return state.write(owner_user_id, "done", KIND, scope=scope, ok=False,
                           applied=outcome["applied"], failed=outcome["failed"],
                           message=f"Could not finish in the rate application: {probe.message}")
    verb = "Would set" if dry else "Set"
    summary = (
        f"{verb} {len(outcome['lines'])} rate(s) for {outcome.get('day', 'today')}"
        + (f"; {outcome['unchanged']} already right" if outcome["unchanged"] else "")
        + (f"; {outcome['failed']} failed" if outcome["failed"] else "")
        + ". " + "; ".join(outcome["lines"])
    )
    log.info("repricing_run_done", owner_user_id=owner_user_id, mode=mode, **{k: v for k, v in outcome.items() if k != "lines"})
    return state.write(owner_user_id, "done", KIND, scope=scope, ok=outcome["failed"] == 0, message=summary,
                       applied=outcome["applied"], failed=outcome["failed"], check_in=check_in.isoformat(),
                       has_screenshot=bool(outcome.get("shot")))


def _any_automatic():
    """An owner whose main switch is on, or the switch of any extra channel.

    Either is a reason to run: Agoda can be automatic while Booking.com is
    still applied by hand, and the run itself decides which channels it does.
    """
    return or_(
        RepricingSettings.auto_enabled.is_(True),
        exists().where(
            RepricingChannelRule.owner_user_id == RepricingSettings.owner_user_id,
            RepricingChannelRule.auto_enabled.is_(True),
        ),
    )


@shared_task(name="repricing.auto_tick")
def auto_tick() -> dict[str, Any]:
    """Run ``auto`` for every owner with an automatic switch on. The scheduler's call.

    Skips an owner whose last run is still going (the state says running),
    so a slow RMS cannot pile a second browser on top of the first.
    """
    started = []
    with sync_session() as session:
        owners = list(session.scalars(
            select(RepricingSettings.owner_user_id).where(_any_automatic())
        ))
    for owner_user_id in owners:
        current = state.read(owner_user_id, KIND)
        if current and current.get("status") == "running":
            continue
        # Its own id, like every other trigger. Without one the redelivery
        # guard fell back to the clock, and a tick within ten minutes of a
        # Preview was taken for a second delivery of it and skipped: on 26 Oct
        # 2026 automatic mode returned the Preview's result and wrote nothing.
        run_repricing.apply_async(args=[owner_user_id, "auto"],
                                  kwargs={"trigger": "tick", "trigger_id": uuid4().hex},
                                  queue="browser")
        started.append(owner_user_id)
    return {"started": started, "enabled": len(owners)}


def owners_following(session, hotel_id: int) -> list[int]:
    """Owners with automatic repricing on who follow this hotel for any room.

    As the benchmark, or as the hotel one paired room follows on its own
    (``Lane.hotels``) on any channel. A room following Ananthyam must move
    when Ananthyam does, not at the next half-hour tick.
    """
    owners = list(session.scalars(
        select(RepricingSettings.owner_user_id).where(
            RepricingSettings.benchmark_hotel_id == hotel_id,
            _any_automatic(),
        )
    ))
    for owner_user_id in session.scalars(
        select(RepricingSettings.owner_user_id).where(_any_automatic())
    ):
        if owner_user_id in owners:
            continue
        settings = settings_for(session, owner_user_id)
        hotels = [*data.pair_hotel_ids(getattr(settings, "benchmark_room_pairs", None)),
                  *(h for lane in extra_lanes(session, owner_user_id) for h in lane.hotels.values())]
        if hotel_id in hotels:
            owners.append(owner_user_id)
    return owners


def watched_as_benchmark(session, hotel_id: int) -> bool:
    """Whether some owner with automatic repricing on follows this hotel."""
    return bool(owners_following(session, hotel_id))


def rooms_whose_benchmark_moved(proposals, mapped, last_market: dict[int, Any]) -> list[str]:
    """Our rooms whose benchmark figure is not the one the last run priced from.

    ``last_market`` is ``room_type_id -> market_price`` from the newest
    automatic or manual action tonight. A room with no action yet counts as
    moved -- nothing has priced it tonight. A room whose benchmark has no
    figure (not paired, not on sale) does not: there is nothing to follow.
    """
    return [
        p.room_name for p in proposals
        if p.room_type_id in mapped and p.market is not None
        and last_market.get(p.room_type_id) != p.market
    ]


def _last_market(session, owner_user_id: int, night, channel: str | None = None,
                 *, main: bool = True) -> dict[int, Any]:
    """The benchmark figure each room was last priced from tonight, on ``channel``.

    Per channel, because Sterling on Agoda and Sterling on Booking.com are
    two different figures, and a room priced from one has not been priced
    from the other. ``None`` is every channel, which is what there was
    before channels were told apart.
    """
    stmt = (
        select(RepricingAction.room_type_id, RepricingAction.market_price)
        .where(
            RepricingAction.owner_user_id == owner_user_id,
            RepricingAction.check_in == night,
            RepricingAction.mode.in_(("auto", "manual")),
            RepricingAction.room_type_id.is_not(None),
        )
        .order_by(RepricingAction.created_at.desc(), RepricingAction.id.desc())
    )
    if channel is not None:
        stmt = stmt.where(data.on_channel(channel, main=main))
    last: dict[int, Any] = {}
    for room_type_id, market in session.execute(stmt).all():
        last.setdefault(room_type_id, market)
    return last


@shared_task(name="repricing.benchmark_moved", ignore_result=True)
def benchmark_moved(hotel_id: int, check_in: str) -> dict[str, Any]:
    """Reprice now if a fresh reading of a benchmark hotel changed its figure.

    Queued by the fetch of that hotel for tonight, so the rate follows
    Sterling within a minute or two of the reading instead of waiting for the
    next tick. On the reading, not on a confirmed price change: confirmation
    takes two sightings, and the rule's lower-of-two already handles a spike.

    Nothing is written here. It computes what the rule would use -- the same
    ``compute`` the run calls -- and starts a run only when that figure is
    not the one the last run priced from, so a check that found Sterling
    where it was costs a query rather than a browser.

    EVERY AUTOMATIC CHANNEL IS ASKED, each against its own last figure: a
    reading of Sterling on Agoda moves nothing on Booking.com, and the run
    that starts does every automatic channel anyway.
    """
    night = date.fromisoformat(check_in)
    if night != local_today(get_settings().timezone):
        return {"started": []}
    moved: list[tuple[int, list[str]]] = []
    with sync_session() as session:
        for owner_user_id in owners_following(session, hotel_id):
            settings = settings_for(session, owner_user_id)
            # ``None`` is the main channel, computed exactly as it always was.
            lanes = ([(None, settings.channel)] if settings.auto_enabled else []) + [
                (lane, lane.channel) for lane in extra_lanes(session, owner_user_id) if lane.auto
            ]
            rooms: list[str] = []
            for lane, channel in lanes:
                tomorrow = night + timedelta(days=1)
                proposals, _settings, mappings = (
                    compute(session, owner_user_id, night, tomorrow) if lane is None
                    else compute(session, owner_user_id, night, tomorrow, lane)
                )
                rooms += [
                    (name if lane is None else f"{channel} {name}")
                    for name in rooms_whose_benchmark_moved(
                        proposals, mappings,
                        _last_market(session, owner_user_id, night, channel, main=lane is None))
                ]
            if rooms:
                moved.append((owner_user_id, rooms))
    for owner_user_id, rooms in moved:
        log.info("repricing_benchmark_moved", owner_user_id=owner_user_id, rooms=rooms)
        run_repricing.apply_async(
            args=[owner_user_id, "auto"],
            kwargs={"trigger": "benchmark", "trigger_id": uuid4().hex},
            queue="browser",
        )
    return {"started": [o for o, _ in moved]}
