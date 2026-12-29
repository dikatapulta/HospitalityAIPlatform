"""Распределение поступления и подтверждение оплаты (spec 0107 §4) — решает человек (P-9).

«Отнести к вехе…» (`work` в отделе вехи): одна или несколько вех, в том числе запросов другого
отдела; поступление «в» — к предоплате и остатку открытого запроса, «из» (возврат клиенту) —
к вехе возврата. Сумма распределений не больше поступления: замок строки поступления и CHECK
`allocated_within_amount` (ERR-SALES-040, и при гонке); к вехе — не больше её неотнесённого
остатка. Снять можно только неподтверждённое (043).

«Подтвердить оплату» — полномочие `confirm_payment` в отделе вехи и окно подтверждения
`platform/staff_confirm` (канон `timesheet/periods.py`): `begin_confirm_allocation` открывает
окно на распределения одного поступления, `confirm_allocation` принимает ключ или пароль и под
замком проверяет, что подтверждаемое не изменилось. Возможный повтор без ответа человека — 042.
Подтверждённые деньги закрывают вехи и ставят «Предоплата получена» / «Оплата получена».
Кто имеет оба полномочия, относит и подтверждает одним окном кабинета: распределение, затем
подтверждение тех же строк.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from decimal import Decimal
from typing import TYPE_CHECKING, Final

from sqlalchemy import func, select
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    ERR_SALES_ALLOCATION_CONFIRMED,
    ERR_SALES_OVER_ALLOCATED,
    ERR_SALES_POSSIBLE_DUPLICATE,
    invalid_transition,
    load_inquiry,
    money_conflict,
    not_found,
    require,
    require_open,
    sales_config,
)
from hospitality.modules.sales.events import SalesPaymentConfirmed
from hospitality.modules.sales.models import PaymentKind, SalesInquiry, SalesPayment
from hospitality.modules.sales.money import sync_money_steps
from hospitality.modules.sales.money_models import (
    ReceiptDirection,
    SalesReceipt,
    SalesReceiptAllocation,
)
from hospitality.modules.sales.money_schemas import (
    AllocationConfirm,
    AllocationPart,
    PasskeyAnswer,
    PasswordAnswer,
    ReceiptRead,
)
from hospitality.modules.sales.payment_links import revoke_links_of
from hospitality.modules.sales.receipt_match import build_receipt_read, find_duplicates
from hospitality.modules.sales.receipts import load_receipt, require_received
from hospitality.modules.sales.schemas import SalesActor
from hospitality.modules.sales.substitution import load_sales_actor
from hospitality.platform.config import TenantConfig
from hospitality.platform.sales_access import SalesPermission
from hospitality.platform.staff_confirm import (
    ConfirmationProof,
    ConfirmationRequest,
    ConfirmationSubject,
    begin_confirmation,
    confirm_with_passkey,
    confirm_with_password,
    content_sha256,
)
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.events import publish
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

ACTION_CONFIRM: Final = "sales_payment_confirm"


def _invalid(message: str) -> AppError:
    return AppError(code=VALIDATION_ERROR_CODE, message=message, status_code=422)


async def _allocated_to(session: AsyncSession, payment_id: uuid.UUID) -> Decimal:
    total = await session.scalar(
        select(func.sum(SalesReceiptAllocation.amount)).where(
            SalesReceiptAllocation.payment_id == payment_id
        )
    )
    return total or Decimal(0)


async def _target(
    session: AsyncSession, actor: SalesActor, receipt: SalesReceipt, part: AllocationPart
) -> SalesPayment:
    """Веха, к которой сотрудник вправе отнести эту часть поступления (замок строки вехи)."""
    payment = await session.get(
        SalesPayment, part.payment_id, with_for_update=True, populate_existing=True
    )
    if payment is None:
        raise not_found("Payment")
    row = await load_inquiry(session, actor, payment.inquiry_id)
    require(actor, SalesPermission.WORK, row.department)
    refund = payment.kind is PaymentKind.REFUND
    if refund != (receipt.direction is ReceiptDirection.OUT):
        raise _invalid("Incoming money goes to payments, outgoing — to refunds")
    if not refund:
        require_open(row)
    if await _allocated_to(session, payment.id) + part.amount > payment.amount:
        raise _invalid("Allocation exceeds what is left on the payment")
    return payment


async def allocate_receipt(
    actor: SalesActor, receipt_id: uuid.UUID, parts: Sequence[AllocationPart]
) -> ReceiptRead:
    """«Отнести к вехе…» — без подтверждения: оплатой это ещё не стало."""
    config = await sales_config(actor)
    if not parts or len({p.payment_id for p in parts}) != len(parts):
        raise _invalid("One part per payment, at least one")
    async with session_scope() as session:
        receipt = await load_receipt(session, actor, receipt_id, lock=True)
        require_received(receipt)
        total = sum((p.amount for p in parts), Decimal(0))
        if receipt.allocated_amount + total > receipt.amount:
            raise money_conflict(ERR_SALES_OVER_ALLOCATED, "Allocated more than the receipt")
        for part in sorted(parts, key=lambda p: p.payment_id):
            payment = await _target(session, actor, receipt, part)
            session.add(
                SalesReceiptAllocation(
                    receipt_id=receipt.id,
                    payment_id=payment.id,
                    amount=part.amount,
                    allocated_by_user_id=actor.user_id,
                )
            )
        receipt.allocated_amount += total
        await session.flush()
        read = await build_receipt_read(session, actor, receipt, config)
    logger.info(
        "sales.receipt_allocated",
        receipt_id=str(receipt_id),
        payment_ids=[str(p.payment_id) for p in parts],
        actor_user_id=str(actor.user_id),
    )
    return read


async def remove_allocation(actor: SalesActor, allocation_id: uuid.UUID) -> ReceiptRead:
    """Снять неподтверждённое распределение (`work` в отделе вехи); подтверждённое — 043:
    исправление — возвратом или новой записью с причиной."""
    config = await sales_config(actor)
    async with session_scope() as session:
        allocation = await session.get(SalesReceiptAllocation, allocation_id)
        if allocation is None:
            raise not_found("Allocation")
        receipt = await load_receipt(session, actor, allocation.receipt_id, lock=True)
        try:
            await session.refresh(allocation, with_for_update=True)
        except InvalidRequestError:  # параллельное «Снять» успело первым — строки уже нет
            raise not_found("Allocation") from None
        payment = await session.get(SalesPayment, allocation.payment_id)
        assert payment is not None
        row = await load_inquiry(session, actor, payment.inquiry_id)
        require(actor, SalesPermission.WORK, row.department)
        if allocation.confirmed_at is not None:
            raise money_conflict(
                ERR_SALES_ALLOCATION_CONFIRMED, "Confirmed allocation is not removed"
            )
        receipt.allocated_amount -= allocation.amount
        await session.delete(allocation)
        await session.flush()
        read = await build_receipt_read(session, actor, receipt, config)
    logger.info(
        "sales.allocation_removed",
        allocation_id=str(allocation_id),
        receipt_id=str(read.id),
        actor_user_id=str(actor.user_id),
    )
    return read


def confirm_subject(
    receipt: SalesReceipt, allocations: Sequence[SalesReceiptAllocation]
) -> ConfirmationSubject:
    """Что подтверждает окно: поступление и его распределения — веха и сумма каждого."""
    parts = sorted(f"{a.id}:{a.payment_id}:{a.amount}" for a in allocations)
    return ConfirmationSubject(
        tenant_id=current_tenant_id(),
        record_id=receipt.id,
        action=ACTION_CONFIRM,
        content_sha256=content_sha256(str(receipt.id), str(receipt.amount), *parts),
    )


async def _confirmable(
    session: AsyncSession,
    actor: SalesActor,
    data: AllocationConfirm,
    config: TenantConfig,
    *,
    lock: bool = False,
) -> tuple[SalesReceipt, list[SalesReceiptAllocation], dict[uuid.UUID, uuid.UUID | None]]:
    """Поступление и его неподтверждённые распределения, которые сотрудник вправе подтвердить;
    за кого он действует — по вехе."""
    receipt = await load_receipt(session, actor, data.receipt_id, lock=lock)
    require_received(receipt)
    query = select(SalesReceiptAllocation).where(
        SalesReceiptAllocation.id.in_(data.allocation_ids),
        SalesReceiptAllocation.receipt_id == receipt.id,
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    allocations = list(await session.scalars(query))
    if len(allocations) != len(data.allocation_ids):
        raise not_found("Allocation")
    behalf: dict[uuid.UUID, uuid.UUID | None] = {}
    for allocation in allocations:
        if allocation.confirmed_at is not None:
            raise invalid_transition("Allocation is already confirmed")
        payment = await session.get(SalesPayment, allocation.payment_id)
        assert payment is not None
        row = await load_inquiry(session, actor, payment.inquiry_id)
        behalf[allocation.id] = require(actor, SalesPermission.CONFIRM_PAYMENT, row.department)
    if await find_duplicates(session, receipt, config.sales.receipt_match_days):
        raise money_conflict(
            ERR_SALES_POSSIBLE_DUPLICATE, "Answer first whether this is the same receipt"
        )
    return receipt, allocations, behalf


async def begin_confirm_allocation(
    staff: StaffContext, data: AllocationConfirm
) -> ConfirmationRequest:
    """Окно «Подтвердить оплату {сумма}» на распределения одного поступления."""
    actor = await load_sales_actor(staff)
    config = await sales_config(actor)
    async with session_scope() as session:
        receipt, allocations, _ = await _confirmable(session, actor, data, config)
        subject = confirm_subject(receipt, allocations)
    return await begin_confirmation(staff, subject)


async def confirm_allocation(
    staff: StaffContext, data: AllocationConfirm, answer: PasskeyAnswer | PasswordAnswer
) -> ReceiptRead:
    """Принять подтверждение: распределения подтверждены, доказательство окна — рядом. Отказ
    окна — ERR-AUTH-017 (бюджет пароля — ERR-AUTH-006); подтверждаемое изменилось — 002."""
    actor = await load_sales_actor(staff)
    config = await sales_config(actor)
    async with session_scope() as session:
        receipt, allocations, _ = await _confirmable(session, actor, data, config)
        subject = confirm_subject(receipt, allocations)
    proof = await confirm_answer(staff, subject, answer)
    async with session_scope() as session:
        receipt, allocations, behalf = await _confirmable(session, actor, data, config, lock=True)
        if confirm_subject(receipt, allocations) != subject:
            raise invalid_transition("Allocations changed after the confirmation window opened")
        confirmed_at = utc_now()
        payments: dict[uuid.UUID, SalesPayment] = {}
        for allocation in allocations:
            allocation.confirmed_by_user_id = actor.user_id
            allocation.confirmed_at = confirmed_at
            allocation.on_behalf_of_user_id = behalf[allocation.id]
            allocation.proof = proof.model_dump(mode="json")
            payment = await session.get(SalesPayment, allocation.payment_id)
            assert payment is not None
            payments[payment.id] = payment
        await session.flush()
        for payment in payments.values():
            await publish(
                session,
                SalesPaymentConfirmed(
                    payment_id=payment.id,
                    inquiry_id=payment.inquiry_id,
                    kind=payment.kind,
                    receipt_id=receipt.id,
                ),
            )
        for inquiry_id in {p.inquiry_id for p in payments.values()}:
            row = await session.get(SalesInquiry, inquiry_id)
            assert row is not None
            await sync_money_steps(session, actor, row)
        read = await build_receipt_read(session, actor, receipt, config)
    # Деньги пришли — живая ссылка вехи взяла бы их второй раз.
    await revoke_links_of(actor, list(payments), reason="payment_confirmed")
    logger.info(
        "sales.payment_confirmed",
        receipt_id=str(read.id),
        allocation_ids=[str(a.id) for a in allocations],
        method=proof.method.value,
        actor_user_id=str(actor.user_id),
        on_behalf_of_user_ids=sorted({str(b) for b in behalf.values() if b}),
    )
    return read


async def confirm_answer(
    staff: StaffContext, subject: ConfirmationSubject, answer: PasskeyAnswer | PasswordAnswer
) -> ConfirmationProof:
    if isinstance(answer, PasskeyAnswer):
        return await confirm_with_passkey(
            staff, subject, challenge_id=answer.challenge_id, credential_json=answer.credential_json
        )
    return await confirm_with_password(
        staff,
        subject,
        challenge_id=answer.challenge_id,
        password=answer.password,
        client_ip=answer.client_ip,
        device_token=answer.device_token,
    )
