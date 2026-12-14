"""Beta: learn when each club releases a new day of courts, from the bot's own probes.

The bot tracks each club's booking horizon (the last day with any bookable slot). Every scan it
asks for the day after the horizon; when that day suddenly has slots, the club has released it.
The release happened between the previous probe and this one, so the midpoint is our estimate.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from statistics import median
from zoneinfo import ZoneInfo

from .store import from_iso

# Releases further apart than this (in minutes, same days-ahead) do not count as a fixed schedule.
MAX_SPREAD_MIN = 120


@dataclass(frozen=True)
class ReleasePattern:
    tenant_id: str
    days_ahead: int        # a day D is released about this many days before D
    minutes_before: int    # release time = local midnight at the start of D minus this many minutes
    observations: int
    spread_min: int        # how much the observed times vary

    def release_at(self, play_date: date, tz: ZoneInfo) -> datetime:
        """Expected release time of `play_date`."""
        midnight = datetime(play_date.year, play_date.month, play_date.day, tzinfo=tz)
        return midnight - timedelta(minutes=self.minutes_before)

    def time_text(self, tz: ZoneInfo) -> str:
        sample = self.release_at(date(2027, 1, 20), tz)
        return f"{sample:%H:%M}"


def lead_minutes(row, tz: ZoneInfo) -> int:
    """Minutes between the estimated release time and local midnight at the start of the released day."""
    observed = from_iso(row["observed_at"])
    prev = from_iso(row["prev_check"])
    estimate = (prev + (observed - prev) / 2).astimezone(tz)
    day = date.fromisoformat(row["play_date"])
    midnight = datetime(day.year, day.month, day.day)
    # Wall-clock minutes (naive local times), like release_at, so a clock change in between doesn't
    # shift the learnt time by an hour.
    return int((midnight - estimate.replace(tzinfo=None)).total_seconds() // 60)


def release_pattern(rows, tz: ZoneInfo, min_observations: int) -> ReleasePattern | None:
    """A pattern if enough releases agree on days ahead and time of day, else None."""
    if not rows:
        return None
    leads = [lead_minutes(r, tz) for r in rows]
    days = Counter(round(m / 1440) for m in leads)
    days_ahead, _ = days.most_common(1)[0]
    same = [m for m in leads if round(m / 1440) == days_ahead]
    if len(same) < min_observations:
        return None
    spread = max(same) - min(same)
    if spread > MAX_SPREAD_MIN:
        return None
    return ReleasePattern(rows[0]["tenant_id"], days_ahead, int(median(same)), len(same), spread)


def due_heads_ups(pattern: ReleasePattern, now: datetime, tz: ZoneInfo, minutes_before: int) -> list[date]:
    """Days whose predicted release falls within the next `minutes_before` minutes."""
    result = []
    base = now.astimezone(tz).date()
    for offset in range(pattern.days_ahead - 1, pattern.days_ahead + 2):
        day = base + timedelta(days=offset)
        at = pattern.release_at(day, tz)
        if now < at <= now + timedelta(minutes=minutes_before):
            result.append(day)
    return result
