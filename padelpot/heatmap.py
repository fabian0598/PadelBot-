"""Heatmaps of when courts are free and when slots open up, built from the bot's own scans."""

from __future__ import annotations

import io
from collections import Counter
from zoneinfo import ZoneInfo

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

from .planner import DAY_NAMES  # noqa: E402
from .store import HEAT_HOURS, Store, from_iso  # noqa: E402

HOURS = list(HEAT_HOURS)
LEAD_BINS = [(0, 3, "<3h"), (3, 12, "3-12h"), (12, 24, "12-24h"), (24, 48, "1-2d"),
             (48, 96, "2-4d"), (96, 168, "4-7d"), (168, 10_000, "7d+")]


def availability_matrix(store: Store, tenant_id: str | None = None, buckets: list[str] | None = None):
    """7 x hours matrix: share of checks where at least one court was free. None = no data."""
    m: list[list[float | None]] = [[None] * len(HOURS) for _ in range(7)]
    samples = 0
    for r in store.heat(tenant_id, buckets):
        if r["hour"] in HEAT_HOURS and r["samples"]:
            m[r["weekday"]][HOURS.index(r["hour"])] = r["free_samples"] / r["samples"]
            samples += r["samples"]
    return m, samples


def openings_data(store: Store, tz: ZoneInfo, tenant_id: str | None = None):
    """Counts of slots that opened up, by weekday x start hour, by lead time and by hour seen."""
    grid = [[0] * len(HOURS) for _ in range(7)]
    lead = Counter()
    seen_hour = Counter()
    events = store.events("opened", tenant_id)
    for e in events:
        start = from_iso(e["start_utc"]).astimezone(tz)
        if start.hour in HEAT_HOURS:
            grid[start.weekday()][HOURS.index(start.hour)] += 1
        hours = e["lead_minutes"] / 60
        for low, high, name in LEAD_BINS:
            if low <= hours < high:
                lead[name] += 1
                break
        seen_hour[from_iso(e["observed_at"]).astimezone(tz).hour] += 1
    return grid, lead, seen_hour, len(events)


def _png(fig) -> bytes:
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=130, bbox_inches="tight")
    plt.close(fig)
    return buf.getvalue()


def render_availability(matrix, title: str) -> bytes:
    fig, ax = plt.subplots(figsize=(10, 3.6))
    data = [[(v if v is not None else float("nan")) for v in row] for row in matrix]
    cmap = matplotlib.colormaps["RdYlGn"].with_extremes(bad="#e6e6e6")
    im = ax.imshow(data, aspect="auto", cmap=cmap, vmin=0, vmax=1)
    ax.set_yticks(range(7), DAY_NAMES)
    ax.set_xticks(range(len(HOURS)), [f"{h}" for h in HOURS])
    ax.set_xlabel("Start hour")
    ax.set_title(title)
    for y, row in enumerate(matrix):
        for x, v in enumerate(row):
            if v is not None:
                ax.text(x, y, f"{v * 100:.0f}", ha="center", va="center", fontsize=7)
    fig.colorbar(im, ax=ax, label="Share of checks with a free court", format=lambda v, _: f"{v * 100:.0f}%")
    return _png(fig)


def render_openings(grid, lead: Counter, seen_hour: Counter, title: str) -> bytes:
    fig = plt.figure(figsize=(10, 6.4))
    gs = fig.add_gridspec(2, 2, height_ratios=[1.2, 1])
    ax = fig.add_subplot(gs[0, :])
    im = ax.imshow(grid, aspect="auto", cmap="Blues")
    ax.set_yticks(range(7), DAY_NAMES)
    ax.set_xticks(range(len(HOURS)), [f"{h}" for h in HOURS])
    ax.set_xlabel("Start hour of the slot that opened up")
    ax.set_title(title)
    for y, row in enumerate(grid):
        for x, v in enumerate(row):
            if v:
                ax.text(x, y, str(v), ha="center", va="center", fontsize=7)
    fig.colorbar(im, ax=ax, label="Slots opened")

    ax2 = fig.add_subplot(gs[1, 0])
    names = [n for _, _, n in LEAD_BINS]
    ax2.bar(names, [lead.get(n, 0) for n in names], color="#3b6ea5")
    ax2.set_title("How long before play it opened")
    ax2.tick_params(axis="x", labelsize=8)

    ax3 = fig.add_subplot(gs[1, 1])
    ax3.bar(range(24), [seen_hour.get(h, 0) for h in range(24)], color="#5a9e6f")
    ax3.set_title("Time of day it was spotted")
    ax3.set_xticks(range(0, 24, 3))
    fig.tight_layout()
    return _png(fig)


def availability_caption(matrix, samples: int, windows: dict | None = None) -> str:
    if not samples:
        return "No data yet. The heatmap fills up as the bot scans (give it a few days)."
    cells = [(v, d, HOURS[h]) for d, row in enumerate(matrix) for h, v in enumerate(row) if v is not None]
    if windows:
        # Only talk about the hours the group actually plays.
        in_window = [c for c in cells
                     if any(ws.hour <= c[2] < we.hour for ws, we in windows.get(c[1], []))]
        cells = in_window or cells
    best = sorted(cells, key=lambda c: -c[0])[:3]
    worst = sorted(cells, key=lambda c: c[0])[:3]
    fmt = lambda c: f"{DAY_NAMES[c[1]]} {c[2]}:00 ({c[0] * 100:.0f}%)"  # noqa: E731
    return (f"Based on {samples} checks{' (your usual times)' if windows else ''}.\nEasiest: " + ", ".join(map(fmt, best))
            + "\nHardest: " + ", ".join(map(fmt, worst)))


def openings_caption(lead: Counter, seen_hour: Counter, total: int) -> str:
    if not total:
        return "No openings seen yet. Cancellations and newly released days show up here over time."
    top_lead = lead.most_common(1)[0][0]
    top_hours = ", ".join(f"{h}:00" for h, _ in seen_hour.most_common(3))
    return (f"{total} slots opened up so far. Most often {top_lead} before play.\n"
            f"Spotted most often around {top_hours}.")
