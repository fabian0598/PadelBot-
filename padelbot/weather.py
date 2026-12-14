"""Rain forecast for outdoor courts (summer mode, beta). Uses Open-Meteo: free, no key, no sign-up."""

from __future__ import annotations

import logging
import time as _time
from datetime import datetime, timedelta, timezone

import httpx

log = logging.getLogger(__name__)

URL = "https://api.open-meteo.com/v1/forecast"


def parse_forecast(data: dict) -> dict[datetime, int]:
    """Open-Meteo hourly response (timezone=UTC) -> {hour start (UTC): rain probability in %}."""
    hourly = data.get("hourly") or {}
    result = {}
    for t, p in zip(hourly.get("time") or [], hourly.get("precipitation_probability") or []):
        if p is None:
            continue
        result[datetime.fromisoformat(t).replace(tzinfo=timezone.utc)] = int(p)
    return result


def rain_chance(forecast: dict[datetime, int], start: datetime, end: datetime) -> int | None:
    """Highest rain probability for the hours the game touches. None if the forecast does not cover it."""
    hour = start.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    values = []
    while hour < end:
        if hour in forecast:
            values.append(forecast[hour])
        hour += timedelta(hours=1)
    return max(values) if values else None


class WeatherClient:
    def __init__(self, latitude: float, longitude: float, http: httpx.Client | None = None,
                 max_age_s: int = 3600, retry_after_s: int = 600):
        self.latitude = latitude
        self.longitude = longitude
        self.http = http or httpx.Client(timeout=20, headers={"User-Agent": "PadelBot/0.1"})
        self.max_age_s = max_age_s
        self.retry_after_s = retry_after_s
        self._forecast: dict[datetime, int] = {}
        self._fetched = float("-inf")
        self._failed = float("-inf")

    @property
    def cached(self) -> dict[datetime, int]:
        return self._forecast

    def forecast(self) -> dict[datetime, int]:
        """Hourly forecast for 16 days, cached for an hour. Returns the old one (or nothing) on errors.

        After a failed request it waits `retry_after_s` before trying again, so an outage at Open-Meteo
        costs one timeout every few minutes, not one per lookup."""
        now = _time.monotonic()
        if self._forecast and now - self._fetched < self.max_age_s:
            return self._forecast
        if now - self._failed < self.retry_after_s:
            return self._forecast
        try:
            resp = self.http.get(URL, params={
                "latitude": self.latitude, "longitude": self.longitude,
                "hourly": "precipitation_probability", "timezone": "UTC", "forecast_days": 16,
            })
            resp.raise_for_status()
            self._forecast = parse_forecast(resp.json())
            self._fetched = _time.monotonic()
        except (httpx.HTTPError, ValueError) as exc:
            self._failed = _time.monotonic()
            log.warning("Weather forecast failed: %s", exc)
        return self._forecast
