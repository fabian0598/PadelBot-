"""Tests for the group features: deadlines, drop-outs, payments, calendar, releases, settings, health, rain."""

import asyncio
import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from conftest import BERLIN
from padelbot import bot as botmod
from padelbot.bot import PadelBot
from padelbot.calendar import game_ics
from padelbot.config import apply_override, parse_days, parse_ranges
from padelbot.models import Slot, SlotOption
from padelbot.releases import due_heads_ups, release_pattern
from padelbot.service import PadelService
from padelbot.store import Store, iso
from padelbot.weather import parse_forecast, rain_chance

UTC = timezone.utc
NOW = datetime(2026, 12, 15, 8, 0, tzinfo=UTC)  # Tue 09:00 Berlin; the fixture's 18:00 slot is 9 h away


def make_bot(pot, settings, monkeypatch, now=NOW, **extra):
    settings = replace(settings, chat_id=-100, bot_token="123:TEST", **extra)
    pot.settings = settings
    clock = {"now": now}
    monkeypatch.setattr(botmod, "now_utc", lambda: clock["now"])
    b = PadelBot(settings, pot)
    b.clock = clock
    return b


def fake_bot():
    counter = iter(range(100, 1000))
    return SimpleNamespace(
        send_message=AsyncMock(side_effect=lambda *a, **k: MagicMock(message_id=next(counter))),
        edit_message_text=AsyncMock(), send_document=AsyncMock(), stop_poll=AsyncMock(),
        get_chat_member=AsyncMock(return_value=SimpleNamespace(status="member")))


def texts(bot):
    return [c.args[1] for c in bot.send_message.await_args_list]


def make_offer(pot, store, players=(1, 2, 3, 4), status="pending", voters=()):
    pot.scan(NOW, 1)
    option = pot.options(NOW, NOW + timedelta(days=1), now=NOW)[0]
    store.save_poll("p1", 1, "weekly", [option], NOW)
    for i, uid in enumerate(list(players) + list(voters)):
        store.upsert_player(uid, f"P{uid}")
        store.set_votes("p1", uid, [0], NOW + timedelta(seconds=i))
    offer_id = store.create_offer("p1", 0, option, list(players), players[0], NOW)
    store.update_offer(offer_id, message_id=50, status=status)
    return offer_id


def press(b, data, uid, bot):
    query = SimpleNamespace(data=data, from_user=SimpleNamespace(id=uid, full_name=f"P{uid}"),
                            answer=AsyncMock(), edit_message_text=AsyncMock(),
                            message=SimpleNamespace(message_id=77))
    update = SimpleNamespace(callback_query=query)
    asyncio.run(b.on_feature_button(update, SimpleNamespace(bot=bot)))
    return query


# ---- 1. booking deadline and handover --------------------------------------------
def test_booker_is_nudged_then_replaced_then_everyone_asked(pot, settings, store, monkeypatch):
    b = make_bot(pot, settings, monkeypatch)
    offer_id = make_offer(pot, store)
    bot = fake_bot()

    asyncio.run(b.check_booking_deadlines(bot, NOW + timedelta(minutes=10)))
    assert bot.send_message.await_count == 0

    asyncio.run(b.check_booking_deadlines(bot, NOW + timedelta(minutes=31)))
    assert "please book" in texts(bot)[-1]
    asyncio.run(b.check_booking_deadlines(bot, NOW + timedelta(minutes=40)))
    assert bot.send_message.await_count == 1  # nudged only once

    asyncio.run(b.check_booking_deadlines(bot, NOW + timedelta(minutes=62)))
    o = store.offer(offer_id)
    assert o["booker_id"] != 1 and json.loads(o["tried"]) == [1, o["booker_id"]]
    assert "hasn't confirmed" in texts(bot)[-1]

    t = NOW + timedelta(minutes=62)
    for _ in range(3):  # the other three each get their turn
        t += timedelta(minutes=31)
        asyncio.run(b.check_booking_deadlines(bot, t))
        t += timedelta(minutes=31)
        asyncio.run(b.check_booking_deadlines(bot, t))
    assert store.offer(offer_id)["open_to_all"] == 1
    assert "Whoever of you can" in texts(bot)[-1]
    assert "Anyone of you" in b.offer_text(offer_id)


def test_offer_expires_shortly_before_start(pot, settings, store, monkeypatch):
    b = make_bot(pot, settings, monkeypatch)
    offer_id = make_offer(pot, store)
    asyncio.run(b.check_booking_deadlines(fake_bot(), NOW + timedelta(hours=8, minutes=30)))
    assert store.offer(offer_id)["status"] == "expired"
    # Only "I booked it" is left, for whoever booked after the deadline.
    assert [b.callback_data for b in b.offer_buttons(offer_id).inline_keyboard[0]] == [f"booked:{offer_id}"]


# ---- 2. drop-out and waitlist ----------------------------------------------------
def test_drop_out_and_someone_takes_the_spot(pot, settings, store, monkeypatch):
    b = make_bot(pot, settings, monkeypatch)
    offer_id = make_offer(pot, store, status="booked", voters=(5,))
    bot = fake_bot()

    q = press(b, f"drop:{offer_id}", 9, bot)  # not playing
    assert "not playing" in q.answer.await_args.args[0]

    press(b, f"drop:{offer_id}", 2, bot)
    o = store.offer(offer_id)
    assert json.loads(o["players"]) == [1, 3, 4] and json.loads(o["dropped"]) == [2]
    announcement = texts(bot)[-1]
    assert "can't make it" in announcement and "1 spot free" in announcement and "P5" in announcement
    assert o["join_msg_id"] is not None
    assert pot.new_offers("p1", NOW) == []  # the dropper is not matched again

    q = press(b, f"join:{offer_id}", 5, bot)
    assert json.loads(store.offer(offer_id)["players"]) == [1, 3, 4, 5]
    assert "took the spot" in q.edit_message_text.await_args.args[0]
    bot.send_document.assert_awaited()  # calendar invite for the newcomer

    q = press(b, f"join:{offer_id}", 6, bot)
    assert "full" in q.answer.await_args.args[0]


def test_pending_booker_dropping_hands_over(pot, settings, store, monkeypatch):
    b = make_bot(pot, settings, monkeypatch)
    offer_id = make_offer(pot, store)
    press(b, f"drop:{offer_id}", 1, fake_bot())
    o = store.offer(offer_id)
    assert o["booker_id"] in (2, 3, 4) and 1 not in json.loads(o["players"])


# ---- 7. calendar invite ----------------------------------------------------------
def test_ics_has_event_fields():
    start = datetime(2026, 12, 18, 17, 0, tzinfo=UTC)
    data = game_ics("x@padelbot", start, 90, "Club, Mitte", "Examplestr. 1", ["Ana", "Ben"],
                    "https://app.playtomic.io/tenant/abc", NOW).decode()
    assert "DTSTART:20261218T170000Z" in data and "DTEND:20261218T183000Z" in data
    assert "SUMMARY:Padel at Club\\, Mitte" in data and data.endswith("END:VCALENDAR\r\n")
    assert all(len(line.encode()) <= 75 for line in data.split("\r\n"))


def test_booked_button_sends_calendar(pot, settings, store, monkeypatch):
    b = make_bot(pot, settings, monkeypatch)
    offer_id = make_offer(pot, store)
    bot = fake_bot()
    query = SimpleNamespace(data=f"booked:{offer_id}", from_user=SimpleNamespace(id=1, full_name="P1"),
                            answer=AsyncMock(), edit_message_text=AsyncMock())
    context = SimpleNamespace(bot=bot, job_queue=None)
    asyncio.run(b.on_button(SimpleNamespace(callback_query=query), context))
    assert store.offer(offer_id)["status"] == "booked"
    bot.send_document.assert_awaited_once()


# ---- 8. payment check ------------------------------------------------------------
def test_payment_check_and_reminder(pot, settings, store, monkeypatch):
    b = make_bot(pot, settings, monkeypatch)
    offer_id = make_offer(pot, store, status="booked")
    bot = fake_bot()
    after = NOW + timedelta(hours=11)  # game 18:00-19:30 Berlin, now 20:00 Berlin
    asyncio.run(b.check_payments(bot, after))
    msg = texts(bot)[-1]
    assert "54 € in total" in msg and "13.5 € each" in msg and "Still open" in msg
    asyncio.run(b.check_payments(bot, after + timedelta(minutes=5)))
    assert bot.send_message.await_count == 1  # asked once

    q = press(b, f"paid:{offer_id}", 1, bot)  # the booker doesn't owe
    assert "Only players" in q.answer.await_args.args[0]
    press(b, f"paid:{offer_id}", 2, bot)
    asyncio.run(b.check_payments(bot, after + timedelta(hours=25)))
    reminder = texts(bot)[-1]
    assert "reminder" in reminder and "P3" in reminder and "P2" not in reminder.split("please pay")[0]
    press(b, f"paid:{offer_id}", 3, bot)
    q = press(b, f"paid:{offer_id}", 4, bot)
    assert store.offer(offer_id)["pay_closed"] == 1
    assert "All settled" in q.edit_message_text.await_args.args[0]


def test_payment_check_can_be_switched_off(pot, settings, store, monkeypatch):
    b = make_bot(pot, settings, monkeypatch, payments_enabled=False)
    make_offer(pot, store, status="booked")
    bot = fake_bot()
    asyncio.run(b.check_payments(bot, NOW + timedelta(hours=11)))
    assert bot.send_message.await_count == 0


# ---- 4. release-time alerts ------------------------------------------------------
def _release(day: date, observed_local: datetime, gap_min: int = 15):
    observed = observed_local.astimezone(UTC)
    return {"tenant_id": "t", "play_date": day.isoformat(), "observed_at": iso(observed),
            "prev_check": iso(observed - timedelta(minutes=gap_min))}


def test_release_pattern_learns_days_ahead_and_time():
    rows = [_release(date(2027, 1, 14 + i), datetime(2027, 1, 1 + i, 0, 10, tzinfo=BERLIN)) for i in range(3)]
    p = release_pattern(rows, BERLIN, 3)
    assert p.days_ahead == 13 and p.time_text(BERLIN) == "00:03"
    assert release_pattern(rows[:2], BERLIN, 3) is None  # not enough yet
    now = datetime(2027, 1, 9, 23, 55, tzinfo=BERLIN).astimezone(UTC)
    assert due_heads_ups(p, now, BERLIN, 10) == [date(2027, 1, 23)]
    assert due_heads_ups(p, now - timedelta(hours=1), BERLIN, 10) == []


class HorizonClient:
    """Every day up to `horizon` has one free indoor slot at 18:00 Berlin."""

    def __init__(self, club, horizon):
        self.club, self.horizon, self.calls = club, horizon, 0

    def search_clubs(self, *a):
        return [self.club]

    def availability(self, tenant_id, day):
        self.calls += 1
        if day > self.horizon:
            return []
        return [Slot(tenant_id, "r-in-1", datetime(day.year, day.month, day.day, 18, tzinfo=BERLIN), 90, "54 EUR")]


def test_probe_finds_horizon_then_spots_release(settings, client):
    store = Store(":memory:", BERLIN)
    hc = HorizonClient(client.club, date(2026, 12, 28))
    pot = PadelService(settings, store, hc)
    pot.refresh_clubs(NOW)
    assert pot.probe_releases(NOW) == []
    assert store.horizon(client.club.tenant_id)["horizon_date"] == "2026-12-28"
    later = NOW + timedelta(minutes=15)
    assert pot.probe_releases(later) == []  # nothing new
    hc.horizon = date(2026, 12, 29)
    released = pot.probe_releases(later + timedelta(minutes=15))
    assert [(c.tenant_id, d) for c, d, _ in released] == [(client.club.tenant_id, date(2026, 12, 29))]
    assert len(store.releases()) == 1


def test_heads_up_message_once(pot, settings, store, monkeypatch):
    b = make_bot(pot, settings, monkeypatch)
    tid = pot.active_clubs(NOW)[0].tenant_id
    # Released 14 days ahead around 00:05, three times.
    for i in range(3):
        day = date(2026, 12, 20 + i)
        obs = datetime(2026, 12, 6 + i, 0, 10, tzinfo=BERLIN).astimezone(UTC)
        store.record_release(tid, day, obs, obs - timedelta(minutes=10))
    bot = fake_bot()
    now = datetime(2026, 12, 15, 23, 58, tzinfo=BERLIN).astimezone(UTC)
    asyncio.run(b.send_release_heads_ups(bot, now))
    assert "usually opens" in texts(bot)[0] and "Wed 30.12" in texts(bot)[0]
    assert bot.send_message.await_args.kwargs["disable_notification"] is True  # quiet hours
    asyncio.run(b.send_release_heads_ups(bot, now + timedelta(minutes=1)))
    assert bot.send_message.await_count == 1


# ---- 6. settings from the chat ---------------------------------------------------
def test_parse_days_and_ranges():
    assert parse_days("weekend") == [5, 6] and parse_days("mon,wed") == [0, 2]
    assert parse_ranges("18-22:30,9:00-12") == ["18:00-22:30", "09:00-12:00"]
    assert parse_ranges("off") == []


def test_settimes_needs_admin_and_survives_restart(pot, settings, store, monkeypatch):
    b = make_bot(pot, settings, monkeypatch)
    bot = fake_bot()
    msg = SimpleNamespace(reply_text=AsyncMock())

    def run(cmd, args, status):
        bot.get_chat_member.return_value = SimpleNamespace(status=status)
        update = SimpleNamespace(effective_chat=SimpleNamespace(id=-100), effective_user=SimpleNamespace(id=1),
                                 effective_message=msg)
        asyncio.run(cmd(update, SimpleNamespace(bot=bot, args=args, job_queue=None)))
        return msg.reply_text.await_args.args[0]

    assert "Only group admins" in run(b.cmd_settimes, ["fri", "off"], "member")
    assert "Fri: off" in run(b.cmd_settimes, ["fri", "off"], "administrator")
    assert b.s.windows[4] == []
    assert "Alerts: off" in run(b.cmd_set, ["alerts", "off"], "creator")
    run(b.cmd_pause, [], "creator")
    assert b.s.paused

    again = PadelBot(replace(settings, chat_id=-100, bot_token="x"), pot)
    assert again.s.windows[4] == [] and again.s.hot_alerts_enabled is False and again.s.paused

    run(b.cmd_resetsettings, [], "creator")
    assert b.s.windows[4] and b.s.hot_alerts_enabled and not b.s.paused and store.overrides() == {}


def test_unknown_override_is_ignored(settings):
    apply_override(settings, "something.new", 1)
    apply_override(settings, "summary", {"weekday": 6, "time": "19:00"})
    assert settings.summary_weekday == 6 and settings.summary_time.hour == 19


# ---- 11. health alerts -----------------------------------------------------------
def test_admin_gets_one_alert_and_one_all_clear(pot, settings, store, monkeypatch):
    b = make_bot(pot, settings, monkeypatch, admin_chat_id=555)
    bot = fake_bot()
    pot.health.record_cycle(NOW, 3, 0, 10)
    asyncio.run(b.check_health(bot, NOW + timedelta(minutes=30)))
    assert bot.send_message.await_count == 0
    for minutes in (61, 76):
        pot.health.record_cycle(NOW + timedelta(minutes=minutes), 0, 3, 0, "ConnectError: boom")
        asyncio.run(b.check_health(bot, NOW + timedelta(minutes=minutes)))
    assert bot.send_message.await_count == 1
    assert bot.send_message.await_args.args[0] == 555 and "ConnectError" in bot.send_message.await_args.args[1]
    pot.health.record_cycle(NOW + timedelta(minutes=90), 3, 0, 5)
    asyncio.run(b.check_health(bot, NOW + timedelta(minutes=90)))
    assert "work again" in bot.send_message.await_args.args[1]


def test_no_slots_for_hours_means_format_changed(pot, settings, monkeypatch):
    b = make_bot(pot, settings, monkeypatch)
    pot.health.record_cycle(NOW, 3, 0, 0)
    pot.health.record_cycle(NOW + timedelta(hours=7), 3, 0, 0)
    assert "format may have changed" in b.health_problem(NOW + timedelta(hours=7))


# ---- 12. summer mode -------------------------------------------------------------
class FakeWeather:
    def __init__(self, forecast):
        self.cached = forecast

    def forecast(self):
        return self.cached


def test_forecast_parsing_and_rain_window():
    f = parse_forecast({"hourly": {"time": ["2027-06-01T17:00", "2027-06-01T18:00"],
                                   "precipitation_probability": [20, 80]}})
    start = datetime(2027, 6, 1, 17, 30, tzinfo=UTC)
    assert rain_chance(f, start, start + timedelta(minutes=60)) == 80
    assert rain_chance(f, start + timedelta(days=30), start + timedelta(days=30, hours=1)) is None


def test_rainy_outdoor_options_are_left_out_in_summer(pot, settings):
    june = datetime(2027, 6, 1, 8, tzinfo=UTC)
    start = datetime(2027, 6, 1, 17, tzinfo=UTC)
    pot.weather = FakeWeather({start: 90, start + timedelta(hours=1): 90})
    outdoor = SlotOption("t", "C", start, 90, 1, "40 EUR", indoor_free=0)
    indoor = SlotOption("t", "C", start, 90, 1, "54 EUR", indoor_free=1)
    assert pot.drop_rainy([outdoor, indoor], june) == [indoor]
    assert pot.drop_rainy([outdoor], NOW) == [outdoor]  # no forecast check outside summer
    pot.settings = replace(pot.settings, weather_enabled=False)
    assert pot.drop_rainy([outdoor], june) == [outdoor]


def test_rain_warning_for_booked_outdoor_game(pot, settings, store, monkeypatch):
    june = datetime(2027, 6, 1, 8, tzinfo=UTC)
    b = make_bot(pot, settings, monkeypatch, now=june)
    start = datetime(2027, 6, 1, 17, tzinfo=UTC)
    pot.weather = FakeWeather({start: 70, start + timedelta(hours=1): 75})
    option = SlotOption(pot.active_clubs(june)[0].tenant_id, "Club", start, 90, 1, "40 EUR", indoor_free=0)
    offer_id = store.create_offer("p", 0, option, [1, 2, 3, 4], 1, june)
    store.update_offer(offer_id, status="booked", message_id=9)
    bot = fake_bot()
    asyncio.run(b.check_rain(bot, june))
    assert "Rain is likely (75%)" in texts(bot)[0]
    asyncio.run(b.check_rain(bot, june))
    assert bot.send_message.await_count == 1
