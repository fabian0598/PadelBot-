"""SQLite storage. The database lives in data/ (gitignored): it holds Telegram user ids and names."""

from __future__ import annotations

import functools
import json
import sqlite3
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .models import Club, Court, Slot, SlotOption

HEAT_HOURS = range(7, 24)  # local hours tracked in the heatmap

LEAD_BUCKETS = [(0, 24, "0-1d"), (24, 72, "1-3d"), (72, 10_000, "3d+")]

SCHEMA = """
CREATE TABLE IF NOT EXISTS clubs (
  tenant_id TEXT PRIMARY KEY, name TEXT, address TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS courts (
  resource_id TEXT PRIMARY KEY, tenant_id TEXT, name TEXT, indoor INTEGER, double INTEGER
);
CREATE TABLE IF NOT EXISTS scanned_dates (
  tenant_id TEXT, play_date TEXT, last_scan TEXT, PRIMARY KEY (tenant_id, play_date)
);
CREATE TABLE IF NOT EXISTS current_free (
  tenant_id TEXT, play_date TEXT, resource_id TEXT, start_utc TEXT, duration INTEGER, price TEXT,
  PRIMARY KEY (tenant_id, resource_id, start_utc, duration)
);
CREATE INDEX IF NOT EXISTS current_free_date ON current_free (tenant_id, play_date);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, tenant_id TEXT, resource_id TEXT,
  start_utc TEXT, duration INTEGER, observed_at TEXT, lead_minutes INTEGER
);
CREATE TABLE IF NOT EXISTS heat (
  tenant_id TEXT, weekday INTEGER, hour INTEGER, lead_bucket TEXT,
  samples INTEGER DEFAULT 0, free_samples INTEGER DEFAULT 0, free_courts_sum INTEGER DEFAULT 0,
  PRIMARY KEY (tenant_id, weekday, hour, lead_bucket)
);
CREATE TABLE IF NOT EXISTS players (
  user_id INTEGER PRIMARY KEY, name TEXT, bookings INTEGER DEFAULT 0, last_booked_at TEXT
);
CREATE TABLE IF NOT EXISTS polls (
  poll_id TEXT PRIMARY KEY, message_id INTEGER, kind TEXT, created_at TEXT, closed INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS poll_options (
  poll_id TEXT, idx INTEGER, tenant_id TEXT, club_name TEXT, start_utc TEXT, duration INTEGER,
  courts_free INTEGER, price TEXT, PRIMARY KEY (poll_id, idx)
);
CREATE TABLE IF NOT EXISTS votes (
  poll_id TEXT, user_id INTEGER, idx INTEGER, voted_at TEXT, PRIMARY KEY (poll_id, user_id, idx)
);
CREATE TABLE IF NOT EXISTS offers (
  id INTEGER PRIMARY KEY AUTOINCREMENT, poll_id TEXT, idx INTEGER, tenant_id TEXT, club_name TEXT,
  start_utc TEXT, duration INTEGER, players TEXT, booker_id INTEGER, status TEXT, message_id INTEGER,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS alerts (
  tenant_id TEXT, start_utc TEXT, duration INTEGER, sent_at TEXT, PRIMARY KEY (tenant_id, start_utc, duration)
);
CREATE TABLE IF NOT EXISTS payments (
  offer_id INTEGER, user_id INTEGER, paid_at TEXT, PRIMARY KEY (offer_id, user_id)
);
CREATE TABLE IF NOT EXISTS horizons (
  tenant_id TEXT PRIMARY KEY, horizon_date TEXT, checked_at TEXT, full_probe_at TEXT
);
CREATE TABLE IF NOT EXISTS releases (
  tenant_id TEXT, play_date TEXT, observed_at TEXT, prev_check TEXT, PRIMARY KEY (tenant_id, play_date)
);
CREATE TABLE IF NOT EXISTS release_alerts (
  tenant_id TEXT, play_date TEXT, sent_at TEXT, PRIMARY KEY (tenant_id, play_date)
);
CREATE TABLE IF NOT EXISTS settings_overrides (
  key TEXT PRIMARY KEY, value TEXT
);
"""

# Columns added after the first release. Added with ALTER TABLE when missing.
FEATURE_COLUMNS = {
    "poll_options": [("indoor_free", "INTEGER")],
    "offers": [
        ("price", "TEXT"), ("indoor_free", "INTEGER"),
        ("assigned_at", "TEXT"), ("nudged_at", "TEXT"), ("tried", "TEXT"), ("open_to_all", "INTEGER DEFAULT 0"),
        ("dropped", "TEXT"), ("join_msg_id", "INTEGER"), ("booked_at", "TEXT"),
        ("pay_msg_id", "INTEGER"), ("pay_asked_at", "TEXT"), ("pay_reminded_at", "TEXT"),
        ("pay_closed", "INTEGER DEFAULT 0"), ("rain_checked", "INTEGER DEFAULT 0"),
    ],
}


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def from_iso(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def lead_bucket(hours: float) -> str:
    for low, high, name in LEAD_BUCKETS:
        if low <= hours < high:
            return name
    return LEAD_BUCKETS[-1][2]


def _locked(cls):
    """Serialise every public method: the bot uses the store from the event loop and worker threads."""
    for name, fn in list(vars(cls).items()):
        if callable(fn) and not name.startswith("_"):
            def wrap(f):
                @functools.wraps(f)
                def inner(self, *a, **kw):
                    with self._lock:
                        return f(self, *a, **kw)
                return inner
            setattr(cls, name, wrap(fn))
    return cls


@_locked
class Store:
    def __init__(self, path: str | Path, local_tz: ZoneInfo):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self._migrate_feature_columns()
        self.tz = local_tz
        self._lock = threading.RLock()

    def _migrate_feature_columns(self) -> None:
        added = set()
        with self.db:
            for table, cols in FEATURE_COLUMNS.items():
                have = {r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")}
                for name, decl in cols:
                    if name not in have:
                        self.db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
                        added.add(f"{table}.{name}")
            # Offers from before the deadline and payment features: start them fresh instead of nudging,
            # handing over and asking for money right after the upgrade.
            now = iso(datetime.now(timezone.utc))
            if "offers.assigned_at" in added:
                self.db.execute("UPDATE offers SET assigned_at=? WHERE status='pending'", (now,))
            if "offers.tried" in added:
                self.db.execute("UPDATE offers SET tried='[' || booker_id || ']' WHERE booker_id IS NOT NULL")
            if "offers.pay_asked_at" in added:
                self.db.execute("UPDATE offers SET pay_asked_at=?, pay_closed=1 WHERE start_utc < ?", (now, now))

    # ---- clubs -------------------------------------------------------------
    def upsert_club(self, club: Club, now: datetime) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO clubs VALUES (?,?,?,?) ON CONFLICT(tenant_id) DO UPDATE SET "
                "name=excluded.name, address=excluded.address, updated_at=excluded.updated_at",
                (club.tenant_id, club.name, club.address, iso(now)),
            )
            self.db.execute("DELETE FROM courts WHERE tenant_id=?", (club.tenant_id,))
            self.db.executemany(
                "INSERT OR REPLACE INTO courts VALUES (?,?,?,?,?)",
                [(c.resource_id, club.tenant_id, c.name, int(c.indoor), int(c.double)) for c in club.courts],
            )

    def delete_clubs_except(self, keep: set[str]) -> list[str]:
        """Forget clubs that are no longer wanted. Heatmap history (heat, events) is kept."""
        gone = [r["tenant_id"] for r in self.db.execute("SELECT tenant_id FROM clubs")
                if r["tenant_id"] not in keep]
        with self.db:
            for table in ("clubs", "courts", "current_free", "scanned_dates"):
                self.db.executemany(f"DELETE FROM {table} WHERE tenant_id=?", [(t,) for t in gone])
        return gone

    def clubs(self) -> list[Club]:
        clubs = []
        for row in self.db.execute("SELECT * FROM clubs ORDER BY name"):
            courts = [
                Court(r["resource_id"], r["name"], bool(r["indoor"]), bool(r["double"]))
                for r in self.db.execute("SELECT * FROM courts WHERE tenant_id=? ORDER BY name", (row["tenant_id"],))
            ]
            clubs.append(Club(row["tenant_id"], row["name"], row["address"] or "", courts))
        return clubs

    def club_names(self) -> dict[str, str]:
        return {r["tenant_id"]: r["name"] for r in self.db.execute("SELECT tenant_id, name FROM clubs")}

    # ---- scans -------------------------------------------------------------
    def record_scan(self, tenant_id: str, play_date: date, slots: list[Slot], now: datetime,
                    heat: bool = True) -> tuple[list[Slot], list[Slot]]:
        """Store the free slots seen for one club and day.

        Returns (opened, taken) compared with the previous scan of the same club and day.
        Only slots that start in the future count. The first scan of a day returns nothing.
        """
        day = play_date.isoformat()
        slots = [s for s in slots if s.start > now]
        current = {(s.resource_id, iso(s.start), s.duration): s for s in slots}

        had_scan = self.db.execute(
            "SELECT 1 FROM scanned_dates WHERE tenant_id=? AND play_date=?", (tenant_id, day)
        ).fetchone() is not None
        previous = {
            (r["resource_id"], r["start_utc"], r["duration"]): Slot(
                tenant_id, r["resource_id"], from_iso(r["start_utc"]), r["duration"], r["price"] or "")
            for r in self.db.execute(
                "SELECT * FROM current_free WHERE tenant_id=? AND play_date=?", (tenant_id, day))
        }
        previous = {k: s for k, s in previous.items() if s.start > now}

        opened = [current[k] for k in current.keys() - previous.keys()] if had_scan else []
        taken = [previous[k] for k in previous.keys() - current.keys()] if had_scan else []

        with self.db:
            for kind, items in (("opened", opened), ("taken", taken)):
                self.db.executemany(
                    "INSERT INTO events (kind, tenant_id, resource_id, start_utc, duration, observed_at, lead_minutes)"
                    " VALUES (?,?,?,?,?,?,?)",
                    [(kind, tenant_id, s.resource_id, iso(s.start), s.duration, iso(now),
                      int((s.start - now).total_seconds() // 60)) for s in items],
                )
            self.db.execute("DELETE FROM current_free WHERE tenant_id=? AND play_date=?", (tenant_id, day))
            self.db.executemany(
                "INSERT OR REPLACE INTO current_free VALUES (?,?,?,?,?,?)",
                [(tenant_id, day, s.resource_id, iso(s.start), s.duration, s.price) for s in slots],
            )
            self.db.execute(
                "INSERT INTO scanned_dates VALUES (?,?,?) ON CONFLICT(tenant_id, play_date) "
                "DO UPDATE SET last_scan=excluded.last_scan",
                (tenant_id, day, iso(now)),
            )
            if heat:  # extra checks (rechecks before booking) would skew the heatmap
                self._add_heat(tenant_id, play_date, slots, now)
        return sorted(opened, key=lambda s: s.start), sorted(taken, key=lambda s: s.start)

    def _add_heat(self, tenant_id: str, play_date: date, slots: list[Slot], now: datetime) -> None:
        courts_by_hour: dict[int, set[str]] = {}
        for s in slots:
            courts_by_hour.setdefault(s.start.astimezone(self.tz).hour, set()).add(s.resource_id)
        weekday = play_date.weekday()
        rows = []
        for hour in HEAT_HOURS:
            hour_start = datetime(play_date.year, play_date.month, play_date.day, hour, tzinfo=self.tz)
            if hour_start <= now:
                continue
            free = len(courts_by_hour.get(hour, ()))
            bucket = lead_bucket((hour_start - now).total_seconds() / 3600)
            rows.append((tenant_id, weekday, hour, bucket, 1 if free else 0, free))
        self.db.executemany(
            "INSERT INTO heat (tenant_id, weekday, hour, lead_bucket, samples, free_samples, free_courts_sum) "
            "VALUES (?,?,?,?,1,?,?) ON CONFLICT(tenant_id, weekday, hour, lead_bucket) DO UPDATE SET "
            "samples=samples+1, free_samples=free_samples+excluded.free_samples, "
            "free_courts_sum=free_courts_sum+excluded.free_courts_sum",
            rows,
        )

    def free_slots(self, start: datetime, end: datetime, tenant_id: str | None = None,
                   fresh_since: datetime | None = None) -> list[Slot]:
        """Free slots seen in the last scan. With fresh_since, only club days scanned since then."""
        sql = ("SELECT f.* FROM current_free f JOIN scanned_dates d "
               "ON d.tenant_id = f.tenant_id AND d.play_date = f.play_date "
               "WHERE f.start_utc >= ? AND f.start_utc < ?")
        args: list = [iso(start), iso(end)]
        if tenant_id:
            sql += " AND f.tenant_id = ?"
            args.append(tenant_id)
        if fresh_since:
            sql += " AND d.last_scan >= ?"
            args.append(iso(fresh_since))
        return [
            Slot(r["tenant_id"], r["resource_id"], from_iso(r["start_utc"]), r["duration"], r["price"] or "")
            for r in self.db.execute(sql + " ORDER BY f.start_utc", args)
        ]

    def club_last_scans(self) -> dict[str, datetime]:
        """Latest successful scan per club."""
        return {r["tenant_id"]: from_iso(r["m"]) for r in self.db.execute(
            "SELECT tenant_id, MAX(last_scan) AS m FROM scanned_dates GROUP BY tenant_id")}

    def last_scan(self) -> datetime | None:
        row = self.db.execute("SELECT MAX(last_scan) AS m FROM scanned_dates").fetchone()
        return from_iso(row["m"]) if row and row["m"] else None

    # ---- heatmap data ------------------------------------------------------
    def heat(self, tenant_id: str | None = None, buckets: list[str] | None = None) -> list[sqlite3.Row]:
        sql = ("SELECT weekday, hour, SUM(samples) AS samples, SUM(free_samples) AS free_samples, "
               "SUM(free_courts_sum) AS free_courts_sum FROM heat WHERE 1=1")
        args: list = []
        if tenant_id:
            sql += " AND tenant_id=?"
            args.append(tenant_id)
        if buckets:
            sql += f" AND lead_bucket IN ({','.join('?' * len(buckets))})"
            args.extend(buckets)
        return list(self.db.execute(sql + " GROUP BY weekday, hour", args))

    def events(self, kind: str, tenant_id: str | None = None) -> list[sqlite3.Row]:
        sql = "SELECT * FROM events WHERE kind=?"
        args: list = [kind]
        if tenant_id:
            sql += " AND tenant_id=?"
            args.append(tenant_id)
        return list(self.db.execute(sql, args))

    # ---- players -----------------------------------------------------------
    def upsert_player(self, user_id: int, name: str) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO players (user_id, name) VALUES (?,?) ON CONFLICT(user_id) DO UPDATE SET name=excluded.name",
                (user_id, name),
            )

    def players(self) -> dict[int, sqlite3.Row]:
        return {r["user_id"]: r for r in self.db.execute("SELECT * FROM players")}

    def player_name(self, user_id: int) -> str:
        row = self.db.execute("SELECT name FROM players WHERE user_id=?", (user_id,)).fetchone()
        return row["name"] if row else str(user_id)

    def record_booking(self, user_id: int, now: datetime) -> None:
        with self.db:
            self.db.execute(
                "UPDATE players SET bookings=bookings+1, last_booked_at=? WHERE user_id=?", (iso(now), user_id))

    # ---- polls and votes ---------------------------------------------------
    def save_poll(self, poll_id: str, message_id: int, kind: str, options: list[SlotOption | None],
                  now: datetime) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO polls VALUES (?,?,?,?,0)", (poll_id, message_id, kind, iso(now)))
            self.db.executemany(
                "INSERT OR REPLACE INTO poll_options (poll_id, idx, tenant_id, club_name, start_utc, duration,"
                " courts_free, price, indoor_free) VALUES (?,?,?,?,?,?,?,?,?)",
                [(poll_id, i, o.tenant_id, o.club_name, iso(o.start), o.duration, o.courts_free, o.price,
                  o.indoor_free) for i, o in enumerate(options) if o is not None],
            )

    def poll(self, poll_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM polls WHERE poll_id=?", (poll_id,)).fetchone()

    def open_polls(self) -> list[sqlite3.Row]:
        """Open polls with the start of their last option."""
        return list(self.db.execute(
            "SELECT p.*, MAX(o.start_utc) AS last_start FROM polls p JOIN poll_options o ON o.poll_id = p.poll_id "
            "WHERE p.closed = 0 GROUP BY p.poll_id"))

    def close_poll(self, poll_id: str) -> None:
        with self.db:
            self.db.execute("UPDATE polls SET closed=1 WHERE poll_id=?", (poll_id,))

    def poll_option(self, poll_id: str, idx: int) -> SlotOption | None:
        r = self.db.execute("SELECT * FROM poll_options WHERE poll_id=? AND idx=?", (poll_id, idx)).fetchone()
        if not r:
            return None
        return SlotOption(r["tenant_id"], r["club_name"], from_iso(r["start_utc"]), r["duration"],
                          r["courts_free"], r["price"] or "", r["indoor_free"])

    def set_votes(self, poll_id: str, user_id: int, option_ids: list[int], now: datetime) -> None:
        """Replace a user's votes, keeping the original time for options they already had."""
        with self.db:
            placeholders = ",".join("?" * len(option_ids)) or "NULL"
            self.db.execute(
                f"DELETE FROM votes WHERE poll_id=? AND user_id=? AND idx NOT IN ({placeholders})",
                [poll_id, user_id, *option_ids],
            )
            self.db.executemany(
                "INSERT OR IGNORE INTO votes VALUES (?,?,?,?)",
                [(poll_id, user_id, i, iso(now)) for i in option_ids],
            )

    def voters(self, poll_id: str, idx: int) -> list[int]:
        return [r["user_id"] for r in self.db.execute(
            "SELECT user_id FROM votes WHERE poll_id=? AND idx=? ORDER BY voted_at, rowid", (poll_id, idx))]

    # ---- offers ------------------------------------------------------------
    def create_offer(self, poll_id: str, idx: int, option: SlotOption, players: list[int], booker_id: int,
                     now: datetime) -> int:
        with self.db:
            cur = self.db.execute(
                "INSERT INTO offers (poll_id, idx, tenant_id, club_name, start_utc, duration, players, booker_id,"
                " status, created_at, price, indoor_free, assigned_at, tried, dropped)"
                " VALUES (?,?,?,?,?,?,?,?, 'pending', ?,?,?,?,?, '[]')",
                (poll_id, idx, option.tenant_id, option.club_name, iso(option.start), option.duration,
                 json.dumps(players), booker_id, iso(now), option.price, option.indoor_free, iso(now),
                 json.dumps([booker_id])),
            )
            return int(cur.lastrowid)

    def offers_for_option(self, poll_id: str, idx: int) -> list[sqlite3.Row]:
        return list(self.db.execute("SELECT * FROM offers WHERE poll_id=? AND idx=? ORDER BY id", (poll_id, idx)))

    def pending_offers_for_slot(self, tenant_id: str, start: datetime, duration: int,
                                exclude_id: int | None = None) -> int:
        """Offers for this club, start and duration that are waiting for someone to book (any poll)."""
        return self.db.execute(
            "SELECT COUNT(*) AS n FROM offers WHERE status='pending' AND tenant_id=? AND start_utc=? AND duration=?"
            " AND id IS NOT ?", (tenant_id, iso(start), duration, exclude_id)).fetchone()["n"]

    def offer(self, offer_id: int) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM offers WHERE id=?", (offer_id,)).fetchone()

    def update_offer(self, offer_id: int, **fields) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.db:
            self.db.execute(f"UPDATE offers SET {cols} WHERE id=?", [*fields.values(), offer_id])

    def update_pending_offer(self, offer_id: int, **fields) -> bool:
        """Like update_offer, but only while the offer is still pending. False if it changed meanwhile
        (someone tapped ✅ or ❌ while a background job was working on it)."""
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.db:
            cur = self.db.execute(f"UPDATE offers SET {cols} WHERE id=? AND status='pending'",
                                  [*fields.values(), offer_id])
        return cur.rowcount > 0

    def booked_offers_after(self, now: datetime) -> list[sqlite3.Row]:
        return list(self.db.execute(
            "SELECT * FROM offers WHERE status='booked' AND start_utc > ? ORDER BY start_utc", (iso(now),)))

    def pending_offers(self) -> list[sqlite3.Row]:
        return list(self.db.execute("SELECT * FROM offers WHERE status='pending' ORDER BY id"))

    def offers_to_ask_payment(self, now: datetime, ask_after_min: int, max_age_days: int = 7) -> list[sqlite3.Row]:
        """Booked games that ended a while ago (but not too long ago) and were not asked about payment yet."""
        rows = self.db.execute(
            "SELECT * FROM offers WHERE status='booked' AND pay_asked_at IS NULL AND start_utc > ? AND start_utc < ?",
            (iso(now - timedelta(days=max_age_days)), iso(now)))
        return [r for r in rows
                if from_iso(r["start_utc"]) + timedelta(minutes=r["duration"] + ask_after_min) <= now]

    def offers_open_payment(self) -> list[sqlite3.Row]:
        return list(self.db.execute(
            "SELECT * FROM offers WHERE pay_asked_at IS NOT NULL AND pay_closed=0 ORDER BY start_utc"))

    def set_paid(self, offer_id: int, user_id: int, now: datetime) -> None:
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO payments VALUES (?,?,?)", (offer_id, user_id, iso(now)))

    def paid_users(self, offer_id: int) -> set[int]:
        return {r["user_id"] for r in self.db.execute("SELECT user_id FROM payments WHERE offer_id=?", (offer_id,))}

    def booked_offers_between(self, start: datetime, end: datetime) -> list[sqlite3.Row]:
        return list(self.db.execute(
            "SELECT * FROM offers WHERE status='booked' AND start_utc >= ? AND start_utc < ? ORDER BY start_utc",
            (iso(start), iso(end))))

    # ---- release times (beta) -----------------------------------------------
    def horizon(self, tenant_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM horizons WHERE tenant_id=?", (tenant_id,)).fetchone()

    def set_horizon(self, tenant_id: str, horizon: date | None, now: datetime, full_probe: bool = False) -> None:
        value = horizon.isoformat() if horizon else None
        with self.db:
            if full_probe:
                self.db.execute(
                    "INSERT INTO horizons VALUES (?,?,?,?) ON CONFLICT(tenant_id) DO UPDATE SET "
                    "horizon_date=excluded.horizon_date, checked_at=excluded.checked_at, "
                    "full_probe_at=excluded.full_probe_at", (tenant_id, value, iso(now), iso(now)))
            else:
                self.db.execute("UPDATE horizons SET horizon_date=?, checked_at=? WHERE tenant_id=?",
                                (value, iso(now), tenant_id))

    def record_release(self, tenant_id: str, play_date: date, observed: datetime, prev_check: datetime) -> None:
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO releases VALUES (?,?,?,?)",
                            (tenant_id, play_date.isoformat(), iso(observed), iso(prev_check)))

    def releases(self, tenant_id: str | None = None) -> list[sqlite3.Row]:
        if tenant_id:
            return list(self.db.execute("SELECT * FROM releases WHERE tenant_id=? ORDER BY play_date", (tenant_id,)))
        return list(self.db.execute("SELECT * FROM releases ORDER BY tenant_id, play_date"))

    def release_alert_sent(self, tenant_id: str, play_date: date) -> bool:
        return self.db.execute("SELECT 1 FROM release_alerts WHERE tenant_id=? AND play_date=?",
                               (tenant_id, play_date.isoformat())).fetchone() is not None

    def mark_release_alert(self, tenant_id: str, play_date: date, now: datetime) -> None:
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO release_alerts VALUES (?,?,?)",
                            (tenant_id, play_date.isoformat(), iso(now)))

    def release_alert_messages_since(self, since: datetime) -> int:
        """Number of distinct heads-up messages (one message can cover several clubs)."""
        return self.db.execute("SELECT COUNT(DISTINCT sent_at) AS n FROM release_alerts WHERE sent_at >= ?",
                               (iso(since),)).fetchone()["n"]

    # ---- settings changed from the chat -------------------------------------
    def overrides(self) -> dict:
        return {r["key"]: json.loads(r["value"]) for r in self.db.execute("SELECT * FROM settings_overrides")}

    def set_override(self, key: str, value) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings_overrides VALUES (?,?)", (key, json.dumps(value)))

    def clear_overrides(self) -> None:
        with self.db:
            self.db.execute("DELETE FROM settings_overrides")

    # ---- hot alerts --------------------------------------------------------
    def was_alerted(self, tenant_id: str, start: datetime, duration: int) -> bool:
        return self.db.execute(
            "SELECT 1 FROM alerts WHERE tenant_id=? AND start_utc=? AND duration=?",
            (tenant_id, iso(start), duration)).fetchone() is not None

    def mark_alerted(self, tenant_id: str, start: datetime, duration: int, now: datetime) -> None:
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO alerts VALUES (?,?,?,?)", (tenant_id, iso(start), duration, iso(now)))

    def alerts_since(self, since: datetime) -> int:
        return self.db.execute("SELECT COUNT(*) AS n FROM alerts WHERE sent_at >= ?", (iso(since),)).fetchone()["n"]

    def stats(self) -> dict:
        q = lambda sql: self.db.execute(sql).fetchone()[0]  # noqa: E731
        return {
            "clubs": q("SELECT COUNT(*) FROM clubs"),
            "scans": q("SELECT COALESCE(SUM(samples),0) FROM heat") ,
            "opened": q("SELECT COUNT(*) FROM events WHERE kind='opened'"),
            "taken": q("SELECT COUNT(*) FROM events WHERE kind='taken'"),
            "first_event": q("SELECT MIN(observed_at) FROM events"),
        }


def add_days(d: date, n: int) -> date:
    return d + timedelta(days=n)
