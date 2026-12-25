"""«Вернуть клиенту» по оплаченной ссылке (spec 0100 §6, #1528): деньги возвращает провайдер.

Возвращает только сотрудник (P-9, NG-4): `confirm_payment` в отделе запроса, номер записки
(spec 0095) и окно подтверждения `platform/staff_confirm`. Порядок: веха возврата коммитом →
возврат у провайдера с id вехи как ключом повтора → поступление «из», отнесённое к этой вехе и
подтверждённое тем же окном. Провайдер не вернул — веха возврата остаётся в «К возврату»:
«Повторить возврат» с тем же ключом второй раз деньги не отдаст, либо вернуть переводом.

Запрос может быть закрыт: оплата, пришедшая после закрытия, — главный повод для возврата.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Final

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.payments import api as payments_api
from hospitality.modules.sales.access import (
    ERR_SALES_REFUND_WITHOUT_MONEY,
    hotel_today,
    invalid_transition,
    lock_row,
    money_conflict,
    not_found,
    sales_config,
)
from hospitality.modules.sales.allocations import confirm_answer
from hospitality.modules.sales.events import SalesPaymentConfirmed, SalesReceiptRecorded
from hospitality.modules.sales.link_schemas import (
    LinkRefund,
    LinkRefundCreate,
    LinkRefundResult,
    LinkRefundRetry,
    PendingLinkRefund,
    ReceiptRefunds,
)
from hospitality.modules.sales.models import PaymentKind, SalesInquiry, SalesPayment
from hospitality.modules.sales.money_models import (
    ReceiptDirection,
    ReceiptSource,
    ReceiptState,
    SalesReceipt,
    SalesReceiptAllocation,
)
from hospitality.modules.sales.money_schemas import PasskeyAnswer, PasswordAnswer
from hospitality.modules.sales.payment_links import from_minor, to_minor
from hospitality.modules.sales.payments import accepted_quote, refundable
from hospitality.modules.sales.receipt_match import link_payment_id
from hospitality.modules.sales.receipts import load_receipt
from hospitality.modules.sales.schemas import SalesActor
from hospitality.modules.sales.substitution import load_sales_actor
from hospitality.platform.sales_access import SalesPermission
from hospitality.platform.staff_confirm import (
    ConfirmationProof,
    ConfirmationRequest,
    ConfirmationSubject,
    begin_confirmation,
    content_sha256,
)
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.events import publish
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_sales_payment_link
from hospitality.shared.tenancy import current_tenant_id

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

ACTION_LINK_REFUND: Final = "sales_link_refund"
REFUND_PURPOSE: Final = "Возврат по ссылке, платёж {provider_id}"
# Провайдер не вернул: не ответил, отказал или не знает платежа — веха возврата остаётся.
_NOT_REFUNDED: Final = frozenset(
    {
        payments_api.ERR_PAYMENTS_PROVIDER_UNAVAILABLE,
        payments_api.ERR_PAYMENTS_REFUND_REJECTED,
        payments_api.ERR_PAYMENTS_NOT_FOUND,
    }
)


@dataclass(frozen=True)
class _Checked:
    """Возврат, который сотрудник вправе сделать сейчас; `refund_id` — веха при повторе."""

    link: payments_api.PaymentRead
    inquiry_id: uuid.UUID
    amount: Decimal
    refund_id: uuid.UUID | None
    on_behalf_of: uuid.UUID | None


async def _left_unallocated(session: AsyncSession, refund: SalesPayment) -> Decimal:
    allocated = await session.scalar(
        select(func.sum(SalesReceiptAllocation.amount)).where(
            SalesReceiptAllocation.payment_id == refund.id
        )
    )
    return refund.amount - (allocated or Decimal(0))


async def _check(
    session: AsyncSession, actor: SalesActor, receipt_id: uuid.UUID, data: LinkRefund
) -> _Checked:
    """Поступление от ссылки, право `confirm_payment` и сумма: не больше полученного по запросу
    и не больше того, что осталось вернуть по этой ссылке, — иначе 044."""
    receipt = await load_receipt(session, actor, receipt_id)
    link_id = link_payment_id(receipt)
    if link_id is None or receipt.inquiry_id is None:
        raise invalid_transition("Receipt did not come from a payment link")
    link = await payments_api.get_payment(link_id)
    if link is None:
        raise not_found("Payment link")
    if isinstance(data, LinkRefundRetry):
        refund = await session.get(SalesPayment, data.refund_id)
        if (
            refund is None
            or refund.inquiry_id != receipt.inquiry_id
            or refund.id not in {a.refund_id for a in link.refunds}
        ):
            raise not_found("Refund")
        _, behalf = await refundable(session, actor, receipt.inquiry_id, None, closed_too=True)
        if await _left_unallocated(session, refund) < refund.amount:
            raise invalid_transition("Refund is already made")
        return _Checked(link, receipt.inquiry_id, refund.amount, refund.id, behalf)
    _, behalf = await refundable(session, actor, receipt.inquiry_id, data.amount, closed_too=True)
    if data.amount > _refundable_by_link(link):
        raise money_conflict(ERR_SALES_REFUND_WITHOUT_MONEY, "Refund exceeds the link payment")
    return _Checked(link, receipt.inquiry_id, data.amount, None, behalf)


def _refundable_by_link(link: payments_api.PaymentRead) -> Decimal:
    """Оплачено минус возвращённое и возвраты без ответа: провайдер мог их сделать."""
    pending = sum(a.amount_minor for a in link.refunds if not a.done)
    return from_minor(max(link.paid_minor - link.refunded_minor - pending, 0))


def _subject(receipt_id: uuid.UUID, data: LinkRefund) -> ConfirmationSubject:
    parts = (
        ("retry", str(data.refund_id))
        if isinstance(data, LinkRefundRetry)
        else ("create", str(data.amount), data.memo_number)
    )
    return ConfirmationSubject(
        tenant_id=current_tenant_id(),
        record_id=receipt_id,
        action=ACTION_LINK_REFUND,
        content_sha256=content_sha256(*parts),
    )


def _require_provider() -> None:
    """Онлайн-оплаты на контуре нет — возвращать нечем; выключатель новых ссылок не при чём."""
    if not payments_api.online_payments_enabled():
        raise not_found("Payment provider")


async def begin_link_refund(
    staff: StaffContext, receipt_id: uuid.UUID, data: LinkRefund
) -> ConfirmationRequest:
    """Окно «Вернуть {сумма} клиенту» либо «Повторить возврат»."""
    actor = await load_sales_actor(staff)
    await sales_config(actor)
    _require_provider()
    async with session_scope() as session:
        await _check(session, actor, receipt_id, data)
    return await begin_confirmation(staff, _subject(receipt_id, data))


async def refund_by_link(
    staff: StaffContext,
    receipt_id: uuid.UUID,
    data: LinkRefund,
    answer: PasskeyAnswer | PasswordAnswer,
) -> LinkRefundResult:
    """Принять подтверждение и вернуть деньги; провайдер не вернул — `refunded=False`."""
    actor = await load_sales_actor(staff)
    config = await sales_config(actor)
    _require_provider()
    async with session_scope() as session:
        checked = await _check(session, actor, receipt_id, data)
    proof = await confirm_answer(staff, _subject(receipt_id, data), answer)
    async with session_scope() as session:
        # Замок запроса — как у вехи возврата рукой: два возврата не делят одни деньги.
        await lock_row(session, SalesInquiry.id, checked.inquiry_id)
        checked = await _check(session, actor, receipt_id, data)
        refund_id = checked.refund_id
        if refund_id is None:
            refund_id = uuid.uuid4()
            session.add(
                SalesPayment(
                    id=refund_id,
                    inquiry_id=checked.inquiry_id,
                    kind=PaymentKind.REFUND,
                    amount=checked.amount,
                    due_date=hotel_today(config),
                    memo_number=data.memo_number if isinstance(data, LinkRefundCreate) else None,
                    quote_id=await accepted_quote(session, checked.inquiry_id),
                    on_behalf_of_user_id=checked.on_behalf_of,
                    proof=proof.model_dump(mode="json"),
                    created_by_user_id=actor.user_id,
                )
            )
    refunded = await _refund_at_provider(actor, checked, refund_id)
    if refunded:
        await _record_refund(actor, checked, refund_id, proof, hotel_today(config))
    record_sales_payment_link("refunded" if refunded else "refund_failed")
    logger.info(
        "sales.link_refund",
        link_id=str(checked.link.id),
        refund_id=str(refund_id),
        refunded=refunded,
        retry=checked.refund_id is not None,
        method=proof.method.value,
        actor_user_id=str(actor.user_id),
        on_behalf_of_user_id=str(checked.on_behalf_of) if checked.on_behalf_of else None,
    )
    return LinkRefundResult(payment_id=refund_id, refunded=refunded)


async def _refund_at_provider(actor: SalesActor, checked: _Checked, refund_id: uuid.UUID) -> bool:
    try:
        await payments_api.refund_payment(
            checked.link.id,
            amount_minor=to_minor(checked.amount),
            refund_id=refund_id,
            acting_user=actor.staff,
        )
    except AppError as error:
        if error.code not in _NOT_REFUNDED:
            raise
        return False
    return True


async def _record_refund(
    actor: SalesActor,
    checked: _Checked,
    refund_id: uuid.UUID,
    proof: ConfirmationProof,
    today: date,
) -> None:
    """Поступление «из» на возвращённое, отнесённое к вехе возврата и подтверждённое этим же
    окном. Повтор находит строку по ключу `refund:{веха}` и ничего не прибавляет."""
    now = utc_now()
    async with session_scope() as session:
        refund = await session.get(
            SalesPayment, refund_id, with_for_update=True, populate_existing=True
        )
        assert refund is not None
        # Пока провайдер отвечал, к вехе могли отнести перевод рукой: тогда поступление ждёт
        # человека неотнесённым, а не превышает веху.
        own = await _left_unallocated(session, refund) >= checked.amount
        receipt_id = await session.scalar(
            insert(SalesReceipt)
            .values(
                id=uuid.uuid4(),
                inquiry_id=checked.inquiry_id,
                direction=ReceiptDirection.OUT,
                source=ReceiptSource.PROVIDER,
                state=ReceiptState.RECEIVED,
                received_on=today,
                amount=checked.amount,
                allocated_amount=checked.amount if own else Decimal(0),
                purpose=REFUND_PURPOSE.format(provider_id=checked.link.provider_payment_id),
                external_id=f"refund:{refund_id}",
                created_by_user_id=actor.user_id,
            )
            .on_conflict_do_nothing(
                index_elements=["tenant_id", "source", "external_id"],
                index_where=text("source <> 'manual'"),
            )
            .returning(SalesReceipt.id)
        )
        if receipt_id is None:
            return
        await publish(
            session,
            SalesReceiptRecorded(
                receipt_id=receipt_id,
                inquiry_id=checked.inquiry_id,
                direction=ReceiptDirection.OUT,
                source=ReceiptSource.PROVIDER,
            ),
        )
        if not own:
            return
        session.add(
            SalesReceiptAllocation(
                receipt_id=receipt_id,
                payment_id=refund_id,
                amount=checked.amount,
                allocated_by_user_id=actor.user_id,
                confirmed_by_user_id=actor.user_id,
                confirmed_at=now,
                on_behalf_of_user_id=checked.on_behalf_of,
                proof=proof.model_dump(mode="json"),
            )
        )
        await publish(
            session,
            SalesPaymentConfirmed(
                payment_id=refund_id,
                inquiry_id=checked.inquiry_id,
                kind=PaymentKind.REFUND,
                receipt_id=receipt_id,
            ),
        )


async def receipt_refunds(
    actor: SalesActor, receipt_ids: list[uuid.UUID]
) -> dict[uuid.UUID, ReceiptRefunds]:
    """Что можно вернуть по поступлениям от ссылок — для карточек; ключа нет у остальных
    поступлений и у того, кто оплату не подтверждает."""
    await sales_config(actor)
    if not payments_api.online_payments_enabled():
        return {}
    found: dict[uuid.UUID, ReceiptRefunds] = {}
    async with session_scope() as session:
        for receipt_id in receipt_ids:
            receipt = await load_receipt(session, actor, receipt_id)
            link_id = link_payment_id(receipt)
            if link_id is None or receipt.inquiry_id is None:
                continue
            row = await session.get(SalesInquiry, receipt.inquiry_id)
            if row is None or not actor.can(SalesPermission.CONFIRM_PAYMENT, row.department):
                continue
            link = await payments_api.get_payment(link_id)
            if link is None:
                continue
            pending = []
            for attempt in link.refunds:
                refund = await session.get(SalesPayment, attempt.refund_id)
                if refund is not None and await _left_unallocated(session, refund) >= refund.amount:
                    pending.append(PendingLinkRefund(refund_id=refund.id, amount=refund.amount))
            found[receipt_id] = ReceiptRefunds(
                refundable=_refundable_by_link(link), pending=pending
            )
    return found
