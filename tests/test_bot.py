import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from padelbot import bot as botmod
from padelbot.bot import PadelBot

NOW = datetime(2026, 12, 15, 8, 0, tzinfo=timezone.utc)


def make_bot(pot, settings):
    settings = replace(settings, chat_id=-100, bot_token="123:TEST")
    pot.settings = settings
    return PadelBot(settings, pot)


def test_app_builds_offline(pot, settings):
    app = make_bot(pot, settings).build()
    assert len(app.handlers[0]) == 20


def test_fourth_vote_posts_offer_with_link(pot, settings, store, monkeypatch):
    monkeypatch.setattr(botmod, "now_utc", lambda: NOW)
    b = make_bot(pot, settings)
    pot.scan(NOW, 1)
    store.save_poll("p1", 1, "weekly", pot.options(NOW, NOW.replace(day=16), now=NOW)[:1], NOW)
    sent = MagicMock(message_id=42)
    context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock(return_value=sent)))
    for uid in (1, 2, 3, 4):
        user = SimpleNamespace(id=uid, full_name=f"Player {uid}")
        update = SimpleNamespace(poll_answer=SimpleNamespace(poll_id="p1", user=user, option_ids=[0]))
        asyncio.run(b.on_poll_answer(update, context))
    assert context.bot.send_message.await_count == 1
    text = context.bot.send_message.await_args.args[1]
    assert "We have 4!" in text and "app.playtomic.io/tenant/" in text
    offer = store.offer(1)
    assert offer["message_id"] == 42 and offer["status"] == "pending"
