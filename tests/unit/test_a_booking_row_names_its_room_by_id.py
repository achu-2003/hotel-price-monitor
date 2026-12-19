"""A Booking.com rate row carries its room's id, and the adapter passes it on.

On 19 Dec Booking printed ASG's, Sterling's and Peters Park's rooms as
"Double", "Family", "Single" and "Suite Room" for hours at a time, over the
same prices. Matching on the name alone filed each as a new room and left the
real ones "gone". The id in ``data-block-id`` does not change with the wording.
"""
from __future__ import annotations

import pytest
from playwright.sync_api import Error as PlaywrightError

from app.adapters.playwright_direct_site import _site_room_id


class _Card:
    def __init__(self, block_id=None, boom=False):
        self._block_id, self._boom = block_id, boom

    def get_attribute(self, name):
        if self._boom:
            raise PlaywrightError("detached")
        assert name == "data-block-id"
        return self._block_id


@pytest.mark.parametrize("block_id, room", [
    ("680595401_430284343_2_42_0", "680595401"),   # room-only
    ("680595401_277356974_3_25_0", "680595401"),   # another plan, same room
    ("680595403_430284343_2_41_0", "680595403"),   # a different room
])
def test_the_room_id_is_the_first_number_and_is_the_same_on_every_plan(block_id, room):
    assert _site_room_id(_Card(block_id)) == room


@pytest.mark.parametrize("block_id", [None, "", "abc", "12_3_4", "tr-row-7"])
def test_a_row_without_a_booking_block_id_has_no_room_id(block_id):
    assert _site_room_id(_Card(block_id)) is None


def test_a_detached_row_has_no_room_id_rather_than_an_error():
    assert _site_room_id(_Card(boom=True)) is None
