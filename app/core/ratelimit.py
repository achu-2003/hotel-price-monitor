"""Redis-backed politeness: token buckets, distributed locks, penalty boxes.

Three concerns share this module because they share one Redis connection and
one failure philosophy.

**Fail open on Redis errors, with one exception.** If Redis is unreachable the
rate limiter allows the request: degrading into "slightly too fast" is better
than a total monitoring outage, and dispatch jitter still spreads the load.
The exception is the dispatch lock, which fails CLOSED — a lock we cannot read
must never be assumed free, or two workers drive two browsers at the same
hotel simultaneously.

Anything that must be atomic is a Lua script. A read-then-write token bucket
is a textbook race: with three browser workers it does not merely drift, it
reliably lets three requests through a one-token budget.
"""
from __future__ import annotations

import time
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache

import redis

from app.config import get_settings
from app.core.logging import get_logger

log = get_logger("ratelimit")


@lru_cache(maxsize=1)
def get_redis() -> redis.Redis:
    """One connection pool per process.

    ``decode_responses`` is left off: the robots cache stores raw text and
    already accepts bytes or str, and binary payloads stay intact.
    """
    settings = get_settings()
    return redis.Redis.from_url(
        settings.cache_url,
        socket_timeout=5,
        socket_connect_timeout=3,
        health_check_interval=30,
        retry_on_timeout=True,
    )


# -- token bucket ----------------------------------------------------
# Refills continuously rather than in fixed windows: a fixed window lets a
# whole minute's budget fire in the last second of one window and the first
# second of the next, which is precisely the burst we are avoiding.
_BUCKET_LUA = """
local key      = KEYS[1]
local capacity = tonumber(ARGV[1])
local rate     = tonumber(ARGV[2])
local now      = tonumber(ARGV[3])
local ttl      = tonumber(ARGV[4])

local bucket = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(bucket[1])
local ts     = tonumber(bucket[2])

if tokens == nil then
  tokens = capacity
  ts = now
end

local elapsed = math.max(0, now - ts)
tokens = math.min(capacity, tokens + elapsed * rate)

local allowed = 0
local wait = 0
if tokens >= 1 then
  tokens = tokens - 1
  allowed = 1
else
  wait = (1 - tokens) / rate
end

redis.call('HMSET', key, 'tokens', tokens, 'ts', now)
redis.call('EXPIRE', key, ttl)
return {allowed, tostring(wait)}
"""


@dataclass(frozen=True, slots=True)
class BucketVerdict:
    allowed: bool
    retry_after_seconds: float


def _bucket_key(source_id: int) -> str:
    return f"ratelimit:source:{source_id}"


def _penalty_key(source_id: int) -> str:
    return f"ratelimit:penalty:{source_id}"


def effective_rate_per_min(source_id: int, configured: int) -> int:
    """The source's budget, halved while it is in the penalty box.

    A 429 means we asked for more than the site wants to give. Halving for an
    hour is the honest response; retrying at the same rate is how a temporary
    throttle becomes a permanent block.
    """
    try:
        if get_redis().exists(_penalty_key(source_id)):
            return max(1, configured // 2)
    except redis.RedisError as exc:
        log.warning("penalty_check_failed", source_id=source_id, error=str(exc))
    return max(1, configured)


def penalise_source(source_id: int, *, seconds: int = 3600) -> None:
    """Halve this source's budget for an hour. Called on HTTP 429."""
    try:
        get_redis().setex(_penalty_key(source_id), seconds, b"1")
        log.warning("source_rate_budget_halved", source_id=source_id, seconds=seconds)
    except redis.RedisError as exc:
        log.warning("penalty_set_failed", source_id=source_id, error=str(exc))


# -- adaptive pacing -------------------------------------------------
# A site that refuses us decides by SPACING, not by volume. Goibibo, 10-13 Nov
# 2026, our three hotels on it, about seven page loads an hour:
#
#     time since the previous Goibibo load    loads that got rooms
#     under 10 minutes                        about 50%
#     10 minutes or more                      about 80%
#
# The three hotels came due together and loaded one to five minutes apart,
# and Goibibo refused half of each burst. So a source that has refused us is
# read one page at a time, with a gap between loads that it teaches us:
#
#   * a refusal doubles the gap (at least five minutes, at most two hours);
#   * every page that comes back halves it;
#   * back down at the source's own budget, the pacing switches itself off.
#
# Settles where about one load in two is refused, which is the pace the site
# actually accepts -- different at 3 am and 3 pm, and found anew every day.
#
# HALVES, NOT 15%. With a 15% shrink one refusal outweighed four successes,
# so the gap only came down while the site served four loads in five. On
# production, 4-5 Dec 2026, Goibibo served about six loads in ten AT the
# two-hour ceiling -- spacing them out was not buying any success -- and the
# gap stayed pinned there all day: 18 loads in 19 hours across three hotels,
# 114 checks skipped, ASG's and Sterling's Goibibo prices ten hours old. A
# site that refuses every load still climbs to the ceiling as before.
# A source that never refuses us is never paced: nothing changes for it.
#
# WHY THE CEILING IS HOURS, NOT THE HALF HOUR THE 80% TABLE WOULD SUGGEST.
# On 16 Nov 2026 Goibibo refused the production server (a data-centre IP) for
# five hours straight -- every probe empty -- while the identical adapter was
# served from a home connection, which recovered about a minute after its own
# one refusal. So the penalty on a data-centre address is far deeper than the
# frequency score the table measured, and the half-hour ceiling we had kept
# probing straight back into it: thirty minutes of quiet was never enough to
# let it lapse, and each probe renewed it. The gap now keeps widening to a
# couple of hours, which is a real quiet window rather than a knock every half
# hour -- and the moment one page comes back, the shrink above walks it back
# down to the ordinary ten-minute pace on its own. Two hours because a block
# that outlasts even that is not ours to pace around; it wants a different
# route out than this IP (and no amount of spacing substitutes for one).
#
# One atomic script reserves the slot, so two browser workers cannot both
# take it. Fails open like the token bucket: a Redis outage paces nothing.
#
# WHOSE TURN: THE HOTEL LOADED LONGEST AGO, NOT WHOEVER KNOCKS FIRST.
# 30 Nov - 1 Dec 2026 on production, Goibibo paced: ASG was loaded ten times,
# Ananthyam ten, Sterling twice -- and Sterling is the hotel every Goibibo
# repricing rule follows, so its price sat thirteen hours old on Attention
# while the site was serving the other two. All three were skipped while the
# gap ran and asked again a minute or three after it, and the first to ask
# took the one load. So every hotel waiting on a paced site is remembered,
# and when the gap opens the one whose last load is oldest goes; the rest are
# told to wait out a short grace and are asked again behind it. A hotel that
# is waiting but does not come back within the grace (switched off, its
# worker busy) gives up its turn to whoever asks next, so a slot is never
# left idle for longer than that.
PACE_MIN_AFTER_REFUSAL = 300
PACE_MAX_SECONDS = 7200
PACE_SHRINK = 0.5
#: How long the hotel whose turn it is has to take an open slot.
PACE_TURN_GRACE_SECONDS = 300
#: A waiter not heard from in this long has stopped waiting (longer than the
#: widest gap, since a waiter is only asked again once per gap).
PACE_WAITER_STALE_SECONDS = PACE_MAX_SECONDS + 900
_PACE_TTL_SECONDS = 24 * 3600

_PACE_TAKE_LUA = """
local gap = tonumber(redis.call('GET', KEYS[1]))
local now = tonumber(ARGV[1])
local ttl = tonumber(ARGV[2])
local me = ARGV[3]
local grace = tonumber(ARGV[4])
local stale = tonumber(ARGV[5])
if gap == nil then
  if me ~= '' then redis.call('HDEL', KEYS[3], me) end
  return '0'
end
if me ~= '' then
  redis.call('HSET', KEYS[3], me, tostring(now))
  redis.call('EXPIRE', KEYS[3], ttl)
end
local last = tonumber(redis.call('GET', KEYS[2]) or '0')
local wait = last + gap - now
if wait > 0 then return tostring(wait) end
local open_for = now - (last + gap)
if open_for < grace then
  local seen = redis.call('HGETALL', KEYS[3])
  local best, best_at = nil, nil
  for i = 1, #seen, 2 do
    local who, at = seen[i], tonumber(seen[i + 1])
    if now - at > stale then
      redis.call('HDEL', KEYS[3], who)
    else
      local loaded = tonumber(redis.call('HGET', KEYS[4], who) or '0')
      if best == nil or loaded < best_at or (loaded == best_at and who < best) then
        best, best_at = who, loaded
      end
    end
  end
  if best ~= nil and best ~= me then return tostring(grace - open_for) end
end
redis.call('SET', KEYS[2], tostring(now), 'EX', ttl)
if me ~= '' then
  redis.call('HDEL', KEYS[3], me)
  redis.call('HSET', KEYS[4], me, tostring(now))
  redis.call('EXPIRE', KEYS[4], ttl)
end
return '0'
"""


def _pace_gap_key(source_id: int) -> str:
    return f"ratelimit:pace_gap:{source_id}"


def _pace_last_key(source_id: int) -> str:
    return f"ratelimit:pace_last:{source_id}"


def _pace_waiting_key(source_id: int) -> str:
    return f"ratelimit:pace_waiting:{source_id}"


def _pace_loaded_key(source_id: int) -> str:
    return f"ratelimit:pace_loaded:{source_id}"


def _pace_outcome_key(source_id: int) -> str:
    return f"ratelimit:pace_outcome:{source_id}"


def pace_take(source_id: int, who: str | int | None = None) -> float:
    """Seconds until this source may be loaded again; 0 means go (slot taken).

    ``who`` is the page asking (a hotel_source id). While the source is paced
    it is remembered as waiting, and an open slot goes to the waiter loaded
    longest ago -- see the comment above.
    """
    try:
        raw = get_redis().eval(
            _PACE_TAKE_LUA, 4,
            _pace_gap_key(source_id), _pace_last_key(source_id),
            _pace_waiting_key(source_id), _pace_loaded_key(source_id),
            time.time(), _PACE_TTL_SECONDS, "" if who is None else str(who),
            PACE_TURN_GRACE_SECONDS, PACE_WAITER_STALE_SECONDS,
        )
        return max(0.0, float(raw))
    except (redis.RedisError, TypeError, ValueError) as exc:
        log.warning("pace_check_failed", source_id=source_id, error=str(exc))
        return 0.0


def pace_gap(source_id: int) -> float:
    """The current gap between loads, in seconds; 0 when not paced."""
    try:
        raw = get_redis().get(_pace_gap_key(source_id))
        return float(raw) if raw is not None else 0.0
    except (redis.RedisError, TypeError, ValueError):
        return 0.0


def _last_outcome(r, source_id: int) -> str:
    raw = r.get(_pace_outcome_key(source_id))
    return raw.decode() if isinstance(raw, bytes) else (raw or "")


def pace_refused(source_id: int, who: str | int | None = None) -> float:
    """The site refused a page: widen the gap. Returns the new gap.

    ONE HOTEL'S REFUSAL RIGHT AFTER ANOTHER HOTEL WAS SERVED DOES NOT DOUBLE
    IT. 30 Nov - 1 Dec 2026, Goibibo on production: every refusal (four) was
    Ananthyam's page, while ASG was served ten times out of ten and Sterling
    two out of two. Each of the four doubled the gap for all three hotels, up
    to two hours, and fifteen-percent shrinks on success never walked it
    back. The site was serving us; one page was not. So a refusal that comes
    straight after a different hotel's page was served keeps the gap as it
    is (at least the five-minute floor, so the turns above still apply) and
    spaces the next load from now. A refusal after a refusal -- this hotel
    again, or a second hotel -- is the site, and doubles it as before.
    """
    try:
        r = get_redis()
        current = pace_gap(source_id)
        previous = _last_outcome(r, source_id)
        me = "" if who is None else str(who)
        isolated = bool(me) and previous.startswith("ok:") and previous != f"ok:{me}"
        if isolated:
            gap = min(PACE_MAX_SECONDS, max(PACE_MIN_AFTER_REFUSAL, current))
        else:
            gap = min(PACE_MAX_SECONDS, max(PACE_MIN_AFTER_REFUSAL, current * 2))
        r.set(_pace_gap_key(source_id), str(gap), ex=_PACE_TTL_SECONDS)
        # The refused load counts as the last one: the gap runs from it.
        r.set(_pace_last_key(source_id), str(time.time()), ex=_PACE_TTL_SECONDS)
        r.set(_pace_outcome_key(source_id), f"refused:{me}", ex=_PACE_TTL_SECONDS)
        log.warning("source_paced", source_id=source_id, gap_s=round(gap),
                    refused=me or None, one_page_only=isolated)
        return gap
    except redis.RedisError as exc:
        log.warning("pace_widen_failed", source_id=source_id, error=str(exc))
        return 0.0


def pace_succeeded(source_id: int, base_seconds: float,
                   who: str | int | None = None) -> None:
    """A page came back: narrow the gap; at the source's own budget, stop pacing."""
    try:
        get_redis().set(_pace_outcome_key(source_id),
                        f"ok:{'' if who is None else who}", ex=_PACE_TTL_SECONDS)
    except redis.RedisError as exc:
        log.warning("pace_outcome_failed", source_id=source_id, error=str(exc))
    gap = pace_gap(source_id)
    if gap <= 0:
        return
    try:
        r = get_redis()
        narrower = gap * PACE_SHRINK
        if narrower <= max(1.0, base_seconds):
            r.delete(_pace_gap_key(source_id))
            log.info("source_unpaced", source_id=source_id)
        else:
            r.set(_pace_gap_key(source_id), str(narrower), ex=_PACE_TTL_SECONDS)
    except redis.RedisError as exc:
        log.warning("pace_narrow_failed", source_id=source_id, error=str(exc))


def take_token(source_id: int, rate_per_min: int) -> BucketVerdict:
    """Spend one request against this source's budget.

    Returns how long to wait when refused, so the caller can defer the task
    rather than block a browser worker doing nothing.
    """
    capacity = max(1, rate_per_min)
    rate = capacity / 60.0
    try:
        raw = get_redis().eval(
            _BUCKET_LUA, 1, _bucket_key(source_id),
            capacity, rate, time.time(), 3600,
        )
    except redis.RedisError as exc:
        # Fail open: a Redis outage must not stop all price monitoring.
        log.warning("rate_limit_unavailable", source_id=source_id, error=str(exc))
        return BucketVerdict(True, 0.0)

    allowed = bool(int(raw[0]))
    try:
        wait = float(raw[1])
    except (TypeError, ValueError):
        wait = 60.0 / rate if rate else 60.0
    return BucketVerdict(allowed, 0.0 if allowed else max(1.0, wait))


# -- distributed lock ------------------------------------------------
# Compare-and-delete on release: without it, a task that overran its TTL would
# delete a lock a DIFFERENT worker had since acquired.
_UNLOCK_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


class LockNotAcquired(RuntimeError):
    """Someone else holds this lock. Not an error — skip this run."""


@contextmanager
def dispatch_lock(name: str, ttl_seconds: int) -> Generator[str, None, None]:
    """Hold ``name`` for at most ``ttl_seconds``.

    Raises :class:`LockNotAcquired` when it is already held, including when
    Redis is unreachable. This is the one place we fail CLOSED: a missed check
    costs one stale data point, while a phantom-free lock puts two browsers on
    the same hotel at once.
    """
    token = uuid.uuid4().hex
    client = get_redis()
    try:
        acquired = client.set(name, token, nx=True, ex=ttl_seconds)
    except redis.RedisError as exc:
        log.warning("lock_unavailable", lock=name, error=str(exc))
        raise LockNotAcquired(f"Redis unavailable while acquiring {name}") from exc

    if not acquired:
        raise LockNotAcquired(name)

    try:
        yield token
    finally:
        try:
            client.eval(_UNLOCK_LUA, 1, name, token)
        except redis.RedisError as exc:  # noqa: BLE001 - the TTL cleans up
            log.warning("lock_release_failed", lock=name, error=str(exc))


# -- per-recipient notification throttle -----------------------------
def recipient_quota_remaining(recipient_id: int, max_per_hour: int) -> int:
    """How many more messages this person may receive this hour.

    Separate from the token bucket because the semantics differ: this is a
    hard cap on how much we are willing to interrupt someone, not a politeness
    budget that refills smoothly.
    """
    key = f"notify:quota:{recipient_id}:{int(time.time() // 3600)}"
    try:
        used = int(get_redis().get(key) or 0)
        return max(0, max_per_hour - used)
    except (redis.RedisError, ValueError) as exc:
        log.warning("quota_read_failed", recipient_id=recipient_id, error=str(exc))
        return max_per_hour  # fail open: a Redis blip must not silence alerts


def consume_recipient_quota(recipient_id: int) -> None:
    key = f"notify:quota:{recipient_id}:{int(time.time() // 3600)}"
    try:
        pipe = get_redis().pipeline()
        pipe.incr(key)
        pipe.expire(key, 7200)
        pipe.execute()
    except redis.RedisError as exc:
        log.warning("quota_write_failed", recipient_id=recipient_id, error=str(exc))
