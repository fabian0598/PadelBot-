from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta


@dataclass(frozen=True)
class Court:
    resource_id: str
    name: str
    indoor: bool
    double: bool


@dataclass
class Club:
    tenant_id: str
    name: str
    address: str = ""
    courts: list[Court] = field(default_factory=list)

    @property
    def indoor_doubles(self) -> int:
        return sum(1 for c in self.courts if c.indoor and c.double)

    @property
    def booking_url(self) -> str:
        return f"https://app.playtomic.io/tenant/{self.tenant_id}"


@dataclass(frozen=True)
class Slot:
    """One free court for one start time and duration. `start` is timezone-aware."""

    tenant_id: str
    resource_id: str
    start: datetime
    duration: int
    price: str = ""

    @property
    def end(self) -> datetime:
        return self.start + timedelta(minutes=self.duration)


@dataclass(frozen=True)
class SlotOption:
    """Free courts at one club for one start time and duration (what the group votes on)."""

    tenant_id: str
    club_name: str
    start: datetime
    duration: int
    courts_free: int
    price: str = ""
    # How many of the free courts are indoor. None = unknown.
    indoor_free: int | None = None

    @property
    def end(self) -> datetime:
        return self.start + timedelta(minutes=self.duration)

    @property
    def outdoor_only(self) -> bool:
        return self.indoor_free == 0
