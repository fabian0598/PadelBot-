"""Tests for the second review: scan errors, races with buttons, weather outages, release probes, upgrades."""

import asyncio
import json
import sqlite3
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx

from conftest import BERLIN
from padelbot import features as featmod
from padelbot.models import Slot, SlotOption
from padelbot.releases import lead_minutes, release_pattern
from padelbot.service import PadelService
from padelbot.store import Store, iso
from padelbot.weather import WeatherClient
from test_features import NOW, fake_bot, make_bot, make_offer

UTC = timezone.utc


# ---- one bad answer must not stop the scan ---------------------------------------
def test_scan_survives_an_answer_that_is_not_json(pot, client):
    orig, calls = client.availability, {"n": 0}

    def flaky(tenant_id, day):
        calls["n"] += 1
        if calls["n"] == 1:
            raise json.JSONDecodeError("Expecting value", "<html>", 0)
        return orig(tenant_id, day)

    client.availability = flaky
    pot.scan(NOW, 3)
    assert calls["n"] == 3  # the other days were still scanned
    assert pot.health.last_cycle_failed == 1 and pot.health.last_cycle_ok == 2
    assert "JSONDecodeError" in pot.health.last_error


def test_release_probe_failure_keeps_hot_alerts(pot, settings, monkeypatch):
    b = make_bot(pot, settings, monkeypatch)
    opened = [Slot("t", "r-in-1", NOW + timedelta(hours=9), 90)]
    monkeypatch.setattr(pot, "scan", lambda now, days: opened)
    monkeypatch.setattr(pot, "probe_releases", MagicMock(side_effect=KeyError("start_time")))
    b.send_hot_alerts = AsyncMock()
    b.close_finished_polls = AsyncMock()
    asyncio.run(b.job_scan(SimpleNamespace(bot=fake_bot())))
    b.send_hot_alerts.assert_awaited_once()
    b.close_finished_polls.assert_awaited_once()


# ---- the 5-minute job must not overwrite a booking made meanwhile --------------------
def _two_offers(pot, store):
    first = make_offer(pot, store)
    option = pot.store.poll_option("p1", 0)
    second = store.create_offer("p1", 0, option, [5, 6, 7, 8], 5, NOW)
    store.update_offer(second, message_id=51)
    return first, second


def test_handover_skips_an_offer_booked_meanwhile(pot, settings, store, monkeypatch):
    b = make_bot(pot, settings, monkeypatch)
    first, second = _two_offers(pot, store)
    for oid in (first, second):
        store.update_offer(oid, nudged_at=iso(NOW))
    bot = fake_bot()

    def booked_meanwhile(*a, **k):  # someone taps ✅ on the second offer while the bot talks about the first
        if bot.send_message.await_count == 1:
            store.update_offer(second, status="booked", booker_id=8)
        return MagicMock(message_id=99)

    bot.send_message.side_effect = booked_meanwhile
    asyncio.run(b.check_booking_deadlines(bot, NOW + timedelta(minutes=62)))
    o = store.offer(second)
    assert o["status"] == "booked" and o["booker_id"] == 8
    assert store.offer(first)["booker_id"] != 1  # the first one was still handed over


def test_expiry_skips_an_offer_booked_meanwhile(pot, settings, store, monkeypatch):
    b = make_bot(pot, settings, monkeypatch)
    first, second = _two_offers(pot, store)
    bot = fake_bot()
    bot.edit_message_text.side_effect = lambda *a, **k: (
        store.update_offer(second, status="booked") if bot.edit_message_text.await_count == 1 else None)
    asyncio.run(b.check_booking_deadlines(bot, NOW + timedelta(hours=8, minutes=30)))
    assert store.offer(first)["status"] == "expired"
    assert store.offer(second)["status"] == "booked"


# ---- an expired offer can still be confirmed -----------------------------------------
def test_expired_offer_can_be_marked_booked(pot, settings, store, monkeypatch):
    b = make_bot(pot, settings, monkeypatch)
    offer_id = make_offer(pot, store, status="expired")
    assert "booked:" in b.offer_buttons(offer_id).inline_keyboard[0][0].callback_data
    bot = fake_bot()

    def press(data, uid):
        query = SimpleNamespace(data=data, from_user=SimpleNamespace(id=uid, full_name=f"P{uid}"),
                                answer=AsyncMock(), edit_message_text=AsyncMock())
        asyncio.run(b.on_button(SimpleNamespace(callback_query=query), SimpleNamespace(bot=bot, job_queue=None)))
        return query

    assert "Already handled" in press(f"gone:{offer_id}", 2).answer.await_args.args[0]
    press(f"booked:{offer_id}", 2)
    o = store.offer(offer_id)
    assert o["status"] == "booked" and o["booker_id"] == 2
    bot.send_document.assert_awaited_once()


# ---- an offer nobody saw must not block the slot ---------------------------------------
def test_offer_that_could_not_be_posted_is_dropped(pot, settings, store, monkeypatch):
    b = make_bot(pot, settings, monkeypatch)
    pot.scan(NOW, 1)
    option = pot.options(NOW, NOW + timedelta(days=1), now=NOW)[0]
    store.save_poll("p9", 1, "weekly", [option], NOW)
    bot = fake_bot()
    bot.send_message.side_effect = RuntimeError("Telegram is down")
    context = SimpleNamespace(bot=bot)

    def vote(uid):
        user = SimpleNamespace(id=uid, full_name=f"P{uid}")
        update = SimpleNamespace(poll_answer=SimpleNamespace(poll_id="p9", user=user, option_ids=[0]))
        asyncio.run(b.on_poll_answer(update, context))

    for uid in (1, 2, 3):
        vote(uid)
    try:
        vote(4)
    except RuntimeError:
        pass
    assert [o["status"] for o in store.offers_for_option("p9", 0)] == ["failed"]
    assert store.pending_offers() == []
    bot.send_message.side_effect = lambda *a, **k: MagicMock(message_id=7)
    vote(4)  # Telegram is back: the next vote tries again with the same four
    offers = store.offers_for_option("p9", 0)
    assert [o["status"] for o in offers] == ["failed", "pending"] and json.loads(offers[1]["players"]) == [1, 2, 3, 4]


def test_expired_offers_free_their_court(pot, settings, store):
    pot.scan(NOW, 1)
    option = replace(pot.options(NOW, NOW + timedelta(days=1), now=NOW)[0], courts_free=1)
    store.save_poll("p2", 1, "weekly", [option], NOW)
    for uid in range(1, 9):
        store.set_votes("p2", uid, [0], NOW + timedelta(seconds=uid))
    oid = store.create_offer("p2", 0, option, [1, 2, 3, 4], 1, NOW)
    assert pot.new_offers("p2", NOW) == []
    store.update_offer(oid, status="expired")
    assert [o.players for o in pot.new_offers("p2", NOW)] == [[5, 6, 7, 8]]


# ---- weather outages -------------------------------------------------------------------
def test_weather_waits_after_a_failure():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(503)

    w = WeatherClient(0, 0, http=httpx.Client(transport=httpx.MockTransport(handler)))
    for _ in range(10):
        assert w.forecast() == {}
    assert calls["n"] == 1
    w._failed -= 601
    w.forecast()
    assert calls["n"] == 2


class NoForecast:
    cached: dict = {}

    def forecast(self):
        return self.cached


def test_rain_check_retries_when_there_was_no_forecast(pot, settings, store, monkeypatch):
    june = datetime(2027, 6, 1, 8, tzinfo=UTC)
    b = make_bot(pot, settings, monkeypatch, now=june)
    start = datetime(2027, 6, 1, 17, tzinfo=UTC)
    weather = NoForecast()
    pot.weather = weather
    option = SlotOption(pot.active_clubs(june)[0].tenant_id, "Club", start, 90, 1, "40 EUR", indoor_free=0)
    offer_id = store.create_offer("p", 0, option, [1, 2, 3, 4], 1, june)
    store.update_offer(offer_id, status="booked", message_id=9)
    bot = fake_bot()
    asyncio.run(b.check_rain(bot, june))
    assert store.offer(offer_id)["rain_checked"] == 0 and bot.send_message.await_count == 0
    weather.cached = {start: 80, start + timedelta(hours=1): 80}
    asyncio.run(b.check_rain(bot, june + timedelta(minutes=5)))
    assert "Rain is likely" in bot.send_message.await_args.args[1]


# ---- release probes --------------------------------------------------------------------
class TwoClubs:
    """Two clubs; every day up to `horizon` has a free indoor slot, the day after only an outdoor one."""

    def __init__(self, club, horizon):
        other = replace(club, tenant_id="other-club", name="Other Club",
                        courts=[replace(c, resource_id="o-" + c.resource_id) for c in club.courts])
        self.clubs = [club, other]
        self.horizon, self.calls = horizon, 0

    def search_clubs(self, *a):
        return self.clubs

    def availability(self, tenant_id, day):
        self.calls += 1
        prefix = "o-" if tenant_id == "other-club" else ""
        at = datetime(day.year, day.month, day.day, 18, tzinfo=BERLIN)
        if day <= self.horizon:
            return [Slot(tenant_id, prefix + "r-in-1", at, 90, "54 EUR")]
        if day == self.horizon + timedelta(days=1):
            return [Slot(tenant_id, prefix + "r-out", at, 90, "40 EUR")]  # not played in winter
        return []


def test_daily_horizon_probe_is_spread_and_uses_the_same_courts(settings, client):
    store = Store(":memory:", BERLIN)
    tc = TwoClubs(client.club, date(2026, 12, 28))
    pot = PadelService(settings, store, tc)
    pot.refresh_clubs(NOW)
    pot.probe_releases(NOW)
    assert len(pot.active_clubs(NOW)) == 2
    probed = [c.tenant_id for c in store.clubs() if store.horizon(c.tenant_id)]
    assert len(probed) == 1  # one club per run
    # The outdoor-only day after the horizon doesn't count as bookable in winter.
    assert store.horizon(probed[0])["horizon_date"] == "2026-12-28"
    pot.probe_releases(NOW + timedelta(minutes=15))
    assert all(store.horizon(c.tenant_id) for c in store.clubs())


def test_release_time_survives_the_clock_change():
    # Released 14 days ahead at about 00:05 local, before and after the March clock change (28.03.2027).
    rows = []
    for d in (26, 27, 28, 29, 30):
        seen = datetime(2027, 3, d, 0, 10, tzinfo=BERLIN).astimezone(UTC)
        rows.append({"tenant_id": "t", "play_date": date(2027, 4, d - 17).isoformat(),
                     "observed_at": iso(seen), "prev_check": iso(seen - timedelta(minutes=10))})
    assert len({lead_minutes(r, BERLIN) % 1440 for r in rows}) == 1
    p = release_pattern(rows, BERLIN, 3)
    assert p.spread_min == 0 and p.time_text(BERLIN) == "00:05"


# ---- upgrading an existing database ------------------------------------------------------
def test_upgrade_starts_old_offers_fresh(tmp_path):
    path = tmp_path / "old.sqlite"
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE offers (id INTEGER PRIMARY KEY AUTOINCREMENT, poll_id TEXT, idx INTEGER, tenant_id TEXT,
          club_name TEXT, start_utc TEXT, duration INTEGER, players TEXT, booker_id INTEGER, status TEXT,
          message_id INTEGER, created_at TEXT);
        CREATE TABLE poll_options (poll_id TEXT, idx INTEGER, tenant_id TEXT, club_name TEXT, start_utc TEXT,
          duration INTEGER, courts_free INTEGER, price TEXT, PRIMARY KEY (poll_id, idx));
        INSERT INTO offers VALUES (1, 'p', 0, 't', 'C', '2099-01-01T18:00:00Z', 90, '[1,2,3,4]', 1, 'pending', 5,
                                   '2020-01-01T10:00:00Z');
        INSERT INTO offers VALUES (2, 'p', 1, 't', 'C', '2020-01-02T18:00:00Z', 90, '[1,2,3,4]', 2, 'booked', 6,
                                   '2020-01-01T10:00:00Z');
    """)
    db.commit()
    db.close()
    store = Store(path, BERLIN)
    pending, played = store.offer(1), store.offer(2)
    assert pending["assigned_at"] > "2020-01-01" and json.loads(pending["tried"]) == [1]
    assert played["pay_closed"] == 1 and pending["pay_closed"] == 0
    assert store.offers_to_ask_payment(datetime(2020, 1, 3, tzinfo=UTC), 30) == []
    Store(path, BERLIN)  # opening again changes nothing
    assert store.offer(1)["assigned_at"] == pending["assigned_at"]


# ---- admin error messages right after a reboot ----------------------------------------------
def test_error_dm_right_after_boot(pot, settings, monkeypatch):
    b = make_bot(pot, settings, monkeypatch, admin_chat_id=555)
    monkeypatch.setattr(featmod._time, "monotonic", lambda: 5.0)  # machine booted 5 s ago
    bot = fake_bot()
    asyncio.run(b.on_error_admin(None, SimpleNamespace(bot=bot, error=ValueError("boom"))))
    assert bot.send_message.await_args.args[0] == 555
