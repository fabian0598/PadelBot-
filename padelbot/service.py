"""Scanning and matching, independent of Telegram."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone


from .config import Settings
from .models import Club, Slot, SlotOption
from .planner import allowed_courts, build_options, choose_booker, club_is_wanted, fits_window
from .playtomic import PlaytomicClient
from .releases import ReleasePattern, release_pattern
from .store import Store, from_iso
from .weather import WeatherClient, rain_chance

log = logging.getLogger(__name__)


@dataclass
class NewOffer:
    poll_id: str
    idx: int
    option: SlotOption
    players: list[int]
    booker_id: int


@dataclass
class ScanHealth:
    """What the last scans did, for the admin health alerts. Kept in memory only."""

    started: datetime | None = None
    last_ok: datetime | None = None          # last request to Playtomic that worked
    last_slots: datetime | None = None       # last scan that returned at least one free slot
    last_error: str = ""
    last_cycle_ok: int = 0
    last_cycle_failed: int = 0

    def record_cycle(self, now: datetime, ok: int, failed: int, slots: int, error: str = "") -> None:
        if self.started is None:
            self.started = now
        self.last_cycle_ok, self.last_cycle_failed = ok, failed
        if ok:
            self.last_ok = now
        if slots:
            self.last_slots = now
        if error:
            self.last_error = error


class PadelService:
    def __init__(self, settings: Settings, store: Store, client: PlaytomicClient,
                 weather: WeatherClient | None = None):
        self.settings = settings
        self.store = store
        self.client = client
        self.weather = weather
        self.health = ScanHealth()
        self._last_far_scan: datetime | None = None

    # ---- clubs -------------------------------------------------------------
    def refresh_clubs(self, now: datetime) -> list[Club]:
        s = self.settings
        clubs = {c.tenant_id: c for c in self.client.search_clubs(s.latitude, s.longitude, s.radius_m)}
        for tenant_id in s.include_tenant_ids:
            if tenant_id not in clubs:
                try:
                    clubs[tenant_id] = self.client.get_club(tenant_id)
                except Exception as exc:  # one club must not stop the refresh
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
        ok = failed = seen = 0
        error = ""
        for club in self.active_clubs(now):
            courts = allowed_courts(club, self.settings, month)
            for i in range(days):
                day = today + timedelta(days=i)
                try:
                    slots = self.client.availability(club.tenant_id, day)
                except Exception as exc:  # HTTP errors, but also a page that isn't JSON or a changed format
                    log.warning("Availability failed for %s on %s: %s", club.name, day, exc)
                    failed += 1
                    error = f"{type(exc).__name__}: {exc}"[:200]
                    continue
                ok += 1
                seen += len(slots)
                slots = [sl for sl in slots if sl.resource_id in courts]
                new, _taken = self.store.record_scan(club.tenant_id, day, slots, now)
                opened.extend(new)
        if not ok and not failed:
            error = "no clubs to scan"
        self.health.record_cycle(now, ok, failed, seen, error)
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
        except Exception as exc:  # HTTP error or an answer that is not JSON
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
            # An offer whose message never reached the group ("failed") doesn't count at all.
            existing = [o for o in self.store.offers_for_option(poll_id, idx) if o["status"] != "failed"]
            # Players who dropped out of an offer are not matched again for the same slot.
            used = {uid for o in existing for uid in _players(o) + _players(o, "dropped")}
            free_voters = [v for v in voters if v not in used]
            # Gone and expired offers don't hold a court.
            courts_left = max(option.courts_free - sum(1 for o in existing if o["status"] not in ("gone", "expired")),
                              0)
            while len(free_voters) >= n and courts_left > 0:
                group, free_voters = free_voters[:n], free_voters[n:]
                offers.append(NewOffer(poll_id, idx, option, group, choose_booker(group, self.store.players())))
                courts_left -= 1
            idx += 1
        return offers

    def window_ok(self, option: SlotOption) -> bool:
        return fits_window(option.start.astimezone(self.settings.tz), option.duration, self.settings)

    def waitlist(self, offer) -> list[int]:
        """Voters for the offer's slot who are not playing in any offer for it and did not drop out."""
        if offer["poll_id"] is None:
            return []
        busy = {uid for o in self.store.offers_for_option(offer["poll_id"], offer["idx"]) if o["status"] != "failed"
                for uid in _players(o) + _players(o, "dropped")}
        return [v for v in self.store.voters(offer["poll_id"], offer["idx"]) if v not in busy]

    # ---- release times (beta) ----------------------------------------------
    def probe_releases(self, now: datetime) -> list[tuple[Club, date, list[Slot]]]:
        """Look one day past each club's booking horizon. Returns (club, day, free slots) for days just released.

        Once a day per club, the horizon itself is found by probing days ahead (stops after two
        empty days in a row). At most one club gets that daily probe per run, so it never holds up a
        scan for long. Otherwise it costs one extra request per club per scan.
        """
        s = self.settings
        if not s.releases_enabled:
            return []
        today = now.astimezone(s.tz).date()
        month = now.astimezone(s.tz).month
        released = []
        full_probe_done = False
        for club in self.active_clubs(now):
            courts = allowed_courts(club, s, month)
            h = self.store.horizon(club.tenant_id)
            try:
                if h is None or h["full_probe_at"] is None or \
                        now - from_iso(h["full_probe_at"]) >= timedelta(hours=24):
                    if full_probe_done:
                        continue  # next run
                    full_probe_done = True
                    self.store.set_horizon(club.tenant_id, self._find_horizon(club, today, courts), now,
                                           full_probe=True)
                    continue
                if h["horizon_date"] is None:
                    continue  # bookable beyond max_days_ahead or nothing at all: cannot track
                day = date.fromisoformat(h["horizon_date"]) + timedelta(days=1)
                if (day - today).days > s.releases_max_days_ahead:
                    continue
                slots = [sl for sl in self.client.availability(club.tenant_id, day) if sl.resource_id in courts]
            except Exception as exc:  # a broken probe must never cost the scan its alerts
                log.warning("Release probe failed for %s: %s", club.name, exc)
                continue
            if slots:
                prev = from_iso(h["checked_at"])
                # Only a short gap between two probes gives a useful release time.
                if now - prev <= timedelta(minutes=3 * s.near_interval_min):
                    self.store.record_release(club.tenant_id, day, now, prev)
                    released.append((club, day, slots))
                self.store.set_horizon(club.tenant_id, day, now)
            else:
                self.store.set_horizon(club.tenant_id, day - timedelta(days=1), now)
        return released

    def _find_horizon(self, club: Club, today: date, courts: set[str]) -> date | None:
        """Last day with a free slot on a court the group plays on (the same courts the release check uses)."""
        last = None
        empty_run = 0
        for i in range(1, self.settings.releases_max_days_ahead + 1):
            day = today + timedelta(days=i)
            if any(sl.resource_id in courts for sl in self.client.availability(club.tenant_id, day)):
                last, empty_run = day, 0
            else:
                empty_run += 1
                if last is not None and empty_run >= 2:
                    return last
        # Still open at max_days_ahead (or never open): nothing to learn.
        return None if empty_run == 0 else last

    def release_patterns(self) -> dict[str, ReleasePattern]:
        result = {}
        for club in self.store.clubs():
            p = release_pattern(self.store.releases(club.tenant_id), self.settings.tz,
                                self.settings.releases_min_observations)
            if p:
                result[club.tenant_id] = p
        return result

    # ---- summer mode (beta) ------------------------------------------------
    def summer(self, now: datetime) -> bool:
        return (self.weather is not None and self.settings.weather_enabled
                and now.astimezone(self.settings.tz).month not in self.settings.indoor_only_months)

    def rain(self, option: SlotOption, now: datetime, fetch: bool = True) -> int | None:
        """Rain probability for an outdoor-only option in summer, else None.

        With fetch, refreshes the forecast when it is older than an hour (a web request, so call it
        from a worker thread). Without, uses whatever forecast is cached.
        """
        if not option.outdoor_only or not self.summer(now):
            return None
        forecast = self.weather.forecast() if fetch else self.weather.cached
        return rain_chance(forecast, option.start, option.end)

    def drop_rainy(self, options: list[SlotOption], now: datetime) -> list[SlotOption]:
        """Leave out outdoor-only options where rain is likely."""
        limit = self.settings.rain_probability_pct
        return [o for o in options if (self.rain(o, now) or 0) < limit]


def _players(row, column: str = "players") -> list[int]:
    import json
    return json.loads(row[column] or "[]")
