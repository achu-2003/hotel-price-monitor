"""Dispatch, health, and the circuit breaker.

The scheduler's job is to answer one question every 60 seconds: *what should be
fetched right now, and by whom?* Everything about how that question is answered
lives here rather than in the Celery task, so it can be tested against a
database without a broker or a browser.

WHY GROUPS
==========
Several monitor targets frequently resolve to the same page load: two targets
on one hotel watching the same weekend at the same occupancy differ only in
their alert thresholds. One page load already lists every room, so fetching per
target would multiply the load we put on a hotel's site for no extra
information. Targets are therefore grouped by everything that changes the
request — hotel source, dates, occupancy — and each group becomes one task.

CIRCUIT BREAKER
===============
Five consecutive failures open the circuit and the target is paused for an
hour. After that it goes half-open: exactly one probe is allowed, and the next
result decides whether it closes or opens again. The point is to stop hammering
a site that is broken, blocked, or gone, without needing a human to remember to
re-enable it once it recovers.
"""
from __future__ import annotations

import random
import time

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.orm import Session

from app.adapters import registry
from app.config import Settings, get_settings
from app.core.errors import ErrorClass, FetchError
from app.core.logging import get_logger
from app.core.redaction import scrub
from app.db.models import (
    CircuitState,
    Hotel,
    HotelSource,
    MonitoringError,
    MonitorTarget,
    Source,
)
from app.services.comparison import Thresholds
from app.services.dates import StayWindow, local_today, resolve_stay_window

log = get_logger("monitoring")

#: Consecutive failures before a target is paused.
FAILURE_THRESHOLD = 5
#: How long an open circuit stays open before a single probe is allowed.
CIRCUIT_COOLDOWN = timedelta(hours=1)
#: How long a half-open probe may go unanswered before it is taken as lost and
#: another is sent. Well past a fetch message's half-hour life in the queue
#: (tasks_fetch._STALE_AFTER_SECONDS) plus the fetch itself.
PROBE_LOST_AFTER = timedelta(hours=1)
#: Intervals a "retries by itself" error is given to do so before Attention
#: shows it. One short of "gone quiet" (three), so the evidence is on screen
#: by the time the silence is.
TRANSIENT_PATIENCE_INTERVALS = 2


def dispatchable_conditions() -> tuple:
    """The WHERE clauses that decide whether the dispatcher fetches a target.

    Shared with Attention, which must judge silence by the same rule: a target
    whose hotel was deactivated, whose source was switched off or never had its
    Terms reviewed is never fetched, so its silence is a decision someone made,
    not a fault. Listing it under "Gone quiet" -- with a Run now button that
    could not run it -- was an alarm with no cure.
    """
    return (
        MonitorTarget.is_enabled.is_(True),
        HotelSource.is_active.is_(True),
        Hotel.is_active.is_(True),
        Source.is_enabled.is_(True),
        # The compliance gate from the vetting checklist; see find_due_groups.
        Source.tos_reviewed_at.is_not(None),
    )


def is_fetched(adapter_key: str) -> bool:
    """Whether the dispatcher ever loads pages for this adapter.

    A manual-entry source is priced from the dashboard and never fetched, so
    it has no schedule to fall behind. An adapter key the registry does not
    know IS counted as fetched: the dispatcher skips it with a warning, and
    the silence that follows is exactly what "Gone quiet" is for.
    """
    try:
        return registry.queue_for(adapter_key) != "manual"
    except Exception:  # noqa: BLE001 - unknown key; see the docstring
        return True


def needs_a_person(
    error: MonitoringError,
    target: MonitorTarget | None,
    now: datetime,
    *,
    watched: bool = True,
) -> bool:
    """Whether an open error belongs on Attention yet.

    A transient error -- a throttle, a timeout -- is resolved by the next
    successful check of its target (record_success), so until that check is
    overdue it is a retry in progress, not a problem. On 29 Oct Goibibo
    throttled one load in three for ASG and Sterling, each followed by a good
    reading within the half hour, and every one sat on Attention in red
    meanwhile. Shown once the target has gone TRANSIENT_PATIENCE_INTERVALS
    without a success; anything a person must act on (a block, drift, a config
    fault) is shown at once, as is an error that names no target.

    ``watched`` is False for a target the dispatcher no longer fetches (see
    :func:`dispatchable_conditions`). Its transient errors are never answered
    by a next success -- there is none coming -- so they would sit on
    Attention forever over a target somebody deliberately stopped. They are
    left off. An error a person must act on still shows: switching a target
    off is not the same as reading why it failed.
    """
    if not error.is_transient or target is None:
        return True
    if not watched:
        return False
    baseline = target.last_success_at or target.created_at
    if baseline is None:
        return True
    patience = timedelta(minutes=target.interval_minutes * TRANSIENT_PATIENCE_INTERVALS)
    return now - baseline > patience


#: How long a source in deliberate back-off may go without a success before it
#: is put under "Gone quiet" anyway; see :func:`gone_quiet`.
PACED_PATIENCE = timedelta(hours=12)


def gone_quiet(target: MonitorTarget, now: datetime, *, source_paced: bool) -> bool:
    """Whether a stale target belongs under "Gone quiet" on Attention.

    "Gone quiet" is for a target that stopped checking with NO explanation --
    the dangerous case, because the dashboard looks healthy while the price it
    shows quietly freezes. A source we are deliberately spacing out after it
    refused us is not that: its silence is known and self-healing (the adaptive
    pacing in core/ratelimit widens the gap after a refusal and narrows it on
    the next good page). On 16 Nov 2026 Goibibo refused the server for hours and
    its three hotels, each genuinely stale, filled this list with an alarm
    nobody could act on while the back-off was already handling it. A stopped
    scheduler -- the fault this list exists to catch -- never paces a source, so
    it still shows.

    BUT ONLY FOR SO LONG. The back-off is self-healing only if it heals. From
    28 Nov 2026 Goibibo refused every read for three days, the back-off kept
    all three hotels off this list the whole time, and Attention said "Nothing
    needs you" while Repricing went on following three-day-old Goibibo prices.
    Past ``PACED_PATIENCE`` without a success, a paced target is shown too.

    A PAUSED TARGET IS NOT GONE QUIET. An open circuit stops the checks, so
    three intervals later the target was also stale, and Attention listed it
    twice -- under "Paused", and under "Gone quiet" with the words "these are
    not erroring" over a target that had failed five times running -- and the
    badge counted it twice. It has an explanation and its own list.
    """
    if target.circuit_state != CircuitState.CLOSED:
        return False
    if not target.is_stale(now):
        return False
    if not source_paced:
        return True
    baseline = target.last_success_at or target.created_at
    return baseline is None or now - baseline > PACED_PATIENCE


@dataclass(frozen=True, slots=True)
class DueGroup:
    """One page load: everything needed to fetch it, resolved up front.

    Fully self-describing on purpose. The fetch task receives primitives over
    the broker, not ORM objects, so a worker deploy that lags the scheduler
    cannot deserialise a stale model.
    """

    hotel_id: int
    hotel_name: str
    hotel_source_id: int
    source_id: int
    adapter_key: str
    queue: str
    url: str | None
    external_id: str | None
    currency: str
    adapter_config: dict[str, Any]
    stay: StayWindow
    adults: int
    children: int
    rooms: int
    meal_plan_filter: str | None
    target_ids: list[int]
    rate_limit_per_min: int

    @property
    def lock_key(self) -> str:
        """One in-flight fetch per hotel source and stay window.

        Keyed on the request rather than the target, because two targets that
        resolve to the same page must not both drive a browser at it.
        """
        return (
            f"fetch:{self.hotel_source_id}:{self.stay.check_in.isoformat()}"
            f":{self.stay.check_out.isoformat()}:{self.adults}:{self.children}"
        )


@dataclass(frozen=True, slots=True)
class _GroupKey:
    hotel_source_id: int
    check_in: Any
    check_out: Any
    adults: int
    children: int
    rooms: int
    meal_plan_filter: str | None


def find_due_groups(session: Session, now: datetime | None = None) -> list[DueGroup]:
    """Targets that are due, resolved into concrete page loads.

    Also performs the half-open transition, because "is this target due?" and
    "has this target's circuit cooled down?" are the same decision and
    splitting them across two passes invites them to disagree.
    """
    settings = get_settings()
    now = now or datetime.now(UTC)
    today = local_today(settings.timezone)

    rows = session.execute(
        select(MonitorTarget, HotelSource, Source, Hotel)
        .join(HotelSource, MonitorTarget.hotel_source_id == HotelSource.id)
        .join(Source, HotelSource.source_id == Source.id)
        .join(Hotel, HotelSource.hotel_id == Hotel.id)
        .where(
            # Enabled all the way up, and a source a human has signed off on
            # (the compliance gate, enforced in the query rather than
            # remembered by an operator). Shared with Attention.
            *dispatchable_conditions(),
            MonitorTarget.next_run_at.is_(None) | (MonitorTarget.next_run_at <= now),
        )
        .with_for_update(of=MonitorTarget, skip_locked=True)
    ).all()

    groups: dict[_GroupKey, DueGroup] = {}

    for target, hotel_source, source, hotel in rows:
        if not _circuit_allows(target, now):
            continue

        try:
            queue = registry.queue_for(source.adapter_key)
        except Exception as exc:  # noqa: BLE001 - an unknown key must not stop the sweep
            log.warning(
                "unknown_adapter_key",
                target_id=target.id,
                adapter_key=source.adapter_key,
                error=str(exc),
            )
            continue

        if queue == "manual":
            # Prices for this source arrive from the dashboard. Nothing to
            # schedule, and no reason to log about it every minute.
            continue

        stay = resolve_stay_window(
            strategy=target.date_strategy,
            today=today,
            fixed_check_in=target.fixed_check_in,
            fixed_check_out=target.fixed_check_out,
            lead_time_days=target.lead_time_days,
            length_of_stay_nights=target.length_of_stay_nights,
        )
        if stay is None:
            # A fixed window whose dates have passed. Disable it rather than
            # re-evaluating it every minute for the rest of time.
            target.is_enabled = False
            target.next_run_at = None
            log.info("target_window_expired", target_id=target.id)
            continue

        key = _GroupKey(
            hotel_source_id=hotel_source.id,
            check_in=stay.check_in,
            check_out=stay.check_out,
            adults=target.adults,
            children=target.children,
            rooms=target.rooms,
            meal_plan_filter=target.meal_plan_filter,
        )

        if (existing := groups.get(key)) is not None:
            existing.target_ids.append(target.id)
            continue

        groups[key] = DueGroup(
            hotel_id=hotel.id,
            hotel_name=hotel.name,
            hotel_source_id=hotel_source.id,
            source_id=source.id,
            adapter_key=source.adapter_key,
            queue=queue,
            url=hotel_source.url,
            external_id=hotel_source.external_id,
            currency=hotel_source.currency,
            adapter_config=dict(hotel_source.adapter_config or {}),
            stay=stay,
            adults=target.adults,
            children=target.children,
            rooms=target.rooms,
            meal_plan_filter=target.meal_plan_filter,
            target_ids=[target.id],
            rate_limit_per_min=source.rate_limit_per_min,
        )

    return list(groups.values())


def _circuit_allows(target: MonitorTarget, now: datetime) -> bool:
    """Whether this target may run, transitioning it to half-open if it is time."""
    if target.circuit_state == CircuitState.CLOSED:
        return True

    opened = target.circuit_opened_at
    if target.circuit_state == CircuitState.HALF_OPEN:
        # A probe is already out. Waiting for its verdict is the entire point
        # of half-open; sending a second would tell us nothing new -- while it
        # can still arrive.
        #
        # A PROBE CAN BE LOST. Ananthyam's Goibibo target went half-open on
        # 5 Dec 2026 and stayed there: its probe never reported back, so it
        # was never read again and the two suites that follow it sat held on
        # Repricing. A fetch message expires unread after half an hour in a
        # paced queue, and a fetch skipped as already-started, lock-busy or
        # site-held writes no verdict either. None of those can answer after
        # PROBE_LOST_AFTER, so past it the probe is lost and another goes out.
        if opened is not None and now - opened < PROBE_LOST_AFTER:
            return False
        target.circuit_opened_at = now
        log.info("circuit_probe_lost", target_id=target.id)
        return True

    if opened is not None and now - opened < CIRCUIT_COOLDOWN:
        return False

    # Stamped with the probe's departure, which is what PROBE_LOST_AFTER is
    # counted from (Attention's "since" then reads "probing since").
    target.circuit_state = CircuitState.HALF_OPEN
    target.circuit_opened_at = now
    log.info("circuit_half_open", target_id=target.id)
    return True


#: How far past its interval a group may be pushed, as a fraction of that
#: interval. Small on purpose: 5% of thirty minutes is at most ninety seconds,
#: which costs about 2% of the checks in a day and is enough to pull a batch
#: apart within a few cycles.
_SPREAD_FRACTION = 0.05


def schedule_next_run(
    session: Session, target_ids: list[int], now: datetime | None = None
) -> None:
    """Push these targets forward by their interval, plus a little.

    Called at DISPATCH time, not at completion. If it waited for the fetch to
    finish, a task that hung would leave its target permanently due and the
    dispatcher would enqueue it again every 60 seconds — the lock would absorb
    the damage, but the queue would fill with skipped work.

    WHY THE INTERVAL ALONE IS NOT ENOUGH
    ====================================
    A single ``now`` for the whole batch gave every target the same
    ``next_run_at`` to the microsecond. Nothing pulls them apart again, so one
    moment of alignment -- a restart, an outage, the day the deployment was
    seeded -- locks every hotel into the same second of every interval for as
    long as the deployment lives. Ten hotels here all read
    ``15:52:20.505328``.

    ``dispatch_jitter_seconds`` hides it today by staggering the ENQUEUE, but
    it is a fixed window: the fetches still all begin inside it, and once the
    number of hotels exceeds what the browser workers can finish in that
    window the surplus tasks pass their ``expires`` deadline and are dropped
    by the broker. A dropped task writes no check_run and no error, so
    coverage would thin out with nothing on any screen to say so.

    So the spacing is put where it lasts, on the schedule itself. Each call
    draws ONE offset and gives it to every target it was passed, which matters:
    the dispatcher calls this once per group, and a group is the set of targets
    that share a single page load. Spreading targets WITHIN a group would turn
    one fetch into several -- the opposite of the intent.
    """
    now = now or datetime.now(UTC)
    targets = session.execute(
        select(MonitorTarget).where(MonitorTarget.id.in_(target_ids))
    ).scalars().all()

    # Drawn once, applied to all of them. See the docstring.
    spread = random.random() * _SPREAD_FRACTION
    for target in targets:
        interval = timedelta(minutes=target.interval_minutes)
        target.next_run_at = now + interval + interval * spread


def record_success(
    session: Session, target_ids: list[int], now: datetime | None = None
) -> None:
    """Clear the failure state, close any half-open circuit, and resolve the
    errors this success has answered.

    A transient error -- a timeout, a 502 page from the site itself -- is
    marked "retries by itself", and it did: this check is the retry. Left
    open, it sat on Attention until somebody pressed Resolve, and a page
    full of problems that had already gone away is how the one that has
    not gets missed.

    Schema drift too. It says "the selectors no longer match this site",
    and a check that has just read rooms off the same site says they do --
    whether because the drift was a slow page all along, or because a repair
    fixed it. A config fault likewise: the config it says is incomplete has
    just read the page. A block or a robots refusal still needs a person,
    and stays.

    EXCEPT THE COLLAPSED-OFFERS ALERT. It is filed as schema drift too, but a
    successful ingest is exactly when it is raised: the page read fine and
    the name selector folded six rooms into one. The next success says
    nothing about whether that is fixed, so it stays until a repair or a
    person resolves it -- rather than closing and reopening every half hour.
    It is the drift row whose context names the collapsed offers.

    STRICTLY BEFORE ``now`` as well, which kept that alert alive through the
    ingest that raised it before it was excluded outright.
    """
    now = now or datetime.now(UTC)
    targets = session.execute(
        select(MonitorTarget).where(MonitorTarget.id.in_(target_ids))
    ).scalars().all()
    for target in targets:
        target.last_success_at = now
        target.consecutive_failures = 0
        if target.circuit_state != CircuitState.CLOSED:
            log.info("circuit_closed", target_id=target.id)
        target.circuit_state = CircuitState.CLOSED
        target.circuit_opened_at = None
    cleared = session.execute(
        update(MonitoringError)
        .where(
            MonitoringError.monitor_target_id.in_(target_ids),
            or_(
                MonitoringError.is_transient.is_(True),
                and_(
                    MonitoringError.error_class == ErrorClass.PARSE_SCHEMA_DRIFT,
                    ~func.coalesce(MonitoringError.context.has_key("names_seen"), False),
                ),
                # "The config is missing its selectors" is answered the same
                # way: this check just read rooms with that same config. On
                # 6 Dec Hotel Hills' Agoda page rendered blank once (0
                # characters), was filed as a config fault, and stayed on
                # Attention after every check since had read the hotel fine.
                MonitoringError.error_class == ErrorClass.ADAPTER_CONFIG,
            ),
            MonitoringError.resolved_at.is_(None),
            MonitoringError.occurred_at < now,
        )
        .values(resolved_at=now)
        .execution_options(synchronize_session=False)
    ).rowcount
    if cleared:
        log.info("transient_errors_resolved", target_ids=target_ids, count=cleared)


def record_failure(
    session: Session,
    target_ids: list[int],
    error: FetchError,
    now: datetime | None = None,
) -> None:
    """Count the failure and open the circuit when it is time.

    Two error classes skip the counter and open immediately: a robots.txt
    refusal and a bot wall. Both are a site saying no, and counting to five
    before believing it would mean four more unwelcome requests.
    """
    now = now or datetime.now(UTC)
    immediate = error.error_class in {ErrorClass.ROBOTS_DISALLOWED, ErrorClass.BLOCKED}

    targets = session.execute(
        select(MonitorTarget).where(MonitorTarget.id.in_(target_ids))
    ).scalars().all()

    for target in targets:
        target.last_failure_at = now
        target.consecutive_failures += 1

        was_probing = target.circuit_state == CircuitState.HALF_OPEN
        if immediate or was_probing or target.consecutive_failures >= FAILURE_THRESHOLD:
            if target.circuit_state != CircuitState.OPEN:
                log.warning(
                    "circuit_opened",
                    target_id=target.id,
                    error_class=str(error.error_class),
                    consecutive_failures=target.consecutive_failures,
                )
            target.circuit_state = CircuitState.OPEN
            target.circuit_opened_at = now


def record_error(
    session: Session,
    *,
    error: FetchError,
    hotel_id: int | None,
    source_id: int | None,
    target_id: int | None,
    check_run_id: str | None,
    now: datetime | None = None,
) -> MonitoringError:
    """Write the row the Health tab reads.

    The screenshot and HTML paths are lifted out of the error context because
    they are what turn "the adapter broke" into a ten-minute fix.
    """
    context = scrub(dict(error.context or {}))
    now = now or datetime.now(UTC)

    # ONE ROW PER TARGET FOR A REPEATING ERROR. On 13 Nov 2026
    # Goibibo refused three hotels every fifteen minutes from 08:30 and
    # Attention grew a fresh row for each refusal: eighteen items saying one
    # thing. A repeat of an open transient error of the same class on the same
    # target now updates that row -- latest message and evidence, a count in
    # ``retry_count``, the first sighting kept in ``context["first_seen_at"]``.
    # The next success resolves it exactly as before (record_success).
    #
    # AND FOR AN ERROR A PERSON MUST ACT ON, TOO. These were one row each on
    # the theory that every one is news, and the first one is. The forty-first
    # is not: from 2 Dec 2026 Booking.com's page for Ananthyam failed every
    # check, the paused target's hourly probe failed again each time, and
    # Attention filled with forty-one identical drift rows, burying the five
    # other errors that were. A person acts on the fault, once; the count
    # says how long it has gone on. Whatever closes the row -- Resolve, a
    # repair, a success -- closes the fault, and a recurrence after that
    # opens a fresh row, which IS news.
    #
    # Same target, same class, same transience -- and the same KIND of drift:
    # the collapsed-offers alert is filed as drift too, but it is raised on a
    # successful read and survives the next success (record_success), so it
    # must never absorb, or be absorbed by, a "nothing matched" row.
    if target_id is not None:
        candidates = session.execute(
            select(MonitoringError)
            .where(
                MonitoringError.monitor_target_id == target_id,
                MonitoringError.error_class == error.error_class,
                MonitoringError.is_transient.is_(error.is_transient),
                MonitoringError.resolved_at.is_(None),
            )
            .order_by(MonitoringError.occurred_at.desc())
            .limit(5)
        ).scalars().all()
        collapsed = "names_seen" in context
        open_row = next(
            (row for row in candidates
             if ("names_seen" in (row.context or {})) == collapsed),
            None,
        )
        if open_row is not None:
            first_seen = (open_row.context or {}).get("first_seen_at") \
                or open_row.occurred_at.isoformat()
            open_row.context = {**context, "first_seen_at": first_seen}
            open_row.occurred_at = now
            open_row.message = str(error)[:4000]
            open_row.check_run_id = check_run_id
            open_row.retry_count = (open_row.retry_count or 0) + 1
            if context.get("screenshot_path"):
                open_row.screenshot_path = context["screenshot_path"]
            if context.get("html_path"):
                open_row.html_path = context["html_path"]
            return open_row

    row = MonitoringError(
        monitor_target_id=target_id,
        hotel_id=hotel_id,
        source_id=source_id,
        check_run_id=check_run_id,
        occurred_at=now or datetime.now(UTC),
        error_class=error.error_class,
        is_transient=error.is_transient,
        message=str(error)[:4000],
        context=context or None,
        screenshot_path=context.get("screenshot_path"),
        html_path=context.get("html_path"),
    )
    session.add(row)
    return row


#: How long a read of the stored defaults is reused, in seconds.
#:
#: These are consulted once per offer, so reading the row every time would put
#: a query in the hottest loop in the system for a value that changes when
#: somebody edits a form. A minute is short enough that a change takes effect
#: while the person who made it is still looking at the page, and long enough
#: that a fetch of forty rooms does not make forty queries.
_DEFAULTS_TTL_SECONDS = 60.0

@dataclass(frozen=True, slots=True)
class StoredDefaults:
    """The whole of the ``alert_defaults`` row that a worker cares about.

    One object rather than a function per column: the row is read on a TTL, and
    two independently cached readers would make two queries and could answer
    from two different reads of the same row -- a dispatch that filtered on the
    new thresholds while deciding the message shape from the old switch.
    """

    thresholds: Thresholds
    #: How often the market summary goes out, in hours; 0 means never.
    #: See ``AlertDefaults.summary_interval_hours``.
    summary_interval_hours: int = 0
    #: Whether a price in a message carries tax, the same switch that decides
    #: it on every screen. See ``AlertDefaults.show_prices_with_tax``.
    show_prices_with_tax: bool = False
    #: Whether the rate alerts go out by email at all.
    #: See ``AlertDefaults.email_alerts_enabled``. Defaults TRUE, because the
    #: fallback is reached when the row cannot be read, and a database blip
    #: must not silently stop a channel somebody is relying on.
    email_alerts_enabled: bool = True
    #: See ``AlertDefaults.whatsapp_alerts_enabled``. TRUE for the same reason.
    whatsapp_alerts_enabled: bool = True


#: (expires_at, defaults). Module-level, so each worker process keeps its
#: own -- there is nothing to coordinate, they all read the same row.
_cached_defaults: tuple[float, StoredDefaults] | None = None


def forget_stored_defaults() -> None:
    """Drop the cache. Called after a write, so an edit is not waited out."""
    global _cached_defaults
    _cached_defaults = None


def stored_defaults(settings: Settings | None = None) -> StoredDefaults:
    """The deployment-wide alert settings, read at most once a minute.

    Read from ``alert_defaults`` -- one row, edited from Settings -- and only
    from the environment when that table has no row yet, which is the window
    between deploying this code and running its migration. A deployment that
    tuned DEFAULT_MIN_DELTA_ABS keeps exactly that value either way: the
    migration seeds the row from the environment it finds.

    Never raises. A database that cannot be read here would otherwise take
    down a fetch that had already succeeded, to decide how sensitive an alert
    should be -- so the environment answers and the check goes on.
    """
    global _cached_defaults

    now = time.monotonic()
    if _cached_defaults is not None and _cached_defaults[0] > now:
        return _cached_defaults[1]

    settings = settings or get_settings()
    defaults = StoredDefaults(
        thresholds=Thresholds(
            min_delta_abs=Decimal(str(settings.default_min_delta_abs)),
            min_delta_pct=Decimal(str(settings.default_min_delta_pct)),
            confirm_checks=settings.default_confirm_checks,
        ),
        # No environment fallback, and deliberately none: the cadence is an
        # operating decision made on the page, and a deployment whose table has
        # not been migrated yet has never been asked the question. Never is
        # what it did yesterday.
        summary_interval_hours=0,
    )

    try:
        from app.db.models import AlertDefaults
        from app.db.session import sync_session

        with sync_session() as session:
            row = session.get(AlertDefaults, 1)
            if row is not None:
                defaults = StoredDefaults(
                    thresholds=Thresholds(
                        min_delta_abs=row.min_delta_abs,
                        min_delta_pct=row.min_delta_pct,
                        confirm_checks=row.confirm_checks,
                    ),
                    summary_interval_hours=row.summary_interval_hours,
                    show_prices_with_tax=bool(row.show_prices_with_tax),
                    email_alerts_enabled=bool(row.email_alerts_enabled),
                    whatsapp_alerts_enabled=bool(row.whatsapp_alerts_enabled),
                )
    except Exception as exc:  # noqa: BLE001 - see the docstring
        log.warning("alert_defaults_unreadable", error=str(exc)[:200])

    _cached_defaults = (now + _DEFAULTS_TTL_SECONDS, defaults)
    return defaults


def default_thresholds(settings: Settings | None = None) -> Thresholds:
    """The global alert sensitivity, for callers with no target in hand."""
    return stored_defaults(settings).thresholds


def summary_interval_hours(settings: Settings | None = None) -> int:
    """How often the market summary goes out, in hours. ``0`` means never.

    Clamped to a day. A window longer than that stops being "what moved
    recently" and becomes a history report, and the one way to reach a number
    like that is a typo in a box that accepts integers.
    """
    return max(0, min(24, stored_defaults(settings).summary_interval_hours))


def alert_prices_with_tax(settings: Settings | None = None) -> bool:
    """Whether the prices in a message include tax.

    The SAME switch the dashboard reads, deliberately. A manager who set the
    matrix to show all-in rates and then received a WhatsApp quoting pre-tax
    ones had two numbers for one room and no way to tell which was which --
    and the message, being the one that arrives unprompted, is the one they
    act on.

    Read through the cached row rather than its own query, so a dispatch
    cannot filter on one read of ``alert_defaults`` and render from another.
    Missing row means off, which is what every message said before this.
    """
    return stored_defaults(settings).show_prices_with_tax


def email_alerts_enabled(settings: Settings | None = None) -> bool:
    """Whether the rate alerts go out by email at all.

    A deployment-wide kill switch over every recipient's channel choice, for
    the morning an inbox is drowning or a mail provider starts bouncing. It
    stops the RATE alerts only: the operator messages about monitoring itself
    are a different question and answer to nobody's inbox preference.

    Read through the cached row for the same reason the tax switch is, so one
    sweep cannot filter on one read and render from another. Missing row means
    ON, which is what every deployment did before this existed.
    """
    return stored_defaults(settings).email_alerts_enabled


def whatsapp_alerts_enabled(settings: Settings | None = None) -> bool:
    """Whether the rate alerts go out on WhatsApp at all.

    The email switch's twin: rate alerts and summaries only, through the same
    cached row, and missing row means ON.
    """
    return stored_defaults(settings).whatsapp_alerts_enabled


def build_thresholds(target: MonitorTarget, settings: Settings | None = None) -> Thresholds:
    """Per-target alert sensitivity, falling back to the global defaults.

    Sensitivity belongs on the target because a ₹200 move matters at a ₹2,000
    hotel and is noise at a ₹20,000 one. A target that states nothing inherits
    the deployment default, which is editable on the Settings page -- so the
    common case needs no per-hotel decision at all.
    """
    fallback = default_thresholds(settings)
    return Thresholds(
        min_delta_abs=(
            target.min_delta_abs
            if target.min_delta_abs is not None
            else fallback.min_delta_abs
        ),
        min_delta_pct=(
            target.min_delta_pct
            if target.min_delta_pct is not None
            else fallback.min_delta_pct
        ),
        confirm_checks=(
            target.confirm_checks
            if target.confirm_checks is not None
            else fallback.confirm_checks
        ),
    )


def stale_targets(session: Session, now: datetime | None = None) -> list[MonitorTarget]:
    """Enabled targets with no success in three intervals.

    Alerting on silence, not only on errors: the failure mode that actually
    costs money is the one where the dashboard looks fine and the prices are
    simply frozen.

    Only targets the dispatcher actually fetches (``dispatchable_conditions``,
    ``is_fetched``): a switched-off source or a manual-entry one is silent by
    decision, and an email about it every day is how the real one gets ignored.
    """
    now = now or datetime.now(UTC)
    rows = session.execute(
        select(MonitorTarget, Source.adapter_key)
        .join(HotelSource, MonitorTarget.hotel_source_id == HotelSource.id)
        .join(Hotel, HotelSource.hotel_id == Hotel.id)
        .join(Source, HotelSource.source_id == Source.id)
        .where(*dispatchable_conditions())
    ).all()
    return [t for t, adapter_key in rows if is_fetched(adapter_key) and t.is_stale(now)]
