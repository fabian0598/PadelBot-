from zoneinfo import ZoneInfo

from conftest import BERLIN, load
from padelbot.playtomic import parse_availability, parse_club, price_value


def test_parse_club_keeps_padel_courts_only():
    club = parse_club(load("tenant.json"))
    assert club.name == "Example Padel Hall"
    assert [c.resource_id for c in club.courts] == ["r-in-1", "r-in-2", "r-single", "r-out"]
    assert club.indoor_doubles == 2
    assert club.booking_url.endswith(club.tenant_id)


def test_parse_availability_converts_time_zone():
    slots = parse_availability(load("availability.json"), ZoneInfo("UTC"), "t")
    first = slots[0]
    assert first.start.astimezone(BERLIN).strftime("%Y-%m-%d %H:%M") == "2026-12-15 18:00"
    assert first.duration == 90 and first.price == "54 EUR"
    assert len(slots) == 6


def test_price_value():
    assert price_value("36 EUR") == 36.0
    assert price_value("22,5 EUR") == 22.5
    assert price_value("") is None
