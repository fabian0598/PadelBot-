"""Tests for the review fixes: scan lock, double booking, stale data, clubs, polls, setup mode."""

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from padelbot import bot as botmod
from padelbot.__main__ import _env_value
from padelbot.bot import PadelBot
from padelbot.models import Club

UTC = timezone.utc
NOW = datetime(2026, 12, 15, 8, 0, tzinfo=UTC)  # Tue 09:00 Berlin


def make_bot(pot, settings, chat_id=-100):
    settings = replace(settings, chat_id=chat_id, bot_token="123:TEST")
    pot.settings = settings
    return PadelBot(settings, pot)


def vote(b, context, poll_id, uids, option_ids=(0,)):
    for uid in uids:
        user = SimpleNamespace(id=uid, full_name=f"Player {uid}")
        update = SimpleNamespace(poll_answer=SimpleNamespace(poll_id=poll_id, user=user, option_ids=list(option_ids)))
        asyncio.run(b.on_poll_answer(update, context))


def bot_context():
    return SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock(return_value=MagicMock(message_id=42)),
                                               stop_poll=AsyncMock()))


def test_options_skip_stale_data(pot):
    pot.scan(NOW, 1)
    assert pot.options(NOW, NOW + timedelta(days=1), now=NOW)
    later = NOW + timedelta(hours=3)  # no scan for 3 hours: data is not trusted
    assert pot.options(NOW, NOW + timedelta(days=1), now=later) == []
    assert [c.name for c in pot.stale_clubs(later)] == ["Example Padel Hall"]
    assert pot.stale_clubs(NOW) == []


def test_options_drop_courts_not_allowed_this_month(pot, store, client):
    pot.scan(NOW, 1)
    # Pretend the outdoor court was stored (e.g. scanned in summer): it must not show up in December.
    from padelbot.models import Slot
    slot = Slot(client.club.tenant_id, "r-out", NOW + timedelta(hours=9), 90, "40 EUR")
    store.db.execute("INSERT INTO current_free VALUES (?,?,?,?,?,?)",
                     (slot.tenant_id, "2026-12-15", slot.resource_id, "2026-12-15T17:00:00Z", 90, "40 EUR"))
    opts = pot.options(NOW, NOW + timedelta(days=1), now=NOW)
    assert all(o.courts_free <= 2 for o in opts)
    assert max(o.courts_free for o in opts if o.start == slot.start and o.duration == 90) == 2


def test_refresh_forgets_unwanted_clubs(pot, store, client):
    assert [c.name for c in store.clubs()] == ["Example Padel Hall"]
    pot.settings = replace(pot.settings, exclude_name_contains=["example"])
    other = Club("t-2", "Other Hall", "", client.club.courts)
    client.search_clubs = lambda *a: [client.club, other]
    pot.refresh_clubs(NOW)
    assert [c.name for c in store.clubs()] == ["Other Hall"]


def test_recheck_does_not_add_heat(pot, store):
    pot.scan(NOW, 1)
    before = store.stats()["scans"]
    opt = pot.options(NOW, NOW + timedelta(days=1), now=NOW)[0]
    assert pot.recheck(opt, NOW) == 2
    assert store.stats()["scans"] == before


def test_no_double_booking_of_one_court(pot, settings, store, monkeypatch, client):
    monkeypatch.setattr(botmod, "now_utc", lambda: NOW)
    b = make_bot(pot, settings)
    pot.scan(NOW, 1)
    opt = pot.options(NOW, NOW + timedelta(days=1), now=NOW)[0]
    assert opt.courts_free == 2
    store.save_poll("p1", 1, "weekly", [opt], NOW)
    # One court gets booked by strangers after the poll went out.
    client.raw[1]["slots"] = [s for s in client.raw[1]["slots"] if s["start_time"] != "17:00:00"]
    context = bot_context()
    vote(b, context, "p1", range(1, 9))
    texts = [c.args[1] for c in context.bot.send_message.await_args_list]
    assert len(texts) == 2
    assert "We have 4!" in texts[0] and "already gone" in texts[1]


def test_scan_lock_does_not_block_offers(pot, settings, store, monkeypatch):
    monkeypatch.setattr(botmod, "now_utc", lambda: NOW)
    b = make_bot(pot, settings)
    pot.scan(NOW, 1)
    store.save_poll("p1", 1, "weekly", pot.options(NOW, NOW + timedelta(days=1), now=NOW)[:1], NOW)
    context = bot_context()

    async def go():
        async with b.scan_lock:  # a long scan is running
            for uid in (1, 2, 3, 4):
                user = SimpleNamespace(id=uid, full_name=f"P{uid}")
                upd = SimpleNamespace(poll_answer=SimpleNamespace(poll_id="p1", user=user, option_ids=[0]))
                await asyncio.wait_for(b.on_poll_answer(upd, context), timeout=5)
    asyncio.run(go())
    assert context.bot.send_message.await_count == 1


def test_finished_polls_are_closed_and_ignored(pot, settings, store, monkeypatch):
    b = make_bot(pot, settings)
    pot.scan(NOW, 1)
    opt = pot.options(NOW, NOW + timedelta(days=1), now=NOW)[0]
    store.save_poll("p1", 7, "weekly", [opt], NOW)
    context = bot_context()
    asyncio.run(b.close_finished_polls(context, NOW))
    assert context.bot.stop_poll.await_count == 0
    after = opt.start + timedelta(minutes=1)
    asyncio.run(b.close_finished_polls(context, after))
    context.bot.stop_poll.assert_awaited_once_with(-100, 7)
    assert store.poll("p1")["closed"] == 1
    monkeypatch.setattr(botmod, "now_utc", lambda: after)
    vote(b, context, "p1", (1, 2, 3, 4))
    assert context.bot.send_message.await_count == 0


def test_setup_mode_only_answers_chatid(pot, settings):
    b = make_bot(pot, settings, chat_id=None)
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=-555))
    assert not b._allowed(update)
    b2 = make_bot(pot, settings, chat_id=-555)
    assert b2._allowed(update)


def test_club_matching_prefers_exact_and_reports_misses(pot, settings):
    b = make_bot(pot, settings)
    assert b._find_club("example padel hall").name == "Example Padel Hall"
    assert b._find_club("padel").name == "Example Padel Hall"
    assert b._find_club("nope") is None
    reply = AsyncMock()
    update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply))
    ok, club = asyncio.run(b._club_arg(update, SimpleNamespace(args=["nope"])))
    assert not ok and club is None and "No club matches" in reply.await_args.args[0]


def test_env_values():
    assert _env_value("-100123 # group") == "-100123"
    assert _env_value('"a # b"  # note') == "a # b"
    assert _env_value("'x'") == "x"
    assert _env_value("123:abc") == "123:abc"


def test_legacy_env_names_still_work(tmp_path):
    from padelbot.config import load_settings
    s = load_settings(tmp_path / "none.yaml", env={"PADELPOT_DB": str(tmp_path / "x.sqlite")})
    assert s.db_path == tmp_path / "x.sqlite"
    s = load_settings(tmp_path / "none.yaml", env={"PADELPOT_DB": "old", "PADELBOT_DB": "new"})
    assert str(s.db_path) == "new"
    assert str(load_settings(tmp_path / "none.yaml", env={}).db_path) == "data/padelbot.sqlite"


def test_legacy_db_is_renamed_once(tmp_path):
    from padelbot.config import migrate_legacy_db
    (tmp_path / "padelpot.sqlite").write_text("db")
    (tmp_path / "padelpot.sqlite-wal").write_text("wal")
    new = tmp_path / "padelbot.sqlite"
    assert migrate_legacy_db(new)
    assert new.read_text() == "db" and (tmp_path / "padelbot.sqlite-wal").read_text() == "wal"
    assert not (tmp_path / "padelpot.sqlite").exists()
    (tmp_path / "padelpot.sqlite").write_text("other")
    assert not migrate_legacy_db(new)          # never overwrites an existing new database
    assert new.read_text() == "db"
    assert not migrate_legacy_db(tmp_path / "custom.sqlite")  # custom paths are left alone
