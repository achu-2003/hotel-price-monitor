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
  // Only inside Quick Quote: RMS keeps a New Reservation screen behind it
  // with its own Arrival, Adults, Bkg Source rows (15 Dec 2026).
  const root = document.querySelector('[data-hpm-root]') || document;
  const find = r => [...r.querySelectorAll('td,th,label,span,div,a')]
    .filter(e => e.offsetParent !== null && (e.innerText || '').trim().toLowerCase() === want);
  let leaves = find(root);
  if (!leaves.length && root !== document) leaves = find(document);
  // The label itself, not a row around it: a row whose boxes hold no text
  // reads as just its label, and its right edge is the far side of the panel.
  leaves = leaves.filter(e => !leaves.some(o => o !== e && e.contains(o)));
  const mark_it = c => {
    document.querySelectorAll('[data-hpm="' + mark + '"]').forEach(x => x.removeAttribute('data-hpm'));
    c.setAttribute('data-hpm', mark);
    return {tag: c.tagName, cls: (c.className || '').toString().slice(0, 80),
            value: (c.value || c.innerText || '').toString().slice(0, 60),
            readonly: !!(c.readOnly || c.disabled),
            combo: !!c.closest('.GridRow-Combo, rms-combo-box'),
            html: c.outerHTML.slice(0, 300)};
  };
  // Quick Quote's grid keeps its row names in one column and the boxes in
  // another (a pinned column), so the box that belongs to a name is the one
  // on the same line, to its right -- not the next one in the page's order,
  // which was the Nights box for every row (16 Dec 2026).
  for (const leaf of leaves) {
    const lr = leaf.getBoundingClientRect(), mid = (lr.top + lr.bottom) / 2;
    const scope = leaf.closest('[data-hpm-root]') || root;
    const onLine = sel => [...scope.querySelectorAll(sel)].filter(c => {
      if (c.offsetParent === null || leaf.contains(c)) return false;
      const r = c.getBoundingClientRect();
      return r.width > 0 && r.top <= mid && r.bottom >= mid && r.left >= lr.right - 4 && r.left - lr.right < 450;
    }).sort((a, b) => a.getBoundingClientRect().left - b.getBoundingClientRect().left);
    const boxes = onLine('input:not([type=hidden]),select,textarea');
    const widgets = onLine('label.datePickerPlaceholder,.GridRow-Combo,[role=combobox],.k-dropdown,.k-widget,'
                           + '.ui-select-container,.dropdown-toggle');
    // A combo's own filter box before a plain box drawn over the same line.
    // Only one in the same cell as the nearest box, though: on the reservation
    // page the next panel's boxes share the line too.
    const near0 = boxes[0] && boxes[0].getBoundingClientRect().left;
    const pick = boxes.find(c => c.closest('.GridRow-Combo, rms-combo-box')
                                 && c.getBoundingClientRect().left - near0 < 60) || boxes[0] || widgets[0];
    if (pick) return mark_it(pick);
  }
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
        near('label.datePickerPlaceholder,.GridRow-Combo,[role=combobox],.k-dropdown,.k-widget,'
             + '.ui-select-container,.dropdown-toggle'));
      if (controls.length) return mark_it(controls[0]);
    }
  }
  return null;
}"""

#: Marks the Quick Quote window -- the nearest box around its Get Quote
#: button that also holds the "Arrival" label -- so every later search stays
#: inside it and never reaches the New Reservation screen behind.
_MARK_ROOT_JS = """() => {
  const btn = document.querySelector('button.getQuoteBtn')
    || [...document.querySelectorAll('button,input,a')].find(b => (b.innerText || b.value || '').trim() === 'Get Quote');
  if (!btn) return null;
  const hasArrival = n => [...n.querySelectorAll('td,th,label,span,div,a')]
    .some(e => e.offsetParent !== null && (e.innerText || '').trim() === 'Arrival');
  document.querySelectorAll('[data-hpm-root]').forEach(x => x.removeAttribute('data-hpm-root'));
  let root = btn.closest('.modal-content, .modal, [role=dialog]');
  if (!root || !hasArrival(root)) {
    root = btn.parentElement;
    while (root && !hasArrival(root)) root = root.parentElement;
    // Widen to the window that also holds the Room Type filter.
    let wide = root;
    while (wide && !wide.querySelector('.ms-choice')) wide = wide.parentElement;
    if (wide && wide !== document.body && wide !== document.documentElement) root = wide;
  }
  if (!root) return null;
  root.setAttribute('data-hpm-root', 'qq');
  return {tag: root.tagName, cls: (root.className || '').toString().slice(0, 80)};
}"""

#: Every visible leaf text inside Quick Quote (or anywhere, for lists RMS
#: draws at the end of the page), to see what a click made appear.
_VISIBLE_TEXTS_JS = """() => [...document.querySelectorAll('li,label,span,div,a,td,option')]
  .filter(e => e.offsetParent !== null && !e.querySelector('li,label,span,div,a,td'))
  .map(e => (e.innerText || '').trim()).filter(t => t && t.length < 80)"""

#: Marks the visible element whose own text is exactly ``text``, preferring
#: the last (a list drawn on open is added at the end of the page).
_MARK_TEXT_JS = """([text, mark]) => {
  const hits = [...document.querySelectorAll('li,label,span,div,a,td,option')]
    .filter(e => e.offsetParent !== null && !e.querySelector('li,label,span,div,a,td')
                 && (e.innerText || '').trim() === text);
  document.querySelectorAll('[data-hpm="' + mark + '"]').forEach(x => x.removeAttribute('data-hpm'));
  if (!hits.length) return false;
  hits[hits.length - 1].setAttribute('data-hpm', mark);
  return true;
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
        if not box.count():
            # A date picker's box closes back into its label once typed in;
            # the caller reads the label to see what took.
            return text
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


_MONTH = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep",
                                        "oct", "nov", "dec"), start=1)}


def _shown_date(text: str) -> date | None:
    """The date in "Tue, 15 Dec 2026 - 12:00 PM" (RMS's date labels)."""
    m = re.search(r"(\d{1,2})[\s-]+([A-Za-z]{3})[a-z]*[\s-]+(\d{4})", text or "")
    if not m or m.group(2).lower() not in _MONTH:
        return None
    try:
        return date(int(m.group(3)), _MONTH[m.group(2).lower()], int(m.group(1)))
    except ValueError:
        return None


def _date_forms(d: date) -> list[str]:
    """The ways a date picker may write ``d``, longest first."""
    day, dd = str(d.day), f"{d.day:02d}"
    forms = [f"{d:%a}, {day} {d:%b %Y}", f"{d:%a}, {dd} {d:%b %Y}", f"{d:%a} {day} {d:%b %Y}",
             f"{day} {d:%b %Y}", f"{dd} {d:%b %Y}", f"{dd}-{d:%b-%Y}", f"{day}-{d:%b-%Y}",
             f"{dd}/{d:%m/%Y}", f"{day}/{d.month}/{d.year}", f"{d:%m}/{dd}/{d.year}", f"{d:%Y-%m-%d}",
             f"{dd}.{d:%m.%Y}", f"{dd}/{d:%m/%y}"]
    return list(dict.fromkeys(forms))


def restyle_date(current: str, was: date | None, d: date) -> str:
    """``current`` with its date (``was``) swapped for ``d``, in the same style and
    keeping the time; else ``d`` the way Quick Quote's labels show dates."""
    current = (current or "").strip()
    if was is not None:
        for old, new in zip(_date_forms(was), _date_forms(d), strict=True):
            if old in current:
                return current.replace(old, new, 1)
    lead = r"^[A-Za-z]{3},?\s+\d{1,2}\s+[A-Za-z]{3}\s+\d{4}"
    return re.sub(lead, _rms_date(d), current) if re.match(lead, current) else _rms_date(d)


def _shows(text: str, d: date) -> bool:
    return any(f in (text or "") for f in _date_forms(d))


#: A Kendo or bootstrap date picker behind a box: set its date, keep its time.
_PICKER_DATE_JS = """([sel, iso]) => {
  const e = document.querySelector(sel), $ = window.jQuery;
  if (!e || !$) return null;
  const [y, m, d] = iso.split('-').map(Number);
  const k = $(e).data('kendoDateTimePicker') || $(e).data('kendoDatePicker');
  if (k) { const n = new Date(k.value() || new Date()); n.setFullYear(y, m - 1, d); k.value(n); k.trigger('change');
           return e.value; }
  const b = $(e).data('DateTimePicker');
  if (b && window.moment) { const cur = b.date() || window.moment(); b.date(window.moment(cur).year(y).month(m - 1).date(d));
                            return e.value; }
  return null;
}"""


_TIME = re.compile(r"\d{1,2}:\d{2}\s*[AP]M", re.I)


def _time_of(text: str) -> str | None:
    """The time in "Tue, 15 Dec 2026 - 12:00 PM", as RMS writes it."""
    m = _TIME.search(text or "")
    return m.group(0).upper() if m else None


def _with_time(text: str, time: str | None) -> str:
    """``text`` with its time made ``time`` (added after " - " if it had none)."""
    if not time:
        return text
    return _TIME.sub(time, text, count=1) if _TIME.search(text) else f"{text} - {time}"


def _set_date(frame, label: str, d: date, run: QuoteRun, keep_time: str | None = None,
              retry: bool = True) -> str:
    """Quick Quote shows a date as a label; a click on it builds the picker's box.

    ``keep_time`` is the time the date must keep (Quick Quote's own check-in or
    check-out time): typing a new date can drop it to 12:00 AM (16 Dec 2026).
    """
    found = _mark(frame, label)
    if not found:
        raise QuoteStepFailed(f"could not find the {label} box")
    run.details.setdefault("boxes", {})[label] = found
    was = _shown_date(found["value"])
    if found["tag"] == "LABEL":
        _click_quick(frame.locator(found["selector"]))
        frame.wait_for_timeout(1_200)
        found = _mark(frame, label)
        run.details["boxes"][f"{label} (picker)"] = found
        if not found or found["tag"] == "LABEL":
            raise QuoteStepFailed(f"clicked the {label} date but no date box opened")
    box = frame.locator(found["selector"])
    current = (_value(box, found) or found["value"]).strip()
    was = _shown_date(current) or was
    now = None
    if found["tag"] == "INPUT":
        try:
            now = frame.evaluate(_PICKER_DATE_JS, [found["selector"], d.isoformat()])
        except Exception as exc:  # noqa: BLE001
            run.details.setdefault("type_problems", {})[f"{label} picker"] = str(exc).splitlines()[0][:200]
        if now is not None:
            run.did(f"{label} (date picker)", now)
    if not now or not _shows(now, d):
        now = _put_text(frame, box, found, label, _with_time(restyle_date(current, was, d), keep_time), run)
    try:
        frame.locator(found["selector"]).press("Tab", timeout=3_000)
    except Exception:  # noqa: BLE001 -- the box may already have closed into a label
        pass
    frame.wait_for_timeout(1_000)
    after = _mark(frame, label)
    shown = (after or {}).get("value") or now or ""
    if after and after["tag"] in ("INPUT", "TEXTAREA"):
        shown = _value(frame.locator(after["selector"]), after) or shown
    if not _shows(shown, d):
        raise QuoteStepFailed(f"set {label} to {_rms_date(d)} but it shows {shown!r}")
    got = _time_of(shown)
    if keep_time and got and got != keep_time.upper():
        if retry:
            run.did(f"{label} (time)", f"RMS showed {got}; putting {keep_time} back")
            return _set_date(frame, label, d, run, keep_time, retry=False)
        # The date is right; a quote is priced by the night, so go on and say so.
        run.did(f"{label} (time)", f"RMS keeps {got}, not {keep_time}")
    return shown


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


#: The ▾ of the RMS combo a box belongs to.
_COMBO_OPENER_JS = """sel => {
  const e = document.querySelector(sel); if (!e) return null;
  // From the parent: the filter box's own class ("RMSComboInput") says Combo too.
  const combo = (e.parentElement && e.parentElement.closest('.GridRow-Combo, rms-combo-box, [class*=Combo]'))
    || e.parentElement;
  const o = combo.querySelector('.comboOpener');
  document.querySelectorAll('[data-hpm="combo-open"]').forEach(x => x.removeAttribute('data-hpm'));
  const input = e.tagName === 'INPUT' ? e : combo.querySelector('input.RMSComboInput, input');
  document.querySelectorAll('[data-hpm="combo-input"]').forEach(x => x.removeAttribute('data-hpm'));
  if (input) input.setAttribute('data-hpm', 'combo-input');
  if (!o) return {opener: false, text: (combo.innerText || '').trim().slice(0, 60)};
  o.setAttribute('data-hpm', 'combo-open');
  return {opener: true, text: (combo.innerText || input && input.value || '').trim().slice(0, 60)};
}"""


def _texts(frame) -> list[str]:
    try:
        return frame.evaluate(_VISIBLE_TEXTS_JS)
    except Exception:  # noqa: BLE001
        return []


def _new_texts(frame, before: set[str], seconds: int = 10) -> list[str]:
    for _ in range(seconds):
        frame.wait_for_timeout(1_000)
        fresh = [t for t in dict.fromkeys(_texts(frame)) if t not in before]
        if fresh:
            return fresh
    return []


def _rms_combo(frame, found: dict, want: Callable[[list[str]], str | None], what: str,
               run: QuoteRun, typed: str = "Direct") -> str:
    """RMS's own combo box (a filter box and a ▾): open it, take the option by
    its text from whatever list appeared."""
    combo = frame.evaluate(_COMBO_OPENER_JS, found["selector"])
    run.details.setdefault("combos", {})[what] = combo
    before = set(_texts(frame))
    if combo and combo.get("opener"):
        _click_quick(frame.locator("[data-hpm='combo-open']"))
    else:
        _click_quick(frame.locator("[data-hpm='combo-input']"))
    fresh = _new_texts(frame, before)
    pick = want(fresh) if fresh else None
    if pick is None:
        # Some combos only list what matches what is typed.
        box = frame.locator("[data-hpm='combo-input']")
        try:
            if not box.evaluate(_FOCUS_JS):
                _click_quick(box)
            frame.page.keyboard.press("Control+a")
            frame.page.keyboard.type(typed, delay=60)
        except Exception as exc:  # noqa: BLE001
            run.details.setdefault("type_problems", {})[what] = str(exc).splitlines()[0][:200]
        fresh = _new_texts(frame, before) or fresh
        pick = want(fresh) if fresh else None
    run.details.setdefault("combo_lists", {})[what] = fresh[:60]
    if pick is None:
        raise QuoteStepFailed(f"{what}: the list showed none that fits"
                              + (f": {', '.join(fresh[:25])}" if fresh else " (no list appeared)"))
    if not frame.evaluate(_MARK_TEXT_JS, [pick, "combo-pick"]):
        raise QuoteStepFailed(f"{what}: saw {pick!r} in the list but could not find it to click")
    _click_quick(frame.locator("[data-hpm='combo-pick']"))
    frame.wait_for_timeout(1_000)
    after = frame.evaluate(_COMBO_OPENER_JS, found["selector"]) or {}
    value = frame.locator("[data-hpm='combo-input']").input_value(timeout=3_000) \
        if frame.locator("[data-hpm='combo-input']").count() else ""
    if _norm(pick) not in _norm(value + " " + after.get("text", "")):
        raise QuoteStepFailed(f"{what}: clicked {pick!r} but the box shows {value or after.get('text')!r}")
    return pick


#: A jQuery "multiple-select" filter (a hidden <select> and a button.ms-choice
#: whose text is its name): its option texts.
_MULTI_OPTIONS_JS = """name => {
  const root = document.querySelector('[data-hpm-root]') || document;
  const btn = [...root.querySelectorAll('button.ms-choice')].find(b => (b.innerText || '').trim() === name
      || (b.closest('.ms-parent') && b.closest('.ms-parent').previousElementSibling
          && (b.closest('.ms-parent').previousElementSibling.getAttribute('placeholder') || '') === name));
  if (!btn) return null;
  document.querySelectorAll('[data-hpm="ms-button"]').forEach(x => x.removeAttribute('data-hpm'));
  btn.setAttribute('data-hpm', 'ms-button');
  const parent = btn.closest('.ms-parent');
  const select = parent && parent.previousElementSibling && parent.previousElementSibling.tagName === 'SELECT'
    ? parent.previousElementSibling : null;
  if (select) { document.querySelectorAll('[data-hpm="ms-select"]').forEach(x => x.removeAttribute('data-hpm'));
                select.setAttribute('data-hpm', 'ms-select'); }
  // RMS leaves the hidden <select> empty and draws the rooms only as the
  // drop-down's checkboxes (16 Dec 2026), and the drop-down may hang off
  // <body> rather than sit beside its button: read whichever has them.
  const drop = (parent && parent.querySelector('.ms-drop'))
    || [...document.querySelectorAll('.ms-drop')].find(d => d.offsetParent !== null) || null;
  document.querySelectorAll('[data-hpm="ms-drop"]').forEach(x => x.removeAttribute('data-hpm'));
  if (drop) drop.setAttribute('data-hpm', 'ms-drop');
  const fromSelect = select ? [...select.options].map(o => ({text: (o.text || '').trim(), value: o.value}))
                                                 .filter(o => o.text) : [];
  const fromDrop = drop ? [...drop.querySelectorAll('li')]
      .filter(li => !li.classList.contains('ms-select-all') && !li.classList.contains('ms-no-results'))
      .map(li => { const l = li.querySelector('label') || li, box = li.querySelector('input');
                   return {text: (l.innerText || l.textContent || '').trim(), value: box ? box.value : ''}; })
      .filter(o => o.text && !/^\\[?select all\\]?$/i.test(o.text)) : [];
  const opts = fromSelect.length ? fromSelect : fromDrop;
  return {options: opts, button: (btn.innerText || '').trim(), from: fromSelect.length ? 'select' : 'list'};
}"""

_MULTI_PICK_JS = """([text]) => {
  const btn = document.querySelector('[data-hpm="ms-button"]'); if (!btn) return false;
  const parent = btn.closest('.ms-parent');
  const drop = document.querySelector('[data-hpm="ms-drop"]') || (parent && parent.querySelector('.ms-drop'));
  if (!drop) return false;
  const label = [...drop.querySelectorAll('li label')]
    .find(l => (l.innerText || l.textContent || '').trim() === text);
  if (!label) return false;
  document.querySelectorAll('[data-hpm="ms-option"]').forEach(x => x.removeAttribute('data-hpm'));
  label.setAttribute('data-hpm', 'ms-option');
  const box = label.querySelector('input'); return box ? box.checked : null;
}"""

_MULTI_TICKED_JS = """() => {
  const l = document.querySelector('[data-hpm="ms-option"]'), box = l && l.querySelector('input');
  return box ? box.checked : null;
}"""

_MULTI_TICK_JS = """() => {
  const l = document.querySelector('[data-hpm="ms-option"]'), box = l && l.querySelector('input');
  if (box && !box.checked) box.click();
  return box ? box.checked : null;
}"""

_MULTI_SET_JS = """value => {
  const s = document.querySelector('[data-hpm="ms-select"]'), $ = window.jQuery;
  if (!s) return false;
  [...s.options].forEach(o => { o.selected = o.value === value; });
  try { $(s).multipleSelect('setSelects', [value]); } catch (x) {}
  try { $(s).trigger('change'); } catch (x) {}
  try { const ev = document.createEvent('HTMLEvents'); ev.initEvent('change', true, true); s.dispatchEvent(ev); } catch (x) {}
  try { $(s).multipleSelect('refresh'); } catch (x) {}
  return true;
}"""


def _drop_open(frame) -> bool:
    """Is the multiple-select's list showing (ours if marked, else any)?"""
    marked = frame.locator("[data-hpm='ms-drop']:visible")
    return bool(marked.count() or frame.locator(".ms-drop:visible").count())


def _multi_select(frame, name: str, want: Callable[[list[str]], str | None], run: QuoteRun,
                  wait: int = 15, empty_ok: bool = False) -> str | None:
    """Pick one option of a multiple-select filter; None if there is no such filter.

    With ``empty_ok``, a list still empty after ``wait`` seconds is closed
    again and ``""`` returned instead of failing.
    """
    info = frame.evaluate(_MULTI_OPTIONS_JS, name)
    run.details.setdefault("multi_selects", {})[name] = info
    if not info:
        return None
    texts = [o["text"] for o in info["options"] if o["text"]]
    opened = False
    if not texts:
        # RMS fills the list only once it is opened, or a moment after the
        # dates are in (16 Dec 2026): open it and wait for the rooms.
        _click_quick(frame.locator("[data-hpm='ms-button']"))
        opened = True
        for _ in range(wait):
            frame.wait_for_timeout(1_000)
            info = frame.evaluate(_MULTI_OPTIONS_JS, name) or info
            texts = [o["text"] for o in info["options"] if o["text"]]
            if texts:
                break
        run.details["multi_selects"][f"{name} (after opening)"] = info
        if not texts and empty_ok:
            try:
                if _drop_open(frame):
                    _click_quick(frame.locator("[data-hpm='ms-button']"))
            except Exception:  # noqa: BLE001
                pass
            return ""
        if not texts:
            raise QuoteStepFailed(f"{name}: opened the list and waited {wait} s, but RMS listed no rooms")
    pick = want(texts)
    if pick is None:
        raise QuoteStepFailed(f"{name}: none of these fits: {', '.join(texts[:40])}")
    value = next((o["value"] for o in info["options"] if o["text"] == pick), "")
    if not (opened and _drop_open(frame)):
        _click_quick(frame.locator("[data-hpm='ms-button']"))
    frame.wait_for_timeout(800)
    checked = frame.evaluate(_MULTI_PICK_JS, [pick])
    if checked is False:
        _click_quick(frame.locator("[data-hpm='ms-option']")) if frame.locator("[data-hpm='ms-option']").count() \
            else frame.evaluate(_MULTI_SET_JS, value)
    elif checked is None or not checked:
        _click_quick(frame.locator("[data-hpm='ms-option']"))
    frame.wait_for_timeout(800)
    # A click that did not tick it (the list hangs off <body>, under RMS's
    # own layers): tick the checkbox itself, which fires the same change.
    if frame.evaluate(_MULTI_TICKED_JS) is False:
        frame.evaluate(_MULTI_TICK_JS)
        frame.wait_for_timeout(800)
    # Close the list (a second press on the button, as a person would).
    try:
        if _drop_open(frame):
            _click_quick(frame.locator("[data-hpm='ms-button']"))
    except Exception:  # noqa: BLE001
        pass
    frame.wait_for_timeout(800)
    shown = frame.locator("[data-hpm='ms-button']").inner_text(timeout=3_000).strip()
    if _norm(pick) not in _norm(shown):
        frame.evaluate(_MULTI_SET_JS, value)
        frame.wait_for_timeout(800)
        shown = frame.locator("[data-hpm='ms-button']").inner_text(timeout=3_000).strip()
    if _norm(pick) not in _norm(shown):
        raise QuoteStepFailed(f"{name}: chose {pick!r} but the filter shows {shown!r}")
    return pick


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
                children: int, room: str, tag: str, rooms: int = 1,
                guest: dict[str, str] | None = None) -> None:
    """Steps 1-4 above. Raises :class:`QuoteStepFailed` naming the step."""
    page.set_viewport_size(_VIEWPORT)
    _wait_for_toolbar(page)
    page.wait_for_timeout(1_500)
    run.did("dashboard", "logged in, the top toolbar is showing")

    qq_page, frame = _open_quick_quote(page, run)
    qq_page.set_viewport_size(_VIEWPORT)
    _settle(frame)
    run.details["quick_quote_window"] = frame.evaluate(_MARK_ROOT_JS)
    if not run.details["quick_quote_window"]:
        raise QuoteStepFailed("Quick Quote opened but its window (around Get Quote) could not be told apart")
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

    # Quick Quote opens on the property's own check-in and check-out times;
    # read them before any date changes (a new Arrival resets Departure).
    times = {name: _time_of((_mark(frame, name) or {}).get("value", "")) for name in ("Arrival", "Departure")}
    run.details["times"] = times
    step("Arrival", lambda: _set_date(frame, "Arrival", check_in, run, times["Arrival"]))
    step("Departure", lambda: _set_date(frame, "Departure", check_out, run, times["Departure"]))
    step("Adults", lambda: _set_number(frame, "Adults", adults, run))
    step("Children", lambda: _set_number(frame, "Children", children, run))

    def source() -> str:
        found = _mark(frame, "Bkg Source")
        if not found:
            raise QuoteStepFailed("could not find the Bkg Source box")
        run.details.setdefault("boxes", {})["Bkg Source"] = found
        if "RMSComboInput" in found["cls"] or found["tag"] == "DIV" or found.get("combo"):
            return _rms_combo(frame, found, _booking_source, f"Bkg Source: {BOOKING_SOURCE}", run)
        return _choose(frame, qq_page, frame.locator(found["selector"]), _booking_source,
                       f"Bkg Source: {BOOKING_SOURCE}", run)

    step("Bkg Source", source)

    def room_type(before_quote: bool) -> str:
        picked = _multi_select(frame, "Room Type", lambda opts: room_choice(room, opts), run,
                               wait=5 if before_quote else 15, empty_ok=before_quote)
        if picked is not None:
            return picked
        control = _room_type_control(frame)
        if control is None:
            raise QuoteStepFailed("could not find the Room Type dropdown")
        return _choose(frame, qq_page, control, lambda opts: room_choice(room, opts),
                       f"Room Type for {room!r}", run)

    def get_quote(what: str) -> None:
        button = frame.locator("button:has-text('Get Quote'), input[value='Get Quote'], a:has-text('Get Quote')").first
        if not _click(button, "Get Quote", run):
            raise QuoteStepFailed(f"could not click Get Quote ({_describe(button)})")
        try:
            qq_page.wait_for_load_state("networkidle", timeout=15_000)
        except Exception:  # noqa: BLE001 -- Angular keeps polling; the pause below is the wait
            pass
        qq_page.wait_for_timeout(3_000)
        run.details["after_quote_fields"] = _fields(frame)
        run.did("Get Quote", what)

    # The Room Type filter sits over the results and RMS fills it from a
    # quote, so on AGS it is empty until Get Quote is pressed (16 Dec 2026):
    # then quote, choose the room, and quote again for that room alone.
    step("Room Type", lambda: room_type(before_quote=True) or "not listed yet; Get Quote first")
    picked = not run.steps[-1]["detail"].startswith("not listed yet")
    _shoot(qq_page, run, "Details filled in", tag)
    get_quote("clicked")
    if not picked:
        step("Room Type", lambda: room_type(before_quote=False))
        get_quote("clicked again, for that room only")
    _shoot(qq_page, run, "After Get Quote", tag)

    step("Rate row", lambda: _pick_last_rate(frame, run))
    step("Rooms to book", lambda: _rooms_to_book(frame, rooms, run))
    _shoot(qq_page, run, "Rooms added", tag)
    shown = _proceed(qq_page, frame, run, tag)
    if guest is not None:
        fill_reservation(shown, run, guest, tag)


#: The rate grid's rows, found by its "Currency" column: every cell below
#: that header and in line with it is one rate row; the last is the one to
#: take (the owner, 15 Dec: "click the last row" -- RACK TARIFF on AGS).
_LAST_RATE_JS = """() => {
  // A cell is any visible element whose OWN text (not its children's) is
  // set: RMS's header cells also hold sort and resize bits (16 Dec 2026),
  // so the innermost-element test never found "Currency".
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0
    && getComputedStyle(e).visibility !== 'hidden'; };
  const own = e => [...e.childNodes].filter(n => n.nodeType === 3).map(n => n.textContent).join('').trim();
  const cellsIn = root => [...root.querySelectorAll('*')].filter(e => own(e) && vis(e));
  const modal = document.querySelector('[data-hpm-root]');
  let all = modal ? cellsIn(modal) : [];
  if (!all.some(e => own(e) === 'Currency')) all = cellsIn(document);
  const heads = all.filter(e => own(e) === 'Currency');
  if (!heads.length) return {rows: 0, why: 'no Currency heading',
    seen: all.map(own).filter(t => t.length < 30).slice(0, 80)};
  const head = heads[heads.length - 1], h = head.getBoundingClientRect();
  const mid = r => (r.top + r.bottom) / 2;
  const col = all.filter(e => { const r = e.getBoundingClientRect();
    return r.top >= h.bottom - 2 && Math.abs(r.left - h.left) < 25 && e !== head; })
    .sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top);
  // one entry per line (a cell and its inner span share a line)
  const lines = [];
  col.forEach(e => { const m = mid(e.getBoundingClientRect());
    if (!lines.some(x => Math.abs(x - m) < 6)) lines.push(m); });
  // Only the rows that run on straight under the heading: stop at the first
  // gap wider than two rows (a form or the screen behind lies further down).
  const step = Math.max(h.height, 14);
  const run = [];
  let prev = mid(h);
  for (const m of lines) { if (m - prev > step * 2.2) break; run.push(m); prev = m; }
  lines.length = 0; lines.push(...run);
  if (!lines.length) return {rows: 0, why: 'no rows under Currency'};
  const lastMid = lines[lines.length - 1];
  // The table is the smallest box holding the heading and the last row's
  // currency cell: labels of the screen behind on the same line are outside.
  const last = col.find(e => Math.abs(mid(e.getBoundingClientRect()) - lastMid) < 6);
  let grid = head.parentElement;
  while (grid && !grid.contains(last)) grid = grid.parentElement;
  const inGrid = all.filter(e => grid && grid.contains(e));
  const row = inGrid.filter(e => { const r = e.getBoundingClientRect();
      return Math.abs(mid(r) - lastMid) < 6 && r.right <= h.left + 2; })
    .sort((a, b) => a.getBoundingClientRect().left - b.getBoundingClientRect().left);
  const whole = inGrid.filter(e => Math.abs(mid(e.getBoundingClientRect()) - lastMid) < 6)
    .sort((a, b) => a.getBoundingClientRect().left - b.getBoundingClientRect().left);
  if (!whole.length) return {rows: 0, why: 'last row not inside the table'};
  const target = row[0] || whole[0];
  document.querySelectorAll('[data-hpm="rate-row"]').forEach(x => x.removeAttribute('data-hpm'));
  target.setAttribute('data-hpm', 'rate-row');
  return {rows: lines.length, name: own(target), cells: whole.map(own).slice(0, 14)};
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


def _proceed(qq_page, frame, run: QuoteRun, tag: str):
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
    return shown


# -- The reservation page after Proceed ------------------------------------
#
# The owner (16 Dec 2026): put the guest's details from the WhatsApp enquiry
# into the Guest panel and "salesdaddy" into Res By. 17 Dec 2026: the guest's
# name goes in BOTH Surname and Given, the meal plan the guest chose goes in
# Meal Plan (Reservation panel, near its foot), and the run SAVES with the
# disk icon at the top right. The room rate is left as RMS quotes it.

RES_BY = "salesdaddy"

_STATES = (
    "Andaman and Nicobar Islands", "Andhra Pradesh", "Arunachal Pradesh", "Assam", "Bihar",
    "Chandigarh", "Chhattisgarh", "Dadra and Nagar Haveli", "Daman and Diu", "Delhi", "Goa",
    "Gujarat", "Haryana", "Himachal Pradesh", "Jammu and Kashmir", "Jharkhand", "Karnataka",
    "Kerala", "Ladakh", "Lakshadweep", "Madhya Pradesh", "Maharashtra", "Manipur", "Meghalaya",
    "Mizoram", "Nagaland", "Odisha", "Orissa", "Puducherry", "Pondicherry", "Punjab", "Rajasthan",
    "Sikkim", "Tamil Nadu", "Tamilnadu", "Telangana", "Tripura", "Uttar Pradesh", "Uttarakhand",
    "West Bengal",
)
_PIN = re.compile(r"(?<!\d)(\d{3})\s?(\d{3})(?!\d)")


def split_name(name: str) -> tuple[str, str]:
    """(Surname, Given): the last word is the surname, the rest given names.

    One word only goes in Surname, which RMS needs.
    """
    words = name.split()
    if not words:
        return "", ""
    if len(words) == 1:
        return words[0], ""
    return words[-1], " ".join(words[:-1])


def split_address(address: str) -> dict[str, str]:
    """One typed address as RMS's Address Line 1, Town, State and Post Code.

    The six-digit PIN is the post code; a known state's name is the state;
    the part before it (else the last part) is the town; the rest is line 1.
    Whatever cannot be told apart stays in line 1, so nothing is lost.
    """
    text = " ".join(address.split())
    out = {"line1": "", "town": "", "state": "", "post_code": ""}
    pin = _PIN.search(text)
    if pin:
        out["post_code"] = pin.group(1) + pin.group(2)
        text = (text[:pin.start()] + text[pin.end():])
    parts = [p.strip(" .-") for p in re.split(r"[,\n]", text)]
    parts = [p for p in parts if p and p.lower() not in ("india", "in")]
    for i, part in enumerate(parts):
        for state in _STATES:
            m = re.search(rf"\b{re.escape(state)}\b", part, re.I)
            if m:
                out["state"] = "Tamil Nadu" if state.lower() == "tamilnadu" else state
                rest = (part[:m.start()] + part[m.end():]).strip(" ,.-")
                parts[i] = rest
                break
        if out["state"]:
            if not parts[i]:
                parts.pop(i)
            break
    if len(parts) >= 2 or (parts and out["state"]):
        out["town"] = parts.pop()
    out["line1"] = ", ".join(parts)
    return out


def local_mobile(mobile: str) -> str:
    """The number without India's +91 / 0: RMS keeps the country beside it."""
    digits = re.sub(r"\D", "", mobile)
    if len(digits) == 12 and digits.startswith("91"):
        return digits[2:]
    if len(digits) == 11 and digits.startswith("0"):
        return digits[1:]
    return digits


def guest_fields(guest: dict[str, str]) -> list[tuple[str, str]]:
    """(RMS label, value) in the order the page lists them; blanks left out.

    The whole name goes in both Surname and Given (the owner, 17 Dec 2026).
    Town and state the guest gave separately win; an older enquiry has only
    the typed address, and they are read out of that.
    """
    name = " ".join(guest.get("name", "").split())
    address = " ".join(guest.get("address", "").split())
    town = " ".join(guest.get("town", "").split())
    state = " ".join(guest.get("state", "").split())
    if town:
        pin = _PIN.search(address)
        addr = {"line1": address.strip(" ,"), "town": town, "state": state,
                "post_code": pin.group(1) + pin.group(2) if pin else ""}
    else:
        addr = split_address(address)
        addr["state"] = state or addr["state"]
    pairs = [("Surname", name), ("Given", name), ("Email", guest.get("email", "").strip()),
             ("Address Line 1", addr["line1"]), ("Town", addr["town"]), ("State", addr["state"]),
             ("Post Code", addr["post_code"]), ("Mobile", local_mobile(guest.get("mobile", ""))),
             ("Res By", RES_BY)]
    return [(k, v) for k, v in pairs if v]


_MEAL_WORDS = {
    "EP": ("ep", "room only", "european plan"),
    "CP": ("cp", "continental plan", "bed and breakfast"),
    "MAP": ("map", "modified american plan", "half board"),
    "AP": ("ap", "american plan", "full board"),
}


def meal_plan_choice(code: str, options: list[str]) -> str | None:
    """The option in RMS's Meal Plan list for EP / CP / MAP / AP, or None.

    The code on its own first ("CP"), then the code or its name as a whole
    word ("CP - Continental Plan"). "MAP" never takes "AP"'s option: words
    are matched whole.
    """
    code = (code or "").strip().upper()
    words = _MEAL_WORDS.get(code)
    if not words:
        return None
    real = [o for o in options if _norm(o)]
    for o in real:
        if _norm(o) == code.lower():
            return o
    fits = [o for o in real if any(f" {w} " in f" {_norm(o)} " for w in words)]
    if code == "AP":  # "Modified American Plan" holds "American Plan"
        fits = [o for o in fits if "modified" not in _norm(o)]
    return fits[0] if len(fits) == 1 else None


#: The Mobile row holds the country's dial-code combo and then the number:
#: mark the number box (type=tel) on the label's line.
_MARK_TEL_JS = """([label, mark]) => {
  const want = label.toLowerCase();
  const leaves = [...document.querySelectorAll('td,th,label,span,div,a')]
    .filter(e => e.offsetParent !== null && (e.innerText || '').trim().toLowerCase() === want);
  for (const leaf of leaves) {
    const lr = leaf.getBoundingClientRect(), mid = (lr.top + lr.bottom) / 2;
    const box = [...document.querySelectorAll('input[type=tel]')].find(c => {
      const r = c.getBoundingClientRect();
      return c.offsetParent !== null && r.top <= mid && r.bottom >= mid && r.left >= lr.right - 4
        && r.left - lr.right < 600; });
    if (box) {
      document.querySelectorAll('[data-hpm="' + mark + '"]').forEach(x => x.removeAttribute('data-hpm'));
      box.setAttribute('data-hpm', mark);
      return {tag: box.tagName, cls: (box.className || '').toString().slice(0, 80), value: box.value || '',
              readonly: !!(box.readOnly || box.disabled), combo: false, html: box.outerHTML.slice(0, 300)};
    }
  }
  return null;
}"""


def _fill_box(frame, label: str, value: str, run: QuoteRun) -> str:
    if label == "Mobile":
        found = frame.evaluate(_MARK_TEL_JS, [label, "mobile"])
        found = {"selector": "[data-hpm='mobile']", **found} if found else _mark(frame, label)
    else:
        found = _mark(frame, label)
    if not found:
        raise QuoteStepFailed(f"could not find the {label} box on the reservation page")
    run.details.setdefault("guest_boxes", {})[label] = found
    box = frame.locator(found["selector"])
    shown = _put_text(frame, box, found, label, value, run)
    # Address boxes are Google place searches: close any suggestion list so
    # nothing is picked in place of what was typed.
    try:
        frame.page.keyboard.press("Escape")
    except Exception:  # noqa: BLE001
        pass
    if value.lower() not in (shown or "").lower():
        raise QuoteStepFailed(f"typed {value!r} into {label} but it shows {shown!r}")
    return shown


def fill_reservation(page, run: QuoteRun, guest: dict[str, str], tag: str, save: bool = True) -> None:
    """Fill the guest's details, Res By and Meal Plan, then save (unless told not to)."""
    frame = page.main_frame
    _settle(frame)
    # Quick Quote is closed now: searches cover the whole page again.
    frame.evaluate("() => document.querySelectorAll('[data-hpm-root]')"
                   ".forEach(x => x.removeAttribute('data-hpm-root'))")
    for label, value in guest_fields(guest):
        try:
            shown = _fill_box(frame, label, value, run)
        except QuoteStepFailed as exc:
            raise QuoteStepFailed(f"{label}: {exc}") from exc
        except Exception as exc:  # noqa: BLE001
            raise QuoteStepFailed(f"{label}: {str(exc).splitlines()[0][:200]}") from exc
        run.did(label, shown)
    code = (guest.get("meal_plan") or "").strip().upper()
    if code:
        try:
            run.did("Meal Plan", _meal_plan(frame, page, code, run))
        except QuoteStepFailed as exc:
            raise QuoteStepFailed(f"Meal Plan: {exc}") from exc
        except Exception as exc:  # noqa: BLE001
            raise QuoteStepFailed(f"Meal Plan: {str(exc).splitlines()[0][:200]}") from exc
    else:
        run.did("Meal Plan", "the enquiry has none; left as RMS had it")
    page.wait_for_timeout(1_000)
    run.details["reservation_fields"] = _fields(frame)
    if not save:
        _shoot(page, run, "Guest details filled (not saved)", tag)
        return
    _shoot(page, run, "Details filled, before Save", tag)
    run.did("Save", _save(frame, page, run, tag))


def _meal_plan(frame, page, code: str, run: QuoteRun) -> str:
    found = _mark(frame, "Meal Plan")
    if not found:
        raise QuoteStepFailed("could not find the Meal Plan box on the reservation page")
    run.details.setdefault("boxes", {})["Meal Plan"] = found
    want = lambda opts: meal_plan_choice(code, opts)  # noqa: E731
    if "RMSComboInput" in found["cls"] or found["tag"] == "DIV" or found.get("combo"):
        return _rms_combo(frame, found, want, f"Meal Plan {code}", run, typed=code)
    return _choose(frame, page, frame.locator(found["selector"]), want, f"Meal Plan {code}", run)


#: Res No reads "(New Reservation)" until RMS has saved it, then the number.
_RES_NO_JS = """() => {
  // The label itself, not the row around it (a row whose box holds no text
  // reads as just its label too).
  const leaves = [...document.querySelectorAll('td,th,label,span,div,a')]
    .filter(e => e.offsetParent !== null && (e.innerText || '').trim().toLowerCase() === 'res no');
  const leaf = leaves.find(e => !leaves.some(o => o !== e && e.contains(o)));
  if (!leaf) return null;
  const lr = leaf.getBoundingClientRect(), mid = (lr.top + lr.bottom) / 2;
  // Only cells one line high: a box around all the rows also crosses the
  // label's line, and read as the dates below it (17 Dec 2026). The box
  // RMS shows the number in is an <input> (a "(New Reservation)" one before).
  const lh = Math.max(lr.height, 16);
  const cells = [...document.querySelectorAll('input,td,span,div')].filter(c => {
    if (c.offsetParent === null || leaf.contains(c) || c.contains(leaf)) return false;
    const r = c.getBoundingClientRect();
    return r.top <= mid && r.bottom >= mid && r.left >= lr.right - 4 && r.left - lr.right < 450
      && r.height <= lh * 2.2 && (c.tagName === 'INPUT' || !c.querySelector('input,td,span,div'));
  }).sort((a, b) => (b.tagName === 'INPUT') - (a.tagName === 'INPUT')
                    || a.getBoundingClientRect().left - b.getBoundingClientRect().left);
  for (const c of cells) {
    const v = (c.value || c.innerText || '').trim();
    if (v) return v.slice(0, 40);
  }
  return '';
}"""

#: The disk icon at the top right: the topmost, then rightmost, visible
#: control whose title, tooltip, text or icon class says "save" -- but not
#: "Save & Exit" / "Save and Close", which would leave the page before the
#: Res No can be read.
_MARK_SAVE_JS = """() => {
  const says = e => [e.title, e.getAttribute('data-original-title'), e.getAttribute('aria-label'),
                     e.getAttribute('ng-click'), (e.innerText || '').trim(), e.value,
                     [...e.querySelectorAll('i,span,svg')].map(i => (i.className && i.className.baseVal !== undefined
                        ? i.className.baseVal : i.className) || '').join(' '),
                     (e.className && e.className.baseVal !== undefined ? e.className.baseVal : e.className) || '']
    .filter(Boolean).join(' ').toLowerCase();
  // Judge each clickable thing as a whole (its own title AND its icon), so
  // the disk inside "Save & Exit" does not pass for Save on its own.
  const CLICK = 'button,a,[ng-click],[role=button]';
  const all = [...document.querySelectorAll(CLICK + ',i,span')]
    .filter(e => e.offsetParent !== null && !e.closest('[data-hpm-root]'))
    .map(e => e.matches(CLICK) ? e : (e.parentElement && e.parentElement.closest(CLICK)) || e);
  // RMS's own (17 Dec 2026): Save runs beginSaveRes(), Save & Exit runs
  // SaveResAndExit(); both are styled "btn-close", so "close" is no sign.
  const own = [...new Set(all)].filter(e => /beginsaveres\(/i.test(e.getAttribute('ng-click') || ''));
  const uniq = own.length ? own : [...new Set(all)].filter(e => {
    const s = says(e);
    return /save/.test(s) && !/(exit|&|and\\s|draft|search)/.test(s)
      && e.getBoundingClientRect().width > 0;
  });
  uniq.sort((a, b) => {
    const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
    return (Math.round(ra.top / 20) - Math.round(rb.top / 20)) || (rb.left - ra.left);
  });
  document.querySelectorAll('[data-hpm="save"]').forEach(x => x.removeAttribute('data-hpm'));
  const pick = uniq[0];
  if (!pick) return null;
  pick.setAttribute('data-hpm', 'save');
  const r = pick.getBoundingClientRect();
  return {tag: pick.tagName, html: pick.outerHTML.slice(0, 300), top: Math.round(r.top), left: Math.round(r.left),
          others: uniq.slice(1, 6).map(e => e.outerHTML.slice(0, 160))};
}"""

#: Anything RMS put up after Save: an error toast, a field it refuses, or a
#: question in a dialog.
_AFTER_SAVE_JS = """() => [...document.querySelectorAll(
    '.toast,.toast-message,.toast-error,.alert,.swal2-popup,.swal-modal,.modal.show,.modal.in,.bootbox,'
    + '.k-notification,.text-danger,.error,.invalid-feedback,[role=alert],[role=dialog]')]
  .filter(e => { const s = getComputedStyle(e), r = e.getBoundingClientRect();
                 return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden'; })
  .map(e => (e.innerText || '').trim().replace(/\\s+/g, ' ')).filter(t => t).slice(0, 8)"""

#: The "Yes" of the occupancy question RMS put up. RMS's dialog Yes need not
#: be a <button> (18 Dec 2026: a button-only search found nothing on the real
#: page), so anything visible whose own text is just "Yes" counts -- a div,
#: span or label with a click handler too. One inside the box that asks the
#: question wins over one elsewhere; among equals, the innermost, then last.
_MARK_YES_JS = """() => {
  document.querySelectorAll('[data-hpm="yes"]').forEach(x => x.removeAttribute('data-hpm'));
  const shown = e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e);
                       return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const txt = e => ((e.tagName === 'INPUT' ? e.value : e.innerText) || '').trim().toLowerCase();
  const isYes = e => /^[^a-z0-9]*yes[^a-z0-9]*$/.test(txt(e));
  const SEL = 'button,a,input[type=button],input[type=submit],[role=button],[ng-click],[onclick],'
            + '.btn,div,span,label,li,td';
  let yes = [...document.querySelectorAll(SEL)].filter(e => shown(e) && isYes(e));
  // A "Yes" wrapped in a "Yes" (div > span): keep the clickable or outer one
  // only when the inner one is not itself clickable.
  const CLICK = 'button,a,input,[role=button],[ng-click],[onclick],.btn';
  yes = yes.filter(e => !yes.some(o => o !== e && e.contains(o) && !e.matches(CLICK)));
  if (!yes.length) return {found: false, html: []};
  const asks = [...document.querySelectorAll('div,section,form,table,[role=dialog]')]
    .filter(e => shown(e) && /occupants/i.test(e.innerText || '') && /proceed/i.test(e.innerText || ''))
    .sort((a, b) => (a.innerText || '').length - (b.innerText || '').length)[0];
  // The nearest box around the question that holds a Yes: the dialog. Going
  // further up reaches the whole page, and a "Yes" in some grid cell with it.
  let near = [];
  for (let p = asks, i = 0; p && i < 6 && !near.length; p = p.parentElement, i++)
    near = yes.filter(e => p.contains(e));
  const pool = near.length ? near : yes;
  const clickable = pool.filter(e => e.matches(CLICK));
  const pick = (clickable.length ? clickable : pool).slice(-1)[0];
  pick.setAttribute('data-hpm', 'yes');
  return {found: true, html: pool.slice(-4).map(e => e.outerHTML.slice(0, 200)),
          picked: pick.outerHTML.slice(0, 200), in_question: near.length > 0};
}"""

#: A click from inside the page, for a Yes that Playwright's click cannot
#: land on (covered by a backdrop, or not a real control).
_JS_CLICK_YES = """() => {
  const e = document.querySelector('[data-hpm="yes"]');
  if (!e) return false;
  for (const t of ['pointerdown', 'mousedown', 'pointerup', 'mouseup'])
    e.dispatchEvent(new MouseEvent(t, {bubbles: true, cancelable: true, view: window}));
  e.click();
  return true;
}"""


#: The same search for the "Ok" of a message box (the teal Ok under "maximum
#: availability has been reached"). Same marker, same click.
_MARK_OK_JS = _MARK_YES_JS.replace("yes[^a-z0-9]", "ok[^a-z0-9]")


def _press_yes(frame, page, run: QuoteRun, by_script: bool = False, mark_js: str = _MARK_YES_JS) -> bool:
    """Press RMS's Yes, looking in the reservation's frame first, then every
    other frame of the page. A normal click, a forced one, then a click from
    inside the page -- straight to that last one when ``by_script``: a forced
    click "lands" on whatever covers Yes, so a second try must not repeat it."""
    frames = [frame] + [f for f in page.frames if f is not frame]
    for f in frames:
        try:
            found = f.evaluate(mark_js)
        except Exception:  # noqa: BLE001 -- a frame going away mid-search
            continue
        run.details.setdefault("yes_search", []).append({"frame": f.url[:120], **(found or {})})
        if not (found or {}).get("found"):
            continue
        if not by_script and _click(f.locator("[data-hpm='yes']"), "Yes", run):
            return True
        try:
            if f.evaluate(_JS_CLICK_YES):
                run.details["yes_clicked_by"] = "page script"
                return True
        except Exception:  # noqa: BLE001
            pass
    return False


def over_capacity_question(said: list[str]) -> bool:
    """RMS asking to save more guests than the room holds ("You have 4 people
    trying to occupy a Room No that only allows 3 occupants ... Are you sure
    you want to proceed?"). The owner (17 Dec 2026): answer Yes."""
    text = " ".join(said).lower()
    return "occupants" in text and "proceed" in text


#: What sits in the top-right toolbar, for when Save is not recognised.
_TOP_RIGHT_JS = """() => [...document.querySelectorAll('button,a,i,span,[ng-click],[role=button],img,svg')]
  .filter(e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.top < 70 && r.left > window.innerWidth / 2; })
  .slice(0, 40).map(e => e.outerHTML.slice(0, 200))"""


def _save(frame, page, run: QuoteRun, tag: str) -> str:
    """Press Save and read back the Res No RMS gave the reservation."""
    before = frame.evaluate(_RES_NO_JS)
    run.details["res_no_before"] = before
    found = frame.evaluate(_MARK_SAVE_JS)
    run.details["save_button"] = found
    if not found:
        run.details["top_right_controls"] = frame.evaluate(_TOP_RIGHT_JS)
        raise QuoteStepFailed("could not find the Save icon at the top right")
    if not _click(frame.locator("[data-hpm='save']"), "Save", run):
        raise QuoteStepFailed(f"could not click Save ({found.get('html', '')[:120]})")
    run.details["save_clicked"] = True
    number = None
    said: list[str] = []
    answered = 0
    oked = 0
    told: list[str] = []  # every message box RMS put up, whether or not Ok cleared it
    for _ in range(30):
        page.wait_for_timeout(1_000)
        now = frame.evaluate(_RES_NO_JS) or ""
        if now and now != before and re.search(r"\d", now):
            number = re.search(r"\d+", now).group(0)
            break
        said = frame.evaluate(_AFTER_SAVE_JS)
        # Asked again after Yes: the press did not land, so try once more
        # (the owner, 18 Dec 2026: it has to click Yes).
        if answered < 2 and over_capacity_question(said):
            # More guests than the room holds: the owner's rule is to save
            # anyway (Unconfirmed); staff sort out the beds on the call.
            run.details["over_capacity"] = " | ".join(said)[:400]
            if not answered:
                _shoot(page, run, "RMS asked: more guests than the room holds", tag)
            else:
                page.wait_for_timeout(1_500)  # a dialog still fading out is not "asked again"
                if not over_capacity_question(frame.evaluate(_AFTER_SAVE_JS)):
                    continue
            if not _press_yes(frame, page, run, by_script=answered > 0):
                raise QuoteStepFailed("RMS asked about more guests than the room holds, "
                                      "but its Yes button could not be clicked")
            answered += 1
            if answered == 1:
                run.did("Over room capacity", "RMS asked; pressed Yes")
            said = []
            continue
        # Any other message box: the owner (21 Dec 2026) -- click Ok and RMS
        # goes on to make the reservation ("maximum availability has been
        # reached" included). Wait for the Res No after each Ok; whatever was
        # said is kept, to be reported if no number ever comes.
        if said and oked < 3 and not over_capacity_question(said):
            if _press_yes(frame, page, run, by_script=oked > 0, mark_js=_MARK_OK_JS):
                oked += 1
                told.append(" | ".join(said)[:300])
                run.details["pressed_ok_on"] = told
                run.did("RMS message", "pressed Ok: " + told[-1])
                said = []
                page.wait_for_timeout(1_500)
                continue
        if said and any(w in " ".join(said).lower() for w in ("error", "required", "invalid", "fail",
                                                               "cannot", "not allowed", "?")):
            break
    run.details["after_save_messages"] = said or frame.evaluate(_AFTER_SAVE_JS)
    run.details["after_save_fields"] = _fields(frame)
    _shoot(page, run, "After Save", tag)
    if number:
        run.details["res_no"] = number
        note = f" (RMS said first: {told[0]}; pressed Ok)" if told else ""
        return f"saved; RMS gave it Res No {number}{note}"
    if told and not said:
        raise QuoteStepFailed("pressed Save, and RMS said: " + " | ".join(told)[:400]
                              + ". Pressed Ok, but no Res No followed")
    if said:
        raise QuoteStepFailed("pressed Save, and RMS said: " + " | ".join(said)[:400])
    # Saved or not, nobody can tell from here: make sure the button is not
    # pressed again blindly, which might book the room twice.
    run.details["res_no"] = "unknown - check RMS"
    raise QuoteStepFailed("pressed Save, but the Res No still shows "
                          f"{(frame.evaluate(_RES_NO_JS) or before)!r}. Look in RMS for this guest "
                          "before trying again")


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
