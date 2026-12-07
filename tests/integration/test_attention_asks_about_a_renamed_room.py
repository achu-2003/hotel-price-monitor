"""Attention's rename question, against real tables, and its answer.

Agoda renamed ASG's Standard Double "Classic Hotel Room" around 13 Nov 2026;
ingest filed the new name as a room of its own and the mapped room was held
on Repricing for three weeks. Here: the Attention query finds that, the
"Same room" answer points the site's aliases at the mapped room (as a manual
decision, which ingest obeys before anything else), and the question then
stops being asked. See app/services/room_renames.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.api.v1.hotels import same_room_on_site
from app.dashboard.routes import WatchedTarget, _rename_suspects
from app.db.models import MatchMethod, PriceSeries, RmsRoomMapping, RoomType, RoomTypeAlias, User
from app.schemas.hotels import SameRoomOnSite
from app.services.dates import local_today
from app.config import get_settings


class _Async:
    """The test's sync session, awaited the way the dashboard awaits its own.

    ``commit`` only flushes: the fixture rolls the test back at the end.
    """

    def __init__(self, session):
        self._s = session

    def add(self, obj):
        self._s.add(obj)

    async def execute(self, stmt):
        return self._s.execute(stmt)

    async def scalars(self, stmt):
        return self._s.scalars(stmt)

    async def scalar(self, stmt):
        return self._s.scalar(stmt)

    async def get(self, model, ident):
        return self._s.get(model, ident)

    async def flush(self):
        self._s.flush()

    async def commit(self):
        self._s.flush()


def _stage(session, hotel_fixture):
    hotel, source, target = hotel_fixture["hotel"], hotel_fixture["source"], hotel_fixture["target"]
    owner = User(username="rename-owner", password_hash="x")
    session.add(owner)
    session.flush()
    hotel.owner_user_id, hotel.is_own_property = owner.id, True

    standard = RoomType(hotel_id=hotel.id, name="Standard Double Room", canonical_name="double standard")
    classic = RoomType(hotel_id=hotel.id, name="Classic Hotel Room", canonical_name="classic hotel")
    session.add_all([standard, classic])
    session.flush()
    session.add(RmsRoomMapping(owner_user_id=owner.id, room_type_id=standard.id, rms_room="CLASSIC"))

    now = datetime.now(UTC)
    today = local_today(get_settings().timezone)
    renamed_at = now - timedelta(days=20)

    def series(room, night, first, last, price):
        session.add(PriceSeries(
            offer_key=f"{room.id:08d}{night:%Y%m%d}".ljust(64, "0"), hotel_id=hotel.id,
            room_type_id=room.id, source_id=source.id, check_in=night,
            check_out=night + timedelta(days=1), adults=2, currency="INR",
            current_price=Decimal(price), is_available=True,
            first_seen_at=first, last_checked_at=last,
        ))

    series(standard, today - timedelta(days=21), now - timedelta(days=40), renamed_at, "5200")
    series(classic, today, renamed_at + timedelta(hours=1), now, "5850")
    session.flush()
    watched = [WatchedTarget(target, hotel.id, hotel.name, source.id, source.display_name)]
    return owner, standard, classic, watched, now


def test_the_rename_is_found_answered_and_not_asked_again(session, hotel_fixture):
    owner, standard, classic, watched, now = _stage(session, hotel_fixture)
    db = _Async(session)

    [suspect] = asyncio.run(_rename_suspects(db, owner, watched, now))
    assert [g.room_type_id for g in suspect.gone] == [standard.id]
    assert [a.room_type_id for a in suspect.appeared] == [classic.id]
    assert suspect.appeared[0].price == Decimal("5850")

    asyncio.run(same_room_on_site(
        classic.id, SameRoomOnSite(source_id=suspect.source_id, room_type_id=standard.id),
        None, db, owner))

    alias = session.query(RoomTypeAlias).filter_by(
        source_id=suspect.source_id, normalized_name="classic hotel").one()
    assert alias.room_type_id == standard.id
    assert alias.match_method == MatchMethod.MANUAL

    assert asyncio.run(_rename_suspects(db, owner, watched, now)) == []


def test_a_different_room_is_pinned_to_itself_and_not_asked_again(session, hotel_fixture):
    owner, standard, classic, watched, now = _stage(session, hotel_fixture)
    db = _Async(session)
    [suspect] = asyncio.run(_rename_suspects(db, owner, watched, now))

    asyncio.run(same_room_on_site(
        classic.id, SameRoomOnSite(source_id=suspect.source_id, room_type_id=None),
        None, db, owner))

    alias = session.query(RoomTypeAlias).filter_by(
        source_id=suspect.source_id, normalized_name="classic hotel").one()
    assert alias.room_type_id == classic.id
    assert asyncio.run(_rename_suspects(db, owner, watched, now)) == []
