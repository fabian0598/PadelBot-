"""Command line: python -m padelbot [run|discover|slots|heatmap]"""

from __future__ import annotations

import argparse
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import load_settings, migrate_legacy_db
from .playtomic import PlaytomicClient
from .service import PadelService
from .store import Store


def load_dotenv(path: str = ".env") -> None:
    """Minimal .env loader, so no extra dependency is needed. Existing variables win."""
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), _env_value(value))


def _env_value(raw: str) -> str:
    """Value of a .env line: quoted ("a b" or 'a b') or bare, with an optional # comment after it."""
    raw = raw.strip()
    if raw[:1] in ('"', "'") and raw.find(raw[0], 1) > 0:
        return raw[1:raw.find(raw[0], 1)]
    return raw.split(" #", 1)[0].split("\t#", 1)[0].strip()


def main() -> None:
    parser = argparse.ArgumentParser(prog="padelbot")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="run the Telegram bot")
    sub.add_parser("discover", help="list clubs near the configured location and their courts")
    sl = sub.add_parser("slots", help="scan now and print free courts")
    sl.add_argument("--days", type=int, default=2)
    sl.add_argument("--all", action="store_true", help="ignore the preferred time windows")
    hm = sub.add_parser("heatmap", help="write heatmap PNGs from the collected data")
    hm.add_argument("--out", default="heatmap")
    args = parser.parse_args()

    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its log lines contain the bot token
    settings = load_settings()
    if migrate_legacy_db(settings.db_path):
        logging.info("Renamed the old padelpot database to %s", settings.db_path)
    store = Store(settings.db_path, settings.tz)
    client = PlaytomicClient(settings.slot_tz, settings.tz, settings.request_delay_s)
    from .weather import WeatherClient
    pot = PadelService(settings, store, client, WeatherClient(settings.latitude, settings.longitude))
    now = datetime.now(timezone.utc)

    if args.cmd == "run":
        from .bot import run
        run(settings, pot)
    elif args.cmd == "discover":
        clubs = pot.refresh_clubs(now)
        for c in sorted(clubs, key=lambda c: -c.indoor_doubles):
            indoor = sum(1 for x in c.courts if x.indoor)
            print(f"{c.name:40} {c.tenant_id}  indoor doubles: {c.indoor_doubles:2}  "
                  f"indoor: {indoor:2}  outdoor: {len(c.courts) - indoor:2}  {c.address}")
    elif args.cmd == "slots":
        if not store.clubs():
            pot.refresh_clubs(now)
        pot.scan(now, args.days)
        for o in pot.options(now, now + timedelta(days=args.days), only_windows=not args.all):
            local = o.start.astimezone(settings.tz)
            print(f"{local:%a %d.%m %H:%M} {o.duration:3}min  {o.club_name:35} courts: {o.courts_free}  {o.price}")
    elif args.cmd == "heatmap":
        from .heatmap import (availability_caption, availability_matrix, openings_caption, openings_data,
                              render_availability, render_openings)
        matrix, samples = availability_matrix(store, None, ["0-1d", "1-3d"])
        Path(f"{args.out}-free.png").write_bytes(render_availability(matrix, "Free indoor courts"))
        print(availability_caption(matrix, samples))
        grid, lead, seen, total = openings_data(store, settings.tz)
        Path(f"{args.out}-openings.png").write_bytes(render_openings(grid, lead, seen, "Slots that opened up"))
        print(openings_caption(lead, seen, total))


if __name__ == "__main__":
    main()
