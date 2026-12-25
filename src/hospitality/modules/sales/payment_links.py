"""«Ссылка на оплату» вехи (spec 0100 §6, #1528): выпустить, показать, отозвать.

Второй потребитель модуля `payments` (spec 0112) после заказа в номер. Ключ — сама веха: у неё
одна живая ссылка на неотнесённую часть суммы, до конца дня срока вехи. Выпускает и отправляет
клиенту менеджер (`work`); частному заказчику или заказчику без действующего договора — по
договору платят по счёту (ERR-SALES-045). Денег платформа не принимает (NG-3).

Оплата по ссылке отметок не ставит — она становится поступлением (`link_receipts.py`).

**Отзыв.** Платить стало не за что — программа отзывает ссылку сразу после своего действия:
запрос закрыт (`lifecycle.py`, `grouping.py`), принята новая версия предложения
(`quote_flow.py`), веху поправили (`payments.py`), деньги пришли иначе (`allocations.py`).
Действие от провайдера не зависит: не отозвал — карточка говорит, что по ссылке ещё можно
заплатить, а такая оплата придёт поступлением и задачей.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.payments import api as payments_api
from hospitality.modules.sales.access import (
    ERR_SALES_DUE_DATE_PAST,
    ERR_SALES_LINK_REFUSED,
    acting,
    forbidden,
    hotel_today,
    invalid_transition,
    load_inquiry,
    money_conflict,
    not_found,
    require,
    require_open,
    sales_config,
)
from hospitality.modules.sales.client_models import ClientKind, SalesAgreement, SalesClient
from hospitality.modules.sales.link_schemas import LinkState, MilestoneLinks, PaymentLinkRead
from hospitality.modules.sales.models import PaymentKind, SalesInquiry, SalesPayment
from hospitality.modules.sales.money import can_see_money, payment_reads
from hospitality.modules.sales.money_schemas import PaymentRead
from hospitality.modules.sales.schemas import SalesActor
from hospitality.modules.sales.steps import is_open
from hospitality.modules.sales.working_time import day_end
from hospitality.platform.config import TenantConfig
from hospitality.platform.sales_access import SalesPermission
from hospitality.shared.config import get_settings
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_sales_payment_link

logger = get_logger(module=__name__)

PURPOSE: Final = payments_api.PaymentPurpose.SALES_PAYMENT
CURRENCY: Final = "KZT"
RETURN_PATH: Final = "/payments/return"
# Назначение платежа на странице провайдера — видит клиент; без имён и названий.
DESCRIPTIONS: Final = {
    PaymentKind.PREPAYMENT: "Предоплата по запросу П-{number}",
    PaymentKind.BALANCE: "Остаток оплаты по запросу П-{number}",
}
_STATES: Final = {
    payments_api.PaymentStatus.PAID: LinkState.PAID,
    payments_api.PaymentStatus.DECLINED: LinkState.DECLINED,
    payments_api.PaymentStatus.EXPIRED: LinkState.EXPIRED,
    payments_api.PaymentStatus.CANCELLED: LinkState.REVOKED,
    payments_api.PaymentStatus.FAILED: LinkState.FAILED,
}


def payment_links_enabled() -> bool:
    """Новые ссылки выпускаются: свой выключатель раздела и онлайн-оплата контура."""
    return get_settings().enable_sales_payment_links and payments_api.online_payments_enabled()


def to_minor(amount: Decimal) -> int:
    return int(amount * 100)


def from_minor(amount_minor: int) -> Decimal:
    return Decimal(amount_minor) / 100


@dataclass(frozen=True)
class _Terms:
    """На что выпускается ссылка — сверяется ещё раз после ответа провайдера."""

    amount: Decimal
    due_date: date
    description: str


async def pays_by_invoice(session: AsyncSession, row: SalesInquiry, on_date: date) -> bool:
    """Плательщик — компания или агентство с действующим договором: ему выставляют счёт."""
    payer_id = row.payer_client_id or row.client_id
    if payer_id is None:
        return False
    found = await session.scalar(
        select(SalesAgreement.id)
        .join(SalesClient, SalesClient.id == SalesAgreement.client_id)
        .where(
            SalesAgreement.client_id == payer_id,
            SalesClient.kind != ClientKind.PRIVATE,
            SalesAgreement.valid_from <= on_date,
            SalesAgreement.valid_to >= on_date,
        )
        .limit(1)
    )
    return found is not None


async def _terms(actor: SalesActor, payment_id: uuid.UUID, config: TenantConfig) -> _Terms:
    async with session_scope() as session:
        payment = await session.get(SalesPayment, payment_id)
        if payment is None:
            raise not_found("Payment")
        row = await load_inquiry(session, actor, payment.inquiry_id)
        require(actor, SalesPermission.WORK, row.department)
        require_open(row)
        read = next(p for p in await payment_reads(session, [row.id]) if p.id == payment.id)
        left = read.amount - read.allocated
        if read.kind is PaymentKind.REFUND or left <= 0:
            raise money_conflict(ERR_SALES_LINK_REFUSED, "Nothing to pay on this payment")
        today = hotel_today(config)
        if read.due_date < today:
            raise AppError(
                code=ERR_SALES_DUE_DATE_PAST, message="Payment due date has passed", status_code=422
            )
        if await pays_by_invoice(session, row, today):
            raise money_conflict(ERR_SALES_LINK_REFUSED, "Payer has an agreement and is invoiced")
        return _Terms(
            amount=left,
            due_date=read.due_date,
            description=DESCRIPTIONS[read.kind].format(number=row.number),
        )


async def issue_payment_link(actor: SalesActor, payment_id: uuid.UUID) -> PaymentLinkRead:
    """«Ссылка на оплату»: повторное нажатие отдаёт ту же живую ссылку (P-8). По вехе уже
    заплатили ссылкой — ERR-PAYMENTS-003, провайдер не ответил — ERR-PAYMENTS-002."""
    config = await sales_config(actor)
    if not payment_links_enabled():
        raise not_found("Payment link")
    terms = await _terms(actor, payment_id, config)
    try:
        issued = await payments_api.start_payment(
            payments_api.PaymentStart(
                purpose=PURPOSE,
                reference_id=payment_id,
                amount_minor=to_minor(terms.amount),
                currency=CURRENCY,
                description=terms.description,
                return_url=f"{get_settings().public_base_url.rstrip('/')}{RETURN_PATH}",
                expires_at=day_end(terms.due_date, config.tzinfo),
                actor_user_id=actor.user_id,
            )
        )
    except AppError as error:
        if error.code == payments_api.ERR_PAYMENTS_PROVIDER_UNAVAILABLE:
            record_sales_payment_link("refused")
        raise
    # Провайдера спрашивают вне транзакции: за это время веху могли поправить, а запрос —
    # закрыть, и их отзыв этой ссылки ещё не видел.
    if not await _same_terms(actor, payment_id, config, terms):
        await _revoke(actor, issued.payment_id, reason="changed_while_issuing")
        raise invalid_transition("Payment changed while the link was being issued")
    if not issued.reused:
        record_sales_payment_link("issued")
        logger.info(
            "sales.payment_link_issued",
            payment_id=str(payment_id),
            link_id=str(issued.payment_id),
            actor_user_id=str(actor.user_id),
        )
    return await _link(issued.payment_id)


async def _same_terms(
    actor: SalesActor, payment_id: uuid.UUID, config: TenantConfig, terms: _Terms
) -> bool:
    try:
        return await _terms(actor, payment_id, config) == terms
    except AppError:
        return False


async def _link(link_id: uuid.UUID) -> PaymentLinkRead:
    payment = await payments_api.get_payment(link_id)
    read = _link_read(payment, utc_now()) if payment is not None else None
    if read is None:
        raise not_found("Payment link")
    return read


def _link_read(payment: payments_api.PaymentRead, now: datetime) -> PaymentLinkRead | None:
    """None — провайдер ещё не ответил на создание: показывать нечего."""
    state = _STATES.get(payment.status)
    if state is None:
        if payment.expires_at is None:
            return None
        state = LinkState.ACTIVE if payment.is_open(now) else LinkState.EXPIRED
    active = state is LinkState.ACTIVE
    changed_at = payment.paid_at or payment.closed_at
    if state is LinkState.EXPIRED:
        changed_at = payment.expires_at
    return PaymentLinkRead(
        id=payment.id,
        payment_id=payment.reference_id,
        state=state,
        amount=from_minor(payment.amount_minor),
        url=payment.payment_url if active else None,
        expires_at=payment.expires_at,
        changed_at=changed_at,
        revoke_failed=active and payment.cancel_failed_at is not None,
    )


async def inquiry_payment_links(
    actor: SalesActor, inquiry_id: uuid.UUID
) -> dict[uuid.UUID, MilestoneLinks]:
    """Ссылки вех запроса для карточки: веха → её ссылки и можно ли выпустить новую."""
    config = await sales_config(actor)
    today = hotel_today(config)
    async with session_scope() as session:
        row = await load_inquiry(session, actor, inquiry_id)
        if not can_see_money(actor, row.department):
            raise forbidden("Sales access does not allow finance")
        payments = await payment_reads(session, [row.id])
        allowed = (
            payment_links_enabled()
            and is_open(row.status)
            and actor.can(SalesPermission.WORK, row.department)
            and not await pays_by_invoice(session, row, today)
        )
    journal = await payments_api.list_payments_by_reference(PURPOSE, [p.id for p in payments])
    now = utc_now()
    found: dict[uuid.UUID, MilestoneLinks] = {}
    for payment in payments:
        links = [
            read for p in journal.get(payment.id, []) if (read := _link_read(p, now)) is not None
        ]
        found[payment.id] = MilestoneLinks(
            can_issue=allowed and _can_issue(payment, links, today), links=links
        )
    return found


def _can_issue(payment: PaymentRead, links: Sequence[PaymentLinkRead], today: date) -> bool:
    left = payment.amount - payment.allocated
    return (
        payment.kind is not PaymentKind.REFUND
        and left > 0
        and payment.due_date >= today
        and not any(
            link.state is LinkState.PAID or (link.state is LinkState.ACTIVE and link.amount == left)
            for link in links
        )
    )


async def revoke_payment_link(actor: SalesActor, link_id: uuid.UUID) -> PaymentLinkRead:
    """«Отозвать ссылку» рукой менеджера — и у закрытого запроса, где программе не удалось."""
    await sales_config(actor)
    payment = await payments_api.get_payment(link_id)
    if payment is None or payment.purpose is not PURPOSE:
        raise not_found("Payment link")
    async with session_scope() as session:
        milestone = await session.get(SalesPayment, payment.reference_id)
        if milestone is None:
            raise not_found("Payment link")
        row = await load_inquiry(session, actor, milestone.inquiry_id)
        require(actor, SalesPermission.WORK, row.department)
        fields = acting(actor, row.department)
    await _revoke(actor, link_id, reason="by_hand", **fields)
    return await _link(link_id)


async def _revoke(
    actor: SalesActor, link_id: uuid.UUID, *, reason: str, **fields: str | None
) -> None:
    after = await payments_api.cancel_payment(link_id, actor_user_id=actor.user_id)
    failed = after.status is payments_api.PaymentStatus.PENDING
    if failed or after.status is payments_api.PaymentStatus.CANCELLED:
        record_sales_payment_link("revoke_failed" if failed else "revoked")
    logger.info(
        "sales.payment_link_revoked",
        link_id=str(link_id),
        payment_id=str(after.reference_id),
        status=after.status.value,
        reason=reason,
        **(fields or {"actor_user_id": str(actor.user_id)}),
    )


async def revoke_links_of(
    actor: SalesActor, payment_ids: Collection[uuid.UUID], *, reason: str
) -> None:
    """Отозвать живые ссылки вех — попутно с действием, после его транзакции."""
    if not payment_ids or not payments_api.online_payments_enabled():
        return
    journal = await payments_api.list_payments_by_reference(PURPOSE, payment_ids)
    now = utc_now()
    for payments in journal.values():
        for payment in payments:
            if payment.is_open(now):
                await _revoke(actor, payment.id, reason=reason)


async def revoke_inquiry_links(actor: SalesActor, inquiry_id: uuid.UUID, *, reason: str) -> None:
    """То же для всех вех запроса: запрос закрыт или принята новая версия предложения."""
    if not payments_api.online_payments_enabled():
        return
    async with session_scope() as session:
        payment_ids = list(
            await session.scalars(
                select(SalesPayment.id).where(SalesPayment.inquiry_id == inquiry_id)
            )
        )
    await revoke_links_of(actor, payment_ids, reason=reason)
