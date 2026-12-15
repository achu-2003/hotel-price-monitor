"""A WhatsApp room enquiry, walked into RMS's Quick Quote.

The steps are the ones the owner showed on 15 Dec 2026, on the screens of
AGS Holiday Resorts Pvt Limited's RMS Cloud:

1. On the dashboard after login, the ⊕ icon -- the first in the top toolbar --
   opens **Quick Quote**.
2. Under *Reservation Details*: **Arrival** and **Departure** are the stay
   (their times are left as RMS sets them), **Adults** and **Children** the
   guests, **Bkg Source** is always "Direct - Phone"; Nights, Infant,
   Company, Travel Agent, Discount and Allotment are left alone.
3. The **Room Type** dropdown above the grid is the room the guest chose,
   and *Room Rate Type* is left empty.
4. **Get Quote**.

Nothing here saves anything in RMS: a quote is a price on the screen. The
steps that create the reservation come after it, once the owner has shown
those screens.

READ BY LABEL, NOT BY POSITION
==============================
This was written before anyone here had seen Quick Quote's markup, only a
picture of it. So every field is found the way a person finds it: the cell
that says "Arrival", and the box on the same row. A step that cannot find
what it wants stops there, says which step, takes a picture, and keeps a
list of every field the page did show -- which is what the next version of
this file is written from.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from app.config import get_settings
from app.core.logging import get_logger

log = get_logger("services.rms_reservation")

BOOKING_SOURCE = "Direct - Phone"

_VIEWPORT = {"width": 1800, "height": 1000}
#: RMS draws its toolbar a while after the login lands, and much later while
#: it says "Initializing System" (see ``rate_app_rms``).
_STARTUP_SECONDS = 180
_STEP_SECONDS = 30
#: How long one click may wait for its box to be visible and uncovered. The
#: first run (15 Dec) timed out at 5 s on Arrival while Quick Quote was still
#: settling, so each box now gets 15 s, then a forced click, then a typed-in value.
_CLICK_MS = 15_000
#: Quick Quote loads its lists (sources, room types) after it is drawn.
_SETTLE_SECONDS = 30
_BUSY_MASKS = (".k-loading-mask:visible, .blockUI:visible, .block-ui-overlay:visible, "
               ".loading-overlay:visible, .spinner:visible, .kt-spinner:visible, [class*='loader']:visible")
_STARTING_UP = "Initializing System"

#: What the ⊕ link is likely to be called. Tried in order before falling
#: back to "the left-most icon of the top toolbar", which is how the owner
#: described it.
_NEW_RESERVATION_LINKS = (
    "a[href*='QuickQuote' i]:visible",
    "a[href*='NewReservation' i]:visible",
    "a[title*='Quick Quote' i]:visible",
    "a[data-original-title*='Quick Quote' i]:visible",
    "a[title*='New Reservation' i]:visible",
    "a[data-original-title*='New Reservation' i]:visible",
)

#: Every visible control of a frame, for the record kept when a step fails.
_FIELDS_JS = """() => [...document.querySelectorAll('input,select,button,textarea,a,[role=combobox],[role=listbox],[ng-model],[ng-click]')]
 .filter(e => e.offsetParent !== null)
 .slice(0, 400)
 .map(e => ({tag: e.tagName, type: e.type || '', id: e.id || '', name: e.name || '',
   ng: e.getAttribute('ng-model') || e.getAttribute('ng-click') || '',
   cls: (e.className || '').toString().slice(0, 80), value: (e.value || '').toString().slice(0, 60),
   text: (e.innerText || '').trim().slice(0, 60), title: e.title || e.getAttribute('data-original-title') || '',
   placeholder: e.placeholder || '', href: e.getAttribute('href') || ''}))"""

#: Marks the control on the same row as a label, so Playwright can act on it.
#: Walks up from the element whose own text IS the label until an ancestor
#: holds a control that is not inside the label itself.
_MARK_BY_LABEL_JS = """([label, mark]) => {
  const want = label.trim().toLowerCase();
  const leaves = [...document.querySelectorAll('td,th,label,span,div,a')]
    .filter(e => e.offsetParent !== null && (e.innerText || '').trim().toLowerCase() === want);
  for (const leaf of leaves) {
    let node = leaf;
    for (let i = 0; i < 5 && node; i++, node = node.parentElement) {
      // On a row like "Arrival [ ] Departure [ ]" every box is in the row:
      // the label's own box is the first one AFTER the label.
      const after = c => !!(leaf.compareDocumentPosition(c) & Node.DOCUMENT_POSITION_FOLLOWING);
      const near = sel => {
        const all = [...node.querySelectorAll(sel)].filter(c => c.offsetParent !== null && !leaf.contains(c));
        const next = all.filter(after);
        return next.length ? next : all.reverse();
      };
      // A real box first; a widget's wrapper only when there is no box.
      const controls = near('input:not([type=hidden]),select,textarea').concat(
        near('[role=combobox],.k-dropdown,.k-widget,.ui-select-container,.dropdown-toggle'));
      if (controls.length) {
        const c = controls[0];
        document.querySelectorAll('[data-hpm="' + mark + '"]').forEach(x => x.removeAttribute('data-hpm'));
        c.setAttribute('data-hpm', mark);
        return {tag: c.tagName, cls: (c.className || '').toString().slice(0, 80),
                value: (c.value || c.innerText || '').toString().slice(0, 60),
                readonly: !!(c.readOnly || c.disabled),
                html: c.outerHTML.slice(0, 300)};
      }
    }
  }
  return null;
}"""

#: Options of whatever dropdown list is open now, wherever it is drawn.
_OPEN_OPTIONS = (
    "[role=option]:visible, .k-list .k-item:visible, .k-list-item:visible, "
    ".ui-select-choices-row:visible, .dropdown-menu li:visible, ul.select2-results li:visible, "
    ".select2-result:visible, .chosen-results li:visible, md-option:visible, .mat-option:visible"
)


class QuoteStepFailed(Exception):
    """A step did not go as expected; the message says which, in plain words."""


@dataclass
class QuoteRun:
    """What happened, step by step, with a picture of each."""

    steps: list[dict[str, Any]] = field(default_factory=list)
    shots: list[dict[str, str]] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    def did(self, step: str, detail: str = "") -> None:
        self.steps.append({"step": step, "ok": True, "detail": detail})
        log.info("rms_quote_step", step=step, detail=detail[:200])


def _artifact(name: str) -> Path:
    directory = Path(get_settings().artifact_dir)
    directory.mkdir(parents=True, exist_ok=True)
    return directory / name


def _shoot(page, run: QuoteRun, label: str, tag: str) -> None:
    try:
        path = _artifact(f"rms-quote-{tag}-{len(run.shots) + 1}-{uuid.uuid4().hex[:6]}.png")
        page.screenshot(path=str(path), full_page=False)
        run.shots.append({"label": label, "path": str(path)})
    except Exception as exc:  # noqa: BLE001 -- a missing picture never fails the run
        log.warning("rms_quote_screenshot_failed", error=str(exc)[:200])


def _fields(frame) -> list[dict[str, Any]]:
    try:
        return frame.evaluate(_FIELDS_JS)
    except Exception as exc:  # noqa: BLE001
        return [{"error": str(exc)[:200]}]


def _text(scope) -> str:
    try:
        return scope.inner_text("body", timeout=3_000) if hasattr(scope, "inner_text") else ""
    except Exception:  # noqa: BLE001
        return ""


def _toolbar_links(page) -> list[dict[str, Any]]:
    try:
        return page.eval_on_selector_all(
            "a[href^='#']",
            """els => els.filter(e => e.offsetParent !== null).map(e => {
                 const r = e.getBoundingClientRect();
                 return {href: e.getAttribute('href'), title: e.title || e.getAttribute('data-original-title') || '',
                         text: (e.innerText || '').trim().slice(0, 30), x: Math.round(r.x), y: Math.round(r.y)};
               })""",
        )
    except Exception:  # noqa: BLE001
        return []


def _wait_for_toolbar(page) -> None:
    deadline = time.monotonic() + _STARTUP_SECONDS
    while time.monotonic() < deadline:
        if page.locator("a.kt-menu__toggle[href^='#!/']:visible").count():
            return
        page.wait_for_timeout(2_000)
    if _STARTING_UP in _text(page):
        raise QuoteStepFailed(f"RMS was still \"{_STARTING_UP} ...\" after {_STARTUP_SECONDS} seconds; "
                              "try again in a few minutes")
    raise QuoteStepFailed("the RMS dashboard's top toolbar did not appear after the login")


def _open_quick_quote(page, run: QuoteRun):
    """Click ⊕ and hand back the frame that holds Quick Quote."""
    links = _toolbar_links(page)
    run.details["toolbar_links"] = links
    target = None
    for selector in _NEW_RESERVATION_LINKS:
        if page.locator(selector).count():
            target = page.locator(selector).first
            break
    if target is None:
        # "the first icon in the top toolbar": a link high on the page, right
        # of the side menu, furthest left.
        top = sorted((l for l in links if l["y"] < 80 and l["x"] > 150), key=lambda l: l["x"])
        if not top:
            raise QuoteStepFailed("could not find the ⊕ icon in the top toolbar")
        target = page.locator(f"a[href='{top[0]['href']}']:visible").first
        run.details["plus_icon"] = top[0]
    pages_before = list(page.context.pages)
    target.click(timeout=10_000)

    deadline = time.monotonic() + _STEP_SECONDS
    while time.monotonic() < deadline:
        page.wait_for_timeout(1_000)
        # A new window, a frame, or the same page: whichever now has the button.
        candidates = [p for p in page.context.pages if p not in pages_before] + [page]
        for p in candidates:
            for frame in p.frames:
                try:
                    if frame.locator("button:has-text('Get Quote'), input[value='Get Quote'], "
                                     "a:has-text('Get Quote')").count():
                        return p, frame
                except Exception:  # noqa: BLE001 -- a frame mid-navigation
                    continue
    raise QuoteStepFailed("clicked ⊕ but Quick Quote (with its Get Quote button) did not open")


def _mark(frame, label: str) -> dict | None:
    mark = re.sub(r"\W+", "-", label.lower())
    found = frame.evaluate(_MARK_BY_LABEL_JS, [label, mark])
    return {"selector": f"[data-hpm='{mark}']", **found} if found else None


def _rms_date(d: date) -> str:
    """The date the way Quick Quote shows it: ``Tue, 15 Dec 2026``."""
    return f"{d:%a}, {d.day} {d:%b %Y}"


def _settle(frame) -> None:
    """Wait (up to ``_SETTLE_SECONDS``) for Quick Quote to stop loading."""
    try:
        frame.page.wait_for_load_state("networkidle", timeout=10_000)
    except Exception:  # noqa: BLE001 -- Angular may poll forever; the mask check is the wait
        pass
    deadline = time.monotonic() + _SETTLE_SECONDS
    while time.monotonic() < deadline:
        try:
            if not frame.locator(_BUSY_MASKS).count():
                break
        except Exception:  # noqa: BLE001
            break
        frame.wait_for_timeout(1_000)
    frame.wait_for_timeout(1_500)


#: What sits on top of a box's middle, when a click on it does not land.
_BLOCKER_JS = """e => {
  e.scrollIntoView({block: 'center'});
  const r = e.getBoundingClientRect();
  const top = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
  return {w: Math.round(r.width), h: Math.round(r.height),
          covered_by: top && top !== e && !e.contains(top) ? top.outerHTML.slice(0, 200) : ''};
}"""

#: Puts a value into a box the way a person's typing would end up: the
#: value, then the events Angular and Kendo listen for. RMS replaces
#: ``window.Event`` (15 Dec: "Event is not a constructor"), so events are
#: made the old way, and Angular's ng-model is told the value directly.
_PUT_VALUE_JS = """([e, v]) => {
  e.removeAttribute('readonly');
  const proto = e.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  Object.getOwnPropertyDescriptor(proto, 'value').set.call(e, v);
  const fire = t => { try { const ev = document.createEvent('HTMLEvents'); ev.initEvent(t, true, true);
                            e.dispatchEvent(ev); } catch (x) {} };
  ['input', 'keyup', 'change'].forEach(fire);
  try {
    const ng = window.angular && window.angular.element(e);
    const model = ng && ng.controller('ngModel');
    if (model) {
      const scope = ng.scope && ng.scope();
      const root = scope ? scope.$root
        : window.angular.element(document.body).injector().get('$rootScope');
      const set = () => model.$setViewValue(v);
      if (root && !root.$$phase) root.$apply(set); else set();
    }
  } catch (x) {}
  try { if (window.jQuery) window.jQuery(e).trigger('change'); } catch (x) {}
  fire('blur');
  return e.value;
}"""

#: Puts the cursor in a box without a mouse click (RMS's grid body lies over
#: its boxes, so a click lands on the grid).
_FOCUS_JS = """e => { e.scrollIntoView({block: 'center'}); e.focus(); if (e.select) e.select();
  return document.activeElement === e; }"""


def _describe(box) -> str:
    try:
        info = box.evaluate(_BLOCKER_JS)
    except Exception as exc:  # noqa: BLE001
        return f"(could not inspect it: {str(exc).splitlines()[0][:100]})"
    bits = [f"{info['w']}x{info['h']} px"]
    if info["covered_by"]:
        bits.append(f"covered by {info['covered_by']}")
    return ", ".join(bits)


def _click(box, label: str, run: QuoteRun) -> bool:
    """A normal click (15 s), else a forced one. False if neither landed."""
    try:
        box.scroll_into_view_if_needed(timeout=_CLICK_MS)
        box.click(timeout=_CLICK_MS)
        return True
    except Exception as exc:  # noqa: BLE001
        run.details.setdefault("click_problems", {})[label] = {
            "error": str(exc).splitlines()[0][:200], "box": _describe(box)}
    try:
        box.click(timeout=5_000, force=True)
        return True
    except Exception:  # noqa: BLE001
        return False


def _put_text(frame, box, found: dict, label: str, text: str, run: QuoteRun) -> str:
    """Type ``text`` into the box; when typing cannot reach it, set it directly.

    1. click the box (15 s) and type; 2. if the click is blocked, put the
    cursor in the box from the page and type on the keyboard; 3. set the
    value and tell Angular. The first that leaves the value in the box wins.
    """
    want = text.split(" - ")[0].strip()
    is_box = found["tag"] in ("INPUT", "TEXTAREA")
    clicked = False
    try:
        box.scroll_into_view_if_needed(timeout=_CLICK_MS)
        box.click(timeout=_CLICK_MS)
        clicked = True
    except Exception as exc:  # noqa: BLE001
        run.details.setdefault("click_problems", {})[label] = {
            "error": str(exc).splitlines()[0][:200], "box": _describe(box)}
    keyboard = frame.page.keyboard
    if not clicked and is_box:
        try:
            clicked = bool(box.evaluate(_FOCUS_JS))
            if clicked:
                run.did(f"{label} (cursor put in the box)", "a click could not reach it")
        except Exception as exc:  # noqa: BLE001
            run.details.setdefault("type_problems", {})[f"{label} focus"] = str(exc).splitlines()[0][:200]
    if not clicked and not is_box:
        try:
            box.click(timeout=5_000, force=True)
            clicked = True
        except Exception:  # noqa: BLE001
            pass
    if clicked:
        try:
            keyboard.press("Control+a")
            keyboard.type(text, delay=30)
            keyboard.press("Tab")
        except Exception as exc:  # noqa: BLE001
            run.details.setdefault("type_problems", {})[label] = str(exc).splitlines()[0][:200]
        frame.wait_for_timeout(800)
        now = _value(box, found)
        if want in now or (not is_box and now):
            return now
        run.details.setdefault("type_problems", {})[f"{label} after typing"] = now[:80]
    if not is_box:
        raise QuoteStepFailed(f"could not type into the {label} box ({found.get('html', '')[:150]}; "
                              f"{_describe(box)})")
    try:
        now = frame.evaluate("([sel, v]) => (" + _PUT_VALUE_JS + ")([document.querySelector(sel), v])",
                             [found["selector"], text])
        run.did(f"{label} (set directly)", "typing did not take, so the value was put in the box")
    except Exception as exc:  # noqa: BLE001
        raise QuoteStepFailed(f"could not fill the {label} box: {str(exc).splitlines()[0][:150]} "
                              f"({found.get('html', '')[:150]}; {_describe(box)})") from exc
    frame.wait_for_timeout(800)
    return _value(box, found) or now


def _value(box, found: dict) -> str:
    try:
        if found["tag"] in ("INPUT", "TEXTAREA", "SELECT"):
            return box.input_value(timeout=5_000)
        return box.inner_text(timeout=5_000)
    except Exception:  # noqa: BLE001
        return ""


def _set_date(frame, label: str, d: date, run: QuoteRun) -> str:
    found = _mark(frame, label)
    if not found:
        raise QuoteStepFailed(f"could not find the {label} box")
    run.details.setdefault("boxes", {})[label] = found
    box = frame.locator(found["selector"])
    current = (_value(box, found) or found["value"]).strip()
    # Keep RMS's time ("- 12:00 PM"): change only the date in front of it.
    lead = r"^[A-Za-z]{3},?\s+\d{1,2}\s+[A-Za-z]{3}\s+\d{4}"
    wanted = re.sub(lead, _rms_date(d), current) if re.match(lead, current) else _rms_date(d)
    now = _put_text(frame, box, found, label, wanted, run)
    if now and f"{d.day} {d:%b %Y}" not in now:
        raise QuoteStepFailed(f"put {wanted!r} into {label} but it shows {now!r}")
    return now or wanted


def _set_number(frame, label: str, n: int, run: QuoteRun) -> str:
    found = _mark(frame, label)
    if not found:
        raise QuoteStepFailed(f"could not find the {label} box")
    run.details.setdefault("boxes", {})[label] = found
    box = frame.locator(found["selector"])
    if found["tag"] == "SELECT":
        box.select_option(label=str(n), timeout=_CLICK_MS)
        return str(n)
    return _put_text(frame, box, found, label, str(n), run)


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def _choose(frame, page, control, want: Callable[[list[str]], str | None], what: str,
            run: QuoteRun) -> str:
    """Pick from a dropdown, whether it is a <select> or a drawn list.

    ``want`` is shown every option text and names the one to take (or None).
    """
    tag = control.evaluate("e => e.tagName")
    if tag == "SELECT":
        options = [o.strip() for o in control.locator("option").all_inner_texts()]
        pick = want(options)
        if pick is None:
            raise QuoteStepFailed(f"{what}: none of these fits: {', '.join(o for o in options if o)}")
        control.select_option(label=pick, timeout=_CLICK_MS)
        frame.wait_for_timeout(800)
        return pick
    if not _click(control, what, run):
        raise QuoteStepFailed(f"{what}: could not click the dropdown ({_describe(control)})")
    # The list can take a moment to arrive (it is loaded from RMS).
    for _ in range(10):
        frame.wait_for_timeout(1_000)
        for scope in (frame, page):
            opts = scope.locator(_OPEN_OPTIONS)
            texts = [t.strip() for t in opts.all_inner_texts()]
            if any(texts):
                pick = want([t for t in texts if t])
                if pick is None:
                    raise QuoteStepFailed(f"{what}: none of these fits: {', '.join(t for t in texts[:40] if t)}")
                option = opts.nth(texts.index(pick))
                try:
                    option.click(timeout=_CLICK_MS)
                except Exception:  # noqa: BLE001
                    option.click(timeout=5_000, force=True)
                frame.wait_for_timeout(800)
                return pick
    raise QuoteStepFailed(f"{what}: opened the dropdown but no list of options appeared")


def _booking_source(options: list[str]) -> str | None:
    for o in options:
        n = _norm(o)
        if "direct" in n and "phone" in n:
            return o
    return None


_ROOM_WORDS = ("classic", "deluxe", "luxury", "suite", "villa", "junior", "premium", "standard",
               "cottage", "family", "pool", "2 bedroom", "3 bedroom", "2br", "3br")


def room_choice(guest_room: str, options: list[str]) -> str | None:
    """The RMS room type for the room the guest picked, or None if unclear.

    Exact (case- and punctuation-blind) first; else the one option sharing the
    guest room's distinguishing words ("Classic", "Luxury Suite"). Two
    options that fit equally -- "Villa" against a 2BR and a 3BR villa -- is
    not a guess this makes.
    """
    g = _norm(guest_room)
    real = [o for o in options if _norm(o) and _norm(o) not in ("room type", "select", "all")]
    for o in real:
        if _norm(o) == g:
            return o
    words = [w for w in _ROOM_WORDS if w in g] or [w for w in g.split() if w not in ("room", "rooms")]
    if not words:
        return None
    fits = [o for o in real if all(w in _norm(o) for w in words)]
    if len(fits) == 1:
        return fits[0]
    if len(fits) > 1:
        # "Suite Room" should not take "Luxury Suite": prefer the option with
        # no room word the guest did not say.
        plain = [o for o in fits if not any(w in _norm(o) for w in _ROOM_WORDS if w not in words)]
        if len(plain) == 1:
            return plain[0]
    return None


def _room_type_control(frame):
    for selector in ("select:has(option:text-is('Room Type'))", "[placeholder='Room Type']",
                     "select[ng-model*='RoomType' i]", "[ng-model*='RoomType' i]"):
        loc = frame.locator(selector)
        if loc.count():
            return loc.first
    found = _mark(frame, "Room Type")
    return frame.locator(found["selector"]) if found else None


def quick_quote(page, run: QuoteRun, *, check_in: date, check_out: date, adults: int,
                children: int, room: str, tag: str, rooms: int = 1) -> None:
    """Steps 1-4 above. Raises :class:`QuoteStepFailed` naming the step."""
    page.set_viewport_size(_VIEWPORT)
    _wait_for_toolbar(page)
    page.wait_for_timeout(1_500)
    run.did("dashboard", "logged in, the top toolbar is showing")

    qq_page, frame = _open_quick_quote(page, run)
    qq_page.set_viewport_size(_VIEWPORT)
    _settle(frame)
    run.details["quick_quote_fields"] = _fields(frame)
    run.did("open Quick Quote", "clicked ⊕; Quick Quote is open")
    _shoot(qq_page, run, "Quick Quote opened", tag)

    def step(name: str, act: Callable[[], str]) -> None:
        """One step; a Playwright surprise is reported under the step's name."""
        try:
            detail = act()
        except QuoteStepFailed:
            raise
        except Exception as exc:  # noqa: BLE001
            raise QuoteStepFailed(f"{name}: {str(exc).splitlines()[0][:200]}") from exc
        run.did(name, detail or "")

    step("Arrival", lambda: _set_date(frame, "Arrival", check_in, run))
    step("Departure", lambda: _set_date(frame, "Departure", check_out, run))
    step("Adults", lambda: _set_number(frame, "Adults", adults, run))
    step("Children", lambda: _set_number(frame, "Children", children, run))

    def source() -> str:
        found = _mark(frame, "Bkg Source")
        if not found:
            raise QuoteStepFailed("could not find the Bkg Source box")
        run.details.setdefault("boxes", {})["Bkg Source"] = found
        return _choose(frame, qq_page, frame.locator(found["selector"]), _booking_source,
                       f"Bkg Source: {BOOKING_SOURCE}", run)

    step("Bkg Source", source)

    def room_type() -> str:
        control = _room_type_control(frame)
        if control is None:
            raise QuoteStepFailed("could not find the Room Type dropdown")
        return _choose(frame, qq_page, control, lambda opts: room_choice(room, opts),
                       f"Room Type for {room!r}", run)

    step("Room Type", room_type)
    _shoot(qq_page, run, "Details filled in", tag)

    button = frame.locator("button:has-text('Get Quote'), input[value='Get Quote'], a:has-text('Get Quote')").first
    if not _click(button, "Get Quote", run):
        raise QuoteStepFailed(f"could not click Get Quote ({_describe(button)})")
    try:
        qq_page.wait_for_load_state("networkidle", timeout=15_000)
    except Exception:  # noqa: BLE001 -- Angular keeps polling; the pause below is the wait
        pass
    qq_page.wait_for_timeout(3_000)
    run.details["after_quote_fields"] = _fields(frame)
    run.did("Get Quote", "clicked")
    _shoot(qq_page, run, "After Get Quote", tag)

    step("Rate row", lambda: _pick_last_rate(frame, run))
    step("Rooms to book", lambda: _rooms_to_book(frame, rooms, run))
    _shoot(qq_page, run, "Rooms added", tag)
    _proceed(qq_page, frame, run, tag)


#: The rate grid's rows, found by its "Currency" column: every cell below
#: that header and in line with it is one rate row; the last is the one to
#: take (the owner, 15 Dec: "click the last row" -- RACK TARIFF on AGS).
_LAST_RATE_JS = """() => {
  const vis = e => e.offsetParent !== null;
  const leaves = [...document.querySelectorAll('div,span,td,th')]
    .filter(e => vis(e) && !e.querySelector('div,span,td,th') && (e.innerText || '').trim());
  const head = leaves.find(e => e.innerText.trim() === 'Currency');
  if (!head) return null;
  const h = head.getBoundingClientRect();
  const cells = leaves.filter(e => { const r = e.getBoundingClientRect();
    return r.top > h.bottom - 2 && Math.abs(r.left - h.left) < 25 && r.height > 0; });
  if (!cells.length) return {rows: 0};
  cells.sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top);
  const last = cells[cells.length - 1], lr = last.getBoundingClientRect();
  const row = leaves.filter(e => { const r = e.getBoundingClientRect();
    return Math.abs((r.top + r.bottom) / 2 - (lr.top + lr.bottom) / 2) < 6; })
    .sort((a, b) => a.getBoundingClientRect().left - b.getBoundingClientRect().left);
  document.querySelectorAll('[data-hpm="rate-row"]').forEach(x => x.removeAttribute('data-hpm'));
  row[0].setAttribute('data-hpm', 'rate-row');
  return {rows: cells.length, name: row[0].innerText.trim(), cells: row.map(e => e.innerText.trim()).slice(0, 14)};
}"""

#: The "+" beside a box: the next clickable thing after it, else whatever
#: is drawn just to its right.
_PLUS_AFTER_JS = """sel => {
  const box = document.querySelector(sel); if (!box) return null;
  const vis = e => e.offsetParent !== null;
  const after = e => !!(box.compareDocumentPosition(e) & Node.DOCUMENT_POSITION_FOLLOWING);
  let node = box.parentElement;
  for (let i = 0; i < 4 && node; i++, node = node.parentElement) {
    const c = [...node.querySelectorAll('a,button,i,span,div')].filter(e => vis(e) && after(e) && !box.contains(e))
      .find(e => (e.innerText || '').trim() === '+' || /(^|[ -])(plus|add)([ -]|$)/i.test((e.className || '').toString()));
    if (c) { c.setAttribute('data-hpm', 'rooms-plus'); return {how: 'next', html: c.outerHTML.slice(0, 160)}; }
  }
  const r = box.getBoundingClientRect();
  const c = document.elementFromPoint(r.right + 16, r.top + r.height / 2);
  if (c && c !== box) { c.setAttribute('data-hpm', 'rooms-plus'); return {how: 'right', html: c.outerHTML.slice(0, 160)}; }
  return null;
}"""


def _click_quick(loc) -> None:
    """A normal click, else one at the element's place (RMS's grid lies over its cells)."""
    try:
        loc.scroll_into_view_if_needed(timeout=5_000)
        loc.click(timeout=5_000)
    except Exception:  # noqa: BLE001
        loc.click(timeout=5_000, force=True)


def _pick_last_rate(frame, run: QuoteRun) -> str:
    found = None
    deadline = time.monotonic() + _STEP_SECONDS
    while time.monotonic() < deadline:
        found = frame.evaluate(_LAST_RATE_JS)
        if found and found.get("rows"):
            break
        frame.wait_for_timeout(1_000)
    run.details["rate_row"] = found
    if not found or not found.get("rows"):
        raise QuoteStepFailed("Get Quote showed no rate rows (no 'Currency' column with rows under it)")
    _click_quick(frame.locator("[data-hpm='rate-row']"))
    frame.wait_for_timeout(1_500)
    return f"{found['name']} (last of {found['rows']} rows)"


def _rooms_to_book(frame, rooms: int, run: QuoteRun) -> str:
    label = "No of Room Nos to Book"
    found = None
    deadline = time.monotonic() + _STEP_SECONDS
    while time.monotonic() < deadline and not found:
        found = _mark(frame, label)
        if not found:
            frame.wait_for_timeout(1_000)
    if not found:
        raise QuoteStepFailed(f"clicked the rate row but '{label}' did not appear")
    run.details.setdefault("boxes", {})[label] = found
    _put_text(frame, frame.locator(found["selector"]), found, label, str(rooms), run)
    plus = frame.evaluate(_PLUS_AFTER_JS, found["selector"])
    run.details["rooms_plus"] = plus
    if not plus:
        raise QuoteStepFailed(f"could not find the + beside '{label}'")
    _click_quick(frame.locator("[data-hpm='rooms-plus']"))
    frame.wait_for_timeout(1_500)
    return f"{rooms} room{'s' if rooms != 1 else ''}, + clicked"


_PROCEED = "button:has-text('Proceed'):visible, a:has-text('Proceed'):visible, input[value='Proceed' i]:visible"


def _proceed(qq_page, frame, run: QuoteRun, tag: str) -> None:
    """Click Proceed and picture the page it opens. Nothing is saved by this."""
    pages_before = list(qq_page.context.pages)
    target = None
    deadline = time.monotonic() + _STEP_SECONDS
    while time.monotonic() < deadline and target is None:
        for f in [frame] + [f for f in qq_page.frames if f is not frame]:
            try:
                loc = f.locator(_PROCEED)
                if loc.count():
                    target = loc.first
                    break
            except Exception:  # noqa: BLE001
                continue
        if target is None:
            qq_page.wait_for_timeout(1_000)
    if target is None:
        raise QuoteStepFailed("added the rooms but no Proceed button appeared")
    try:
        _click_quick(target)
    except Exception as exc:  # noqa: BLE001
        raise QuoteStepFailed(f"Proceed: {str(exc).splitlines()[0][:200]}") from exc
    qq_page.wait_for_timeout(2_000)
    new = [p for p in qq_page.context.pages if p not in pages_before]
    shown = new[-1] if new else qq_page
    try:
        shown.wait_for_load_state("domcontentloaded", timeout=15_000)
    except Exception:  # noqa: BLE001
        pass
    if new:
        shown.set_viewport_size(_VIEWPORT)
    _settle(shown.main_frame)
    run.details["after_proceed_fields"] = [{"frame": f.url, "fields": _fields(f)} for f in shown.frames[:6]]
    run.did("Proceed", "clicked; the next page is open" + (" in a new window" if new else ""))
    _shoot(shown, run, "After Proceed", tag)


def save_details(run: QuoteRun, tag: str) -> str | None:
    """Everything the run saw, as one JSON file next to the pictures."""
    try:
        path = _artifact(f"rms-quote-{tag}-details-{uuid.uuid4().hex[:6]}.json")
        path.write_text(json.dumps({"steps": run.steps, **run.details}, ensure_ascii=False,
                                   indent=1, default=str), encoding="utf-8")
        return str(path)
    except Exception as exc:  # noqa: BLE001
        log.warning("rms_quote_details_failed", error=str(exc)[:200])
        return None


def fail_snapshot(page, run: QuoteRun, tag: str) -> None:
    """Where a failed run stopped: a picture of every open window and its fields."""
    for i, p in enumerate(page.context.pages):
        _shoot(p, run, "Where it stopped" + (f" (window {i + 1})" if i else ""), tag)
        run.details[f"stopped_fields_window_{i + 1}"] = [
            {"frame": f.url, "fields": _fields(f)} for f in p.frames[:6]
        ]
    run.details.setdefault("toolbar_links", _toolbar_links(page))
