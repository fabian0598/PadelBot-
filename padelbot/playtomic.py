"""Read-only client for Playtomic's public availability data.

Playtomic has no official API for players. This uses the same public, unauthenticated
endpoints the Playtomic web app reads. They are undocumented and can change, so all
parsing is kept here and covered by tests with recorded responses.

Checked against other open-source Playtomic readers (Dec 2026): /v1/availability takes
sport_id, tenant_id, start_min and start_max (at most one day apart), and returns start_date and
start_time in UTC. Club pages open at app.playtomic.io/tenant/<tenant_id>.

House rules: read only, only the configured clubs, a pause between requests, an honest
user agent, no proxies or tricks.
"""

from __future__ import annotations

import logging
import threading
import time as _time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from .models import Club, Court, Slot

log = logging.getLogger(__name__)

BASE_URL = "https://api.playtomic.io/v1"
USER_AGENT = "PadelBot/0.1 (private friends group bot; low volume)"


def parse_club(data: dict) -> Club:
    address = data.get("address") or {}
    addr = ", ".join(p for p in [address.get("street"), address.get("postal_code"), address.get("city")] if p)
    courts = []
    for res in data.get("resources") or []:
        if (res.get("sport_id") or "PADEL").upper() != "PADEL":
            continue
        props = res.get("properties") or {}
        courts.append(
            Court(
                resource_id=res["resource_id"],
                name=res.get("name", ""),
                indoor=(props.get("resource_type") or "").lower() == "indoor",
                double=(props.get("resource_size") or "double").lower() == "double",
            )
        )
    return Club(tenant_id=data["tenant_id"], name=data.get("tenant_name") or data.get("name", ""), address=addr, courts=courts)


def parse_availability(data: list, slot_tz: ZoneInfo, tenant_id: str) -> list[Slot]:
    slots = []
    for entry in data or []:
        resource_id = entry.get("resource_id")
        day = entry.get("start_date")
        if not resource_id or not day:
            continue
        for s in entry.get("slots") or []:
            start_naive = datetime.fromisoformat(f"{day}T{s['start_time']}")
            slots.append(
                Slot(
                    tenant_id=tenant_id,
                    resource_id=resource_id,
                    start=start_naive.replace(tzinfo=slot_tz),
                    duration=int(s.get("duration", 60)),
                    price=str(s.get("price", "")),
                )
            )
    return slots


def price_value(price: str) -> float | None:
    """'36 EUR' -> 36.0"""
    try:
        return float(price.split()[0].replace(",", "."))
    except (ValueError, IndexError, AttributeError):
        return None


class PlaytomicClient:
    def __init__(self, slot_tz: ZoneInfo, local_tz: ZoneInfo, request_delay_s: float = 2.0,
                 http: httpx.Client | None = None):
        self.slot_tz = slot_tz
        self.local_tz = local_tz
        self.request_delay_s = request_delay_s
        self.http = http or httpx.Client(base_url=BASE_URL, timeout=20, headers={"User-Agent": USER_AGENT})
        self._last_request = 0.0
        # Scans and rechecks run in worker threads: keep requests one at a time and spaced out.
        self._lock = threading.Lock()

    def _get(self, path: str, params: dict | None = None):
        with self._lock:
            wait = self.request_delay_s - (_time.monotonic() - self._last_request)
            if wait > 0:
                _time.sleep(wait)
            try:
                resp = self.http.get(path, params=params)
            finally:
                self._last_request = _time.monotonic()
        resp.raise_for_status()
        return resp.json()

    def search_clubs(self, lat: float, lon: float, radius_m: int) -> list[Club]:
        data = self._get("/tenants", {
            "coordinate": f"{lat},{lon}",
            "sport_id": "PADEL",
            "radius": radius_m,
            "playtomic_status": "ACTIVE",
            "size": 100,
        })
        return [parse_club(t) for t in data]

    def get_club(self, tenant_id: str) -> Club:
        return parse_club(self._get(f"/tenants/{tenant_id}"))

    def availability(self, tenant_id: str, day: date) -> list[Slot]:
        """Free slots whose local start falls on `day`."""
        local_start = datetime(day.year, day.month, day.day, tzinfo=self.local_tz)
        start_min = local_start.astimezone(self.slot_tz)
        start_max = (local_start + timedelta(days=1) - timedelta(seconds=1)).astimezone(self.slot_tz)
        data = self._get("/availability", {
            "sport_id": "PADEL",
            "tenant_id": tenant_id,
            "start_min": start_min.strftime("%Y-%m-%dT%H:%M:%S"),
            "start_max": start_max.strftime("%Y-%m-%dT%H:%M:%S"),
        })
        slots = parse_availability(data, self.slot_tz, tenant_id)
        return [s for s in slots if s.start.astimezone(self.local_tz).date() == day]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
