"""Calendar invites (.ics) for booked games."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone


def _esc(text: str) -> str:
    return (text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\r\n", "\\n").replace("\n", "\\n"))


def _fold(line: str) -> str:
    """Lines longer than 75 octets are folded (RFC 5545)."""
    out, cur = [], ""
    for ch in line:
        if len((cur + ch).encode()) > 74:
            out.append(cur)
            cur = " "
        cur += ch
    out.append(cur)
    return "\r\n".join(out)


def _utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def game_ics(uid: str, start: datetime, duration_min: int, club: str, address: str, players: list[str],
             link: str, now: datetime, alarm_min: int = 60) -> bytes:
    end = start + timedelta(minutes=duration_min)
    description = "Players: " + ", ".join(players) + f"\nBooking: {link}"
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//PadelBot//EN", "CALSCALE:GREGORIAN", "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:{uid}",
        f"DTSTAMP:{_utc(now)}",
        f"DTSTART:{_utc(start)}",
        f"DTEND:{_utc(end)}",
        f"SUMMARY:{_esc('Padel at ' + club)}",
        f"LOCATION:{_esc(address or club)}",
        f"DESCRIPTION:{_esc(description)}",
        f"URL:{link}",
        "BEGIN:VALARM", "ACTION:DISPLAY", "DESCRIPTION:Padel", f"TRIGGER:-PT{alarm_min}M", "END:VALARM",
        "END:VEVENT", "END:VCALENDAR",
    ]
    return ("\r\n".join(_fold(line) for line in lines) + "\r\n").encode()
