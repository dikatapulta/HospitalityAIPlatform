"""«Данные счёта для 1С» и «Строки для акта» — файлы направления «продажи» порта 1С (spec 0100 §5).

Обе выгрузки — полномочие `transfer_accounting` в отделе запроса (spec 0108 §3): видит, но не
вправе — 006, чужой отдел — 001. «Строки для акта» несут ФИО гостей из списка, поэтому это ещё
и выгрузка списка гостей: `export_pd` и строка журнала выгрузок (`exports.record_export`), как у
«Скачать список». «Данные счёта» — по версии, которую принял клиент, и реквизитам плательщика,
проверенным бухгалтером (spec 0052 Р-2). Снимок собирает модуль (`accounting_lines.py`),
адаптер ничего не считает. Файл не хранится: собран, отдан, забыт. Не собрать — 409
ERR-SALES-080 / 081, причина — ключом; в тексте и логе нет ни ФИО, ни реквизитов.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Final

from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    acting,
    hotel_today,
    load_inquiry,
    not_found,
    require,
    sales_config,
)
from hospitality.modules.sales.accounting_lines import (
    InvoiceProblem,
    SaleLinesProblem,
    compose_sale_lines,
    invoice_lines,
    last_departure,
    room_lines,
)
from hospitality.modules.sales.client_models import (
    SalesAgreement,
    SalesClient,
    SalesClientRequisites,
)
from hospitality.modules.sales.exports import record_export
from hospitality.modules.sales.handover_schemas import ExportKind
from hospitality.modules.sales.models import SalesInquiry
from hospitality.modules.sales.quote_models import QuoteStatus, SalesQuote
from hospitality.modules.sales.quote_schemas import QuoteLineRead
from hospitality.modules.sales.quotes import quote_lines
from hospitality.modules.sales.rooming import latest_version, version_rows
from hospitality.modules.sales.schemas import SalesActor
from hospitality.platform.sales_access import SalesPermission
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_sales_accounting_file
from hospitality.shared.ports.accounting.core import CounterpartyRequisites, ExportFile
from hospitality.shared.ports.accounting.sales import (
    InvoiceRequest,
    SaleLines,
    get_sales_accounting,
)

logger = get_logger(module=__name__)

ERR_SALES_INVOICE_REFUSED: Final = "ERR-SALES-080"
ERR_SALES_SALE_LINES_REFUSED: Final = "ERR-SALES-081"
CONTRACT: Final = "№ {number}, действует с {start:%d.%m.%Y} по {end:%d.%m.%Y}"


class AccountingState(BaseModel):
    """Что кнопкам «Для 1С» карточки: принятая версия, можно ли собрать каждый лист и почему
    нет. `sale_lines_allowed` — есть ли ещё и `export_pd`; `lines_off` — номера строк списка
    гостей без строки версии (без имён); `departure` — последний выезд по версии."""

    accepted_quote_id: uuid.UUID | None
    invoice_problem: InvoiceProblem | None
    sale_lines_allowed: bool
    sale_lines_problem: SaleLinesProblem | None
    lines_off: list[int]
    departure: date | None


def _refused(code: str, kind: str, problem: str) -> AppError:
    record_sales_accounting_file(kind, "refused")
    return AppError(code=code, message=f"Accounting file not composed: {problem}", status_code=409)


async def _accepted(session: AsyncSession, inquiry_id: uuid.UUID) -> SalesQuote | None:
    return await session.scalar(
        select(SalesQuote).where(
            SalesQuote.inquiry_id == inquiry_id, SalesQuote.status == QuoteStatus.ACCEPTED
        )
    )


async def _payer(
    session: AsyncSession, row: SalesInquiry
) -> tuple[CounterpartyRequisites | None, InvoiceProblem | None]:
    """Реквизиты плательщика сделки (NULL — «тот же, кто заказчик», spec 0098 §3)."""
    payer_id = row.payer_client_id or row.client_id
    client = await session.get(SalesClient, payer_id) if payer_id else None
    if client is None:
        return None, InvoiceProblem.NO_PAYER
    requisites = await session.scalar(
        select(SalesClientRequisites).where(SalesClientRequisites.client_id == client.id)
    )
    if requisites is None:
        return None, InvoiceProblem.NO_REQUISITES
    if requisites.verified_at is None:
        return None, InvoiceProblem.UNVERIFIED
    return (
        CounterpartyRequisites(
            company_name=client.name,
            bin_iin=client.bin_iin or "",
            address=requisites.legal_address,
            iik=requisites.iik,
            bik=requisites.bik,
            bank_name=requisites.bank_name,
        ),
        None,
    )


async def _contract(session: AsyncSession, client_id: uuid.UUID | None, on_date: date) -> str:
    """Договор плательщика, действующий на первую ночь версии; при двух — начавшийся позже.
    Дня подписания в карточке нет — период действия; договора нет — пусто («не заключён»)."""
    if client_id is None:
        return ""
    agreement = await session.scalar(
        select(SalesAgreement)
        .where(
            SalesAgreement.client_id == client_id,
            SalesAgreement.valid_from <= on_date,
            SalesAgreement.valid_to >= on_date,
        )
        .order_by(SalesAgreement.valid_from.desc())
        .limit(1)
    )
    if agreement is None:
        return ""
    return CONTRACT.format(
        number=agreement.number, start=agreement.valid_from, end=agreement.valid_to
    )


async def _name(session: AsyncSession, client_id: uuid.UUID | None) -> str:
    client = await session.get(SalesClient, client_id) if client_id else None
    return client.name if client else ""


def _first_night(lines: Sequence[QuoteLineRead], row: SalesInquiry, today: date) -> date:
    nights = [line.check_in for line in room_lines(lines) if line.check_in]
    return min(nights, default=row.check_in or today)


async def accounting_state(actor: SalesActor, inquiry_id: uuid.UUID) -> AccountingState | None:
    """Для карточки: None — у сотрудника нет `transfer_accounting` в отделе запроса."""
    config = await sales_config(actor)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id)
        if not actor.can(SalesPermission.TRANSFER_ACCOUNTING, row.department):
            return None
        quote = await _accepted(session, row.id)
        lines = await quote_lines(session, quote.id) if quote else []
        _, payer_problem = await _payer(session, row)
        version = await latest_version(session, row.id)
        rows = await version_rows(session, version.id) if version else []
    departure = last_departure(lines)
    composed = compose_sale_lines(lines, rows)
    sale_problem = composed.problem
    if quote is None:
        sale_problem = SaleLinesProblem.NO_ACCEPTED
    elif departure is not None and departure > hotel_today(config):
        sale_problem = SaleLinesProblem.NOT_DEPARTED
    return AccountingState(
        accepted_quote_id=quote.id if quote else None,
        invoice_problem=InvoiceProblem.NO_ACCEPTED if quote is None else payer_problem,
        sale_lines_allowed=actor.can(SalesPermission.EXPORT_PD, row.department),
        sale_lines_problem=sale_problem,
        lines_off=list(composed.lines_off),
        departure=departure,
    )


async def export_invoice_data(actor: SalesActor, quote_id: uuid.UUID) -> ExportFile:
    """«Данные счёта для 1С» по принятой версии: файл адаптера направления «продажи»."""
    config = await sales_config(actor)
    today = hotel_today(config)
    async with session_scope() as session:
        quote = await session.get(SalesQuote, quote_id)
        if quote is None:
            raise not_found("Quote")
        row = await load_inquiry(session, actor, quote.inquiry_id)
        require(actor, SalesPermission.TRANSFER_ACCOUNTING, row.department)
        if quote.status is not QuoteStatus.ACCEPTED:
            raise _refused(ERR_SALES_INVOICE_REFUSED, "invoice", InvoiceProblem.NO_ACCEPTED)
        payer, problem = await _payer(session, row)
        if payer is None:
            raise _refused(ERR_SALES_INVOICE_REFUSED, "invoice", problem or "no_payer")
        lines = await quote_lines(session, quote.id)
        payer_id = row.payer_client_id or row.client_id
        contract = await _contract(session, payer_id, _first_night(lines, row, today))
        customer = await _name(session, row.client_id)
        recipient = await _name(session, row.recipient_client_id) or customer
    try:
        invoice = InvoiceRequest(
            reference=f"КП П-{row.number}/{quote.version}",
            composed_on=today,
            payer=payer,
            customer=customer,
            recipient=recipient,
            contract=contract,
            prices_include_vat=quote.prices_include_vat,
            lines=invoice_lines(lines),
            total=quote.total,
        )
    except ValidationError as error:
        logger.error(
            "sales.invoice_data_rejected",
            quote_id=str(quote_id),
            error_code=ERR_SALES_INVOICE_REFUSED,
            errors=[item["type"] for item in error.errors(include_input=False)],
        )
        raise _refused(ERR_SALES_INVOICE_REFUSED, "invoice", "snapshot") from None
    exported = await get_sales_accounting().export_invoice_request(invoice)
    record_sales_accounting_file("invoice", "exported")
    logger.info(
        "sales.invoice_data_exported",
        quote_id=str(quote_id),
        inquiry_id=str(row.id),
        lines_count=len(invoice.lines),
        **acting(actor, row.department, SalesPermission.TRANSFER_ACCOUNTING),
    )
    return exported


async def export_sale_lines(actor: SalesActor, inquiry_id: uuid.UUID) -> ExportFile:
    """«Строки для акта» после выезда: номер на строку по последнему списку гостей."""
    config = await sales_config(actor)
    today = hotel_today(config)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id)
        require(actor, SalesPermission.TRANSFER_ACCOUNTING, row.department)
        quote = await _accepted(session, row.id)
        if quote is None:
            raise _refused(ERR_SALES_SALE_LINES_REFUSED, "sale_lines", SaleLinesProblem.NO_ACCEPTED)
        lines = await quote_lines(session, quote.id)
        version = await latest_version(session, row.id)
        rows = await version_rows(session, version.id) if version else []
        customer = await _name(session, row.client_id)
    departure = last_departure(lines)
    if departure is not None and departure > today:
        raise _refused(ERR_SALES_SALE_LINES_REFUSED, "sale_lines", SaleLinesProblem.NOT_DEPARTED)
    composed = compose_sale_lines(lines, rows)
    if composed.problem is not None:
        raise _refused(ERR_SALES_SALE_LINES_REFUSED, "sale_lines", composed.problem)
    try:
        sale = SaleLines(
            reference=f"П-{row.number}",
            composed_on=today,
            customer=customer,
            prices_include_vat=quote.prices_include_vat,
            lines=composed.lines,
            total=sum((line.amount for line in composed.lines), Decimal("0.00")),
        )
    except ValidationError as error:
        logger.error(
            "sales.sale_lines_rejected",
            inquiry_id=str(inquiry_id),
            error_code=ERR_SALES_SALE_LINES_REFUSED,
            errors=[item["type"] for item in error.errors(include_input=False)],
        )
        raise _refused(ERR_SALES_SALE_LINES_REFUSED, "sale_lines", "snapshot") from None
    # Список гостей файлом: `export_pd` и строка журнала — до файла, отказ ничего не отдаёт.
    await record_export(actor, ExportKind.GUESTS, len(sale.lines), department=row.department)
    exported = await get_sales_accounting().export_sale_lines(sale)
    record_sales_accounting_file("sale_lines", "exported")
    logger.info(
        "sales.sale_lines_exported",
        inquiry_id=str(row.id),
        lines_count=len(sale.lines),
        **acting(actor, row.department, SalesPermission.TRANSFER_ACCOUNTING),
    )
    return exported
