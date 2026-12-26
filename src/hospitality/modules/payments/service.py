"""Начало платежа и чтение журнала (spec 0112 §4, ADR-037 п. 2, 4).

Платёж пишется строкой `payments` и коммитится до вызова провайдера: наш id — ключ повтора,
поэтому сбой между шагами и гонка двух «Оплатить» дают одну ссылку, а уведомление,
пришедшее раньше ответа на создание, находит платёж по нашему id. Решение «новый платёж
или прежний» принимается под advisory-блокировкой ссылки (`purpose`, `reference_id`).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Sequence
from datetime import datetime, timedelta
from typing import Final

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.payments.models import (
    Payment,
    PaymentEvent,
    PaymentEventKind,
    PaymentEventSource,
    PaymentPurpose,
)
from hospitality.modules.payments.schemas import (
    PaymentLinkRead,
    PaymentRead,
    PaymentStart,
    PaymentStatus,
    RefundAttempt,
)
from hospitality.platform.models import Tenant
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.payments import (
    PaymentCreate,
    PaymentPort,
    PaymentProviderUnavailableError,
    PaymentRejectedError,
    payments_or_none,
)
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

ERR_PAYMENTS_DISABLED: Final = "ERR-PAYMENTS-001"
ERR_PAYMENTS_PROVIDER_UNAVAILABLE: Final = "ERR-PAYMENTS-002"
ERR_PAYMENTS_ALREADY_PAID: Final = "ERR-PAYMENTS-003"
ERR_PAYMENTS_BAD_SIGNATURE: Final = "ERR-PAYMENTS-004"
ERR_PAYMENTS_NOT_FOUND: Final = "ERR-PAYMENTS-005"
ERR_PAYMENTS_NOT_APPLIED: Final = "ERR-PAYMENTS-006"
ERR_PAYMENTS_REFUND_REJECTED: Final = "ERR-PAYMENTS-007"
ERR_PAYMENTS_RECONCILE_FAILED: Final = "ERR-PAYMENTS-008"

LINK_TTL: Final = timedelta(minutes=30)
# Ссылка, которой осталось жить меньше, гостю не отдаётся: он не успеет заплатить.
LINK_REUSE_MARGIN: Final = timedelta(minutes=2)
NOTIFICATION_PATH: Final = "/payments/notifications"

_TERMINAL_UNPAID: Final = {
    PaymentEventKind.DECLINED: PaymentStatus.DECLINED,
    PaymentEventKind.EXPIRED: PaymentStatus.EXPIRED,
    PaymentEventKind.CANCELLED: PaymentStatus.CANCELLED,
    PaymentEventKind.CREATE_FAILED: PaymentStatus.FAILED,
}
# После такого события платёж не «ждёт» (`payment_status`) — по ним сверка отбирает ждущие.
CLOSING_KINDS: Final = frozenset({PaymentEventKind.PAID, *_TERMINAL_UNPAID})


def online_payments_enabled() -> bool:
    """Онлайн-оплата на контуре: выключатель включён и адаптер положен (ADR-037 п. 7)."""
    return get_settings().enable_online_payments and payments_or_none() is not None


def payment_port() -> PaymentPort:
    """Адаптер процесса; онлайн-оплаты нет — 404 ERR-PAYMENTS-001 (раздел «тёмный»)."""
    port = payments_or_none()
    if not get_settings().enable_online_payments or port is None:
        raise AppError(
            code=ERR_PAYMENTS_DISABLED, message="Online payments are disabled", status_code=404
        )
    return port


def payment_status(events: Sequence[PaymentEvent]) -> PaymentStatus:
    """Состояние из событий: оплата главнее отказа, срока и отзыва — деньги пришли (§4)."""
    if any(event.kind is PaymentEventKind.PAID for event in events):
        return PaymentStatus.PAID
    for event in sorted(events, key=lambda item: item.recorded_at, reverse=True):
        status = _TERMINAL_UNPAID.get(event.kind)
        if status is not None:
            return status
    return PaymentStatus.PENDING


def payment_read(payment: Payment, events: Sequence[PaymentEvent]) -> PaymentRead:
    paid = sum(e.amount_minor or 0 for e in events if e.kind is PaymentEventKind.PAID)
    refunded = sum(e.amount_minor or 0 for e in events if e.kind is PaymentEventKind.REFUNDED)
    provider_ids = [e.provider_payment_id for e in events if e.provider_payment_id]
    paid_at = min((e.recorded_at for e in events if e.kind is PaymentEventKind.PAID), default=None)
    link = next((e for e in events if e.kind is PaymentEventKind.LINK_ISSUED), None)
    status = payment_status(events)
    closed = [e.recorded_at for e in events if e.kind in _TERMINAL_UNPAID]
    refused = [e.recorded_at for e in events if e.kind is PaymentEventKind.CANCEL_FAILED]
    return PaymentRead(
        id=payment.id,
        purpose=payment.purpose,
        reference_id=payment.reference_id,
        amount_minor=payment.amount_minor,
        currency=payment.currency,
        status=status,
        paid_minor=paid,
        refunded_minor=refunded,
        provider_payment_id=provider_ids[0] if provider_ids else None,
        created_at=payment.created_at,
        paid_at=paid_at,
        payment_url=link.payment_url if link is not None else None,
        expires_at=link.expires_at if link is not None else None,
        closed_at=max(closed) if closed and status is not PaymentStatus.PAID else None,
        cancel_failed_at=max(refused, default=None),
        refunds=_refund_attempts(events),
    )


def _refund_attempts(events: Sequence[PaymentEvent]) -> tuple[RefundAttempt, ...]:
    """Возвраты по ключу: первая просьба и вернул ли провайдер."""
    done = {e.refund_id for e in events if e.kind is PaymentEventKind.REFUNDED}
    attempts: dict[uuid.UUID, RefundAttempt] = {}
    for event in sorted(events, key=lambda item: item.recorded_at):
        if event.kind is PaymentEventKind.REFUND_REQUESTED and event.refund_id is not None:
            attempts.setdefault(
                event.refund_id,
                RefundAttempt(
                    refund_id=event.refund_id,
                    amount_minor=event.amount_minor or 0,
                    done=event.refund_id in done,
                    requested_at=event.recorded_at,
                ),
            )
    return tuple(attempts.values())


async def list_payments(purpose: PaymentPurpose, reference_id: uuid.UUID) -> list[PaymentRead]:
    """Платежи сущности, старые первыми — для потребителя («вторая оплата?») и кабинета."""
    found = await list_payments_by_reference(purpose, [reference_id])
    return found.get(reference_id, [])


async def list_payments_by_reference(
    purpose: PaymentPurpose, reference_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, list[PaymentRead]]:
    """То же для нескольких сущностей одним чтением; у сущности без платежей ключа нет."""
    async with session_scope() as session:
        rows = await _payments_with_events(session, purpose, reference_ids)
    found: dict[uuid.UUID, list[PaymentRead]] = {}
    for payment, events in rows:
        found.setdefault(payment.reference_id, []).append(payment_read(payment, events))
    return found


async def get_payment(payment_id: uuid.UUID) -> PaymentRead | None:
    """Платёж по нашему id; нет у этого отеля — None."""
    async with session_scope() as session:
        payment = await session.get(Payment, payment_id)
        if payment is None:
            return None
        events = list(
            await session.scalars(select(PaymentEvent).where(PaymentEvent.payment_id == payment.id))
        )
    return payment_read(payment, events)


async def start_payment(start: PaymentStart) -> PaymentLinkRead:
    """Ссылка на оплату (ADR-037 п. 2); правила — spec 0112 §4. Подтверждает плательщик на
    странице провайдера: ссылку выпускает гость сам или сотрудник для клиента (продажи)."""
    port = payment_port()
    now = utc_now()
    async with session_scope() as session:
        await _lock_reference(session, start.purpose, start.reference_id)
        rows = await _payments_with_events(session, start.purpose, [start.reference_id])
        if any(payment_status(events) is PaymentStatus.PAID for _, events in rows):
            raise AppError(
                code=ERR_PAYMENTS_ALREADY_PAID,
                message="This order is already paid",
                status_code=409,
            )
        reused = _open_link(rows, start.amount_minor, now)
        if reused is not None:
            return reused
        payment = _unanswered_payment(rows, start)
        if payment is None:
            payment = Payment(
                id=uuid.uuid4(),
                purpose=start.purpose,
                reference_id=start.reference_id,
                amount_minor=start.amount_minor,
                currency=start.currency,
                backend=port.backend,
            )
            session.add(payment)
        payment_id = payment.id
    return await _create_at_provider(port, payment_id, start, now)


async def _create_at_provider(
    port: PaymentPort, payment_id: uuid.UUID, start: PaymentStart, now: datetime
) -> PaymentLinkRead:
    request = PaymentCreate(
        payment_id=payment_id,
        amount_minor=start.amount_minor,
        currency=start.currency,
        description=start.description,
        return_url=start.return_url,
        notification_url=await notification_url(),
        expires_at=start.expires_at or now + LINK_TTL,
    )
    try:
        link = await port.create_payment(request)
    except (PaymentProviderUnavailableError, PaymentRejectedError) as error:
        await record_event(
            payment_id,
            kind=PaymentEventKind.CREATE_FAILED,
            source=PaymentEventSource.PLATFORM,
            detail=type(error).__name__,
        )
        logger.warning(
            "payment_create_failed",
            error_code=ERR_PAYMENTS_PROVIDER_UNAVAILABLE,
            payment_id=str(payment_id),
            reason=type(error).__name__,
        )
        raise AppError(
            code=ERR_PAYMENTS_PROVIDER_UNAVAILABLE,
            message="Online payment is unavailable right now",
            status_code=503,
        ) from error
    await record_event(
        payment_id,
        kind=PaymentEventKind.LINK_ISSUED,
        source=PaymentEventSource.STAFF if start.actor_user_id else PaymentEventSource.PLATFORM,
        actor_user_id=start.actor_user_id,
        provider_payment_id=link.provider_payment_id,
        payment_url=link.payment_url,
        expires_at=link.expires_at,
    )
    logger.info("payment_link_issued", payment_id=str(payment_id), backend=port.backend)
    return PaymentLinkRead(
        payment_id=payment_id,
        payment_url=link.payment_url,
        expires_at=link.expires_at,
        reused=False,
    )


async def record_event(
    payment_id: uuid.UUID,
    *,
    kind: PaymentEventKind,
    source: PaymentEventSource,
    session: AsyncSession | None = None,
    **fields: object,
) -> bool:
    """Строка журнала; повтор (тот же ключ события, второй `paid`) — `False`, без записи."""
    statement = (
        insert(PaymentEvent)
        .values(
            id=uuid.uuid4(),
            tenant_id=current_tenant_id(),
            payment_id=payment_id,
            kind=kind,
            source=source,
            occurred_at=fields.pop("occurred_at", None) or utc_now(),
            recorded_at=utc_now(),
            **fields,
        )
        .on_conflict_do_nothing()
        .returning(PaymentEvent.id)
    )
    if session is not None:
        return (await session.scalar(statement)) is not None
    async with session_scope() as own_session:
        return (await own_session.scalar(statement)) is not None


async def notification_url() -> str:
    """Адрес вебхука отеля: slug в пути выбирает тенанта уведомления."""
    async with platform_session_scope() as session:
        slug = await session.scalar(select(Tenant.slug).where(Tenant.id == current_tenant_id()))
    return f"{get_settings().public_base_url.rstrip('/')}{NOTIFICATION_PATH}/{slug}"


async def _lock_reference(
    session: AsyncSession, purpose: PaymentPurpose, reference_id: uuid.UUID
) -> None:
    key = f"payments:{current_tenant_id()}:{purpose.value}:{reference_id}"
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key}
    )


async def _payments_with_events(
    session: AsyncSession, purpose: PaymentPurpose, reference_ids: Collection[uuid.UUID]
) -> list[tuple[Payment, list[PaymentEvent]]]:
    payments = list(
        await session.scalars(
            select(Payment)
            .where(Payment.purpose == purpose, Payment.reference_id.in_(reference_ids))
            .order_by(Payment.created_at, Payment.id)
        )
    )
    if not payments:
        return []
    events = await session.scalars(
        select(PaymentEvent)
        .where(PaymentEvent.payment_id.in_([payment.id for payment in payments]))
        .order_by(PaymentEvent.recorded_at, PaymentEvent.id)
    )
    by_payment: dict[uuid.UUID, list[PaymentEvent]] = {payment.id: [] for payment in payments}
    for event in events:
        by_payment[event.payment_id].append(event)
    return [(payment, by_payment[payment.id]) for payment in payments]


def _open_link(
    rows: list[tuple[Payment, list[PaymentEvent]]], amount_minor: int, now: datetime
) -> PaymentLinkRead | None:
    """Живая ссылка на ту же сумму; на другую (веху продаж поправили) прежнюю не отдаём."""
    for payment, events in reversed(rows):
        if (
            payment_status(events) is not PaymentStatus.PENDING
            or payment.amount_minor != amount_minor
        ):
            continue
        for event in events:
            if (
                event.kind is PaymentEventKind.LINK_ISSUED
                and event.payment_url is not None
                and event.expires_at is not None
                and event.expires_at - LINK_REUSE_MARGIN > now
            ):
                return PaymentLinkRead(
                    payment_id=payment.id,
                    payment_url=event.payment_url,
                    expires_at=event.expires_at,
                    reused=True,
                )
    return None


def _unanswered_payment(
    rows: list[tuple[Payment, list[PaymentEvent]]], start: PaymentStart
) -> Payment | None:
    """Платёж без единого события: провайдер не ответил или ответ ещё в пути у соседа."""
    for payment, events in reversed(rows):
        if not events and payment.amount_minor == start.amount_minor:
            return payment
    return None
