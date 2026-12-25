"""Поступления (spec 0107 §4, §6): записать, принять снимок порта, «Не наша оплата»,
«Это то же поступление» и «Это другое».

**Поступление — не оплата.** Новое поступление — «Получена информация об оплате» и событие
`SalesReceiptRecorded`: подписчик задач (#1514) ставит задачу менеджеру запроса. Ни отметки шага,
ни брони зала оно не меняет — относит и подтверждает человек (`allocations.py`). Пришло по
запросу в статусе «Отказ» — пометка «Оплата по закрытому запросу».

Рукой — «Добавить поступление» (ведёт отдел или подтверждает оплату); 1С и провайдер —
`ingest_receipts` по снимку порта, без сотрудника: ключ повтора (отель, источник, внешний id) —
тот же файл и то же уведомление строк не прибавляют (P-8). Порты — #1520 (1С) и оплата по
ссылке (`link_receipts.py`); проверку прав на загрузку файла делает вызывающий маршрут.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    ERR_SALES_RECEIPT_SETTLED,
    forbidden,
    invalid_transition,
    load_config,
    load_inquiry,
    money_conflict,
    not_found,
    sales_config,
)
from hospitality.modules.sales.events import SalesReceiptRecorded
from hospitality.modules.sales.models import InquiryStatus, SalesInquiry, SalesPayment
from hospitality.modules.sales.money import money_hands
from hospitality.modules.sales.money_models import (
    ReceiptSource,
    ReceiptState,
    SalesReceipt,
)
from hospitality.modules.sales.money_schemas import (
    ForeignMark,
    IngestResult,
    ReceiptCreate,
    ReceiptIncoming,
    ReceiptRead,
)
from hospitality.modules.sales.receipt_match import build_receipt_read, receipt_departments
from hospitality.modules.sales.schemas import SalesActor
from hospitality.modules.sales.steps import is_open
from hospitality.platform.sales_access import SalesDepartment
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.events import publish
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


async def load_receipt(
    session: AsyncSession, actor: SalesActor, receipt_id: uuid.UUID, *, lock: bool = False
) -> SalesReceipt:
    """Поступление, которое сотрудник видит: по отделу запроса и вех; «Без запроса» — любой
    с отметкой раздела. `lock` — замок строки: распределение меняет её сумму."""
    receipt = await session.get(
        SalesReceipt, receipt_id, with_for_update=lock, populate_existing=lock
    )
    if receipt is None:
        raise not_found("Receipt")
    departments = await receipt_departments(session, receipt)
    if departments and not any(actor.can_view(d) for d in departments):
        raise not_found("Receipt")
    return receipt


async def require_hands(session: AsyncSession, actor: SalesActor, receipt: SalesReceipt) -> None:
    """Решить судьбу поступления — ведёт его отдел или подтверждает в нём оплату, иначе 006."""
    if not money_hands(actor, await receipt_departments(session, receipt)):
        raise forbidden("Sales access does not allow handling receipts")


async def _closed_inquiry(
    session: AsyncSession, inquiry_id: uuid.UUID | None, source: ReceiptSource
) -> bool:
    """«Оплата по закрытому запросу»: «Отказ», а у оплаты по ссылке — любой закрытый статус:
    при закрытии ссылку отзывают, и такая оплата — всегда неожиданность."""
    if inquiry_id is None:
        return False
    row = await session.get(SalesInquiry, inquiry_id)
    if row is None:
        return False
    if source is ReceiptSource.PROVIDER:
        return not is_open(row.status)
    return row.status is InquiryStatus.LOST


async def _recorded(session: AsyncSession, receipt: SalesReceipt) -> None:
    await publish(
        session,
        SalesReceiptRecorded(
            receipt_id=receipt.id,
            inquiry_id=receipt.inquiry_id,
            direction=receipt.direction,
            source=receipt.source,
            closed_inquiry=receipt.closed_inquiry,
        ),
    )


async def record_receipt(actor: SalesActor, data: ReceiptCreate) -> ReceiptRead:
    """«Добавить поступление» рукой: из карточки запроса или во вкладке «Деньги»."""
    config = await sales_config(actor)
    async with session_scope() as session:
        departments: set[SalesDepartment] = set()
        if data.inquiry_id is not None:
            row = await load_inquiry(session, actor, data.inquiry_id)
            departments = {row.department}
        if not money_hands(actor, departments):
            raise forbidden("Sales access does not allow recording receipts")
        receipt = SalesReceipt(
            inquiry_id=data.inquiry_id,
            direction=data.direction,
            source=ReceiptSource.MANUAL,
            received_on=data.received_on,
            amount=data.amount,
            payer_name=data.payer_name,
            payer_bin_iin=data.payer_bin_iin,
            purpose=data.purpose,
            external_id=data.basis,
            closed_inquiry=await _closed_inquiry(session, data.inquiry_id, ReceiptSource.MANUAL),
            created_by_user_id=actor.user_id,
        )
        session.add(receipt)
        await session.flush()
        await _recorded(session, receipt)
        read = await build_receipt_read(session, actor, receipt, config)
    logger.info(
        "sales.receipt_recorded",
        receipt_id=str(read.id),
        inquiry_id=str(read.inquiry_id) if read.inquiry_id else None,
        source=read.source.value,
        direction=read.direction.value,
        closed_inquiry=read.closed_inquiry,
        actor_user_id=str(actor.user_id),
    )
    return read


async def ingest_receipts(source: ReceiptSource, rows: Sequence[ReceiptIncoming]) -> IngestResult:
    """Снимок порта — строки выгрузки 1С или уведомления провайдера — в поступления.
    Идемпотентно: строка с уже записанным внешним id — повтор, новой строки нет. Веха по
    ссылке провайдера даёт запрос; чужой или неизвестный id вехи — поступление без запроса."""
    if source is ReceiptSource.MANUAL:
        raise AppError(
            code=VALIDATION_ERROR_CODE,
            message="Manual receipts are recorded by hand",
            status_code=422,
        )
    # Уведомление провайдера записывается и при выключенном разделе: деньги уже у отеля.
    await load_config(check_flag=source is not ReceiptSource.PROVIDER)
    created = 0
    async with session_scope() as session:
        for row in rows:
            payment = await session.get(SalesPayment, row.payment_id) if row.payment_id else None
            inquiry_id = payment.inquiry_id if payment is not None else None
            receipt_id = await session.scalar(
                insert(SalesReceipt)
                .values(
                    id=uuid.uuid4(),
                    inquiry_id=inquiry_id,
                    direction=row.direction,
                    source=source,
                    state=ReceiptState.RECEIVED,
                    received_on=row.received_on,
                    amount=row.amount,
                    payer_name=row.payer_name or None,
                    payer_bin_iin=row.payer_bin_iin,
                    purpose=row.purpose or None,
                    external_id=row.external_id,
                    closed_inquiry=await _closed_inquiry(session, inquiry_id, source),
                )
                .on_conflict_do_nothing(
                    index_elements=["tenant_id", "source", "external_id"],
                    index_where=text("source <> 'manual'"),
                )
                .returning(SalesReceipt.id)
            )
            if receipt_id is None:
                continue
            created += 1
            receipt = await session.get(SalesReceipt, receipt_id)
            assert receipt is not None
            await _recorded(session, receipt)
    result = IngestResult(created=created, repeated=len(rows) - created)
    logger.info(
        "sales.receipts_ingested",
        source=source.value,
        created=result.created,
        repeated=result.repeated,
    )
    return result


async def get_receipt(actor: SalesActor, receipt_id: uuid.UUID) -> ReceiptRead:
    config = await sales_config(actor)
    async with session_scope() as session:
        receipt = await load_receipt(session, actor, receipt_id)
        return await build_receipt_read(session, actor, receipt, config)


def require_received(receipt: SalesReceipt) -> None:
    """«Не наша» или «то же» уже учтено иначе — 041."""
    if receipt.state is not ReceiptState.RECEIVED:
        raise money_conflict(ERR_SALES_RECEIPT_SETTLED, f"Receipt is {receipt.state.value}")


async def mark_receipt_foreign(
    actor: SalesActor, receipt_id: uuid.UUID, data: ForeignMark
) -> ReceiptRead:
    """«Не наша оплата» с причиной — только поступлению без запроса и без распределений;
    в суммах его больше нет."""
    config = await sales_config(actor)
    async with session_scope() as session:
        receipt = await load_receipt(session, actor, receipt_id, lock=True)
        await require_hands(session, actor, receipt)
        require_received(receipt)
        if receipt.inquiry_id is not None or receipt.allocated_amount > 0:
            raise invalid_transition("Only a receipt without an inquiry is marked as foreign")
        receipt.state = ReceiptState.FOREIGN
        receipt.foreign_reason = data.reason
        _decided(receipt, actor)
        await session.flush()
        read = await build_receipt_read(session, actor, receipt, config)
    logger.info(
        "sales.receipt_marked_foreign", receipt_id=str(receipt_id), actor_user_id=str(actor.user_id)
    )
    return read


async def link_same_receipt(
    actor: SalesActor, receipt_id: uuid.UUID, original_id: uuid.UUID
) -> ReceiptRead:
    """«Это то же поступление»: `receipt_id` — повтор `original_id`, в суммах один раз.
    Повтор не должен быть отнесён (сначала снять распределение — 002); сумма и направление
    совпадают, иначе это не тот же перевод (422)."""
    config = await sales_config(actor)
    if receipt_id == original_id:
        raise AppError(code=VALIDATION_ERROR_CODE, message="Same receipt", status_code=422)
    async with session_scope() as session:
        first, second = sorted((receipt_id, original_id))
        locked = {
            first: await load_receipt(session, actor, first, lock=True),
            second: await load_receipt(session, actor, second, lock=True),
        }
        receipt, original = locked[receipt_id], locked[original_id]
        await require_hands(session, actor, receipt)
        require_received(receipt)
        require_received(original)
        if (receipt.amount, receipt.direction) != (original.amount, original.direction):
            raise AppError(
                code=VALIDATION_ERROR_CODE,
                message="Linked receipts differ in amount or direction",
                status_code=422,
            )
        if receipt.allocated_amount > 0:
            raise invalid_transition("Remove allocations of the repeated receipt first")
        receipt.state = ReceiptState.DUPLICATE
        receipt.same_as_receipt_id = original.id
        _decided(receipt, actor)
        await session.flush()
        read = await build_receipt_read(session, actor, receipt, config)
    logger.info(
        "sales.receipt_linked_same",
        receipt_id=str(receipt_id),
        original_id=str(original_id),
        actor_user_id=str(actor.user_id),
    )
    return read


async def mark_receipts_different(
    actor: SalesActor, receipt_id: uuid.UUID, other_id: uuid.UUID
) -> ReceiptRead:
    """«Это другое»: пара больше не предлагается как повтор, подтверждать можно."""
    config = await sales_config(actor)
    async with session_scope() as session:
        first, second = sorted((receipt_id, other_id))
        locked = {
            first: await load_receipt(session, actor, first, lock=True),
            second: await load_receipt(session, actor, second, lock=True),
        }
        receipt, other = locked[receipt_id], locked[other_id]
        await require_hands(session, actor, receipt)
        if other.id not in receipt.not_same_receipt_ids:
            receipt.not_same_receipt_ids = [*receipt.not_same_receipt_ids, other.id]
        if receipt.id not in other.not_same_receipt_ids:
            other.not_same_receipt_ids = [*other.not_same_receipt_ids, receipt.id]
        await session.flush()
        read = await build_receipt_read(session, actor, receipt, config)
    logger.info(
        "sales.receipts_marked_different",
        receipt_id=str(receipt_id),
        other_id=str(other_id),
        actor_user_id=str(actor.user_id),
    )
    return read


def _decided(receipt: SalesReceipt, actor: SalesActor) -> None:
    receipt.decided_by_user_id = actor.user_id
    receipt.decided_at = utc_now()
