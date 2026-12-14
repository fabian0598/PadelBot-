from datetime import datetime, timezone

from conftest import BERLIN, load
from padelbot.models import SlotOption
from padelbot.planner import (allowed_courts, build_options, choose_booker, in_quiet_hours, pick_poll_options,
                              poll_label, weekly_summary_text)
from padelbot.playtomic import parse_availability, parse_club
from zoneinfo import ZoneInfo


def test_winter_means_indoor_doubles_only(settings):
    club = parse_club(load("tenant.json"))
    assert allowed_courts(club, settings, 12) == {"r-in-1", "r-in-2"}
    assert allowed_courts(club, settings, 6) == {"r-in-1", "r-in-2", "r-out"}


def test_build_options_groups_courts_and_applies_windows(settings):
    club = parse_club(load("tenant.json"))
    slots = [s for s in parse_availability(load("availability.json"), ZoneInfo("UTC"), club.tenant_id)
             if s.resource_id in allowed_courts(club, settings, 12)]
    options = build_options(slots, {club.tenant_id: club}, settings)
    assert [(o.start.astimezone(BERLIN).strftime("%H:%M"), o.duration, o.courts_free) for o in options] == [
        ("18:00", 90, 2), ("18:00", 60, 1)]
    picked = pick_poll_options(options, settings)
    assert len(picked) == 1 and picked[0].duration == 90
    assert "13.5 €/person" in poll_label(picked[0], settings)


def _opt(day, hour, courts=1):
    return SlotOption("t", "Club", datetime(2026, 12, day, hour, tzinfo=BERLIN), 90, courts, "48 EUR")


def test_poll_spreads_across_days(settings):
    options = [_opt(d, h) for d in (15, 16, 17) for h in (18, 19, 20, 21)]
    picked = pick_poll_options(options, settings, limit=5)
    days = [o.start.day for o in picked]
    assert len(picked) == 5
    assert all(days.count(d) <= settings.max_options_per_day for d in set(days))
    assert set(days) == {15, 16, 17}


def test_choose_booker_rotates():
    players = {1: {"bookings": 2, "last_booked_at": "2026-12-01T00:00:00Z"},
               2: {"bookings": 0, "last_booked_at": None},
               3: {"bookings": 0, "last_booked_at": None}}
    assert choose_booker([1, 2, 3, 4], players) == 2
    assert choose_booker([1], players) == 1


def test_quiet_hours(settings):
    assert in_quiet_hours(datetime(2026, 12, 14, 23, 30, tzinfo=BERLIN), settings)
    assert in_quiet_hours(datetime(2026, 12, 14, 7, 0, tzinfo=BERLIN), settings)
    assert not in_quiet_hours(datetime(2026, 12, 14, 12, 0, tzinfo=BERLIN), settings)


def test_weekly_summary_lists_each_day(settings):
    text = weekly_summary_text([_opt(15, 19, 2)], settings, datetime(2026, 12, 14).date(), 3)
    assert "Mon 14.12: nothing free" in text
    assert "Tue 15.12: 19:00 (Club)" in text
