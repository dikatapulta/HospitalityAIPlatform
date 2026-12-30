"""Выгрузка операционных данных уходящего отеля (spec 0113 §2.1): один zip, который отель откроет
без нас, — CSV для Excel и табели файлами для 1С.

Состав — по шаблону договора («Прекращение договора»): заявки, статистика, табели по месяцам.
Каждое число считает владелец данных через свой `api.py` (заявки — `period_summary`, оценки —
`count_feedback`, табель — `export_month`, тот же файл, что «Скачать Excel»); здесь их только
раскладывают по файлам. Время — по поясу отеля. Архив собирается в памяти; на диск его пишет
команда, и до передачи отелю это носитель ПД (PII_REGISTRY, строка «Выгрузка оффбординга»).
"""

from __future__ import annotations

import calendar
import csv
import hashlib
import io
import uuid
import zipfile
from dataclasses import dataclass
from datetime import UTC, date, datetime, tzinfo
from typing import Final

from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.requests import api as requests_api
from hospitality.modules.timesheet import api as timesheet_api
from hospitality.platform.config import load_tenant_config
from hospitality.platform.tenant_offboarding import HotelRef
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import tenant_context

logger = get_logger(module=__name__)

README: Final = "Прочти меня.txt"
REQUESTS_FILE: Final = "Заявки.csv"
STATS_FILE: Final = "Статистика по месяцам.csv"
TIMESHEET_FOLDER: Final = "Табель"
CHECKSUMS: Final = "Контрольные суммы.txt"
ALL_SERVICES: Final = "Все службы"
_PAGE: Final = 500
_FORMULA_STARTS: Final = ("=", "+", "-", "@", "\t", "\r")

REQUEST_COLUMNS: Final = (
    "№ за день",
    "День",
    "Создана",
    "Служба",
    "Комната",
    "Суть",
    "Подробности",
    "Срочная",
    "Статус",
    "Откуда",
    "Взял",
    "Взята",
    "Закрыл",
    "Закрыта",
    "Примечание к закрытию",
    "Причина отмены",
    "Оплачена",
    "Возвращали в работу",
)
STATS_COLUMNS: Final = (
    "Месяц",
    "Служба",
    "Создано",
    "Выполнено",
    "Отменено",
    "Просрочено",
    "Взяли за, мин (медиана)",
    "Выполнили за, мин (медиана)",
    "Хороших оценок",
    "Плохих оценок",
)
STATUS_WORDS: Final = {
    "new": "Новая",
    "in_progress": "В работе",
    "done": "Выполнена",
    "cancelled": "Отменена",
}
ORIGIN_WORDS: Final = {
    "guest_chat": "чат гостя",
    "staff_manual": "персонал",
    "api": "внешняя система",
    "escalation": "бот позвал человека",
    "guest_form": "форма гостя",
    "showroom_form": "3D-витрина",
    "feedback": "плохая оценка гостя",
    "remainder": "остаток заявки",
    "complaint": "жалоба гостя",
}
CANCEL_WORDS: Final = {
    "unavailable": "услуга недоступна",
    "guest_declined": "гость отказался",
    "duplicate": "повтор",
    "not_provided": "отель такого не делает",
    "other": "другое",
    "by_guest": "отменил гость",
}
README_TEXT: Final = """Выгрузка данных отеля «{hotel}» с платформы — {day}.
Время в файлах — по часовому поясу отеля ({zone}).

{requests} — все заявки гостей и персонала, по времени создания: номер за день, служба,
комната, суть, статус, кто и когда взял и закрыл. У старых заявок текст уже обезличен по сроку
хранения из политики конфиденциальности — вместо сути в них заглушка.

{stats} — по каждому месяцу и службе: сколько заявок создано, выполнено, отменено
и просрочено, за сколько минут их брали и выполняли (медиана), сколько хороших и плохих оценок
поставили гости. Пустая клетка — числа нет: например, в месяце ничего не выполняли.

{timesheet}/ — табель каждого месяца файлом Excel для 1С, тот же, что кнопка «Скачать Excel»
в разделе «Табель». Папки нет — табель на платформе не вели.

{checksums} — SHA-256 каждого файла: по ним видно, что файлы не менялись после выгрузки.

CSV открывается в Excel двойным щелчком: разделитель — точка с запятой, кодировка — UTF-8.
"""


@dataclass(frozen=True)
class HotelExport:
    """Архив выгрузки и сколько в нём строк — для отчёта команды и лога (без ПД)."""

    filename: str
    content: bytes
    requests: int
    months: int
    timesheet_months: int


def csv_bytes(columns: tuple[str, ...], rows: list[list[str]]) -> bytes:
    """CSV, который Excel открывает двойным щелчком: BOM, `;`, формул нет (канон архива записок)."""
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";", quoting=csv.QUOTE_ALL, lineterminator="\r\n")
    writer.writerow(columns)
    for row in rows:
        writer.writerow([f"'{cell}" if cell.startswith(_FORMULA_STARTS) else cell for cell in row])
    return out.getvalue().encode("utf-8-sig")


def _when(moment: datetime | None, zone: tzinfo) -> str:
    return "" if moment is None else f"{moment.astimezone(zone):%d.%m.%Y %H:%M}"


def _minutes(seconds: int | None) -> str:
    return "" if seconds is None else str(round(seconds / 60))


def _number(value: int | None) -> str:
    return "" if value is None else str(value)


async def _zone(hotel: HotelRef) -> tzinfo:
    """Пояс отеля; конфиг не читается — UTC, и «Прочти меня» это называет."""
    try:
        async with platform_session_scope() as session:
            return (await load_tenant_config(session, hotel.id)).tzinfo
    except AppError:
        return UTC


async def _all_requests() -> list[requests_api.ServiceRequestRead]:
    items: list[requests_api.ServiceRequestRead] = []
    while True:
        page = await requests_api.list_requests(limit=_PAGE, offset=len(items))
        items.extend(page.items)
        if not page.items or len(items) >= page.total:
            break
    return sorted(items, key=lambda item: (item.created_at, item.id))


def _request_row(
    item: requests_api.ServiceRequestRead, services: dict[uuid.UUID, str], zone: tzinfo
) -> list[str]:
    return [
        _number(item.daily_number),
        "" if item.service_day is None else f"{item.service_day:%d.%m.%Y}",
        _when(item.created_at, zone),
        services.get(item.category_id, ""),
        item.room_number or "",
        item.summary,
        item.details or "",
        "да" if item.is_urgent else "",
        STATUS_WORDS.get(item.status.value, item.status.value),
        ORIGIN_WORDS.get(item.origin.value, item.origin.value),
        item.claimed_by_display_name or "",
        _when(item.claimed_at, zone),
        item.closed_by_display_name or "",
        _when(item.closed_at, zone),
        item.resolution_note or "",
        "" if item.cancel_reason is None else CANCEL_WORDS.get(item.cancel_reason.value, ""),
        _when(item.paid_at, zone),
        str(item.reopen_count) if item.reopen_count else "",
    ]


def _months(items: list[requests_api.ServiceRequestRead], zone: tzinfo, today: date) -> list[date]:
    """Месяцы от первой заявки по день выгрузки — и те, где только закрывали или оценивали."""
    days = [item.service_day or item.created_at.astimezone(zone).date() for item in items]
    if not days:
        return []
    month, last = min(days).replace(day=1), max(*days, today).replace(day=1)
    months = []
    while month <= last:
        months.append(month)
        month = date(month.year + month.month // 12, month.month % 12 + 1, 1)
    return months


async def _stats_rows(months: list[date], services: dict[uuid.UUID, str]) -> list[list[str]]:
    rows: list[list[str]] = []
    for first in months:
        last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
        summary = await requests_api.period_summary(first, last)
        feedback = await feedback_api.count_feedback(
            start=summary.period_start, end=summary.period_end
        )
        up = {row.category_id: row.up for row in feedback}
        down = {row.category_id: row.down for row in feedback}
        lines: list[tuple[str, requests_api.PeriodCounts, int, int]] = [
            (ALL_SERVICES, summary.total, sum(up.values()), sum(down.values()))
        ]
        by_service: dict[uuid.UUID, requests_api.PeriodCounts] = {
            row.category_id: row for row in summary.by_service
        }
        # Служба, которую в этом месяце только оценили, — тоже строка: иначе её оценка есть
        # в «Все службы», а чья она — не видно.
        for category_id in sorted(by_service.keys() | up.keys(), key=lambda k: services.get(k, "")):
            lines.append(
                (
                    services.get(category_id, ""),
                    by_service.get(category_id, requests_api.PeriodCounts()),
                    up.get(category_id, 0),
                    down.get(category_id, 0),
                )
            )
        for name, counts, good, bad in lines:
            rows.append(
                [
                    f"{first:%m.%Y}",
                    name,
                    str(counts.created),
                    str(counts.done),
                    str(counts.cancelled),
                    _number(counts.overdue),
                    _minutes(counts.claim_median_seconds),
                    _minutes(counts.done_median_seconds),
                    str(good),
                    str(bad),
                ]
            )
    return rows


async def build_export(hotel: HotelRef, *, now: datetime) -> HotelExport:
    """Собрать архив отеля (§2.1) в памяти: файлы, «Прочти меня», контрольные суммы."""
    zone = await _zone(hotel)
    today = now.astimezone(zone).date()
    files: dict[str, bytes] = {}
    with tenant_context(hotel.id):
        services: dict[uuid.UUID, str] = {
            category.id: category.name for category in await requests_api.list_categories()
        }
        items = await _all_requests()
        months = _months(items, zone, today)
        files[REQUESTS_FILE] = csv_bytes(
            REQUEST_COLUMNS, [_request_row(item, services, zone) for item in items]
        )
        files[STATS_FILE] = csv_bytes(STATS_COLUMNS, await _stats_rows(months, services))
        timesheet_months = await timesheet_api.months_with_days()
        for month in timesheet_months:
            exported = await timesheet_api.export_month(month, actor_user_id=None)
            files[f"{TIMESHEET_FOLDER}/{exported.filename}"] = exported.content
    readme = README_TEXT.format(
        hotel=hotel.name,
        day=f"{today:%d.%m.%Y}",
        zone=str(zone),
        requests=REQUESTS_FILE,
        stats=STATS_FILE,
        timesheet=TIMESHEET_FOLDER,
        checksums=CHECKSUMS,
    )
    content = _zip({README: readme.encode(), **files}, today)
    logger.info(
        "tenant_offboarding_exported",
        offboarded_tenant_id=str(hotel.id),
        requests=len(items),
        months=len(months),
        timesheet_months=len(timesheet_months),
        size_bytes=len(content),
    )
    return HotelExport(
        filename=f"{hotel.slug}-выгрузка-{today:%Y-%m-%d}.zip",
        content=content,
        requests=len(items),
        months=len(months),
        timesheet_months=len(timesheet_months),
    )


def _zip(files: dict[str, bytes], today: date) -> bytes:
    out = io.BytesIO()
    stamp = (today.year, today.month, today.day, 0, 0, 0)
    sums = [f"{hashlib.sha256(data).hexdigest()}  {name}" for name, data in files.items()]
    with zipfile.ZipFile(out, "w") as package:
        for name, data in [*files.items(), (CHECKSUMS, ("\n".join(sums) + "\n").encode())]:
            entry = zipfile.ZipInfo(name, date_time=stamp)
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = 0o644 << 16
            package.writestr(entry, data)
    return out.getvalue()
