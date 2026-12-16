"""Разбор JSON-логов под хронологию инцидента и статьи каталога ошибок (spec 0097 §2–3).

Чистые функции без базы и вывода: что считать записью запроса, какие поля из неё
переносить и где в ``errors.md`` статья кода. Склейку с базой и черновик собирает
``tools/incident.py``.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final

from pydantic import AwareDatetime, BaseModel, ConfigDict

# Формат кода каталога (docs/runbooks/errors.md, «Правила»).
ERROR_CODE: Final = re.compile(r"ERR-[A-Z0-9]+-\d{3}")

# Поля записи, которые несут код: `app_error` пишет `code`, фоновые шаги — `error_code`.
_CODE_FIELDS: Final = ("code", "error_code")

# События, у которых кода в записи нет, а статья каталога называет событие сама
# (тест сверяет пары с текстом errors.md, чтобы они не разошлись молча).
EVENT_CODES: Final = {
    "unhandled_error": "ERR-PLATFORM-001",
    "request_validation_failed": "ERR-PLATFORM-002",
}

# Белый список полей записи, которые попадают в хронологию (spec 0097 §3). Текстов гостя,
# трасс и id людей в нём нет; новое поле — строка здесь и в спеке.
DETAIL_FIELDS: Final = (
    "method",
    "path",
    "status_code",
    "duration_ms",
    "error_type",
    "event_name",
    "attempts",
    "reason",
    "purpose",
    "flow",
)

# Второй замок белого списка: значение — «слово» без пробелов. Свободный текст (ввод гостя
# в строке исключения) не проходит, даже если однажды ляжет в поле из списка.
_TOKEN: Final = re.compile(r"[A-Za-z0-9_.:/*\-]{1,80}")

# Префикс строки `docker compose logs`: «app-1  | », у старых compose — «проект-app-1  | ».
_COMPOSE_PREFIX: Final = re.compile(r"^\s*(?P<name>[A-Za-z0-9_.-]+?)(?:-\d+)?\s+\|")

_CATALOG_RELATIVE_PATH: Final = Path("docs") / "runbooks" / "errors.md"
_ARTICLE_HEADING: Final = re.compile(r"## (?P<code>ERR-[A-Z0-9]+-\d{3}) — ")


class _Record(BaseModel):
    """Обязательные поля записи журнала (FOUNDATION §10.1); остальное — сырой словарь."""

    model_config = ConfigDict(extra="ignore")

    timestamp: AwareDatetime
    event: str
    correlation_id: str | None = None
    tenant_id: uuid.UUID | None = None
    level: str | None = None
    module: str | None = None


@dataclass(frozen=True, slots=True)
class LogEntry:
    """Одна запись хронологии — только поля из белого списка."""

    at: datetime  # UTC-aware: из `_Record.timestamp`
    process: str | None
    level: str
    event: str
    tenant_id: uuid.UUID | None
    codes: tuple[str, ...]
    details: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class ParsedLog:
    """Записи запроса по времени и число строк с его id, которые не удалось разобрать."""

    entries: tuple[LogEntry, ...]
    unreadable: int


def is_token(value: str) -> bool:
    """Годится ли строка в черновик как есть: «слово» без пробелов и не длиннее 80 знаков."""
    return _TOKEN.fullmatch(value) is not None


def mask_path(path: str) -> str:
    """Сегмент пути с цифрой — `*`: номер комнаты и id не нужны, чтобы узнать адрес."""
    return "/".join("*" if any(ch.isdigit() for ch in part) else part for part in path.split("/"))


def _process(prefix: str) -> str | None:
    match = _COMPOSE_PREFIX.match(prefix)
    if match is None:
        return None
    # «hospitality-pilot-app» → «app»: в именах сервисов стека дефисов нет.
    return match.group("name").rsplit("-", 1)[-1]


def _codes(raw: dict[str, object], event: str) -> tuple[str, ...]:
    found = [
        value
        for field in _CODE_FIELDS
        if isinstance(value := raw.get(field), str) and ERROR_CODE.fullmatch(value)
    ]
    implied = EVENT_CODES.get(event)
    if implied is not None and implied not in found:
        found.append(implied)
    return tuple(found)


def _details(raw: dict[str, object]) -> tuple[tuple[str, str], ...]:
    kept: list[tuple[str, str]] = []
    for field in DETAIL_FIELDS:
        value = raw.get(field)
        if isinstance(value, bool) or not isinstance(value, str | int | float):
            continue
        text = str(value)
        if field == "path":
            text = mask_path(text)
        if is_token(text):
            kept.append((field, text))
    return tuple(kept)


def _event_name(record: _Record) -> str:
    if is_token(record.event):
        return record.event
    # Сообщение сторонней библиотеки — текст, а не имя события; модуль — имя её логгера.
    module = record.module if record.module and is_token(record.module) else "?"
    return f"(сообщение библиотеки {module})"


def read_entries(lines: Iterable[str], correlation_id: str) -> ParsedLog:
    """Записи журнала с этим correlation id, по времени; дубли строк — одна запись."""
    entries: list[LogEntry] = []
    seen: set[tuple[str | None, str]] = set()
    unreadable = 0
    for line in lines:
        if correlation_id not in line:
            continue
        start = line.find("{")
        if start < 0:
            unreadable += 1
            continue
        process = _process(line[:start])
        body = line[start:].strip()
        try:
            raw = json.loads(body)
            record = _Record.model_validate(raw)
        except ValueError:  # не JSON или не запись журнала (ValidationError — тоже ValueError)
            unreadable += 1
            continue
        if record.correlation_id != correlation_id or (process, body) in seen:
            continue
        seen.add((process, body))
        level = record.level if record.level and is_token(record.level) else "?"
        entries.append(
            LogEntry(
                at=record.timestamp,
                process=process,
                level=level,
                event=_event_name(record),
                tenant_id=record.tenant_id,
                codes=_codes(raw, record.event),
                details=_details(raw),
            )
        )
    entries.sort(key=lambda entry: entry.at)
    return ParsedLog(entries=tuple(entries), unreadable=unreadable)


def parse_catalog(text: str) -> dict[str, str]:
    """Статьи каталога по кодам: заголовок `## ERR-… — …` и всё до следующего `## ` или `---`."""
    articles: dict[str, str] = {}
    code: str | None = None
    lines: list[str] = []
    for line in [*text.splitlines(), "---"]:
        if line.startswith("## ") or line.strip() == "---":
            if code is not None:
                articles[code] = "\n".join(lines).strip()
            heading = _ARTICLE_HEADING.match(line)
            code = heading.group("code") if heading else None
            lines = [line]
        elif code is not None:
            lines.append(line)
    return articles


def load_catalog() -> dict[str, str] | None:
    """Статьи из `docs/runbooks/errors.md`; файла нет — None.

    Два места, как у политики конфиденциальности (`platform/legal.py`): репозиторий
    разработчика (от `__file__` вверх) и рабочая директория — в образе это `/app`, куда
    файл кладёт `COPY` в `ops/Dockerfile`.
    """
    repo_root = Path(__file__).resolve().parents[3]
    for candidate in (repo_root / _CATALOG_RELATIVE_PATH, Path.cwd() / _CATALOG_RELATIVE_PATH):
        try:
            return parse_catalog(candidate.read_text(encoding="utf-8"))
        except OSError:
            continue
    return None
