#!/usr/bin/env python
"""Tick RMS's Cloudflare "Verify you are human" box ONCE, by hand, in the bot's own browser.

WHY
===
RMS Cloud sits behind Cloudflare. When it decides the bot looks risky it
shows a check that only a person can pass, and every run stops with "RMS asked
for a human check". Cloudflare's pass (the ``cf_clearance`` cookie) belongs to
the browser and the IP address that earned it, so it has to be earned in the
bot's own browser on the machine the bot runs on -- ticking it in your own
Chrome does nothing for the server.

WHAT IT DOES
============
Opens a VISIBLE Chromium on the container's virtual screen (watch it through
the noVNC viewer, see docs/HUMAN-CHECK.md), loaded with the session the bot
already has. You tick the box. When the check is gone the browser's cookies,
the new pass included, are saved back into the rate application's encrypted
session -- the same place a good login saves them -- so the next runs open
RMS with the pass already in hand.

It never logs in and never clicks the box itself: only a person passes the
check, and a script that signed in repeatedly is how the score got bad.

USE (inside the worker-browser container)
=========================================
    python scripts/rms_human_check.py            # the only / first account
    python scripts/rms_human_check.py --owner 1
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import UTC, datetime

# A visible window, on DISPLAY :99. Set before the app's settings are read.
os.environ["BROWSER_HEADLESS"] = "false"

from sqlalchemy import select  # noqa: E402

from app.adapters.playwright_base import browser_pool  # noqa: E402
from app.core.crypto import decrypt, encrypt  # noqa: E402
from app.db.models import RateApplication  # noqa: E402
from app.db.session import sync_session  # noqa: E402
from app.services.rate_app_login import _human_check  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--owner", type=int, help="owner_user_id (default: the only rate application)")
    ap.add_argument("--wait", type=int, default=600, help="seconds to wait for the tick (default 600)")
    args = ap.parse_args()

    with sync_session() as session:
        q = select(RateApplication)
        if args.owner:
            q = q.where(RateApplication.owner_user_id == args.owner)
        rows = session.scalars(q).all()
        if len(rows) != 1:
            print(f"Found {len(rows)} rate applications; pass --owner <id>.")
            return 2
        row = rows[0]
        owner, login_url = row.owner_user_id, row.login_url
        state = None
        if row.encrypted_session_state:
            try:
                state = json.loads(decrypt(row.encrypted_session_state))
            except Exception:  # noqa: BLE001 -- unreadable memory is the same as none
                state = None

    print(f"Opening {login_url} in a visible browser (owner {owner})...")
    # as_person: the same user agent and context the login uses, so the pass
    # is the one the later headless runs present.
    with browser_pool.context(
        locale="en-IN", timezone="Asia/Kolkata", as_person=True, storage_state=state,
    ) as ctx:
        page = ctx.new_page()
        page.goto(login_url, wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_timeout(4_000)
        if not _human_check(page):
            print("No human check is showing -- nothing to tick. Saving the session as it is.")
        else:
            print("The check is showing. Open the viewer, click 'Verify you are human'.")
            deadline = time.monotonic() + args.wait
            while _human_check(page):
                if time.monotonic() > deadline:
                    print("Nobody ticked it in time. Nothing saved.")
                    return 1
                page.wait_for_timeout(2_000)
            try:
                page.wait_for_load_state("networkidle", timeout=15_000)
            except Exception:  # noqa: BLE001
                pass
            print("Check passed.")
        new_state = ctx.storage_state()

    names = {c["name"] for c in new_state.get("cookies", [])}
    with sync_session() as session:
        row = session.scalar(select(RateApplication).where(RateApplication.owner_user_id == owner))
        row.encrypted_session_state = encrypt(json.dumps(new_state))
        row.session_state_saved_at = datetime.now(UTC)
        session.commit()
    print(f"Saved {len(new_state.get('cookies', []))} cookies "
          f"(cf_clearance: {'yes' if 'cf_clearance' in names else 'NO'}). Next runs will reuse them.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
