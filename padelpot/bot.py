"""Telegram group bot."""

from __future__ import annotations

import asyncio
import html
import json
import logging
from datetime import datetime, time, timedelta, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    PollAnswerHandler,
)

from .config import Settings
from .heatmap import (
    availability_caption,
    availability_matrix,
    openings_caption,
    openings_data,
    render_availability,
    render_openings,
)
from .models import Club, SlotOption
from .planner import (
    DAY_NAMES,
    format_option,
    in_quiet_hours,
    per_person,
    pick_poll_options,
    poll_label,
    weekly_summary_text,
)
from .service import NewOffer, PadelPot
from .store import from_iso, iso

log = logging.getLogger(__name__)

HELP = """🎾 <b>PadelPot</b> finds free padel courts and organises the group.

/slots [today|tomorrow|mon..sun] – free courts in your usual times
/slots all [day] – all free courts, any time
/week – summary of the week plus a poll
/heatmap [club] – when courts are usually free
/openings [club] – when slots open up (cancellations, releases)
/clubs – clubs the bot watches
/stats – what the bot has collected so far

When 4 people vote for the same slot, the bot picks a booker and posts the booking link."""


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def mention(user_id: int, name: str) -> str:
    return f'<a href="tg://user?id={user_id}">{html.escape(name)}</a>'


class PadelBot:
    def __init__(self, settings: Settings, pot: PadelPot):
        self.s = settings
        self.pot = pot
        self.store = pot.store
        # Only scans take this lock (so two scans never overlap). Reads and rechecks don't wait for it.
        self.scan_lock = asyncio.Lock()

    # ---- helpers -----------------------------------------------------------
    def _allowed(self, update: Update) -> bool:
        chat = update.effective_chat
        # Without TELEGRAM_CHAT_ID the bot only answers /chatid, so strangers can't use it.
        return self.s.chat_id is not None and chat is not None and chat.id == self.s.chat_id

    def _club(self, tenant_id: str) -> Club | None:
        return next((c for c in self.store.clubs() if c.tenant_id == tenant_id), None)

    def _find_club(self, query: str) -> Club | None:
        """Exact name first, then the start of a name, then any part of it."""
        q = query.lower().strip()
        clubs = self.store.clubs()
        for test in (lambda n: n == q, lambda n: n.startswith(q), lambda n: q in n):
            match = next((c for c in clubs if test(c.name.lower())), None)
            if match:
                return match
        return None

    async def _club_arg(self, update: Update, context) -> tuple[bool, Club | None]:
        """(ok, club) for commands that take an optional club name. Replies when nothing matches."""
        if not context.args:
            return True, None
        query = " ".join(context.args)
        club = self._find_club(query)
        if club is None:
            await update.effective_message.reply_text(f"No club matches “{query}”. See /clubs.")
            return False, None
        return True, club

    async def _run(self, fn, *args):
        return await asyncio.to_thread(fn, *args)

    async def _scan(self, fn, *args):
        async with self.scan_lock:
            return await asyncio.to_thread(fn, *args)

    def _stale_note(self, now: datetime) -> str:
        stale = self.pot.stale_clubs(now)
        if not stale:
            return ""
        return "\n⚠️ No fresh data from " + ", ".join(c.name for c in stale) + ", so they are left out."

    def _parse_day(self, word: str):
        today = now_utc().astimezone(self.s.tz).date()
        word = word.lower()
        if word in ("today", "heute"):
            return today
        if word in ("tomorrow", "morgen"):
            return today + timedelta(days=1)
        names = [d.lower() for d in DAY_NAMES]
        if word[:3] in names:
            delta = (names.index(word[:3]) - today.weekday()) % 7
            return today + timedelta(days=delta)
        return None

    # ---- commands ----------------------------------------------------------
    async def cmd_chatid(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        await update.effective_message.reply_text(f"This chat's id is {update.effective_chat.id}")

    async def cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if self._allowed(update):
            await update.effective_message.reply_text(HELP, parse_mode=ParseMode.HTML)

    async def cmd_slots(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._allowed(update):
            return
        args = [a.lower() for a in context.args]
        only_windows = "all" not in args
        args = [a for a in args if a != "all"]
        now = now_utc()
        if args:
            day = self._parse_day(args[0])
            if day is None:
                await update.effective_message.reply_text("Try /slots today, /slots tomorrow or /slots fri.")
                return
            start = max(now, datetime(day.year, day.month, day.day, tzinfo=self.s.tz))
            end = datetime(day.year, day.month, day.day, tzinfo=self.s.tz) + timedelta(days=1)
        else:
            start, end = now, now + timedelta(days=3)
        options = await self._run(self.pot.options, start, end, only_windows, now)
        stale = self._stale_note(now)
        if not options:
            await update.effective_message.reply_text("No free courts found for that time. 😕" + stale)
            return
        lines = []
        for o in options[:20]:
            extra = per_person(o.price, self.s.players_needed)
            lines.append(f"• {html.escape(format_option(o, self.s))} – {o.courts_free} court"
                         f"{'s' if o.courts_free > 1 else ''}{' · ' + extra if extra else ''}")
        if len(options) > 20:
            lines.append(f"…and {len(options) - 20} more")
        last = self.store.last_scan()
        if last:
            lines.append(f"\n<i>Checked {last.astimezone(self.s.tz):%H:%M}</i>")
        if stale:
            lines.append(html.escape(stale.strip()))
        await update.effective_message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML,
                                                   disable_web_page_preview=True)

    async def cmd_week(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if self._allowed(update):
            await self.post_week(context, chat_id=update.effective_chat.id)

    async def cmd_heatmap(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._allowed(update):
            return
        ok, club = await self._club_arg(update, context)
        if not ok:
            return
        matrix, samples = await self._run(availability_matrix, self.store, club.tenant_id if club else None,
                                          ["0-1d", "1-3d"])
        title = f"Free indoor courts, checked up to 3 days ahead – {club.name if club else 'all clubs'}"
        caption = availability_caption(matrix, samples, self.s.windows)
        if not samples:
            await update.effective_message.reply_text(caption)
            return
        png = await asyncio.to_thread(render_availability, matrix, title)
        await update.effective_message.reply_photo(png, caption=caption)

    async def cmd_openings(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._allowed(update):
            return
        ok, club = await self._club_arg(update, context)
        if not ok:
            return
        grid, lead, seen, total = await self._run(openings_data, self.store, self.s.tz,
                                                  club.tenant_id if club else None)
        caption = openings_caption(lead, seen, total)
        if not total:
            await update.effective_message.reply_text(caption)
            return
        title = f"Slots that opened up – {club.name if club else 'all clubs'}"
        png = await asyncio.to_thread(render_openings, grid, lead, seen, title)
        await update.effective_message.reply_photo(png, caption=caption)

    async def cmd_clubs(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._allowed(update):
            return
        clubs = self.pot.active_clubs(now_utc())
        if not clubs:
            await update.effective_message.reply_text("No clubs loaded yet. The first scan runs shortly.")
            return
        lines = [f"• <a href=\"{html.escape(c.booking_url)}\">{html.escape(c.name)}</a> – {c.indoor_doubles} indoor doubles"
                 for c in sorted(clubs, key=lambda c: -c.indoor_doubles)]
        await update.effective_message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML,
                                                   disable_web_page_preview=True)

    async def cmd_stats(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._allowed(update):
            return
        st = self.store.stats()
        since = from_iso(st["first_event"]).astimezone(self.s.tz).strftime("%d.%m.%Y") if st["first_event"] else "-"
        await update.effective_message.reply_text(
            f"Clubs watched: {st['clubs']}\nHourly checks stored: {st['scans']}\n"
            f"Slots opened up: {st['opened']} · taken: {st['taken']}\nTracking since: {since}")

    # ---- weekly summary and poll ------------------------------------------
    async def post_week(self, context: ContextTypes.DEFAULT_TYPE, chat_id: int | None = None):
        chat_id = chat_id or self.s.chat_id
        now = now_utc()
        today = now.astimezone(self.s.tz).date()
        days = self.s.summary_days_ahead
        end = datetime(today.year, today.month, today.day, tzinfo=self.s.tz) + timedelta(days=days)
        options = await self._run(self.pot.options, now + timedelta(hours=self.s.hot_min_hours_ahead), end,
                                  True, now)
        await context.bot.send_message(chat_id, weekly_summary_text(options, self.s, today, days)
                                       + self._stale_note(now))
        picks = pick_poll_options(options, self.s)
        if len(picks) < 2:
            return
        msg = await context.bot.send_poll(
            chat_id,
            question=f"Who can play? Vote for every slot that works. {self.s.players_needed} votes = we book.",
            options=[poll_label(o, self.s) for o in picks],
            is_anonymous=False,
            allows_multiple_answers=True,
        )
        self.store.save_poll(msg.poll.id, msg.message_id, "weekly", picks, now)

    async def job_weekly(self, context: ContextTypes.DEFAULT_TYPE):
        try:
            await self._scan(self.pot.scan, now_utc(), self.s.far_days)
        except Exception:
            log.exception("Weekly scan failed, posting from the last data")
        await self.post_week(context)

    # ---- scanning and hot alerts ------------------------------------------
    async def job_scan(self, context: ContextTypes.DEFAULT_TYPE):
        now = now_utc()
        try:
            if not self.store.clubs() or now.astimezone(self.s.tz).hour == 4 and now.minute < self.s.near_interval_min:
                clubs = await self._scan(self.pot.refresh_clubs, now)
                log.info("Loaded %d clubs", len(clubs))
            days = self.pot.days_to_scan(now)
            opened = await self._scan(self.pot.scan, now, days)
            log.info("Scanned %d days, %d slots opened", days, len(opened))
        except Exception:  # keep the job alive
            log.exception("Scan failed")
            return
        if opened and self.s.hot_alerts_enabled and self.s.chat_id:
            await self.send_hot_alerts(context, opened, now)
        await self.close_finished_polls(context, now)

    async def close_finished_polls(self, context, now: datetime):
        """Stop polls whose last slot has started, so late votes don't create offers."""
        for p in self.store.open_polls():
            if from_iso(p["last_start"]) > now:
                continue
            self.store.close_poll(p["poll_id"])
            if self.s.chat_id and p["message_id"]:
                try:
                    await context.bot.stop_poll(self.s.chat_id, p["message_id"])
                except Exception as exc:  # already closed or deleted: nothing to do
                    log.info("Could not stop poll %s: %s", p["poll_id"], exc)

    async def send_hot_alerts(self, context, opened, now: datetime):
        if in_quiet_hours(now.astimezone(self.s.tz), self.s):
            return
        local_midnight = datetime.combine(now.astimezone(self.s.tz).date(), time(0), tzinfo=self.s.tz)
        budget = self.s.hot_max_per_day - self.store.alerts_since(local_midnight)
        for option in self.pot.hot_candidates(opened, now)[:max(budget, 0)]:
            msg = await context.bot.send_poll(
                self.s.chat_id,
                question=f"🔥 Court just opened: {poll_label(option, self.s)}"[:300],
                options=["I'm in 🎾", "Can't"],
                is_anonymous=False,
            )
            self.store.save_poll(msg.poll.id, msg.message_id, "hot", [option, None], now)
            self.store.mark_alerted(option.tenant_id, option.start, option.duration, now)

    # ---- votes and offers --------------------------------------------------
    async def on_poll_answer(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        answer = update.poll_answer
        poll = self.store.poll(answer.poll_id) if answer.user is not None else None
        if poll is None or poll["closed"] or self.s.chat_id is None:
            return
        now = now_utc()
        self.store.upsert_player(answer.user.id, answer.user.full_name)
        self.store.set_votes(answer.poll_id, answer.user.id, list(answer.option_ids), now)
        for offer in self.pot.new_offers(answer.poll_id, now):
            await self.make_offer(context, offer, now)

    async def make_offer(self, context, offer: NewOffer, now: datetime):
        offer_id = self.store.create_offer(offer.poll_id, offer.idx, offer.option, offer.players, offer.booker_id, now)
        free = await self._run(self.pot.recheck, offer.option, now)
        # Courts another group is already about to book are still free on Playtomic: don't count them.
        free -= self.store.pending_offers_for_slot(offer.option.tenant_id, offer.option.start,
                                                   offer.option.duration, exclude_id=offer_id)
        if free <= 0:
            self.store.update_offer(offer_id, status="gone")
            await context.bot.send_message(
                self.s.chat_id,
                f"😕 {self.s.players_needed} votes for {format_option(offer.option, self.s)}, "
                f"but the court is already gone. Try /slots.")
            return
        text = self.offer_text(offer_id)
        msg = await context.bot.send_message(self.s.chat_id, text, parse_mode=ParseMode.HTML,
                                             reply_markup=self.offer_buttons(offer_id),
                                             disable_web_page_preview=True)
        self.store.update_offer(offer_id, message_id=msg.message_id)

    def offer_text(self, offer_id: int) -> str:
        o = self.store.offer(offer_id)
        option = SlotOption(o["tenant_id"], o["club_name"], from_iso(o["start_utc"]), o["duration"], 1)
        players = json.loads(o["players"])
        names = ", ".join(mention(p, self.store.player_name(p)) for p in players)
        club = self._club(o["tenant_id"])
        link = club.booking_url if club else "https://playtomic.com"
        when = html.escape(format_option(option, self.s))
        booker = mention(o["booker_id"], self.store.player_name(o["booker_id"]))
        if o["status"] == "booked":
            return f"✅ <b>Booked:</b> {when}\nPlayers: {names}\nBooked by {booker}. Have fun! 🎾"
        if o["status"] == "gone":
            return f"❌ <s>{when}</s> was gone before booking. Try /slots."
        return (f"🎾 <b>We have {len(players)}!</b> {when}\nPlayers: {names}\n\n"
                f"{booker}, please book now: <a href=\"{html.escape(link)}\">open in Playtomic</a> "
                f"(split the payment in the app), then tap ✅.")

    def offer_buttons(self, offer_id: int) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Booked", callback_data=f"booked:{offer_id}"),
            InlineKeyboardButton("❌ Gone", callback_data=f"gone:{offer_id}"),
            InlineKeyboardButton("🔁 Other booker", callback_data=f"swap:{offer_id}"),
        ]])

    async def on_button(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        action, _, raw_id = (query.data or "").partition(":")
        offer = self.store.offer(int(raw_id)) if raw_id.isdigit() else None
        if offer is None or offer["status"] != "pending":
            await query.answer("Already handled.")
            return
        players = json.loads(offer["players"])
        user = query.from_user
        if user.id not in players:
            await query.answer("Only the 4 players of this slot can do that.", show_alert=True)
            return
        now = now_utc()
        offer_id = offer["id"]
        if action == "booked":
            self.store.update_offer(offer_id, status="booked", booker_id=user.id)
            self.store.record_booking(user.id, now)
            self.schedule_reminder(context.job_queue, offer_id)
            await query.answer("Great, booked!")
            await query.edit_message_text(self.offer_text(offer_id), parse_mode=ParseMode.HTML,
                                          disable_web_page_preview=True)
        elif action == "gone":
            self.store.update_offer(offer_id, status="gone")
            await query.answer("Marked as gone.")
            await query.edit_message_text(self.offer_text(offer_id), parse_mode=ParseMode.HTML)
        elif action == "swap":
            others = [p for p in players if p != offer["booker_id"]]
            from .planner import choose_booker
            new_booker = choose_booker(others, self.store.players()) if others else offer["booker_id"]
            self.store.update_offer(offer_id, booker_id=new_booker)
            await query.answer("Booker changed.")
            await query.edit_message_text(self.offer_text(offer_id), parse_mode=ParseMode.HTML,
                                          reply_markup=self.offer_buttons(offer_id),
                                          disable_web_page_preview=True)

    # ---- reminders ---------------------------------------------------------
    def schedule_reminder(self, job_queue, offer_id: int):
        o = self.store.offer(offer_id)
        when = from_iso(o["start_utc"]) - timedelta(hours=self.s.reminder_hours_before)
        if when > now_utc() and job_queue is not None:
            job_queue.run_once(self.job_reminder, when, data=offer_id, name=f"reminder-{offer_id}")

    async def job_reminder(self, context: ContextTypes.DEFAULT_TYPE):
        o = self.store.offer(context.job.data)
        if o is None or o["status"] != "booked":
            return
        option = SlotOption(o["tenant_id"], o["club_name"], from_iso(o["start_utc"]), o["duration"], 1)
        names = ", ".join(mention(p, self.store.player_name(p)) for p in json.loads(o["players"]))
        await context.bot.send_message(self.s.chat_id, f"⏰ Padel today: {html.escape(format_option(option, self.s))}"
                                       f"\n{names}", parse_mode=ParseMode.HTML)

    # ---- errors ------------------------------------------------------------
    async def on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE):
        """Log handler errors without the update (it holds names and ids) and tell the user."""
        log.error("Error while handling an update", exc_info=context.error)
        if isinstance(update, Update) and update.callback_query is not None:
            try:
                await update.callback_query.answer("Something went wrong, please try again.", show_alert=True)
            except Exception:
                pass
        elif isinstance(update, Update) and update.effective_message is not None and self._allowed(update):
            try:
                await update.effective_message.reply_text("Something went wrong, please try again.")
            except Exception:
                pass

    # ---- wiring ------------------------------------------------------------
    def build(self) -> Application:
        app = Application.builder().token(self.s.bot_token).build()
        app.add_handler(CommandHandler("chatid", self.cmd_chatid))
        app.add_handler(CommandHandler(["start", "help"], self.cmd_help))
        app.add_handler(CommandHandler("slots", self.cmd_slots))
        app.add_handler(CommandHandler("week", self.cmd_week))
        app.add_handler(CommandHandler("heatmap", self.cmd_heatmap))
        app.add_handler(CommandHandler("openings", self.cmd_openings))
        app.add_handler(CommandHandler("clubs", self.cmd_clubs))
        app.add_handler(CommandHandler("stats", self.cmd_stats))
        app.add_handler(PollAnswerHandler(self.on_poll_answer))
        app.add_handler(CallbackQueryHandler(self.on_button))
        app.add_error_handler(self.on_error)

        jq = app.job_queue
        jq.run_repeating(self.job_scan, interval=timedelta(minutes=self.s.near_interval_min), first=5)
        if self.s.chat_id:
            # python-telegram-bot counts days from Sunday = 0.
            ptb_day = (self.s.summary_weekday + 1) % 7
            jq.run_daily(self.job_weekly, time=self.s.summary_time.replace(tzinfo=self.s.tz), days=(ptb_day,))
            for o in self.store.booked_offers_after(now_utc()):
                self.schedule_reminder(jq, o["id"])
        return app


def run(settings: Settings, pot: PadelPot) -> None:
    if not settings.bot_token:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set. Copy .env.example to .env and fill it in.")
    if settings.chat_id is None:
        log.warning("TELEGRAM_CHAT_ID is not set: setup mode. The bot only answers /chatid and collects data. "
                    "Add the bot to your group, send /chatid and put the id in .env.")
    app = PadelBot(settings, pot).build()
    app.run_polling(allowed_updates=Update.ALL_TYPES)


__all__ = ["PadelBot", "run", "iso"]
