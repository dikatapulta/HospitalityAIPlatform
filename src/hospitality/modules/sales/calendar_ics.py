"""Текст ленты iCalendar (RFC 5545) без базы (spec 0100 §9, #1526).

Событие — UID, надпись и время: у задачи — срок в UTC (15 минут, «свободно»), у срока группы —
день целиком. Других свойств у события нет: ни описания, ни места, ни участников, ни ссылки —
ленту читают серверы календаря, в том числе за границей, и всё, что сюда попало, уезжает к ним
(`tests` сверяют набор свойств). UID постоянный: перенесённый срок календарь двигает, а не
дублирует. Строки — CRLF и не длиннее 75 октетов (свёртка §3.1 по границе символа UTF-8).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Final

# Сколько длится событие задачи в календаре: срок — момент, нулевое событие Outlook рисует
# точкой, которую не видно. «Свободно» (TRANSP) — срок не занимает время в расписании.
TASK_EVENT_LENGTH: Final = timedelta(minutes=15)
# Как часто программе календаря перечитывать ленту (RFC 7986 и Outlook); решает она сама.
REFRESH: Final = "PT1H"
_PRODID: Final = "-//Necturn//Sales calendar//RU"
_LINE_OCTETS: Final = 75


@dataclass(frozen=True)
class CalendarEvent:
    """Строка ленты: `starts_at` — срок задачи (aware), `day` — срок группы на весь день."""

    uid: str
    summary: str
    starts_at: datetime | None = None
    day: date | None = None


def render_calendar(events: Sequence[CalendarEvent], *, name: str, stamp: datetime) -> str:
    """VCALENDAR с событиями в данном порядке; `stamp` — DTSTAMP каждого события."""
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        f"PRODID:{_PRODID}",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{_text(name)}",
        f"REFRESH-INTERVAL;VALUE=DURATION:{REFRESH}",
        f"X-PUBLISHED-TTL:{REFRESH}",
    ]
    for event in events:
        lines.extend(_event(event, _utc(stamp)))
    lines.append("END:VCALENDAR")
    return "".join(f"{_fold(line)}\r\n" for line in lines)


def _event(event: CalendarEvent, stamp: str) -> list[str]:
    lines = ["BEGIN:VEVENT", f"UID:{_text(event.uid)}", f"DTSTAMP:{stamp}"]
    if event.starts_at is not None:
        lines += [
            f"DTSTART:{_utc(event.starts_at)}",
            f"DTEND:{_utc(event.starts_at + TASK_EVENT_LENGTH)}",
        ]
    elif event.day is not None:
        lines += [
            f"DTSTART;VALUE=DATE:{event.day:%Y%m%d}",
            f"DTEND;VALUE=DATE:{event.day + timedelta(days=1):%Y%m%d}",
        ]
    else:
        raise ValueError("calendar event needs a time or a day")
    lines += [f"SUMMARY:{_text(event.summary)}", "TRANSP:TRANSPARENT", "END:VEVENT"]
    return lines


def _utc(moment: datetime) -> str:
    if moment.tzinfo is None:
        raise ValueError("naive datetime in calendar feed")
    return moment.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def _text(value: str) -> str:
    """Значение TEXT (§3.3.11): обратный слэш, `;`, `,` и перевод строки — экранируются."""
    return (
        value.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace("\r", "\\n")
    )


def _fold(line: str) -> str:
    """Свёртка §3.1: кусок не длиннее 75 октетов, продолжение начинается с пробела; символ
    UTF-8 не разрезается (кириллица — два октета)."""
    parts: list[str] = []
    current, size = "", 0
    for char in line:
        width = len(char.encode())
        if size + width > _LINE_OCTETS:
            parts.append(current)
            current, size = " ", 1
        current += char
        size += width
    parts.append(current)
    return "\r\n".join(parts)
