"""Pure logic: which courts count, which slots fit the group, what goes into a poll, who books."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, time, timedelta

from .config import Settings
from .models import Club, Slot, SlotOption
from .playtomic import price_value

DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def allowed_courts(club: Club, settings: Settings, month: int) -> set[str]:
    indoor_only = month in settings.indoor_only_months
    return {
        c.resource_id for c in club.courts
        if (c.double or not settings.doubles_only) and (c.indoor or not indoor_only)
    }


def club_is_wanted(club: Club, settings: Settings) -> bool:
    name = club.name.lower()
    return not any(word in name for word in settings.exclude_name_contains)


def fits_window(start_local: datetime, duration: int, settings: Settings) -> bool:
    end_local = start_local + timedelta(minutes=duration)
    if end_local.date() != start_local.date() and end_local.time() != time(0, 0):
        return False
    end_t = end_local.time() if end_local.date() == start_local.date() else time(23, 59, 59)
    for w_start, w_end in settings.windows.get(start_local.weekday(), []):
        if w_start <= start_local.time() and end_t <= w_end:
            return True
    return False


def build_options(slots: list[Slot], clubs: dict[str, Club], settings: Settings,
                  only_windows: bool = True) -> list[SlotOption]:
    """Group free courts by club, start and duration."""
    grouped: dict[tuple, list[Slot]] = defaultdict(list)
    for s in slots:
        if s.duration not in settings.durations:
            continue
        local = s.start.astimezone(settings.tz)
        if only_windows and not fits_window(local, s.duration, settings):
            continue
        grouped[(s.tenant_id, s.start, s.duration)].append(s)
    options = []
    for (tenant_id, start, duration), group in grouped.items():
        club = clubs.get(tenant_id)
        indoor_ids = {c.resource_id for c in club.courts if c.indoor} if club else set()
        options.append(SlotOption(
            tenant_id=tenant_id,
            club_name=club.name if club else tenant_id,
            start=start,
            duration=duration,
            courts_free=len({s.resource_id for s in group}),
            price=group[0].price,
            indoor_free=len({s.resource_id for s in group} & indoor_ids) if club else None,
        ))
    return sorted(options, key=lambda o: (o.start, settings.durations.index(o.duration), -o.courts_free))


def pick_poll_options(options: list[SlotOption], settings: Settings, limit: int | None = None) -> list[SlotOption]:
    """Choose a spread of slots for a poll: one club per start time, a few per day, across the week."""
    limit = limit or settings.max_poll_options
    best: dict[tuple[date, datetime], SlotOption] = {}
    for o in options:
        key = (o.start.astimezone(settings.tz).date(), o.start)
        cur = best.get(key)
        rank = (settings.durations.index(o.duration), -o.courts_free)
        if cur is None or rank < (settings.durations.index(cur.duration), -cur.courts_free):
            best[key] = o

    by_day: dict[date, list[SlotOption]] = defaultdict(list)
    for (day, _), o in sorted(best.items()):
        by_day[day].append(o)

    per_day: dict[date, list[SlotOption]] = {}
    for day, opts in by_day.items():
        chosen: list[SlotOption] = []
        # Prefer options at least 90 minutes apart, so a day offers different times.
        for o in sorted(opts, key=lambda o: (-o.courts_free, o.start)):
            if len(chosen) >= settings.max_options_per_day:
                break
            if all(abs((o.start - c.start).total_seconds()) >= 90 * 60 for c in chosen):
                chosen.append(o)
        per_day[day] = sorted(chosen, key=lambda o: o.start)

    picked: list[SlotOption] = []
    round_no = 0
    while len(picked) < limit and any(len(v) > round_no for v in per_day.values()):
        for day in sorted(per_day):
            if round_no < len(per_day[day]) and len(picked) < limit:
                picked.append(per_day[day][round_no])
        round_no += 1
    return sorted(picked, key=lambda o: o.start)


def choose_booker(candidates: list[int], players: dict) -> int:
    """The candidate who has booked least, then the one who booked longest ago, then first voter."""
    def key(item):
        pos, uid = item
        row = players.get(uid)
        bookings = row["bookings"] if row else 0
        last = (row["last_booked_at"] if row else None) or ""
        return (bookings, last, pos)
    return min(enumerate(candidates), key=key)[1]


def in_quiet_hours(now_local: datetime, settings: Settings) -> bool:
    start, end = settings.quiet_hours
    t = now_local.time()
    if start <= end:
        return start <= t < end
    return t >= start or t < end


def per_person(price: str, players: int) -> str:
    value = price_value(price)
    if value is None:
        return ""
    return f"{round(value / players, 1):g} €/person"


def format_option(o: SlotOption, settings: Settings, with_club: bool = True) -> str:
    local = o.start.astimezone(settings.tz)
    end = o.end.astimezone(settings.tz)
    text = f"{DAY_NAMES[local.weekday()]} {local:%d.%m} {local:%H:%M}-{end:%H:%M}"
    if with_club:
        text += f" · {o.club_name}"
    return text


def poll_label(o: SlotOption, settings: Settings) -> str:
    label = format_option(o, settings)
    extra = per_person(o.price, settings.players_needed)
    if extra:
        label += f" · {extra}"
    return label[:100]


def weekly_summary_text(options: list[SlotOption], settings: Settings, start_day: date, days: int) -> str:
    """Overview of free indoor courts in the group's windows for the coming days."""
    lines = ["🎾 Free courts this week (in your usual times)", ""]
    by_day: dict[date, list[SlotOption]] = defaultdict(list)
    for o in options:
        by_day[o.start.astimezone(settings.tz).date()].append(o)
    for i in range(days):
        day = start_day + timedelta(days=i)
        opts = by_day.get(day, [])
        header = f"{DAY_NAMES[day.weekday()]} {day:%d.%m}"
        if not opts:
            lines.append(f"{header}: nothing free")
            continue
        times: dict[str, set[str]] = defaultdict(set)
        for o in opts:
            times[o.start.astimezone(settings.tz).strftime("%H:%M")].add(o.club_name)
        parts = [f"{t} ({', '.join(sorted(c))})" for t, c in sorted(times.items())[:6]]
        more = len(times) - 6
        lines.append(f"{header}: " + "; ".join(parts) + (f"; +{more} more" if more > 0 else ""))
    return "\n".join(lines)
