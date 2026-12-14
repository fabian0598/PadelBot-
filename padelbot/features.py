"""Group features on top of the core bot: booking deadlines, drop-outs, payments, calendar invites,
release-time alerts (beta), settings from the chat, admin health alerts and summer rain checks (beta).

Everything here reads its state from the database, so it keeps working after a restart.
"""

from __future__ import annotations

import asyncio
import copy
import html
import json
import logging
import time as _time
from datetime import datetime, time, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from .calendar import game_ics
from .config import BOOL_OVERRIDES, WEEKDAYS, apply_override, format_windows, parse_days, parse_hhmm, parse_ranges
from .models import SlotOption
from .planner import DAY_NAMES, build_options, choose_booker, format_option, in_quiet_hours
from .playtomic import price_value
from .releases import due_heads_ups
from .store import from_iso, iso

log = logging.getLogger(__name__)

FEATURES_HELP = """
<b>During a game</b>
The named booker has {handover} min to tap ✅, then the job moves on.
🙋 <i>Can't make it</i> frees your spot and asks the others to fill it.
After the game the bot asks everyone to pay the booker.

/releases – when clubs release new days (beta)
/owed – open payments
/settings – current settings
Admins: /settimes, /set, /pause, /resume, /resetsettings, /health"""

SET_HELP = ("Usage:\n/set alerts on|off – short-notice alerts\n/set releases on|off – release heads-ups\n"
            "/set payments on|off – payment check after games\n/set weather on|off – rain forecast in summer\n"
            "/set summary mon 08:00 – when the weekly summary is posted")

SETTIMES_HELP = ("Usage: /settimes <days> <times>\nExamples:\n/settimes weekdays 18:00-22:30\n"
                 "/settimes sat,sun 09:00-13:00,16:00-20:00\n/settimes fri off")


def _now():
    from . import bot
    return bot.now_utc()


def _mention(user_id: int, name: str) -> str:
    return f'<a href="tg://user?id={user_id}">{html.escape(name)}</a>'


def _ids(row, column: str) -> list[int]:
    return json.loads(row[column] or "[]")


def _money(value: float) -> str:
    return f"{round(value, 2):g} €"


class FeaturesMixin:
    """Mixed into PadelBot. Uses self.s, self.pot, self.store, self._run, self._scan and self.offer_text."""

    # ---- setup -------------------------------------------------------------
    def init_features(self) -> None:
        self._base_settings = copy.deepcopy(self.s)
        self._health_alerted = False
        self._last_error_dm = float("-inf")  # monotonic() counts from boot, so 0.0 could be "recent"
        for key, value in self.store.overrides().items():
            apply_override(self.s, key, value)

    def _quiet(self, now: datetime) -> bool:
        return in_quiet_hours(now.astimezone(self.s.tz), self.s)

    def _local_midnight(self, now: datetime) -> datetime:
        return datetime.combine(now.astimezone(self.s.tz).date(), time(0), tzinfo=self.s.tz)

    def _offer_option(self, o) -> SlotOption:
        return SlotOption(o["tenant_id"], o["club_name"], from_iso(o["start_utc"]), o["duration"], 1,
                          o["price"] or "", o["indoor_free"])

    def _when(self, o) -> str:
        return html.escape(format_option(self._offer_option(o), self.s))

    def _name(self, user_id: int) -> str:
        return _mention(user_id, self.store.player_name(user_id))

    async def _refresh_offer(self, bot, offer_id: int) -> None:
        o = self.store.offer(offer_id)
        if o is None or not o["message_id"] or not self.s.chat_id:
            return
        try:
            await bot.edit_message_text(self.offer_text(offer_id), chat_id=self.s.chat_id, message_id=o["message_id"],
                                        parse_mode=ParseMode.HTML, reply_markup=self.offer_buttons(offer_id),
                                        disable_web_page_preview=True)
        except BadRequest as exc:  # "message is not modified" or deleted
            log.info("Could not update offer %s: %s", offer_id, exc)

    async def _send(self, bot, text: str, silent: bool = False, reply_to: int | None = None, markup=None):
        kwargs = {}
        if reply_to:
            kwargs.update(reply_to_message_id=reply_to, allow_sending_without_reply=True)
        return await bot.send_message(self.s.chat_id, text, parse_mode=ParseMode.HTML,
                                      disable_web_page_preview=True, disable_notification=silent,
                                      reply_markup=markup, **kwargs)

    # ---- the periodic job --------------------------------------------------
    async def job_housekeeping(self, context: ContextTypes.DEFAULT_TYPE):
        """Every few minutes: booking deadlines, payments, release heads-ups, rain checks."""
        if not self.s.chat_id:
            return
        now = _now()
        for step in (self.check_booking_deadlines, self.check_payments, self.send_release_heads_ups,
                     self.check_rain):
            try:
                await step(context.bot, now)
            except Exception:  # one broken step must not stop the others
                log.exception("Housekeeping step %s failed", step.__name__)

    # ---- 1. booking deadline and handover -----------------------------------
    async def check_booking_deadlines(self, bot, now: datetime) -> None:
        s = self.s
        for row in self.store.pending_offers():
            # Re-read each offer: earlier steps await Telegram, and buttons keep working meanwhile.
            o = self.store.offer(row["id"])
            if o is None or o["status"] != "pending":
                continue
            start = from_iso(o["start_utc"])
            if start - now <= timedelta(minutes=s.booking_stop_before_start_min):
                if self.store.update_pending_offer(o["id"], status="expired"):
                    await self._refresh_offer(bot, o["id"])
                continue
            if o["open_to_all"] or self._quiet(now):
                continue
            assigned = from_iso(o["assigned_at"] or o["created_at"])
            if o["nudged_at"] is None:
                if now - assigned >= timedelta(minutes=s.booking_nudge_after_min):
                    if self.store.update_pending_offer(o["id"], nudged_at=iso(now)):
                        await self._send(bot, f"⏰ {self._name(o['booker_id'])}, please book {self._when(o)} now, "
                                              f"or tap 🔁 if you can't.", reply_to=o["message_id"])
                continue
            wait = timedelta(minutes=max(s.booking_handover_after_min - s.booking_nudge_after_min, 0))
            if now - from_iso(o["nudged_at"]) < wait:
                continue
            players, tried = _ids(o, "players"), _ids(o, "tried")
            candidates = [p for p in players if p not in tried]
            old = o["booker_id"]
            if candidates:
                new = choose_booker(candidates, self.store.players())
                if not self.store.update_pending_offer(o["id"], booker_id=new, assigned_at=iso(now), nudged_at=None,
                                                       tried=json.dumps(tried + [new])):
                    continue
                await self._refresh_offer(bot, o["id"])
                await self._send(bot, f"🔁 {self._name(old)} hasn't confirmed, so {self._name(new)} books "
                                      f"{self._when(o)} now.", reply_to=o["message_id"])
            elif self.store.update_pending_offer(o["id"], open_to_all=1):
                await self._refresh_offer(bot, o["id"])
                await self._send(bot, f"⚠️ {self._when(o)} is still not booked. Whoever of you can: "
                                      f"book it and tap ✅.", reply_to=o["message_id"])

    # ---- 2. drop-out and waitlist -------------------------------------------
    async def on_feature_button(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        action, _, raw_id = (query.data or "").partition(":")
        offer = self.store.offer(int(raw_id)) if raw_id.isdigit() else None
        if offer is None:
            await query.answer("Not found.")
            return
        handler = {"drop": self._drop, "join": self._join, "paid": self._paid, "paysplit": self._pay_split}[action]
        await handler(query, context, offer)

    async def _drop(self, query, context, o):
        user = query.from_user
        now = _now()
        players = _ids(o, "players")
        if o["status"] not in ("pending", "booked") or from_iso(o["start_utc"]) <= now:
            await query.answer("Too late for that.")
            return
        if user.id not in players:
            await query.answer("You're not playing in this one.")
            return
        players.remove(user.id)
        dropped = _ids(o, "dropped") + [user.id]
        fields = {"players": json.dumps(players), "dropped": json.dumps(dropped)}
        new_booker = None
        if o["status"] == "pending" and user.id == o["booker_id"] and players:
            new_booker = choose_booker(players, self.store.players())
            fields.update(booker_id=new_booker, assigned_at=iso(now), nudged_at=None,
                          tried=json.dumps(_ids(o, "tried") + [new_booker]))
        self.store.update_offer(o["id"], **fields)
        await query.answer("OK, you're out. I'll look for someone.")
        await self._refresh_offer(context.bot, o["id"])

        need = self.s.players_needed - len(players)
        lines = [f"😕 {self._name(user.id)} can't make it to {self._when(o)}. "
                 f"{need} spot{'s' if need != 1 else ''} free: tap 🙋 to take it."]
        if o["status"] == "booked" and user.id == o["booker_id"]:
            lines.append(f"The booking stays on {self._name(user.id)}'s Playtomic account: whoever takes the spot "
                         f"pays them.")
        if new_booker:
            lines.append(f"{self._name(new_booker)} is the booker now.")
        waiting = self.pot.waitlist(self.store.offer(o["id"]))
        if waiting:
            lines.append("Also voted for this slot: " + ", ".join(self._name(u) for u in waiting))
        msg = await self._send(context.bot, "\n".join(lines), reply_to=o["message_id"],
                               markup=self.join_buttons(o["id"]))
        self.store.update_offer(o["id"], join_msg_id=msg.message_id)

    def join_buttons(self, offer_id: int) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([[InlineKeyboardButton("🙋 I'm in", callback_data=f"join:{offer_id}")]])

    async def _join(self, query, context, o):
        user = query.from_user
        players = _ids(o, "players")
        if o["status"] not in ("pending", "booked") or from_iso(o["start_utc"]) <= _now():
            await query.answer("Too late, sorry.")
            return
        if user.id in players:
            await query.answer("You're already in.")
            return
        if len(players) >= self.s.players_needed:
            await query.answer("Already full, thanks!")
            return
        self.store.upsert_player(user.id, user.full_name)
        players.append(user.id)
        dropped = [d for d in _ids(o, "dropped") if d != user.id]
        self.store.update_offer(o["id"], players=json.dumps(players), dropped=json.dumps(dropped))
        await query.answer("You're in! 🎾")
        await self._refresh_offer(context.bot, o["id"])
        need = self.s.players_needed - len(players)
        text = f"✅ {self._name(user.id)} took the spot for {self._when(o)}."
        if need > 0:
            text += f" Still {need} free."
        try:
            await query.edit_message_text(text, parse_mode=ParseMode.HTML,
                                          reply_markup=self.join_buttons(o["id"]) if need > 0 else None)
        except BadRequest:
            pass
        if o["status"] == "booked":
            await self.send_calendar(context.bot, o["id"], reply_to=query.message.message_id if query.message else None)

    # ---- 7. calendar invite --------------------------------------------------
    async def send_calendar(self, bot, offer_id: int, reply_to: int | None = None) -> None:
        o = self.store.offer(offer_id)
        club = self._club(o["tenant_id"])
        start = from_iso(o["start_utc"])
        data = game_ics(
            uid=f"padelbot-{o['id']}@padelbot", start=start, duration_min=o["duration"], club=o["club_name"],
            address=club.address if club else "", link=club.booking_url if club else "",
            players=[self.store.player_name(p) for p in _ids(o, "players")], now=_now())
        name = f"padel-{start.astimezone(self.s.tz):%Y-%m-%d-%H%M}.ics"
        try:
            await bot.send_document(self.s.chat_id, InputFile(data, filename=name),
                                    caption="📅 Add it to your calendar", disable_notification=True,
                                    reply_to_message_id=reply_to, allow_sending_without_reply=True)
        except TelegramError as exc:
            log.warning("Could not send calendar file: %s", exc)

    # ---- 8. payment check ------------------------------------------------------
    def payment_text(self, o) -> str:
        players = _ids(o, "players")
        booker = o["booker_id"]
        payers = [p for p in players if p != booker]
        paid = self.store.paid_users(o["id"])
        total = price_value(o["price"] or "")
        lines = [f"💸 <b>Paying for</b> {self._when(o)}"]
        if total and players:
            lines.append(f"{_money(total)} in total, <b>{_money(total / len(players))} each</b>. "
                         f"Please pay {self._name(booker)}.")
        else:
            lines.append(f"Please settle up with {self._name(booker)}.")
        if o["pay_closed"]:
            lines.append("✅ All settled.")
            return "\n".join(lines)
        done = [p for p in payers if p in paid]
        open_ = [p for p in payers if p not in paid]
        if done:
            lines.append("Paid: " + ", ".join(self._name(p) for p in done))
        if open_:
            lines.append("Still open: " + ", ".join(self._name(p) for p in open_))
        return "\n".join(lines)

    def payment_buttons(self, offer_id: int) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([[
            InlineKeyboardButton("💸 I paid", callback_data=f"paid:{offer_id}"),
            InlineKeyboardButton("✅ Split in Playtomic", callback_data=f"paysplit:{offer_id}"),
        ]])

    async def check_payments(self, bot, now: datetime) -> None:
        s = self.s
        if not s.payments_enabled or self._quiet(now):
            return
        for o in self.store.offers_to_ask_payment(now, s.payments_ask_after_min):
            if len(_ids(o, "players")) < 2:
                self.store.update_offer(o["id"], pay_asked_at=iso(now), pay_closed=1)
                continue
            msg = await self._send(bot, self.payment_text(o), markup=self.payment_buttons(o["id"]))
            self.store.update_offer(o["id"], pay_asked_at=iso(now), pay_msg_id=msg.message_id)
        for o in self.store.offers_open_payment():
            remind_at = from_iso(o["pay_asked_at"]) + timedelta(hours=s.payments_remind_after_hours)
            if o["pay_reminded_at"] or now < remind_at:
                continue
            paid = self.store.paid_users(o["id"])
            open_ = [p for p in _ids(o, "players") if p != o["booker_id"] and p not in paid]
            self.store.update_offer(o["id"], pay_reminded_at=iso(now))
            if open_:
                await self._send(bot, "💸 Friendly reminder: " + ", ".join(self._name(p) for p in open_)
                                 + f", please pay {self._name(o['booker_id'])} for {self._when(o)}.",
                                 reply_to=o["pay_msg_id"])

    async def _paid(self, query, context, o):
        user = query.from_user
        if o["pay_closed"]:
            await query.answer("Already settled.")
            return
        if user.id not in _ids(o, "players") or user.id == o["booker_id"]:
            await query.answer("Only players who owe the booker can tap this.")
            return
        self.store.set_paid(o["id"], user.id, _now())
        o = self.store.offer(o["id"])
        paid = self.store.paid_users(o["id"])
        if all(p in paid for p in _ids(o, "players") if p != o["booker_id"]):
            self.store.update_offer(o["id"], pay_closed=1)
            o = self.store.offer(o["id"])
        await query.answer("Thanks!")
        await query.edit_message_text(self.payment_text(o), parse_mode=ParseMode.HTML,
                                      reply_markup=None if o["pay_closed"] else self.payment_buttons(o["id"]),
                                      disable_web_page_preview=True)

    async def _pay_split(self, query, context, o):
        if query.from_user.id not in _ids(o, "players") + [o["booker_id"]]:
            await query.answer("Only the players can close this.")
            return
        self.store.update_offer(o["id"], pay_closed=1)
        await query.answer("Closed.")
        await query.edit_message_text(self.payment_text(self.store.offer(o["id"])), parse_mode=ParseMode.HTML,
                                      disable_web_page_preview=True)

    async def cmd_owed(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._allowed(update):
            return
        lines = []
        for o in self.store.offers_open_payment():
            paid = self.store.paid_users(o["id"])
            open_ = [p for p in _ids(o, "players") if p != o["booker_id"] and p not in paid]
            if open_:
                lines.append(f"• {self._when(o)}: " + ", ".join(html.escape(self.store.player_name(p)) for p in open_)
                             + f" → {html.escape(self.store.player_name(o['booker_id']))}")
        await update.effective_message.reply_text("\n".join(lines) or "Nobody owes anything. 🎉",
                                                   parse_mode=ParseMode.HTML)

    # ---- 4. release-time alerts (beta) -----------------------------------------
    def _release_club_wanted(self, name: str) -> bool:
        wanted = self.s.releases_alert_clubs
        return not wanted or any(w in name.lower() for w in wanted)

    async def send_release_heads_ups(self, bot, now: datetime) -> None:
        s = self.s
        if s.paused or not s.releases_enabled or not s.releases_alerts_enabled:
            return
        if self.store.release_alert_messages_since(self._local_midnight(now)) >= s.releases_max_alerts_per_day:
            return
        clubs = {c.tenant_id: c for c in self.pot.active_clubs(now)}
        due = []
        for tenant_id, pattern in (await self._run(self.pot.release_patterns)).items():
            club = clubs.get(tenant_id)
            if club is None or not self._release_club_wanted(club.name):
                continue
            for day in due_heads_ups(pattern, now, s.tz, s.releases_alert_minutes_before):
                if s.windows.get(day.weekday()) and not self.store.release_alert_sent(tenant_id, day):
                    due.append((club, day, pattern))
        if not due:
            return
        lines = ["⏰ <b>New courts coming soon</b> (beta)"]
        for club, day, pattern in due:
            at = pattern.release_at(day, s.tz)
            lines.append(f"• <a href=\"{html.escape(club.booking_url)}\">{html.escape(club.name)}</a> usually opens "
                         f"<b>{DAY_NAMES[day.weekday()]} {day:%d.%m}</b> around {at:%H:%M}. Your times that day: "
                         f"{format_windows(s.windows[day.weekday()])}")
        await self._send(bot, "\n".join(lines), silent=self._quiet(now))
        for club, day, _ in due:
            self.store.mark_release_alert(club.tenant_id, day, now)

    async def post_released(self, bot, released, now: datetime) -> None:
        """After a heads-up, say what the newly released day actually has in the group's times."""
        lines = []
        for club, day, slots in released:
            if not self.store.release_alert_sent(club.tenant_id, day):
                continue
            options = build_options(slots, {club.tenant_id: club}, self.s, only_windows=True)
            if not options:
                lines.append(f"• {html.escape(club.name)} {DAY_NAMES[day.weekday()]} {day:%d.%m}: "
                             f"nothing in your times")
                continue
            times = sorted({o.start.astimezone(self.s.tz).strftime("%H:%M") for o in options})
            lines.append(f"• <a href=\"{html.escape(club.booking_url)}\">{html.escape(club.name)}</a> "
                         f"{DAY_NAMES[day.weekday()]} {day:%d.%m}: {', '.join(times[:8])}")
        if lines and self.s.chat_id and not self.s.paused:
            await self._send(bot, "🆕 <b>Just released</b>\n" + "\n".join(lines), silent=self._quiet(now))

    async def cmd_releases(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not self._allowed(update):
            return
        now = _now()
        patterns = await self._run(self.pot.release_patterns)
        lines = ["<b>When clubs release new days</b> (beta, learnt from the bot's own checks)"]
        for club in sorted(self.pot.active_clubs(now), key=lambda c: c.name):
            name = html.escape(club.name)
            p = patterns.get(club.tenant_id)
            if p:
                lines.append(f"• {name}: {p.days_ahead} days ahead, around {p.time_text(self.s.tz)} "
                             f"(seen {p.observations}×)")
                continue
            h = self.store.horizon(club.tenant_id)
            seen = len(self.store.releases(club.tenant_id))
            if h and h["horizon_date"]:
                until = datetime.fromisoformat(h["horizon_date"])
                lines.append(f"• {name}: learning ({seen} seen), bookable until "
                             f"{DAY_NAMES[until.weekday()]} {until:%d.%m}")
            elif h:
                lines.append(f"• {name}: can't tell (bookable more than {self.s.releases_max_days_ahead} days "
                             f"ahead, or nothing free)")
            else:
                lines.append(f"• {name}: not checked yet")
        await update.effective_message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)

    # ---- 12. summer mode (beta) ------------------------------------------------
    async def check_rain(self, bot, now: datetime) -> None:
        s = self.s
        if not self.pot.summer(now) or self._quiet(now):
            return
        soon = self.store.booked_offers_between(now, now + timedelta(hours=s.rain_check_hours_before))
        todo = [o for o in soon if not o["rain_checked"] and o["indoor_free"] == 0]
        if not todo:
            return
        await asyncio.to_thread(self.pot.weather.forecast)  # fetch once, off the event loop
        for o in todo:
            option = self._offer_option(o)
            chance = self.pot.rain(option, now, fetch=False)
            if chance is None:
                continue  # no forecast for it (yet, or Open-Meteo is down): try again next time
            self.store.update_offer(o["id"], rain_checked=1)
            if chance < s.rain_probability_pct:
                continue
            start = option.start
            indoor = [x for x in self.pot.options(start - timedelta(minutes=30), start + timedelta(minutes=31),
                                                  False, now) if x.indoor_free]
            text = f"🌧 Rain is likely ({chance}%) for {self._when(o)} (outdoor)."
            if indoor:
                text += "\nIndoor courts free around then:\n" + "\n".join(
                    f"• {html.escape(format_option(x, s))}" for x in indoor[:5])
            else:
                text += " No indoor court is free around then."
            await self._send(bot, text, reply_to=o["message_id"])

    def rain_note(self, option: SlotOption, now: datetime) -> str:
        chance = self.pot.rain(option, now, fetch=False)
        return f" · ☔{chance}%" if chance is not None and chance >= 30 else ""

    # ---- 6. settings from the chat ---------------------------------------------
    async def _is_admin(self, update: Update, context) -> bool:
        user = update.effective_user
        if user is None:
            return False
        if self.s.admin_chat_id and user.id == self.s.admin_chat_id:
            return True
        if not self.s.chat_id:
            return False
        try:
            member = await context.bot.get_chat_member(self.s.chat_id, user.id)
        except TelegramError:
            return False
        return member.status in ("administrator", "creator")

    def _admin_chat(self, update: Update) -> bool:
        chat = update.effective_chat
        return self._allowed(update) or (chat is not None and self.s.admin_chat_id is not None
                                         and chat.id == self.s.admin_chat_id)

    async def _admin_only(self, update: Update, context) -> bool:
        if not self._admin_chat(update):
            return False
        if not await self._is_admin(update, context):
            await update.effective_message.reply_text("Only group admins can change settings.")
            return False
        return True

    def settings_text(self) -> str:
        s = self.s
        onoff = lambda v: "on" if v else "off"  # noqa: E731
        times = "\n".join(f"  {DAY_NAMES[i]}: {format_windows(s.windows.get(i, []))}" for i in range(7))
        return (f"⚙️ <b>Settings</b>{' – ⏸ PAUSED' if s.paused else ''}\n"
                f"Playing times:\n{times}\n"
                f"Weekly summary: {DAY_NAMES[s.summary_weekday]} {s.summary_time:%H:%M}\n"
                f"Short-notice alerts: {onoff(s.hot_alerts_enabled)}\n"
                f"Release heads-ups (beta): {onoff(s.releases_alerts_enabled)}\n"
                f"Payment check: {onoff(s.payments_enabled)}\n"
                f"Rain forecast in summer (beta): {onoff(s.weather_enabled)}\n"
                f"Booker gets {s.booking_handover_after_min} min before the job moves on.")

    async def cmd_settings(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if self._admin_chat(update):
            await update.effective_message.reply_text(self.settings_text(), parse_mode=ParseMode.HTML)

    def _save(self, key: str, value) -> None:
        self.store.set_override(key, value)
        apply_override(self.s, key, value)

    async def cmd_settimes(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self._admin_only(update, context):
            return
        if len(context.args) != 2:
            await update.effective_message.reply_text(SETTIMES_HELP)
            return
        try:
            days = parse_days(context.args[0])
            ranges = parse_ranges(context.args[1])
        except ValueError:
            await update.effective_message.reply_text("I couldn't read that.\n" + SETTIMES_HELP)
            return
        for d in days:
            self._save(f"windows.{WEEKDAYS[d]}", ranges)
        await update.effective_message.reply_text(
            f"Playing times for {', '.join(DAY_NAMES[d] for d in days)}: {', '.join(ranges) or 'off'}")

    async def cmd_set(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self._admin_only(update, context):
            return
        args = [a.lower() for a in context.args]
        if len(args) == 2 and args[0] in BOOL_OVERRIDES and args[0] != "paused" and args[1] in ("on", "off"):
            self._save(args[0], args[1] == "on")
            await update.effective_message.reply_text(f"{args[0].capitalize()}: {args[1]}")
            return
        if len(args) == 3 and args[0] == "summary":
            try:
                day = parse_days(args[1])
                at = parse_hhmm(args[2])
            except ValueError:
                day = []
            if len(day) == 1:
                self._save("summary", {"weekday": day[0], "time": f"{at:%H:%M}"})
                self.schedule_weekly(context.job_queue)
                await update.effective_message.reply_text(f"Weekly summary: {DAY_NAMES[day[0]]} {at:%H:%M}")
                return
        await update.effective_message.reply_text(SET_HELP)

    async def cmd_pause(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if await self._admin_only(update, context):
            self._save("paused", True)
            await update.effective_message.reply_text(
                "⏸ Paused: no weekly poll and no alerts. I keep collecting data for the heatmap. /resume to restart.")

    async def cmd_resume(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if await self._admin_only(update, context):
            self._save("paused", False)
            await update.effective_message.reply_text("▶️ Back on.")

    async def cmd_resetsettings(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self._admin_only(update, context):
            return
        self.store.clear_overrides()
        base = self._base_settings
        self.s.windows.clear()
        self.s.windows.update(copy.deepcopy(base.windows))
        for attr in [*BOOL_OVERRIDES.values(), "summary_weekday", "summary_time"]:
            setattr(self.s, attr, getattr(base, attr))
        self.schedule_weekly(context.job_queue)
        await update.effective_message.reply_text("Settings are back to config.yaml.\n\n" + self.settings_text(),
                                                   parse_mode=ParseMode.HTML)

    def schedule_weekly(self, job_queue) -> None:
        if job_queue is None or not self.s.chat_id:
            return
        for job in job_queue.get_jobs_by_name("weekly"):
            job.schedule_removal()
        # python-telegram-bot counts days from Sunday = 0.
        ptb_day = (self.s.summary_weekday + 1) % 7
        job_queue.run_daily(self.job_weekly, time=self.s.summary_time.replace(tzinfo=self.s.tz), days=(ptb_day,),
                            name="weekly")

    # ---- 11. health alerts to the admin ----------------------------------------
    async def _dm_admin(self, bot, text: str) -> None:
        if not self.s.admin_chat_id:
            return
        try:
            await bot.send_message(self.s.admin_chat_id, text)
        except TelegramError as exc:
            log.warning("Could not message the admin (did they /start the bot privately?): %s", exc)

    def health_problem(self, now: datetime) -> str:
        h = self.pot.health
        if h.started is None:
            return ""
        if now - (h.last_ok or h.started) >= timedelta(minutes=self.s.health_alert_after_min):
            since = (h.last_ok or h.started).astimezone(self.s.tz)
            return f"No successful Playtomic check since {since:%d.%m %H:%M}. Last error: {h.last_error or '-'}"
        if now - (h.last_slots or h.started) >= timedelta(hours=self.s.health_no_slots_alert_hours):
            return (f"Playtomic answers but returned no free slots at all for {self.s.health_no_slots_alert_hours} "
                    f"hours. Their data format may have changed (see padelbot/playtomic.py).")
        return ""

    async def check_health(self, bot, now: datetime) -> None:
        problem = self.health_problem(now)
        if problem and not self._health_alerted:
            self._health_alerted = True
            await self._dm_admin(bot, "⚠️ PadelBot: " + problem)
        elif not problem and self._health_alerted:
            self._health_alerted = False
            await self._dm_admin(bot, "✅ PadelBot: scans work again.")

    async def on_error_admin(self, update: object, context: ContextTypes.DEFAULT_TYPE):
        """Tell the admin about errors, at most every 30 minutes, without any user data."""
        if _time.monotonic() - self._last_error_dm < 1800:
            return
        self._last_error_dm = _time.monotonic()
        err = context.error
        await self._dm_admin(context.bot, f"⚠️ PadelBot error: {type(err).__name__}: {str(err)[:200]}")

    async def cmd_health(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self._admin_only(update, context):
            return
        h = self.pot.health
        fmt = lambda d: d.astimezone(self.s.tz).strftime("%d.%m %H:%M") if d else "-"  # noqa: E731
        problem = self.health_problem(_now())
        await update.effective_message.reply_text(
            f"{'⚠️ ' + problem if problem else '✅ All good.'}\n"
            f"Last successful request: {fmt(h.last_ok)}\nLast slots seen: {fmt(h.last_slots)}\n"
            f"Last scan: {h.last_cycle_ok} ok, {h.last_cycle_failed} failed\n"
            f"Last error: {h.last_error or '-'}\n"
            f"Admin alerts: {'on' if self.s.admin_chat_id else 'off (set ADMIN_CHAT_ID)'}")
