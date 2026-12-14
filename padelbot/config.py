"""Settings: public defaults from config.yaml, secrets from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def parse_hhmm(value: str) -> time:
    hours, minutes = value.strip().split(":")
    return time(int(hours), int(minutes))


def parse_range(value: str) -> tuple[time, time]:
    start, end = value.split("-")
    return parse_hhmm(start), parse_hhmm(end)


@dataclass
class Settings:
    tz: ZoneInfo
    latitude: float
    longitude: float
    radius_m: int
    include_tenant_ids: list[str]
    exclude_name_contains: list[str]
    doubles_only: bool
    indoor_only_months: list[int]
    windows: dict[int, list[tuple[time, time]]]
    durations: list[int]
    players_needed: int
    summary_weekday: int
    summary_time: time
    summary_days_ahead: int
    max_poll_options: int
    max_options_per_day: int
    near_days: int
    near_interval_min: int
    far_days: int
    far_interval_min: int
    request_delay_s: float
    hot_alerts_enabled: bool
    hot_within_hours: int
    hot_min_hours_ahead: int
    hot_max_per_day: int
    quiet_hours: tuple[time, time]
    reminder_hours_before: int
    slot_tz: ZoneInfo
    # Booking deadline and handover.
    booking_nudge_after_min: int = 30
    booking_handover_after_min: int = 60
    booking_stop_before_start_min: int = 60
    # Payment check after the game.
    payments_enabled: bool = True
    payments_ask_after_min: int = 30
    payments_remind_after_hours: int = 24
    # Release-time alerts (beta).
    releases_enabled: bool = True
    releases_max_days_ahead: int = 21
    releases_min_observations: int = 3
    releases_alerts_enabled: bool = True
    releases_alert_minutes_before: int = 10
    releases_max_alerts_per_day: int = 2
    releases_alert_clubs: list[str] = field(default_factory=list)
    # Health alerts to the admin.
    health_alert_after_min: int = 60
    health_no_slots_alert_hours: int = 6
    # Summer mode (beta): rain forecast for outdoor courts.
    weather_enabled: bool = True
    rain_probability_pct: int = 60
    rain_check_hours_before: int = 24
    # Changed from the chat with /pause.
    paused: bool = False
    # Secrets / deployment, from the environment only.
    bot_token: str = field(default="", repr=False)
    chat_id: int | None = None
    admin_chat_id: int | None = None
    db_path: Path = Path("data/padelbot.sqlite")  # keep in sync with DEFAULT_DB


DEFAULT_DB = Path("data/padelbot.sqlite")
LEGACY_DB = Path("data/padelpot.sqlite")  # name before the PadelPot -> PadelBot rename


def _env(env: dict, name: str) -> str | None:
    """PADELBOT_<name>, or the old PADELPOT_<name> so existing .env files keep working."""
    return env.get(f"PADELBOT_{name}") or env.get(f"PADELPOT_{name}")


def migrate_legacy_db(db_path: Path) -> bool:
    """Rename data/padelpot.sqlite (and its -wal/-shm files) to the new default name once.

    Only for the default path, and only when the new file does not exist yet, so nothing is overwritten.
    """
    db_path = Path(db_path)
    legacy = db_path.with_name(LEGACY_DB.name)
    if db_path.name != DEFAULT_DB.name or db_path.exists() or not legacy.exists():
        return False
    for suffix in ("", "-wal", "-shm"):
        old = legacy.with_name(legacy.name + suffix)
        if old.exists():
            old.rename(db_path.with_name(db_path.name + suffix))
    return True


def load_settings(config_path: str | os.PathLike | None = None, env: dict | None = None) -> Settings:
    env = dict(os.environ if env is None else env)
    path = Path(config_path or _env(env, "CONFIG") or "config.yaml")
    raw = yaml.safe_load(path.read_text()) if path.exists() else {}
    raw = raw or {}

    search = raw.get("search", {})
    courts = raw.get("courts", {})
    weekly = raw.get("weekly_summary", {})
    scan = raw.get("scan", {})
    hot = raw.get("hot_alerts", {})
    booking = raw.get("booking", {})
    payments = raw.get("payments", {})
    releases = raw.get("releases", {})
    health = raw.get("health", {})
    summer = raw.get("summer", {})

    windows: dict[int, list[tuple[time, time]]] = {}
    for idx, name in enumerate(WEEKDAYS):
        windows[idx] = [parse_range(w) for w in (raw.get("windows", {}).get(name) or [])]

    chat_id = env.get("TELEGRAM_CHAT_ID")
    admin_chat_id = env.get("ADMIN_CHAT_ID")
    return Settings(
        tz=ZoneInfo(raw.get("timezone", "Europe/Berlin")),
        latitude=float(search.get("latitude", 52.52)),
        longitude=float(search.get("longitude", 13.405)),
        radius_m=int(search.get("radius_m", 30000)),
        include_tenant_ids=list(search.get("include_tenant_ids") or []),
        exclude_name_contains=[s.lower() for s in (search.get("exclude_name_contains") or [])],
        doubles_only=bool(courts.get("doubles_only", True)),
        indoor_only_months=list(courts.get("indoor_only_months") or []),
        windows=windows,
        durations=[int(d) for d in raw.get("durations", [90, 60])],
        players_needed=int(raw.get("players_needed", 4)),
        summary_weekday=int(weekly.get("weekday", 0)),
        summary_time=parse_hhmm(weekly.get("time", "08:00")),
        summary_days_ahead=int(weekly.get("days_ahead", 7)),
        max_poll_options=min(int(weekly.get("max_poll_options", 10)), 10),
        max_options_per_day=int(weekly.get("max_options_per_day", 2)),
        near_days=int(scan.get("near_days", 2)),
        near_interval_min=int(scan.get("near_interval_min", 15)),
        far_days=int(scan.get("far_days", 7)),
        far_interval_min=int(scan.get("far_interval_min", 60)),
        request_delay_s=float(scan.get("request_delay_s", 2.0)),
        hot_alerts_enabled=bool(hot.get("enabled", True)),
        hot_within_hours=int(hot.get("within_hours", 48)),
        hot_min_hours_ahead=int(hot.get("min_hours_ahead", 3)),
        hot_max_per_day=int(hot.get("max_per_day", 3)),
        quiet_hours=parse_range(raw.get("quiet_hours", "23:00-08:00")),
        reminder_hours_before=int(raw.get("reminder_hours_before", 3)),
        slot_tz=ZoneInfo(raw.get("playtomic_slot_timezone", "UTC")),
        booking_nudge_after_min=int(booking.get("nudge_after_min", 30)),
        booking_handover_after_min=int(booking.get("handover_after_min", 60)),
        booking_stop_before_start_min=int(booking.get("stop_before_start_min", 60)),
        payments_enabled=bool(payments.get("enabled", True)),
        payments_ask_after_min=int(payments.get("ask_after_min", 30)),
        payments_remind_after_hours=int(payments.get("remind_after_hours", 24)),
        releases_enabled=bool(releases.get("enabled", True)),
        releases_max_days_ahead=int(releases.get("max_days_ahead", 21)),
        releases_min_observations=int(releases.get("min_observations", 3)),
        releases_alerts_enabled=bool(releases.get("alerts", True)),
        releases_alert_minutes_before=int(releases.get("alert_minutes_before", 10)),
        releases_max_alerts_per_day=int(releases.get("max_alerts_per_day", 2)),
        releases_alert_clubs=[s.lower() for s in (releases.get("alert_clubs") or [])],
        health_alert_after_min=int(health.get("alert_after_min", 60)),
        health_no_slots_alert_hours=int(health.get("no_slots_alert_hours", 6)),
        weather_enabled=bool(summer.get("weather", True)),
        rain_probability_pct=int(summer.get("rain_probability_pct", 60)),
        rain_check_hours_before=int(summer.get("rain_check_hours_before", 24)),
        bot_token=env.get("TELEGRAM_BOT_TOKEN", ""),
        chat_id=int(chat_id) if chat_id else None,
        admin_chat_id=int(admin_chat_id) if admin_chat_id else None,
        db_path=Path(_env(env, "DB") or DEFAULT_DB),
    )


# ---- settings changed from the chat (/settimes, /set, /pause) -------------
# Stored in the database, applied on top of config.yaml at start-up.
BOOL_OVERRIDES = {
    "alerts": "hot_alerts_enabled",
    "releases": "releases_alerts_enabled",
    "payments": "payments_enabled",
    "weather": "weather_enabled",
    "paused": "paused",
}


def format_windows(windows: list[tuple[time, time]]) -> str:
    return ", ".join(f"{a:%H:%M}-{b:%H:%M}" for a, b in windows) or "off"


def apply_override(settings: Settings, key: str, value) -> None:
    """Apply one stored override. Unknown keys are ignored (they may come from a newer version)."""
    if key in BOOL_OVERRIDES:
        setattr(settings, BOOL_OVERRIDES[key], bool(value))
    elif key.startswith("windows."):
        day = key.split(".", 1)[1]
        if day in WEEKDAYS:
            settings.windows[WEEKDAYS.index(day)] = [parse_range(w) for w in value]
    elif key == "summary":
        settings.summary_weekday = int(value["weekday"])
        settings.summary_time = parse_hhmm(value["time"])


def parse_days(word: str) -> list[int]:
    """'mon', 'mon,wed', 'weekdays', 'weekend', 'all' -> weekday indexes. Raises ValueError."""
    word = word.lower()
    groups = {"weekdays": range(0, 5), "weekend": range(5, 7), "all": range(7), "daily": range(7)}
    if word in groups:
        return list(groups[word])
    days = []
    for part in word.split(","):
        part = part.strip()[:3]
        if part not in WEEKDAYS:
            raise ValueError(part)
        days.append(WEEKDAYS.index(part))
    return days


def parse_ranges(text: str) -> list[str]:
    """'18:00-22:30,9-12' -> ['18:00-22:30', '09:00-12:00']. 'off' -> []. Raises ValueError."""
    if text.lower() in ("off", "none", "-"):
        return []
    result = []
    for part in text.split(","):
        start, end = part.strip().split("-")
        a, b = (parse_hhmm(x if ":" in x else f"{x}:00") for x in (start, end))
        if b <= a:
            raise ValueError(part)
        result.append(f"{a:%H:%M}-{b:%H:%M}")
    return result
