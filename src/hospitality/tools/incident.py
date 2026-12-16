"""Хронология инцидента по correlation id и черновик отчёта (spec 0097, issue #1190).

Алерт называет correlation id; команда собирает по нему ход запроса из JSON-логов app и
worker, подставляет к кодам статьи каталога ``docs/runbooks/errors.md`` и печатает в stdout
черновик отчёта в Markdown. Без модели: логи — недоверенный ввод (FOUNDATION §7.6).
В черновик идут только поля белого списка (``incident_logs.DETAIL_FIELDS``).

Запуск — на сервере, из каталога контура (команда целиком — docs/runbooks/alerts.md):

    docker compose -f docker-compose.staging.yml logs --no-color app worker \\
      | docker compose -f docker-compose.staging.yml exec -T app \\
          python -m hospitality.tools.incident <correlation_id> | tee logs/incident-<id>.md

Локально — ``make incident ID=<correlation_id> LOGS="<файлы>"`` (``.gz`` тоже).
Отель и его пояс команда читает из базы контура; не ответила — время только UTC.
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import io
import logging
import sys
import uuid
from collections import Counter
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from hospitality.platform.config import load_tenant_config
from hospitality.platform.models import Tenant
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import configure_logging, get_logger
from hospitality.tools.incident_logs import LogEntry, ParsedLog, load_catalog, read_entries

logger = get_logger(module=__name__)

_ERROR_LEVELS = frozenset({"error", "critical"})


@dataclass(frozen=True, slots=True)
class Hotel:
    slug: str
    tz: tzinfo | None  # None — конфиг отеля не прочитан


@dataclass(frozen=True, slots=True)
class HotelLookup:
    hotels: dict[uuid.UUID, Hotel]
    failure: str | None = None  # тип ошибки, если база не ответила


async def load_hotels(tenant_ids: Collection[uuid.UUID]) -> dict[uuid.UUID, Hotel]:
    """Код отеля и пояс из `TenantConfig.timezone` (§9) — для отелей, найденных в базе."""
    hotels: dict[uuid.UUID, Hotel] = {}
    async with platform_session_scope() as session:
        rows = await session.execute(
            select(Tenant.id, Tenant.slug).where(Tenant.id.in_(list(tenant_ids)))
        )
        for tenant_id, slug in rows.all():
            try:
                zone: tzinfo | None = (await load_tenant_config(session, tenant_id)).tzinfo
            except AppError:  # конфиг не задан или не по схеме (ERR-PLATFORM-005/006)
                zone = None
            hotels[tenant_id] = Hotel(slug=slug, tz=zone)
    return hotels


def lookup_hotels(tenant_ids: Collection[uuid.UUID]) -> HotelLookup:
    """Отели записей; база не ответила — пустой итог и тип ошибки для черновика."""
    if not tenant_ids:
        return HotelLookup(hotels={})
    try:
        return HotelLookup(hotels=asyncio.run(load_hotels(tenant_ids)))
    except (SQLAlchemyError, OSError, ValueError) as error:
        logger.warning("incident_hotel_lookup_failed", error_type=type(error).__name__)
        return HotelLookup(hotels={}, failure=type(error).__name__)


def _utc(moment: datetime) -> str:
    utc = moment.astimezone(UTC)
    return utc.strftime("%d.%m %H:%M:%S.") + f"{utc.microsecond // 1000:03d}"


def _full(moment: datetime, zone: tzinfo) -> str:
    return moment.astimezone(zone).strftime("%d.%m.%Y %H:%M:%S")


class _Report:
    """Черновик (spec 0097 §4): шапка, хронология, статьи, пробелы, место для вывода."""

    def __init__(
        self,
        correlation_id: str,
        parsed: ParsedLog,
        lookup: HotelLookup,
        catalog: dict[str, str] | None,
    ) -> None:
        self.correlation_id = correlation_id
        self.entries = parsed.entries
        self.unreadable = parsed.unreadable
        self.lookup = lookup
        self.catalog = catalog
        self.tenant_ids = sorted({e.tenant_id for e in self.entries if e.tenant_id}, key=str)
        self.codes = sorted({code for entry in self.entries for code in entry.codes})
        zones = {h.tz for h in lookup.hotels.values() if h.tz is not None}
        # Запись до контекста отеля (tenant_id null) — по поясу отеля запроса, если он один.
        self.default_tz = zones.pop() if len(zones) == 1 else None

    def _tz(self, entry: LogEntry) -> tzinfo | None:
        hotel = self.lookup.hotels.get(entry.tenant_id) if entry.tenant_id else None
        return hotel.tz if hotel is not None and hotel.tz is not None else self.default_tz

    def _hotel(self, tenant_id: uuid.UUID | None) -> str:
        if tenant_id is None:
            return "—"
        hotel = self.lookup.hotels.get(tenant_id)
        return hotel.slug if hotel is not None else str(tenant_id)[:8]

    def render(self) -> str:
        return "\n".join(
            [
                *self._header(),
                "",
                *self._timeline(),
                "",
                *self._articles(),
                "",
                "## Чего в логах не нашлось",
                "",
                *(f"- {note}" for note in self._gaps()),
                "",
                "## Причина и что сделано",
                "",
                "_Заполнить: причина, что сделано, что поменять, чтобы не повторилось._",
                "",
            ]
        )

    def _header(self) -> list[str]:
        first, last = self.entries[0].at, self.entries[-1].at
        when = f"{_full(first, UTC)} – {_full(last, UTC)} UTC"
        if self.default_tz is not None:
            when += f"; по отелю — {_full(first, self.default_tz)} – {_full(last, self.default_tz)}"
        hotels = [self._hotel_with_tz(tenant_id) for tenant_id in self.tenant_ids]
        processes = sorted({e.process for e in self.entries if e.process})
        levels = Counter(entry.level for entry in self.entries)
        return [
            "# Черновик отчёта об инциденте",
            "",
            "> Собран командой `python -m hospitality.tools.incident` (spec 0097) из логов:",
            "> проверь и допиши причину. Здесь код отеля — в GitHub черновик идёт без него",
            "> (CLAUDE.md, «Публичный репозиторий»).",
            "",
            f"- **Correlation id:** `{self.correlation_id}`",
            f"- **Отель:** {', '.join(hotels) or 'не определён'}",
            f"- **Когда:** {when}",
            f"- **Процессы:** {', '.join(processes) or 'не известны'}",
            f"- **Записей:** {len(self.entries)}: "
            + ", ".join(f"{level} — {count}" for level, count in sorted(levels.items())),
            f"- **Коды:** {', '.join(self.codes) or 'нет'}",
            f"- **Что случилось:** {self._summary()}",
        ]

    def _hotel_with_tz(self, tenant_id: uuid.UUID) -> str:
        hotel = self.lookup.hotels.get(tenant_id)
        if hotel is None or hotel.tz is None:
            return f"`{self._hotel(tenant_id)}`"
        return f"`{hotel.slug}`, пояс {hotel.tz}"

    def _summary(self) -> str:
        parts = []
        for entry in [e for e in self.entries if e.event == "http_request"][:3]:
            details = dict(entry.details)
            parts.append(
                f"`{details.get('method', '?')} {details.get('path', '?')}` → "
                f"{details.get('status_code', '?')}"
            )
        error = next((e for e in self.entries if e.level in _ERROR_LEVELS), None)
        warning = next((e for e in self.entries if e.level == "warning"), None)
        if error is not None:
            parts.append(f"первая ошибка — {self._describe(error)}")
        elif warning is not None:
            parts.append(
                f"ошибок уровня error нет; первое предупреждение — {self._describe(warning)}"
            )
        else:
            parts.append("ни ошибок, ни предупреждений в записях нет")
        return "; ".join(parts) + "."

    def _describe(self, entry: LogEntry) -> str:
        codes = f" ({', '.join(entry.codes)})" if entry.codes else ""
        return f"`{entry.event}`{codes}, {entry.process or 'процесс ?'}, {_utc(entry.at)} UTC"

    def _timeline(self) -> list[str]:
        rows = [
            "## Хронология",
            "",
            "| Время UTC | По отелю | Процесс | Уровень | Событие | Код | Отель | Подробности |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for entry in self.entries:
            zone = self._tz(entry)
            local = entry.at.astimezone(zone).strftime("%d.%m %H:%M:%S") if zone else "—"
            details = "; ".join(f"{key}={value}" for key, value in entry.details) or "—"
            rows.append(
                f"| {_utc(entry.at)} | {local} | {entry.process or '—'} | {entry.level} "
                f"| `{entry.event}` | {', '.join(entry.codes) or '—'} "
                f"| {self._hotel(entry.tenant_id)} | {details} |"
            )
        return rows

    def _articles(self) -> list[str]:
        lines = ["## Что советует каталог", ""]
        if self.catalog is None:
            return [*lines, "Каталог `docs/runbooks/errors.md` не найден — статьи не подставлены."]
        if not self.codes:
            return [*lines, "Кодов в записях нет — подставлять нечего."]
        lines.append("Статьи — из `docs/runbooks/errors.md` как есть.")
        for code in self.codes:
            article = self.catalog.get(code)
            if article is not None:
                lines.extend(["", "#" + article])  # «## ERR-…» каталога → «### ERR-…»
        return lines

    def _gaps(self) -> list[str]:
        gaps = self._hotel_gaps()
        if not any(entry.event == "http_request" for entry in self.entries):
            gaps.append(
                "Записи `http_request` нет: итог HTTP-запроса неизвестен — это фоновая работа "
                "воркера, запрос ещё шёл или журнал неполный (до последнего деплоя — "
                "`logs/containers-*.log.gz`, errors.md, «Как найти ошибку в логах»)."
            )
        if not self.codes:
            gaps.append("Кодов каталога в записях нет — смотри события уровня error и warning.")
        if self.catalog is not None:
            gaps.extend(
                f"Статьи для {code} в errors.md нет."
                for code in self.codes
                if code not in self.catalog
            )
        nameless = sum(1 for entry in self.entries if entry.process is None)
        if nameless:
            gaps.append(
                f"У записей без имени процесса ({nameless}) логи переданы без префикса "
                "`docker compose logs` — процесс не известен."
            )
        if self.unreadable:
            gaps.append(
                f"Строк с этим id, не разобранных как запись журнала, — {self.unreadable}: "
                "в черновик не вошли."
            )
        gaps.append(
            "Поля вне белого списка (spec 0097 §3) — тексты, трассы стека, id людей — сюда не "
            "перенесены: полный след — в логе по correlation id."
        )
        return gaps

    def _hotel_gaps(self) -> list[str]:
        if not self.tenant_ids:
            return ["Ни в одной записи нет `tenant_id` — отель по логам не определить."]
        if self.lookup.failure is not None:
            return [
                f"База отелей не ответила ({self.lookup.failure}) — отель назван началом "
                "`tenant_id`, время только UTC."
            ]
        gaps = []
        for tenant_id in self.tenant_ids:
            hotel = self.lookup.hotels.get(tenant_id)
            if hotel is None:
                gaps.append(f"Отеля `{tenant_id}` нет в базе этого контура — время только UTC.")
            elif hotel.tz is None:
                gaps.append(f"Конфиг отеля `{hotel.slug}` не прочитан — время только UTC.")
        return gaps


def render_report(
    correlation_id: str, parsed: ParsedLog, lookup: HotelLookup, catalog: dict[str, str] | None
) -> str:
    """Черновик отчёта в Markdown; `parsed` — хотя бы одна запись."""
    return _Report(correlation_id, parsed, lookup, catalog).render()


def _lines(paths: Sequence[Path]) -> Iterator[str]:
    if not paths:
        yield from io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace")
        return
    for path in paths:
        if path.suffix == ".gz":
            with gzip.open(path, "rt", encoding="utf-8", errors="replace") as archive:
                yield from archive
        else:
            with path.open(encoding="utf-8", errors="replace") as plain:
                yield from plain


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m hospitality.tools.incident",
        description="Хронология запроса по correlation id и черновик отчёта (spec 0097).",
    )
    parser.add_argument("correlation_id", help="correlation id из алерта или ответа с ошибкой")
    parser.add_argument(
        "logs", nargs="*", type=Path, help="файлы JSON-логов (.gz тоже); без них — вход"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI; черновик — в stdout, всё остальное — в stderr."""
    args = _build_parser().parse_args(argv)
    configure_logging("INFO")
    # stdout — черновик, его пишут в файл через tee: логи самой команды туда не идут.
    for handler in logging.getLogger().handlers:
        if isinstance(handler, logging.StreamHandler):
            handler.setStream(sys.stderr)
    if not args.logs and sys.stdin.isatty():
        print(
            "Логи не переданы: файлы аргументами или вход — `docker compose … logs | …` "
            "(docs/runbooks/alerts.md).",
            file=sys.stderr,
        )
        return 2
    try:
        parsed = read_entries(_lines(args.logs), args.correlation_id)
    except OSError as error:
        print(f"Логи не прочитаны: {error}", file=sys.stderr)
        return 1
    if not parsed.entries:
        print(
            f"Записей с correlation id {args.correlation_id} нет. Журнал до последнего деплоя — "
            "в logs/containers-*.log.gz (docs/runbooks/errors.md, «Как найти ошибку в логах»).",
            file=sys.stderr,
        )
        return 1
    lookup = lookup_hotels({entry.tenant_id for entry in parsed.entries if entry.tenant_id})
    print(render_report(args.correlation_id, parsed, lookup, load_catalog()), end="")
    logger.info("incident_report_built", entries=len(parsed.entries), unreadable=parsed.unreadable)
    return 0


if __name__ == "__main__":  # pragma: no cover — точка входа; логика покрыта тестами
    raise SystemExit(main())
