"""Адаптер Opera: снимок из принятой выгрузки отчёта (spec 0058 §2.1, §2.4, ADR-004).

Отель раз в 5 минут шлёт файл отчёта «in-house» на маршрут загрузки
(`router.py`); адаптер разбирает его (`parse.py`) и хранит последний принятый
снимок тенанта в своей таблице `pms_report_feeds` — на диск файл не ложится.
Порт отдаёт этот снимок сверке (`fetch_snapshot`).

Каждый принятый файл — новый `source_id`, даже с теми же строками: сверка
считает выезд со второго снимка подряд без брони (§2.2), а снимок — это
выгрузка, а не изменение. Исключение — тот же файл байт в байт в пределах
`DUPLICATE_WINDOW`: это повтор задачи планировщика, а не второй снимок.

Второй файл — свободные номера по ночам (spec 0059 §2.1, `accept_availability`):
своя задача планировщика, свои колонки той же строки тенанта; повтор — по тому
же правилу. Порт отдаёт его боту о продлении (`fetch_availability`).

Третий файл — отчёт заездов (spec 0101 §3, `accept_arrivals`): разбор, хранение и стирание
почты — `arrivals.py`, своя таблица `pms_arrival_reports`; повтор — по тому же правилу.
Порт отдаёт его сверке заездов (`fetch_arrivals`).

Четвёртый — отчёт оплат за бизнес-дату (spec 0103 §7): его приём ждёт образца файла
(#1567), до него `fetch_payment_totals` отвечает «отчётов ещё не было».

Ещё три — для «Продаж» (spec 0100 §2): наличие по категориям, блоки групп и выручка по
источникам (`accept_sales_report`, строки и чтение — `sales_feed.py`, таблица `pms_sales_feeds`).

В обратную сторону — один файл: список гостей группы для импорта в блок (spec 0100 §2,
`render_rooming_list` — `rooming_list.py`). Импортирует его менеджер; записи в Opera нет.

Токен загрузки — на тенанта, в БД только SHA-256 (ADR-008); plaintext
печатает один раз выпуск (`python -m hospitality.tools.pms_token`).
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Final

from sqlalchemy import select

from hospitality.integrations.pms.opera_report.arrivals import (
    load_arrival_contacts,
    load_arrivals,
    parse_arrivals,
    store_arrivals,
)
from hospitality.integrations.pms.opera_report.models import PmsReportFeed
from hospitality.integrations.pms.opera_report.parse import parse_availability, parse_report
from hospitality.integrations.pms.opera_report.rooming_list import render_rooming_list_xml
from hospitality.integrations.pms.opera_report.sales_feed import (
    load_blocks,
    load_production,
    load_type_availability,
    parse_sales_report,
)
from hospitality.integrations.pms.opera_report.sales_models import PmsSalesFeed, SalesReport
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.ports.accounting.core import ExportFile
from hospitality.shared.ports.pms import (
    PmsArrivals,
    PmsAvailability,
    PmsNightAvailability,
    PmsPaymentTotals,
    PmsSnapshot,
    PmsStayRow,
)
from hospitality.shared.ports.pms_rooming import PmsRoomingRow
from hospitality.shared.ports.pms_sales import (
    PmsBlockSnapshot,
    PmsProduction,
    PmsTypeAvailability,
)
from hospitality.shared.tenancy import tenant_context

# Тот же файл в пределах минуты — повтор задачи Windows, а не второй снимок (§2.4).
DUPLICATE_WINDOW: Final = timedelta(seconds=60)


@dataclass(frozen=True)
class UploadResult:
    """Итог приёма файла: `accepted=False` — повтор, прежний файл не менялся.

    `rows` — строк данных в файле: броней у снимка и заездов, ночей у свободных номеров.
    `emails` — строк с адресом почты в отчёте заездов, сохранённых или нет; у других — None.
    """

    accepted: bool
    rows: int
    emails: int | None = None


class UploadFeedMissingError(LookupError):
    """У тенанта нет строки выгрузки — токен не выпускался (маршрут сюда не пустит)."""


def hash_upload_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def issue_upload_token(tenant_id: uuid.UUID) -> str:
    """Выпустить токен загрузки тенанта; прежний гаснет. Вернуть plaintext — один раз.

    Снимок, если он был, остаётся: перевыпуск меняет только ключ двери.
    """
    token = secrets.token_urlsafe(32)
    with tenant_context(tenant_id):
        async with session_scope() as session:
            feed = await session.get(PmsReportFeed, tenant_id, with_for_update=True)
            if feed is None:
                session.add(PmsReportFeed(tenant_id=tenant_id, token_hash=hash_upload_token(token)))
            else:
                feed.token_hash = hash_upload_token(token)
    return token


async def upload_token_matches(tenant_id: uuid.UUID, token: str) -> bool:
    """Подходит ли токен тенанту; токен не выпускался — False."""
    with tenant_context(tenant_id):
        async with session_scope() as session:
            stored = await session.scalar(
                select(PmsReportFeed.token_hash).where(PmsReportFeed.tenant_id == tenant_id)
            )
    # Сравнение хэшей за постоянное время: обычное `==` утекает длиной совпавшего префикса.
    return stored is not None and secrets.compare_digest(stored, hash_upload_token(token))


class OperaReportPmsAdapter:
    backend = "opera_report"

    def __init__(self, *, max_guests: int) -> None:
        # Потолок гостей одного Stay знает домен; адаптеру его передаёт composition root.
        self._max_guests = max_guests

    async def fetch_snapshot(self, tenant_id: uuid.UUID) -> PmsSnapshot | None:
        with tenant_context(tenant_id):
            async with session_scope() as session:
                feed = await session.get(PmsReportFeed, tenant_id)
        if feed is None or feed.source_id is None or feed.taken_at is None:
            return None
        return PmsSnapshot(
            source_id=feed.source_id,
            taken_at=feed.taken_at,
            rows=tuple(_row_from_json(row) for row in feed.rows),
        )

    async def fetch_availability(self, tenant_id: uuid.UUID) -> PmsAvailability | None:
        with tenant_context(tenant_id):
            async with session_scope() as session:
                feed = await session.get(PmsReportFeed, tenant_id)
        if feed is None or feed.availability_taken_at is None:
            return None
        return PmsAvailability(
            taken_at=feed.availability_taken_at,
            nights=tuple(_night_from_json(night) for night in feed.availability_nights),
        )

    async def fetch_availability_by_type(self, tenant_id: uuid.UUID) -> PmsTypeAvailability | None:
        return await load_type_availability(tenant_id)

    async def fetch_blocks(self, tenant_id: uuid.UUID) -> PmsBlockSnapshot | None:
        return await load_blocks(tenant_id)

    async def fetch_production(self, tenant_id: uuid.UUID) -> PmsProduction | None:
        return await load_production(tenant_id)

    async def fetch_arrivals(self, tenant_id: uuid.UUID) -> PmsArrivals | None:
        return await load_arrivals(tenant_id)

    async def fetch_arrival_contacts(self, tenant_id: uuid.UUID) -> PmsArrivals | None:
        return await load_arrival_contacts(tenant_id)

    async def fetch_payment_totals(self, tenant_id: uuid.UUID) -> PmsPaymentTotals | None:
        # Отчёт оплат — четвёртый файл (spec 0103 §7); маршрут и разбор — #1567 по образцу
        # файла от IT отеля, до него ответ контракта — «отчётов ещё не было».
        del tenant_id
        return None

    async def render_rooming_list(
        self, block_code: str, rows: Sequence[PmsRoomingRow]
    ) -> ExportFile:
        return render_rooming_list_xml(block_code, rows)

    async def check(self) -> bool:
        # Источник — таблица в той же БД: её готовность проверяет `/health/ready`,
        # опоздавший файл — алерт ERR-GUESTS-010 (spec 0058 §2.6).
        return True

    async def accept_upload(
        self, tenant_id: uuid.UUID, body: bytes, *, now: datetime | None = None
    ) -> UploadResult:
        """Принять файл: разбор, повтор, новый снимок. Не по контракту — `ReportRejectedError`.

        Отказ разбора снимок не меняет: прежний остаётся в силе.
        """
        rows = parse_report(body, max_guests=self._max_guests)
        digest = hashlib.sha256(body).hexdigest()
        moment = now if now is not None else utc_now()
        with tenant_context(tenant_id):
            async with session_scope() as session:
                # FOR UPDATE: два одновременных файла не примут один повтор дважды.
                feed = await session.get(PmsReportFeed, tenant_id, with_for_update=True)
                if feed is None:
                    raise UploadFeedMissingError(str(tenant_id))
                if (
                    feed.content_sha256 == digest
                    and feed.taken_at is not None
                    and moment - feed.taken_at < DUPLICATE_WINDOW
                ):
                    return UploadResult(accepted=False, rows=len(rows))
                feed.source_id = uuid.uuid4()
                feed.taken_at = moment
                feed.content_sha256 = digest
                feed.rows = [_row_to_json(row) for row in rows]
        return UploadResult(accepted=True, rows=len(rows))

    async def accept_availability(
        self, tenant_id: uuid.UUID, body: bytes, *, now: datetime | None = None
    ) -> UploadResult:
        """Принять файл свободных номеров: разбор, повтор, замена целиком.

        Не по контракту — `ReportRejectedError`, прежний файл остаётся в силе.
        Снимок «кто в доме» не трогает: у файлов свои колонки строки тенанта.
        """
        nights = parse_availability(body)
        digest = hashlib.sha256(body).hexdigest()
        moment = now if now is not None else utc_now()
        with tenant_context(tenant_id):
            async with session_scope() as session:
                feed = await session.get(PmsReportFeed, tenant_id, with_for_update=True)
                if feed is None:
                    raise UploadFeedMissingError(str(tenant_id))
                if (
                    feed.availability_sha256 == digest
                    and feed.availability_taken_at is not None
                    and moment - feed.availability_taken_at < DUPLICATE_WINDOW
                ):
                    return UploadResult(accepted=False, rows=len(nights))
                feed.availability_taken_at = moment
                feed.availability_sha256 = digest
                feed.availability_nights = [
                    {"night": night.night.isoformat(), "free_rooms": night.free_rooms}
                    for night in nights
                ]
        return UploadResult(accepted=True, rows=len(nights))

    async def accept_arrivals(
        self,
        tenant_id: uuid.UUID,
        body: bytes,
        *,
        keep_contacts: bool,
        now: datetime | None = None,
    ) -> UploadResult:
        """Принять отчёт заездов: разбор, повтор, замена целиком (`arrivals.py`).

        Не по контракту — `ReportRejectedError`, прежний отчёт остаётся в силе.
        `keep_contacts=False` (письма выключены) — почта и язык не ложатся в базу.
        """
        rows = parse_arrivals(body)
        accepted = await store_arrivals(
            tenant_id,
            rows,
            hashlib.sha256(body).hexdigest(),
            keep_contacts=keep_contacts,
            now=now if now is not None else utc_now(),
            duplicate_window=DUPLICATE_WINDOW,
        )
        emails = sum(1 for row in rows if row.email is not None)
        return UploadResult(accepted=accepted, rows=len(rows), emails=emails)

    async def accept_sales_report(
        self,
        tenant_id: uuid.UUID,
        report: SalesReport,
        body: bytes,
        *,
        now: datetime | None = None,
    ) -> UploadResult:
        """Принять отчёт «Продаж» вида `report` (spec 0100 §2): разбор, повтор, замена целиком.

        Не по контракту — `ReportRejectedError`, прежний файл этого вида остаётся в силе.
        `rows` итога — строк данных файла: пар «ночь × категория», «блок × категория» или
        строк выручки.
        """
        rows, count = parse_sales_report(report, body)
        digest = hashlib.sha256(body).hexdigest()
        moment = now if now is not None else utc_now()
        with tenant_context(tenant_id):
            async with session_scope() as session:
                # FOR UPDATE строки токена: два одновременных файла отеля не примут один
                # повтор дважды и не заведут строку вида дважды.
                if await session.get(PmsReportFeed, tenant_id, with_for_update=True) is None:
                    raise UploadFeedMissingError(str(tenant_id))
                feed = await session.get(PmsSalesFeed, (tenant_id, report.value))
                if (
                    feed is not None
                    and feed.content_sha256 == digest
                    and moment - feed.taken_at < DUPLICATE_WINDOW
                ):
                    return UploadResult(accepted=False, rows=count)
                if feed is None:
                    feed = PmsSalesFeed(tenant_id=tenant_id, report=report.value)
                    session.add(feed)
                feed.source_id = uuid.uuid4()
                feed.taken_at = moment
                feed.content_sha256 = digest
                feed.rows = rows
        return UploadResult(accepted=True, rows=count)


def _night_from_json(night: dict[str, Any]) -> PmsNightAvailability:
    return PmsNightAvailability(
        night=date.fromisoformat(night["night"]), free_rooms=night["free_rooms"]
    )


def _row_to_json(row: PmsStayRow) -> dict[str, Any]:
    return {
        "room": row.room_number,
        "booking_ref": row.booking_ref,
        "arrival": row.arrival.isoformat(),
        "departure": row.departure.isoformat(),
        "guests": row.guests_count,
    }


def _row_from_json(row: dict[str, Any]) -> PmsStayRow:
    return PmsStayRow(
        room_number=row["room"],
        booking_ref=row["booking_ref"],
        arrival=date.fromisoformat(row["arrival"]),
        departure=date.fromisoformat(row["departure"]),
        guests_count=row["guests"],
    )
