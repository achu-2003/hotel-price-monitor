"""The WhatsApp enquiry's details, split the way RMS's Guest panel asks."""
import pytest

from app.services.rms_reservation import (
    RES_BY, guest_fields, local_mobile, meal_plan_choice, split_address, split_name,
)


def test_last_word_is_the_surname():
    assert split_name("Achuthan E") == ("E", "Achuthan")
    assert split_name("Ravi Kumar Sharma") == ("Sharma", "Ravi Kumar")
    assert split_name("Ravi") == ("Ravi", "")
    assert split_name("  ") == ("", "")


def test_a_full_address_is_split_into_its_rows():
    assert split_address("12, Gandhi Street, Anna Nagar, Chennai, Tamil Nadu 600040") == {
        "line1": "12, Gandhi Street, Anna Nagar", "town": "Chennai", "state": "Tamil Nadu",
        "post_code": "600040"}


def test_state_and_pin_without_commas():
    out = split_address("5 MG Road, Bengaluru Karnataka 560 001, India")
    assert out["post_code"] == "560001"
    assert out["state"] == "Karnataka"
    assert out["town"] == "Bengaluru"
    assert out["line1"] == "5 MG Road"


def test_what_cannot_be_told_apart_stays_in_line_one():
    assert split_address("Near bus stand Ooty") == {"line1": "Near bus stand Ooty", "town": "",
                                                    "state": "", "post_code": ""}
    assert split_address("Tamilnadu")["state"] == "Tamil Nadu"


def test_mobile_drops_indias_code():
    assert local_mobile("+91 98765 43210") == "9876543210"
    assert local_mobile("919876543210") == "9876543210"
    assert local_mobile("09876543210") == "9876543210"
    assert local_mobile("9876543210") == "9876543210"


def test_the_whole_name_goes_in_surname_and_given():
    fields = dict(guest_fields({"name": "Ravi  Kumar", "mobile": "+919876543210"}))
    assert fields["Surname"] == fields["Given"] == "Ravi Kumar"


def test_fields_in_page_order_blanks_left_out_and_res_by_last():
    fields = guest_fields({"name": "Ravi", "mobile": "+919876543210", "email": "r@x.in",
                           "address": "Ooty, Tamil Nadu 643001"})
    assert fields == [("Surname", "Ravi"), ("Given", "Ravi"), ("Email", "r@x.in"), ("Town", "Ooty"),
                      ("State", "Tamil Nadu"), ("Post Code", "643001"), ("Mobile", "9876543210"),
                      ("Res By", RES_BY)]
    assert RES_BY == "salesdaddy"


def test_a_town_and_state_the_guest_gave_win_over_the_address():
    fields = dict(guest_fields({"name": "Achu", "mobile": "9042147220", "address": "1/298, Main Road",
                                "town": "Tirupattur", "state": "Tamil Nadu"}))
    assert fields["Address Line 1"] == "1/298, Main Road"
    assert fields["Town"] == "Tirupattur" and fields["State"] == "Tamil Nadu"
    assert "Post Code" not in fields


@pytest.mark.parametrize("code, options, pick", [
    ("CP", ["AP", "CP", "EP", "MAP"], "CP"),
    ("AP", ["AP", "CP", "EP", "MAP"], "AP"),
    ("MAP", ["CP - Continental Plan", "MAP - Modified American Plan", "AP - American Plan"],
     "MAP - Modified American Plan"),
    ("AP", ["CP - Continental Plan", "MAP - Modified American Plan", "AP - American Plan"],
     "AP - American Plan"),
    ("EP", ["Room Only", "Bed and Breakfast"], "Room Only"),
    ("AP", ["CP", "EP", "MAP"], None),
    ("XX", ["CP"], None),
])
def test_the_meal_plan_option_is_found_by_its_code(code, options, pick):
    assert meal_plan_choice(code, options) == pick


def test_only_rmss_over_capacity_question_is_answered_yes():
    from app.services.rms_reservation import over_capacity_question

    assert over_capacity_question([
        "You have 4 people trying to occupy a Room No that only allows 3 occupants. "
        "Are you sure you want to proceed? Yes No"])
    assert not over_capacity_question(["Are you sure you want to cancel this reservation? Yes No"])
    assert not over_capacity_question(["Surname is required"])
