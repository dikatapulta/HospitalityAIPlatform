"""Переходы версии предложения (spec 0106 §4): на утверждение, утвердить, вернуть, отправить,
ответ клиента, истечение срока.

`draft` → `pending` → `approved` → `sent` → `accepted` | `declined` | `expired`; `pending` →
`draft` — «Вернуть на доработку». Версии без утверждения (`quote_rules.approval_reasons` пуст)
«Отправить» ведёт из черновика сразу в `sent`; группе — только с действующей отметкой «Проверено
в PMS» на её расчёт (009, spec 0098 §5). Утверждает сотрудник с полномочием «утверждать цену»
(`approve_price`, spec 0108 §3) — своим или по замещению; автор своё не утверждает, если в отделе
есть второй утверждающий или действующий заместитель с этим полномочием (032), иначе — сам,
с комментарием и пометкой «утверждено автором». Срок прошёл — `expired` ставит проход воркера:
дата — факт, а не решение. Повтор того же действия — та же версия (P-8).
"""

from __future__ import annotations

import uuid
from typing import Final

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    ERR_SALES_AVAILABILITY_UNCHECKED,
    ERR_SALES_LETTERHEAD_MISSING,
    ERR_SALES_QUOTE_EXPIRY_FAILED,
    ERR_SALES_QUOTE_NOT_APPROVED,
    ERR_SALES_QUOTE_OWN_APPROVAL,
    acting,
    hotel_today,
    invalid_transition,
    require_approver,
    sales_config,
)
from hospitality.modules.sales.availability import availability_current
from hospitality.modules.sales.calculation import agreement_rates
from hospitality.modules.sales.models import InquiryKind, SalesInquiry
from hospitality.modules.sales.payment_links import revoke_inquiry_links
from hospitality.modules.sales.quote_models import QuoteStatus, SalesQuote
from hospitality.modules.sales.quote_rules import approval_reasons, is_complete
from hospitality.modules.sales.quote_schemas import (
    QuoteAnswer,
    QuoteApproval,
    QuoteLineRead,
    QuoteRead,
    QuoteReturn,
)
from hospitality.modules.sales.quotes import (
    build_quote_read,
    lock_quote,
    not_draft,
    quote_expired,
    quote_lines,
    sync_marks,
    transition,
)
from hospitality.modules.sales.schemas import SalesActor
from hospitality.modules.sales.substitution import active_deputies
from hospitality.platform.config import TenantConfig, list_configured_tenant_ids, load_tenant_config
from hospitality.platform.sales_access import SalesPermission
from hospitality.platform.staff_sales_access import list_price_approvers
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.events import publish
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id, tenant_context

logger = get_logger(module=__name__)

# Потолок версий на отель за проход истечения; остаток подберёт следующий проход.
_EXPIRE_LIMIT: Final = 500


def _not_approved(message: str) -> AppError:
    return AppError(code=ERR_SALES_QUOTE_NOT_APPROVED, message=message, status_code=409)


def _invalid_input(message: str) -> AppError:
    return AppError(code=VALIDATION_ERROR_CODE, message=message, status_code=422)


def _require_ready(quote: SalesQuote, lines: list[QuoteLineRead], config: TenantConfig) -> None:
    """Версию можно утверждать и отправлять: у всех строк цена, срок не в прошлом."""
    if not is_complete(lines):
        raise _invalid_input("Every quote line needs a price")
    if quote.valid_until < hotel_today(config):
        raise quote_expired(f"Quote version {quote.version} validity date has passed")


async def _needs_approval(
    session: AsyncSession, row: SalesInquiry, lines: list[QuoteLineRead], config: TenantConfig
) -> bool:
    rates = await agreement_rates(session, row, config.sales)
    return bool(approval_reasons(row.kind, lines, config.sales, rates))


async def submit_quote(actor: SalesActor, quote_id: uuid.UUID) -> QuoteRead:
    """«На утверждение»: черновик → `pending`."""
    config = await sales_config(actor)
    async with session_scope() as session:
        row, quote = await lock_quote(session, actor, quote_id)
        if quote.status is QuoteStatus.PENDING:
            return await build_quote_read(session, row, quote)
        if quote.status is not QuoteStatus.DRAFT:
            raise not_draft(f"Quote version {quote.version} is {quote.status.value}")
        lines = await quote_lines(session, quote.id)
        _require_ready(quote, lines, config)
        quote.needs_approval = await _needs_approval(session, row, lines, config)
        quote.submitted_at = utc_now()
        await publish(session, transition(quote, QuoteStatus.PENDING))
        return await _finish(session, row, quote, actor)


async def approve_quote(
    actor: SalesActor, quote_id: uuid.UUID, decision: QuoteApproval
) -> QuoteRead:
    """«Утвердить»: `pending` → `approved`. Своё — только без второго утверждающего в отделе, с
    комментарием; иначе 032."""
    config = await sales_config(actor)
    async with session_scope() as session:
        row, quote = await lock_quote(session, actor, quote_id)
        on_behalf_of = require_approver(actor, row.department)
        if quote.status is QuoteStatus.APPROVED:
            return await build_quote_read(session, row, quote)
        if quote.status is not QuoteStatus.PENDING:
            raise invalid_transition(f"Quote version {quote.version} is not on approval")
        _require_ready(quote, await quote_lines(session, quote.id), config)
        own = actor.user_id in (quote.created_by_user_id, quote.edited_by_user_id)
        if own:
            approvers = set(await list_price_approvers(current_tenant_id(), row.department))
            approvers |= await active_deputies(
                session, row.department, SalesPermission.APPROVE_PRICE, hotel_today(config)
            )
            if any(user_id != actor.user_id for user_id in approvers):
                raise AppError(
                    code=ERR_SALES_QUOTE_OWN_APPROVAL,
                    message="Another approver of the department approves this version",
                    status_code=403,
                )
            if decision.comment is None:
                raise _invalid_input("A comment is required to approve your own version")
        quote.approved_by_user_id = actor.user_id
        quote.approved_at = utc_now()
        quote.approval_comment = decision.comment
        quote.approved_by_author = own
        await publish(session, transition(quote, QuoteStatus.APPROVED))
        return await _finish(session, row, quote, actor, on_behalf_of)


async def return_quote(actor: SalesActor, quote_id: uuid.UUID, data: QuoteReturn) -> QuoteRead:
    """«Вернуть на доработку»: `pending` → черновик с комментарием утверждающего."""
    await sales_config(actor)
    async with session_scope() as session:
        row, quote = await lock_quote(session, actor, quote_id)
        on_behalf_of = require_approver(actor, row.department)
        if quote.status is not QuoteStatus.PENDING:
            raise invalid_transition(f"Quote version {quote.version} is not on approval")
        quote.returned_by_user_id = actor.user_id
        quote.returned_at = utc_now()
        quote.return_comment = data.comment
        quote.submitted_at = None
        quote.needs_approval = None
        await publish(session, transition(quote, QuoteStatus.DRAFT))
        return await _finish(session, row, quote, actor, on_behalf_of)


async def send_quote(
    actor: SalesActor, quote_id: uuid.UUID, *, message_id: uuid.UUID | None = None
) -> QuoteRead:
    """«Отправить клиенту»: утверждённая версия или черновик, которому утверждение не нужно,
    → `sent`. Нужно и не утверждено — 031; бланк не настроен — 034; срок прошёл — 033; группе
    без действующей «Проверено в PMS» — 009."""
    config = await sales_config(actor)
    if config.sales.letterhead is None:
        raise AppError(
            code=ERR_SALES_LETTERHEAD_MISSING,
            message="Hotel letterhead for quotes is not configured",
            status_code=409,
        )
    async with session_scope() as session:
        row, quote = await lock_quote(session, actor, quote_id)
        if quote.status is QuoteStatus.SENT:
            return await build_quote_read(session, row, quote)
        lines = await quote_lines(session, quote.id)
        if quote.status is QuoteStatus.DRAFT:
            _require_ready(quote, lines, config)
            if await _needs_approval(session, row, lines, config):
                raise _not_approved(f"Quote version {quote.version} needs approval")
            quote.needs_approval = False
        elif quote.status is QuoteStatus.PENDING:
            raise _not_approved(f"Quote version {quote.version} is not approved yet")
        elif quote.status is not QuoteStatus.APPROVED:
            raise invalid_transition(f"Quote version {quote.version} is {quote.status.value}")
        _require_ready(quote, lines, config)
        if row.kind is InquiryKind.GROUP and not await availability_current(session, row):
            raise AppError(
                code=ERR_SALES_AVAILABILITY_UNCHECKED,
                message="Room availability is not checked in PMS for this calculation",
                status_code=409,
            )
        quote.sent_by_user_id = actor.user_id
        quote.sent_at = utc_now()
        quote.sent_message_id = message_id
        await publish(session, transition(quote, QuoteStatus.SENT))
        return await _finish(session, row, quote, actor)


async def mark_quote_answer(
    actor: SalesActor, quote_id: uuid.UUID, answer: QuoteAnswer
) -> QuoteRead:
    """«Клиент согласился» · «Клиент отказался» у отправленной версии. Принятая заменяет
    прежнюю принятую (§4); истёкшую принять нельзя (033) — «Продлить» новой версией."""
    config = await sales_config(actor)
    replaced = False
    wanted = QuoteStatus.ACCEPTED if answer.accepted else QuoteStatus.DECLINED
    async with session_scope() as session:
        row, quote = await lock_quote(session, actor, quote_id)
        if quote.status is wanted:
            return await build_quote_read(session, row, quote)
        if quote.status is not QuoteStatus.SENT:
            raise invalid_transition(f"Quote version {quote.version} is not sent")
        if answer.accepted and quote.valid_until < hotel_today(config):
            raise quote_expired(f"Quote version {quote.version} validity date has passed")
        events = []
        if answer.accepted:
            previous = await session.scalar(
                select(SalesQuote).where(
                    SalesQuote.inquiry_id == row.id, SalesQuote.status == QuoteStatus.ACCEPTED
                )
            )
            if previous is not None:
                replaced = True
                events.append(transition(previous, QuoteStatus.REPLACED, replaced_by=quote.version))
                await session.flush()  # одна принятая на запрос (uq_sales_quotes_accepted)
        quote.answered_by_user_id = actor.user_id
        quote.answered_at = utc_now()
        quote.answer_basis = answer.basis
        events.append(transition(quote, wanted))
        for event in events:
            await publish(session, event)
        read = await _finish(session, row, quote, actor)
    if replaced:
        # Цена другая — ссылки на оплату по прежней версии больше не нужны (spec 0100 §6).
        await revoke_inquiry_links(actor, read.inquiry_id, reason="new_quote_accepted")
    return read


async def _finish(
    session: AsyncSession,
    row: SalesInquiry,
    quote: SalesQuote,
    actor: SalesActor,
    on_behalf_of: uuid.UUID | None = None,
) -> QuoteRead:
    await sync_marks(session, row)
    logger.info(
        "sales.quote_action",
        quote_id=str(quote.id),
        inquiry_id=str(row.id),
        version=quote.version,
        status=quote.status.value,
        actor_user_id=str(actor.user_id),
        on_behalf_of_user_id=(
            str(on_behalf_of)
            if on_behalf_of
            else acting(actor, row.department)["on_behalf_of_user_id"]
        ),
    )
    return await build_quote_read(session, row, quote)


async def expire_quotes() -> int:
    """Проход воркера: отправленные версии со сроком в прошлом (день отеля) → `expired` (§4).
    Задачу менеджеру ставит подписчик события (#1514). Повтор прохода ничего не меняет (P-8)."""
    with structlog.contextvars.bound_contextvars(correlation_id=uuid.uuid4().hex):
        async with platform_session_scope() as session:
            tenant_ids = await list_configured_tenant_ids(session)
        expired = 0
        for tenant_id in tenant_ids:
            try:
                with tenant_context(tenant_id):
                    expired += await _expire_for_tenant()
            except Exception:
                logger.error(
                    "sales.quote_expiry_failed",
                    error_code=ERR_SALES_QUOTE_EXPIRY_FAILED,
                    tenant_id=str(tenant_id),
                    exc_info=True,
                )
        logger.info("sales.quote_expiry_scanned", tenants=len(tenant_ids), expired=expired)
        return expired


async def _expire_for_tenant() -> int:
    async with session_scope() as session:
        config = await load_tenant_config(session, current_tenant_id())
    if config is None or not config.sales_enabled:
        return 0
    today = hotel_today(config)
    async with session_scope() as session:
        candidates = list(
            await session.scalars(
                select(SalesQuote.id)
                .where(SalesQuote.status == QuoteStatus.SENT, SalesQuote.valid_until < today)
                .limit(_EXPIRE_LIMIT)
            )
        )
    expired = 0
    for quote_id in candidates:
        async with session_scope() as session:
            quote = await session.get(SalesQuote, quote_id)
            if quote is None:
                continue
            row = await session.scalar(
                select(SalesInquiry)
                .where(SalesInquiry.id == quote.inquiry_id)
                .with_for_update(skip_locked=True)
            )
            if row is None:
                continue  # запрос сейчас правят — следующий проход
            await session.refresh(quote)
            if quote.status is not QuoteStatus.SENT or quote.valid_until >= today:
                continue
            await publish(session, transition(quote, QuoteStatus.EXPIRED))
            await sync_marks(session, row)
            expired += 1
    return expired
