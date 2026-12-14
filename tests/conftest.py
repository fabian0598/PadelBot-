import json
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from padelbot.config import load_settings
from padelbot.playtomic import parse_availability, parse_club
from padelbot.service import PadelService
from padelbot.store import Store

FIX = Path(__file__).parent / "fixtures"
BERLIN = ZoneInfo("Europe/Berlin")
UTC = timezone.utc


def load(name):
    return json.loads((FIX / name).read_text())


class FakeClient:
    """Stands in for PlaytomicClient; returns fixture data, mutable per test."""

    def __init__(self):
        self.club = parse_club(load("tenant.json"))
        self.raw = load("availability.json")
        self.calls = 0

    def search_clubs(self, lat, lon, radius):
        return [self.club]

    def get_club(self, tenant_id):
        return self.club

    def availability(self, tenant_id, day):
        self.calls += 1
        slots = parse_availability(self.raw, ZoneInfo("UTC"), tenant_id)
        return [s for s in slots if s.start.astimezone(BERLIN).date() == day]


@pytest.fixture
def settings():
    return load_settings(Path(__file__).parent.parent / "config.yaml", env={})


@pytest.fixture
def store():
    return Store(":memory:", BERLIN)


@pytest.fixture
def client():
    return FakeClient()


@pytest.fixture
def pot(settings, store, client):
    p = PadelService(settings, store, client)
    p.refresh_clubs(datetime(2026, 12, 14, 8, tzinfo=UTC))
    return p
