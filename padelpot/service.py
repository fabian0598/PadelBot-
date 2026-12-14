"""Scanning and matching, independent of Telegram."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx

from .config import Settings
from .models import Club, Slot, SlotOption
from .planner import allowed_courts, build_options, choose_booker, club_is_wanted, fits_window
from .playtomic import PlaytomicClient
from .store import Store

log = logging.getLogger(__name__)


@dataclass
class NewOffer:
    poll_id: str
    idx: int
    option: SlotOption
    players: list[int]
    booker_id: int


class PadelPot:
    def __init__(self, settings: Settings, store: Store, client: PlaytomicClient):
        self.settings = settings
        self.store = store
        self.client = client
        self._last_far_scan: datetime | None = None

    # ---- clubs -------------------------------------------------------------
    def refresh_clubs(self, now: datetime) -> list[Club]:
        s = self.settings
        clubs = {c.tenant_id: c for c in self.client.search_clubs(s.latitude, s.longitude, s.radius_m)}
        for tenant_id in s.include_tenant_ids:
            if tenant_id not in clubs:
                try:
                    clubs[tenant_id] = self.client.get_club(tenant_id)
                except httpx.HTTPError as exc:
                    log.warning("Could not load club %s: %s", tenant_id, exc)
        wanted = [c for c in clubs.values() if club_is_wanted(c, s) and c.courts]
        for club in wanted:
            self.store.upsert_club(club, now)
        if wanted:  # never wipe the list because of one empty answer
            gone = self.store.delete_clubs_except({c.tenant_id for c in wanted} | set(s.include_tenant_ids))
            if gone:
                log.info("No longer watching %d clubs", len(gone))
        return wanted

    def active_clubs(self, now: datetime) -> list[Club]:
        """Clubs that have at least one court the group would play on this month."""
        month = now.astimezone(self.settings.tz).month
        return [c for c in self.store.clubs() if allowed_courts(c, self.settings, month)]

    # ---- scanning ----------------------------------------------------------
    def days_to_scan(self, now: datetime) -> int:
        """Near days every run; all days when the far interval has passed."""
        s = self.settings
        if self._last_far_scan is None or now - self._last_far_scan >= timedelta(minutes=s.far_interval_min - 1):
            self._last_far_scan = now
            return s.far_days
        return s.near_days

    def scan(self, now: datetime, days: int) -> list[Slot]:
        """Fetch availability for the next `days` days. Returns slots that opened since the last scan."""
        today = now.astimezone(self.settings.tz).date()
        month = now.astimezone(self.settings.tz).month
        opened: list[Slot] = []
        for club in self.active_clubs(now):
            courts = allowed_courts(club, self.settings, month)
            for i in range(days):
                day = today + timedelta(days=i)
                try:
                    slots = self.client.availability(club.tenant_id, day)
                except httpx.HTTPError as exc:
                    log.warning("Availability failed for %s on %s: %s", club.name, day, exc)
                    continue
                slots = [sl for sl in slots if sl.resource_id in courts]
                new, _taken = self.store.record_scan(club.tenant_id, day, slots, now)
                opened.extend(new)
        return opened

    def fresh_since(self, now: datetime) -> datetime:
        """Data older than this is not trusted: two missed far scans plus some slack."""
        return now - timedelta(minutes=2 * self.settings.far_interval_min + 15)

    def options(self, start: datetime, end: datetime, only_windows: bool = True,
                now: datetime | None = None) -> list[SlotOption]:
        """Free courts the group would play on, from recent scans only."""
        now = now or datetime.now(timezone.utc)
        clubs = {c.tenant_id: c for c in self.active_clubs(now)}
        month = now.astimezone(self.settings.tz).month
        courts = {tid: allowed_courts(c, self.settings, month) for tid, c in clubs.items()}
        slots = [sl for sl in self.store.free_slots(start, end, fresh_since=self.fresh_since(now))
                 if sl.resource_id in courts.get(sl.tenant_id, ())]
        return build_options(slots, clubs, self.settings, only_windows)

    def stale_clubs(self, now: datetime) -> list[Club]:
        """Watched clubs with no recent successful scan (Playtomic errors or blocks)."""
        last = self.store.club_last_scans()
        limit = self.fresh_since(now)
        return [c for c in self.active_clubs(now) if c.tenant_id not in last or last[c.tenant_id] < limit]

    def hot_candidates(self, opened: list[Slot], now: datetime) -> list[SlotOption]:
        s = self.settings
        lo = now + timedelta(hours=s.hot_min_hours_ahead)
        hi = now + timedelta(hours=s.hot_within_hours)
        opened_keys = {(o.tenant_id, o.start, o.duration) for o in opened}
        result = []
        for o in self.options(lo, hi, now=now):
            if (o.tenant_id, o.start, o.duration) in opened_keys and not self.store.was_alerted(
                    o.tenant_id, o.start, o.duration):
                result.append(o)
        # One alert per club and start time: prefer the preferred duration.
        best: dict[tuple, SlotOption] = {}
        for o in result:
            key = (o.tenant_id, o.start)
            if key not in best or s.durations.index(o.duration) < s.durations.index(best[key].duration):
                best[key] = o
        return sorted(best.values(), key=lambda o: o.start)

    def recheck(self, option: SlotOption, now: datetime) -> int:
        """Ask Playtomic again how many courts are free for this option. Returns the count."""
        club = next((c for c in self.store.clubs() if c.tenant_id == option.tenant_id), None)
        if club is None:
            return 0
        courts = allowed_courts(club, self.settings, now.astimezone(self.settings.tz).month)
        day = option.start.astimezone(self.settings.tz).date()
        try:
            slots = [sl for sl in self.client.availability(option.tenant_id, day) if sl.resource_id in courts]
        except httpx.HTTPError as exc:
            log.warning("Recheck failed: %s", exc)
            return option.courts_free  # cannot tell; let the booker check
        self.store.record_scan(option.tenant_id, day, slots, now, heat=False)
        return len({sl.resource_id for sl in slots if sl.start == option.start and sl.duration == option.duration})

    # ---- matching ----------------------------------------------------------
    def new_offers(self, poll_id: str, now: datetime | None = None) -> list[NewOffer]:
        """Groups of `players_needed` voters that do not have an offer yet, one per free court.

        With `now`, options that have already started are skipped."""
        n = self.settings.players_needed
        offers: list[NewOffer] = []
        idx = 0
        while True:
            option = self.store.poll_option(poll_id, idx)
            if option is None:
                break
            if now is not None and option.start <= now:
                idx += 1
                continue
            voters = self.store.voters(poll_id, idx)
            existing = self.store.offers_for_option(poll_id, idx)
            used = {uid for o in existing for uid in _players(o)}
            free_voters = [v for v in voters if v not in used]
            courts_left = max(option.courts_free - sum(1 for o in existing if o["status"] != "gone"), 0)
            while len(free_voters) >= n and courts_left > 0:
                group, free_voters = free_voters[:n], free_voters[n:]
                offers.append(NewOffer(poll_id, idx, option, group, choose_booker(group, self.store.players())))
                courts_left -= 1
            idx += 1
        return offers

    def window_ok(self, option: SlotOption) -> bool:
        return fits_window(option.start.astimezone(self.settings.tz), option.duration, self.settings)


def _players(row) -> list[int]:
    import json
    return json.loads(row["players"] or "[]")
