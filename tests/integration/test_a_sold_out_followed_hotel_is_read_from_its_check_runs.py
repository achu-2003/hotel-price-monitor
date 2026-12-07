"""The sold-out lift's two readings, against real tables.

A site that is full for the night lists no rooms, so nothing in tonight's
prices says "sold out"; the check run does (``CheckRun.sold_out``). And the
lift is anchored on the room's last on-sale price from an earlier night.
See repricing._sold_out_lift and repricing_data.with_sold_out.
"""
from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from app.db.models import CheckRun, CheckRunStatus, PriceSeries
from app.services import repricing as rule
from app.services import repricing_data as data
from app.services.room_matching import normalize_room_name

NIGHT = date(2026, 12, 20)


def _run(session, target, *, sold_out, finished):
    session.add(CheckRun(
        id=str(uuid.uuid4()), monitor_target_id=target.id, started_at=finished,
        finished_at=finished, status=CheckRunStatus.SUCCESS, check_in=NIGHT,
        check_out=NIGHT + timedelta(days=1), sold_out=sold_out,
    ))
    session.flush()


def _bench(hotel):
    return rule.Benchmark(hotel_id=hotel.id, hotel=hotel.name, with_tax=False)


def _full(session, hotel, now):
    return data.with_sold_out(
        _bench(hotel), session.execute(data.full_hotels_stmt([hotel.id], NIGHT, now)).all(), [],
    ).full


def test_the_latest_fresh_sold_out_run_marks_the_hotel_full(session, hotel_fixture):
    hotel, target = hotel_fixture["hotel"], hotel_fixture["target"]
    now = datetime.now(UTC)
    _run(session, target, sold_out=False, finished=now - timedelta(minutes=50))
    _run(session, target, sold_out=True, finished=now - timedelta(minutes=10))
    assert _full(session, hotel, now) == {hotel.id: "Test booking engine"}


def test_rooms_again_after_a_sell_out_is_not_full(session, hotel_fixture):
    hotel, target = hotel_fixture["hotel"], hotel_fixture["target"]
    now = datetime.now(UTC)
    _run(session, target, sold_out=True, finished=now - timedelta(minutes=50))
    _run(session, target, sold_out=False, finished=now - timedelta(minutes=10))
    assert _full(session, hotel, now) == {}


def test_an_old_sell_out_is_not_tonights(session, hotel_fixture):
    hotel, target = hotel_fixture["hotel"], hotel_fixture["target"]
    now = datetime.now(UTC)
    _run(session, target, sold_out=True, finished=now - timedelta(hours=3))
    assert _full(session, hotel, now) == {}


def test_the_last_on_sale_price_of_an_earlier_night(session, hotel_fixture):
    hotel, source, room = hotel_fixture["hotel"], hotel_fixture["source"], hotel_fixture["room"]
    now = datetime.now(UTC)

    def series(night, price, available=True):
        session.add(PriceSeries(
            offer_key=f"{room.id:08d}{night:%Y%m%d}{price}".ljust(64, "0"), hotel_id=hotel.id,
            room_type_id=room.id, source_id=source.id, check_in=night,
            check_out=night + timedelta(days=1), adults=2, currency="INR",
            current_price=Decimal(price), last_price_exclusive=Decimal(price),
            is_available=available, first_seen_at=now, last_checked_at=now,
        ))

    series(NIGHT - timedelta(days=5), "9000")
    series(NIGHT - timedelta(days=2), "12000")
    series(NIGHT - timedelta(days=1), "15000", available=False)   # not a price they sold at
    series(NIGHT - timedelta(days=30), "4000")                     # too old
    session.flush()

    last = data.with_sold_out(
        _bench(hotel), [], session.execute(data.last_sold_stmt([hotel.id], NIGHT)).all(),
    ).last_sold
    assert last[(hotel.id, normalize_room_name("Deluxe Room"), None)].price == Decimal("12000")
