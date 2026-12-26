"""Отчёт заездов Opera — третий файл адаптера: разбор, хранение, стирание почты (spec 0101 §3).

Файл — на общих правилах `parse.py` (UTF-8, заголовок первой строкой, разделитель, даты,
отказ целиком с номером строки). Колонки — ровно `confirmation_no`, `arrival` и
необязательные `email`, `lang`, порядок любой. Имени, телефона, комнаты и тарифа нет:
лишняя колонка отвергает файл (`arrival_columns`) — состав выгрузки держит код.
Номер брони и дата заезда — как у снимка: пустые, длинный номер, не дата, бронь дважды —
отказ файлу. Почта и язык — то, что человек ввёл в Opera руками: неверный адрес или язык —
строка без них, а не отказ файлу, иначе одна опечатка в чужой брони останавливала бы листки
всего отеля. Язык приводится к нижнему регистру. Файл из одного заголовка принимается:
это отчёт, а не сбой разбора (что с ним делает сверка — `modules/prearrival/sync.py`).

Хранение — последний принятый файл отеля в `pms_arrival_reports`. Почта и язык ложатся,
только когда у отеля включены письма (`prearrival.messages` не `off`), только у броней не
дальше трёх дней до заезда (`CONTACTS_DAYS_AHEAD`) и только шифртекстом
(`platform/field_encryption`); иначе отбрасываются до записи. Шаг воркера
`purge_arrival_contacts` стирает их, когда письма выключили или файл старше суток
(spec 0101 §7, «Сроки»). Чтений два: `load_arrivals` — брони и даты, почту не расшифровывает
(сверка раз в минуту); `load_arrival_contacts` — с почтой, его зовёт только письмо до заезда
(#1553). В логах — ни номеров броней, ни адресов.
"""

from __future__ import annotations

import csv
import json
import re
import uuid
from datetime import date, datetime, timedelta
from typing import Any, Final

from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert

from hospitality.integrations.pms.opera_report.arrival_models import PmsArrivalReport
from hospitality.integrations.pms.opera_report.parse import (
    ReportRejectedError,
    _date,
    _delimiter,
    _lines,
)
from hospitality.platform.config import TenantConfig, list_configured_tenant_ids, load_tenant_config
from hospitality.platform.field_encryption import decrypt_field, encrypt_field, field_aad
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.pms import (
    ARRIVAL_CONTACTS_TTL,
    MAX_BOOKING_REF_LENGTH,
    MAX_EMAIL_LENGTH,
    PmsArrivalRow,
    PmsArrivals,
)
from hospitality.shared.tenancy import tenant_context

logger = get_logger(module=__name__)

# Код каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_PMS_CONTACTS_PURGE_FAILED = "ERR-PMS-006"

ARRIVAL_COLUMNS: Final = ("confirmation_no", "arrival")
ARRIVAL_OPTIONAL_COLUMNS: Final = ("email", "lang")

# Почта ложится не раньше чем за три дня до заезда — предел `prearrival.days_ahead` и обещание
# политики гостя: отчёт, выгруженный на месяц вперёд, чужих адресов в базу не принесёт.
CONTACTS_DAYS_AHEAD: Final = 3

_TABLE: Final = "pms_arrival_reports"
_CONTACTS_COLUMN: Final = "contacts_ciphertext"
# Адрес — «что-то@домен.зона» без пробелов и разделителей списка: «ivan@mail», «-», два
# адреса через «;» — не адрес.
_EMAIL: Final = re.compile(r"[^@\s,;<>]+@[^@\s,;<>.]+(\.[^@\s,;<>.]+)+")


def parse_arrivals(body: bytes) -> tuple[PmsArrivalRow, ...]:
    """Строки отчёта заездов; файл не по контракту — `ReportRejectedError`."""
    lines = _lines(body)
    reader = csv.reader(lines, delimiter=_delimiter(lines[0]), strict=True)
    try:
        columns = _arrival_columns(next(reader))
        rows: list[PmsArrivalRow] = []
        seen: set[str] = set()
        for cells in reader:
            if not any(cell.strip() for cell in cells):
                continue  # пустая строка в конце файла — не бронь
            row = _arrival_row(cells, columns, reader.line_num)
            if row.booking_ref in seen:
                raise ReportRejectedError("duplicate_booking", reader.line_num)
            seen.add(row.booking_ref)
            rows.append(row)
    except csv.Error:
        raise ReportRejectedError("row_shape", reader.line_num) from None
    return tuple(rows)


def keeps_arrival_contacts(config: TenantConfig) -> bool:
    """Ложатся ли почта и язык в снимок: только при включённых письмах (`dry_run`, `auto`)."""
    return config.prearrival.messages != "off"


async def arrival_contacts_wanted(tenant_id: uuid.UUID) -> bool:
    """То же по id отеля — для маршрута приёма; конфиг не читается — почта не ложится."""
    try:
        async with platform_session_scope() as session:
            return keeps_arrival_contacts(await load_tenant_config(session, tenant_id))
    except AppError:
        return False


async def store_arrivals(
    tenant_id: uuid.UUID,
    rows: tuple[PmsArrivalRow, ...],
    digest: str,
    *,
    keep_contacts: bool,
    now: datetime,
    duplicate_window: timedelta,
) -> bool:
    """Положить файл последним снимком отеля; `False` — повтор того же файла, ничего не менялось.

    `keep_contacts=False` — почта и язык отбрасываются здесь, до записи; у брони с заездом
    дальше `CONTACTS_DAYS_AHEAD` — тоже.
    """
    last_day = now.date() + timedelta(days=CONTACTS_DAYS_AHEAD)
    with tenant_context(tenant_id):
        async with session_scope() as session:
            # FOR UPDATE: два одновременных файла не примут один повтор дважды.
            current = await session.get(PmsArrivalReport, tenant_id, with_for_update=True)
            if (
                current is not None
                and current.content_sha256 == digest
                and now - current.taken_at < duplicate_window
            ):
                return False
            source_id = uuid.uuid4()
            contacts = {
                row.booking_ref: {"email": row.email, "lang": row.lang}
                for row in rows
                if keep_contacts
                and row.arrival <= last_day
                and (row.email is not None or row.lang is not None)
            }
            values: dict[str, Any] = {
                "source_id": source_id,
                "taken_at": now,
                "content_sha256": digest,
                "rows": [
                    {"booking_ref": row.booking_ref, "arrival": row.arrival.isoformat()}
                    for row in rows
                ],
                "contacts_ciphertext": (
                    encrypt_field(json.dumps(contacts), _contacts_aad(tenant_id, source_id))
                    if contacts
                    else None
                ),
            }
            # Upsert: первый файл отеля заводит строку, и два первых файла разом не столкнутся.
            await session.execute(
                insert(PmsArrivalReport)
                .values(tenant_id=tenant_id, **values)
                .on_conflict_do_update(index_elements=[PmsArrivalReport.tenant_id], set_=values)
            )
    return True


async def load_arrivals(tenant_id: uuid.UUID) -> PmsArrivals | None:
    """Последний принятый отчёт заездов отеля без почты и языка; файлов не было — `None`."""
    report = await _last_report(tenant_id)
    return None if report is None else _arrivals(report, {})


async def load_arrival_contacts(tenant_id: uuid.UUID) -> PmsArrivals | None:
    """Тот же отчёт с почтой и языком — для письма до заезда; файлу больше суток — `None`.

    Шифртекст почты не читается (ключ сменили) — строки без почты и WARNING: письмо без
    адреса не уходит, у гостя остаётся листок.
    """
    report = await _last_report(tenant_id)
    if report is None or utc_now() - report.taken_at >= ARRIVAL_CONTACTS_TTL:
        return None
    return _arrivals(report, _read_contacts(tenant_id, report))


async def _last_report(tenant_id: uuid.UUID) -> PmsArrivalReport | None:
    with tenant_context(tenant_id):
        async with session_scope() as session:
            return await session.get(PmsArrivalReport, tenant_id)


def _arrivals(report: PmsArrivalReport, contacts: dict[str, dict[str, Any]]) -> PmsArrivals:
    return PmsArrivals(
        source_id=report.source_id,
        taken_at=report.taken_at,
        rows=tuple(
            _row_from_json(row, contacts.get(row["booking_ref"], {})) for row in report.rows
        ),
    )


async def purge_arrival_contacts(*, now: datetime | None = None) -> int:
    """Шаг воркера: стереть почту и язык из снимков заездов; вернуть число отелей, где стёрто.

    Стирается у отеля, где письма выключены (или конфиг не читается), и у файла старше суток.
    Сбой одного отеля не останавливает остальных, исключений шаг наружу не бросает
    (ERR-PMS-006).
    """
    moment = now if now is not None else utc_now()
    try:
        async with platform_session_scope() as session:
            tenant_ids = await list_configured_tenant_ids(session)
    except Exception:  # шаг воркера не роняет цикл: повтор — через интервал сверки
        logger.error(
            "pms_arrival_contacts_purge_failed",
            error_code=ERR_PMS_CONTACTS_PURGE_FAILED,
            exc_info=True,
        )
        return 0
    purged = 0
    for tenant_id in tenant_ids:
        try:
            purged += await _purge_tenant(tenant_id, moment)
        except Exception:
            logger.error(
                "pms_arrival_contacts_purge_failed",
                error_code=ERR_PMS_CONTACTS_PURGE_FAILED,
                tenant_id=str(tenant_id),
                exc_info=True,
            )
    return purged


async def _purge_tenant(tenant_id: uuid.UUID, now: datetime) -> int:
    keep = await arrival_contacts_wanted(tenant_id)
    with tenant_context(tenant_id):
        async with session_scope() as session:
            statement = update(PmsArrivalReport).where(
                PmsArrivalReport.tenant_id == tenant_id,
                PmsArrivalReport.contacts_ciphertext.is_not(None),
            )
            if keep:
                statement = statement.where(PmsArrivalReport.taken_at < now - ARRIVAL_CONTACTS_TTL)
            result = await session.execute(statement.values(contacts_ciphertext=None))
    erased = int(getattr(result, "rowcount", 0) or 0)
    if erased:
        logger.info(
            "pms_arrival_contacts_purged",
            tenant_id=str(tenant_id),
            reason="stale" if keep else "messages_off",
        )
    return erased


def _arrival_columns(header: list[str]) -> dict[str, int]:
    names = [name.strip().lower() for name in header]
    if len(set(names)) != len(names):
        raise ReportRejectedError("header", 1)
    allowed = (*ARRIVAL_COLUMNS, *ARRIVAL_OPTIONAL_COLUMNS)
    if any(name not in allowed for name in names) or any(
        name not in names for name in ARRIVAL_COLUMNS
    ):
        raise ReportRejectedError("arrival_columns", 1)
    return {name: index for index, name in enumerate(names)}


def _arrival_row(cells: list[str], columns: dict[str, int], line: int) -> PmsArrivalRow:
    if len(cells) != len(columns):
        raise ReportRejectedError("row_shape", line)
    values = {name: cells[index].strip() for name, index in columns.items()}
    if any(not values[name] for name in ARRIVAL_COLUMNS):
        raise ReportRejectedError("empty_cell", line)
    if len(values["confirmation_no"]) > MAX_BOOKING_REF_LENGTH:
        raise ReportRejectedError("booking_ref", line)
    return PmsArrivalRow(
        booking_ref=values["confirmation_no"],
        arrival=_date(values["arrival"], line),
        email=_email(values.get("email", "")),
        lang=_lang(values.get("lang", "")),
    )


def _email(value: str) -> str | None:
    """Адрес из ячейки или `None`: пусто или не адрес — строка без почты (докстринг модуля)."""
    if len(value) > MAX_EMAIL_LENGTH or not _EMAIL.fullmatch(value):
        return None
    return value


def _lang(value: str) -> str | None:
    """Код языка ISO 639-1 в нижнем регистре или `None`."""
    code = value.lower()
    return code if len(code) == 2 and code.isascii() and code.isalpha() else None


def _contacts_aad(tenant_id: uuid.UUID, source_id: uuid.UUID) -> str:
    # AAD — файл, а не строка отеля: шифртекст прежнего файла под новым `source_id` не прочтётся.
    return field_aad(tenant_id, _TABLE, source_id, _CONTACTS_COLUMN)


def _read_contacts(tenant_id: uuid.UUID, report: PmsArrivalReport) -> dict[str, dict[str, Any]]:
    if report.contacts_ciphertext is None:
        return {}
    try:
        plaintext = decrypt_field(
            report.contacts_ciphertext, _contacts_aad(tenant_id, report.source_id)
        )
    except AppError as error:
        logger.warning("pms_arrival_contacts_unreadable", error_code=error.code)
        return {}
    contacts: dict[str, dict[str, Any]] = json.loads(plaintext)
    return contacts


def _row_from_json(row: dict[str, Any], contact: dict[str, Any]) -> PmsArrivalRow:
    return PmsArrivalRow(
        booking_ref=row["booking_ref"],
        arrival=date.fromisoformat(row["arrival"]),
        email=contact.get("email"),
        lang=contact.get("lang"),
    )
