"""Room enquiries a guest finished on WhatsApp, read from Sales Daddy.

THE FLOW
========
AGS Holiday Resort's WhatsApp number runs on Sales Daddy. A guest who taps
"Book now" walks through a chat flow there (name, mobile, room, dates, adults,
children, email, address, town and state, meal plan -- the last two added
17 Dec 2026 for the RMS reservation page), and each answer is saved on their lead under
``lead.custom.*``. Only the LAST step moves the lead to the "Room enquiry"
stage, and only that stage change makes Sales Daddy's automation call our
webhook, so a guest who stops half way is never sent here.

The webhook carries the lead's id and contact details but not its answers
(Sales Daddy's ``automation.fired`` body has no ``custom``), so the worker
reads the lead back through Sales Daddy's API and this module turns that lead
into an enquiry -- or into the list of what is missing.

Everything here is pure: no session, no HTTP. The route checks signatures with
:func:`verify_signature`, the worker parses with :func:`enquiry_from_lead`.
"""
from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass, field
from datetime import date, timedelta

#: A delivery older than this is refused even with a good signature. Sales
#: Daddy signs every attempt afresh (its retries run up to six hours later),
#: so only a REPLAYED body arrives with an old timestamp.
MAX_SKEW_SECONDS = 300

#: A stay longer than this is a typo ("1 to 31") rather than a holiday.
MAX_NIGHTS = 30
#: How far ahead a check-in may be. "5 Jan" typed in December means next
#: January; anything past a year is a date that was read wrongly.
MAX_DAYS_AHEAD = 366

MAX_GUESTS = 20

#: The lead.custom keys the flow saves. One place, so the flow file in Sales
#: Daddy's repo and this reader cannot quietly disagree about a spelling.
KEYS = {
    "name": "guest_name",
    "mobile": "mobile",
    "room": "room",
    "check_in": "check_in",
    "check_out": "check_out",
    "dates": "dates",
    "adults": "adults",
    "children": "children",
    "email": "email",
    "address": "address",
    "town": "town",
    "state": "state",
    "meal_plan": "meal_plan",
}

#: RMS's meal plans, as the flow saves them. A guest who typed instead of
#: tapping is read by these words too.
MEAL_PLANS = ("EP", "CP", "MAP", "AP")
_MEAL_WORDS = {
    "EP": ("ep", "room only", "european", "no meal", "no meals", "without food"),
    "CP": ("cp", "continental", "breakfast", "bed and breakfast"),
    "MAP": ("map", "modified american", "half board"),
    "AP": ("ap", "american plan", "all meals", "full board"),
}


def meal_plan(text: str) -> str | None:
    """"CP", "cp - with breakfast", "Room only" -> the RMS code, else None.

    MAP and AP are checked before CP: "MAP – Breakfast + 1 meal" names
    breakfast too.
    """
    s = " " + re.sub(r"[^a-z]+", " ", (text or "").lower()) + " "
    for code in ("MAP", "AP", "EP", "CP"):
        if any(f" {w} " in s for w in _MEAL_WORDS[code]):
            return code
    return None

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

_MONTHS = {
    m: i
    for i, names in enumerate(
        [
            ("jan", "january"), ("feb", "february"), ("mar", "march"),
            ("apr", "april"), ("may",), ("jun", "june"), ("jul", "july"),
            ("aug", "august"), ("sep", "sept", "september"), ("oct", "october"),
            ("nov", "november"), ("dec", "december"),
        ],
        start=1,
    )
    for m in names
}


# -- signature ---------------------------------------------------------------


def verify_signature(
    secret: str, timestamp: str, raw_body: bytes, signature: str, *, now_ms: int
) -> str | None:
    """None when the delivery is genuine; otherwise why it was refused.

    Sales Daddy signs ``timestamp + "." + body`` with HMAC-SHA256 and sends
    ``sha256=<hex>`` in ``X-Sales-Daddy-Signature`` and the millisecond
    timestamp in ``X-Sales-Daddy-Timestamp``. Signing the timestamp is what
    makes a captured body worthless later, which is only true if the
    timestamp is also checked -- so it is.
    """
    if not secret:
        return "no secret configured"
    if not timestamp or not signature:
        return "unsigned"
    try:
        sent_ms = int(timestamp)
    except ValueError:
        return "bad timestamp"
    if abs(now_ms - sent_ms) > MAX_SKEW_SECONDS * 1000:
        return "stale timestamp"
    expected = hmac.new(
        secret.encode(), timestamp.encode() + b"." + raw_body, hashlib.sha256
    ).hexdigest()
    given = signature.strip().removeprefix("sha256=").lower()
    if not hmac.compare_digest(given, expected):
        return "bad signature"
    return None


# -- dates -------------------------------------------------------------------


@dataclass(frozen=True)
class _DayMonth:
    day: int
    month: int | None
    year: int | None


def _part(text: str) -> _DayMonth | None:
    """One end of a stay as the guest typed it: "24", "24 Dec", "Dec 24",
    "24/12", "24-12-2026", "2026-12-24", "24th December"."""
    s = text.strip().lower().replace(",", " ")
    s = re.sub(r"(\d+)(st|nd|rd|th)\b", r"\1", s)
    if not s:
        return None
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        return _DayMonth(int(m[3]), int(m[2]), int(m[1]))
    m = re.fullmatch(r"(\d{1,2})\s*[/.\-]\s*(\d{1,2})(?:\s*[/.\-]\s*(\d{2,4}))?", s)
    if m:
        year = int(m[3]) if m[3] else None
        if year is not None and year < 100:
            year += 2000
        return _DayMonth(int(m[1]), int(m[2]), year)
    m = re.fullmatch(r"(\d{1,2})\s*([a-z]+)\.?(?:\s+(\d{4}))?", s)
    if m and m[2] in _MONTHS:
        return _DayMonth(int(m[1]), _MONTHS[m[2]], int(m[3]) if m[3] else None)
    m = re.fullmatch(r"([a-z]+)\.?\s*(\d{1,2})(?:\s+(\d{4}))?", s)
    if m and m[1] in _MONTHS:
        return _DayMonth(int(m[2]), _MONTHS[m[1]], int(m[3]) if m[3] else None)
    m = re.fullmatch(r"\d{1,2}", s)
    if m:
        return _DayMonth(int(s), None, None)
    return None


def _split_range(text: str) -> tuple[str, str] | None:
    """"24 to 26 Dec", "01 - 02", "24 Dec – 26 Dec" -> the two ends.

    A hyphen counts only with spaces round it: "01-02" is as much 1 February
    as it is the 1st to the 2nd, so it is left unread rather than guessed.
    """
    pieces = re.split(r"\s+(?:to|till|until)\s+|\s*[–—]\s*|\s+-\s+", text.strip(), maxsplit=1,
                      flags=re.IGNORECASE)
    if len(pieces) != 2 or not pieces[0].strip() or not pieces[1].strip():
        return None
    return pieces[0], pieces[1]


def _on_or_after(day: int, month: int, year: int, earliest: date) -> date | None:
    """The first ``day``/``month`` on or after ``earliest``, from ``year``."""
    for y in (year, year + 1):
        try:
            d = date(y, month, day)
        except ValueError:
            continue
        if d >= earliest:
            return d
    return None


def _next_day_of_month(day: int, earliest: date) -> date | None:
    """The next date with this day number, on or after ``earliest``."""
    y, m = earliest.year, earliest.month
    for _ in range(13):
        try:
            d = date(y, m, day)
        except ValueError:
            d = None
        if d is not None and d >= earliest:
            return d
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return None


def _resolve(part: _DayMonth, earliest: date) -> date | None:
    if part.month is None:
        return _next_day_of_month(part.day, earliest)
    if part.year is not None:
        try:
            return date(part.year, part.month, part.day)
        except ValueError:
            return None
    return _on_or_after(part.day, part.month, earliest.year, earliest)


def resolve_stay(
    check_in: str | None, check_out: str | None, dates: str | None, *, today: date
) -> tuple[date, date] | str:
    """The stay as two dates, or a sentence saying why it could not be read.

    A date with no month or year is the NEXT time it comes round (agreed with
    the owner on 14 Dec 2026): "5 Jan" typed on 20 Dec is next month, and a
    bare "01 to 02" is the next 1st. A check-out with no month of its own
    takes the check-in's, rolling into the next month when it would otherwise
    fall before it ("30 Dec to 2" is 30 Dec -> 2 Jan).
    """
    a_text, b_text = (check_in or "").strip(), (check_out or "").strip()
    if not (a_text and b_text) and dates:
        pair = _split_range(dates)
        if pair is None:
            return f'could not read the dates "{dates.strip()}"'
        a_text, b_text = pair
    if not a_text or not b_text:
        return "check-in or check-out date is missing"

    a, b = _part(a_text), _part(b_text)
    if a is None:
        return f'could not read the check-in date "{a_text}"'
    if b is None:
        return f'could not read the check-out date "{b_text}"'
    # "24 to 26 Dec": the month written once, at the end, belongs to both.
    if a.month is None and b.month is not None:
        a = _DayMonth(a.day, b.month, b.year)

    start = _resolve(a, today)
    if start is None:
        return f'"{a_text}" is not a date'
    if b.month is None:
        end = _next_day_of_month(b.day, start + timedelta(days=1))
    elif b.year is not None:
        try:
            end = date(b.year, b.month, b.day)
        except ValueError:
            end = None
    else:
        # Same year as the check-in, unless the month is earlier than the
        # check-in's ("30 Dec to 2 Jan"). "26 Dec to 24 Dec" stays backwards
        # and is refused below rather than read as next December.
        year = start.year + 1 if b.month < start.month else start.year
        try:
            end = date(year, b.month, b.day)
        except ValueError:
            end = None
    if end is None:
        return f'"{b_text}" is not a date'

    if start < today:
        return f"check-in {start:%d %b %Y} is in the past"
    if (start - today).days > MAX_DAYS_AHEAD:
        return f"check-in {start:%d %b %Y} is more than a year away"
    if end <= start:
        return "check-out is not after check-in"
    if (end - start).days > MAX_NIGHTS:
        return f"{(end - start).days} nights is longer than {MAX_NIGHTS}"
    return start, end


# -- the enquiry -------------------------------------------------------------


@dataclass
class Enquiry:
    lead_id: str
    guest_name: str
    mobile: str
    whatsapp: str | None
    room: str
    check_in: date
    check_out: date
    adults: int
    children: int
    email: str
    address: str
    town: str = ""
    state: str = ""
    #: EP / CP / MAP / AP; None from a flow that did not ask (before 17 Dec).
    meal_plan: str | None = None
    raw: dict = field(default_factory=dict)

    @property
    def nights(self) -> int:
        return (self.check_out - self.check_in).days


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        value = value[0] if value else ""
    return str(value).strip()


def _count(value, *, label: str, minimum: int) -> int | str:
    """"2", "2 adults", "3+" -> 2, 2, 3; otherwise the reason."""
    text = _text(value)
    m = re.search(r"\d+", text)
    if not m:
        if minimum == 0 and text.lower() in {"no", "none", "nil", "zero", "illa"}:
            return 0
        return f"{label} is missing" if not text else f'could not read {label} "{text}"'
    n = int(m[0])
    if n < minimum or n > MAX_GUESTS:
        return f"{label} {n} is out of range"
    return n


def _phone(value: str) -> str | None:
    """An Indian mobile as +91XXXXXXXXXX, or None when it is not one."""
    digits = re.sub(r"\D", "", value)
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) == 10 and digits[0] in "6789":
        return "+91" + digits
    return None


def enquiry_from_lead(lead: dict, *, today: date) -> Enquiry | list[str]:
    """The enquiry on a Sales Daddy lead, or every reason it is not complete.

    All problems are collected rather than the first one returned: the note
    left on the lead should tell staff everything to ask the guest in one go.
    """
    custom = lead.get("custom") or {}
    if not isinstance(custom, dict):
        custom = {}
    get = lambda key: custom.get(KEYS[key])  # noqa: E731
    problems: list[str] = []

    name = _text(get("name")) or _text(lead.get("name"))
    if not name:
        problems.append("name is missing")

    whatsapp = _phone(_text(lead.get("whatsapp_normalized") or lead.get("phone_normalized")))
    mobile_text = _text(get("mobile"))
    # The flow's "Use this number" button saves its own label, not a number:
    # anything without digits means the WhatsApp number they wrote from.
    mobile = _phone(mobile_text) if re.search(r"\d", mobile_text) else whatsapp
    if mobile is None:
        problems.append(
            f'mobile "{mobile_text}" is not a 10-digit number' if mobile_text
            else "mobile is missing"
        )

    room = _text(get("room"))
    if not room:
        problems.append("room is missing")

    stay = resolve_stay(_text(get("check_in")), _text(get("check_out")), _text(get("dates")),
                        today=today)
    if isinstance(stay, str):
        problems.append(stay)

    adults = _count(get("adults"), label="adults", minimum=1)
    if isinstance(adults, str):
        problems.append(adults)
    children = _count(get("children"), label="children", minimum=0)
    if isinstance(children, str):
        problems.append(children)

    email = _text(get("email")) or _text(lead.get("email"))
    if not email:
        problems.append("email is missing")
    elif not _EMAIL.match(email):
        problems.append(f'email "{email}" is not an email address')

    address = _text(get("address"))
    town = _text(get("town"))
    if not address and not town:
        problems.append("address is missing")

    meal_text = _text(get("meal_plan"))
    meal = meal_plan(meal_text) if meal_text else None
    if meal_text and meal is None:
        problems.append(f'could not read the meal plan "{meal_text}"')

    if problems:
        return problems
    assert not isinstance(stay, str) and isinstance(adults, int) and isinstance(children, int)
    return Enquiry(
        lead_id=str(lead.get("id")),
        guest_name=name[:200],
        mobile=mobile or "",
        whatsapp=whatsapp,
        room=room[:120],
        check_in=stay[0],
        check_out=stay[1],
        adults=adults,
        children=children,
        email=email[:254],
        address=address[:1000],
        town=town[:120],
        state=_text(get("state"))[:80],
        meal_plan=meal,
        raw={k: custom.get(v) for k, v in KEYS.items() if v in custom},
    )


def received_note(enquiry: Enquiry) -> str:
    """What the lead's timeline says once the enquiry is saved."""
    return (
        "Room enquiry received by the price monitor: "
        f"{enquiry.room}, {enquiry.check_in:%d %b %Y} to {enquiry.check_out:%d %b %Y} "
        f"({enquiry.nights} night{'s' if enquiry.nights != 1 else ''}), "
        f"{enquiry.adults} adult{'s' if enquiry.adults != 1 else ''}, "
        f"{enquiry.children} child{'ren' if enquiry.children != 1 else ''}."
    )


def problem_note(problems: list[str]) -> str:
    return (
        "Room enquiry NOT saved by the price monitor -- please check with the guest: "
        + "; ".join(problems) + "."
    )
