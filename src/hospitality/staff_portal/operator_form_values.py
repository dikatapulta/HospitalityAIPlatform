"""Значения формы мастера оператора (spec 0097 §4): номера, пояса страны, языки, набор пилота.

Чистые функции без запросов — их зовёт `operator_form`. Номера: ввод списком через запятую
или с новой строки, диапазон `101-112`; обратно в поле — тем же видом, подряд идущие номера
одной длины сворачиваются в диапазон, и разбор свёрнутого даёт ту же последовательность.
Пояса страны — из `zone.tab` пакета `tzdata` (зависимость проекта: в `python:3.12-slim`
системного tzdata нет). Набор пилота — публичный профиль `ops/onboarding/pilot-hotel.json`
(в образе — `COPY ops/onboarding`), прочитанный тем же `load_profile`, что у команды.
"""

from __future__ import annotations

import functools
import importlib.resources
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from hospitality.platform.hotel_rooms import MAX_HOTEL_ROOMS, MAX_ROOM_NUMBER_LENGTH
from hospitality.tools.onboard_tenant import (
    OnboardingError,
    ProfileCategory,
    load_profile,
)

# Подписи языков ответа гостю — порядок списка на экране.
LANGUAGE_LABELS: Final = {"ru": "Русский", "kk": "Казахский", "en": "Английский"}

_PILOT_PROFILE: Final = Path("ops") / "onboarding" / "pilot-hotel.json"
_RANGE: Final = re.compile(r"^(\d+)\s*-\s*(\d+)$")
_SEPARATORS: Final = re.compile(r"[,;\n\r]+")


class RoomsError(ValueError):
    """Список номеров не разобрать; текст — для оператора на экране."""


def parse_rooms(text: str) -> tuple[str, ...]:
    """Номера из поля формы в порядке ввода; пустое поле — пустой список."""
    numbers: list[str] = []
    for token in (part.strip() for part in _SEPARATORS.split(text)):
        if not token:
            continue
        span = _RANGE.match(token)
        numbers.extend(_expand(token, span.group(1), span.group(2)) if span else [token])
        if len(numbers) > MAX_HOTEL_ROOMS:
            raise RoomsError(f"Номеров больше {MAX_HOTEL_ROOMS} — проверьте диапазоны.")
    seen: set[str] = set()
    for number in numbers:
        if len(number) > MAX_ROOM_NUMBER_LENGTH:
            raise RoomsError(f"Номер «{number}» длиннее {MAX_ROOM_NUMBER_LENGTH} знаков.")
        if number in seen:
            raise RoomsError(f"Номер «{number}» повторяется.")
        seen.add(number)
    return tuple(numbers)


def _expand(token: str, first: str, last: str) -> list[str]:
    start, end = int(first), int(last)
    if start > end:
        raise RoomsError(f"Диапазон «{token}»: сначала меньший номер.")
    if end - start >= MAX_HOTEL_ROOMS:
        raise RoomsError(f"Номеров больше {MAX_HOTEL_ROOMS} — проверьте диапазоны.")
    # «01-12» — номера с ведущим нулём той же длины; «9-12» — как написаны числа.
    width = len(first) if len(first) == len(last) else 0
    return [str(number).zfill(width) for number in range(start, end + 1)]


def format_rooms(numbers: Sequence[str]) -> str:
    """Номера в поле формы: подряд идущие одной длины — диапазоном, остальные — через запятую."""
    parts: list[str] = []
    index = 0
    while index < len(numbers):
        run_end = index
        while run_end + 1 < len(numbers) and _follows(numbers[run_end], numbers[run_end + 1]):
            run_end += 1
        if run_end - index >= 2:
            parts.append(f"{numbers[index]}-{numbers[run_end]}")
        else:
            parts.extend(numbers[index : run_end + 1])
        index = run_end + 1
    return ", ".join(parts)


def _follows(previous: str, number: str) -> bool:
    return (
        previous.isdigit()
        and number.isdigit()
        and len(previous) == len(number)
        and int(number) == int(previous) + 1
    )


@functools.cache
def _zones_by_country() -> dict[str, tuple[str, ...]]:
    table = importlib.resources.files("tzdata").joinpath("zoneinfo", "zone.tab")
    zones: dict[str, list[str]] = {}
    for line in table.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        columns = line.split("\t")
        zones.setdefault(columns[0], []).append(columns[2])
    return {country: tuple(sorted(names)) for country, names in zones.items()}


def country_timezones(country_code: str) -> tuple[str, ...]:
    """IANA-пояса страны по коду ISO 3166-1 alpha-2; неизвестный код — пусто."""
    return _zones_by_country().get(country_code, ())


def pilot_services() -> tuple[ProfileCategory, ...]:
    """Службы публичного профиля пилота; файла нет — `OnboardingError`."""
    for candidate in (
        Path(__file__).resolve().parents[3] / _PILOT_PROFILE,
        Path.cwd() / _PILOT_PROFILE,
    ):
        if candidate.is_file():
            return load_profile(candidate).categories
    raise OnboardingError(f"Нет файла {_PILOT_PROFILE}")
