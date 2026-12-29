"""Чтение переписки (spec 0098 §7, spec 0100 §3): лента запроса, «Входящие без запроса»,
состояние ящиков отделов. Общие помощники шифрования строки письма — здесь же.

Переписку видит тот, кто ведёт запросы отдела (`work`; письмо без запроса — отдел ящика):
«смотрит» и бухгалтер её не видят (spec 0108 §3), отдела не видно — 001, видно без `work` — 006.
У связанного запроса другого отдела переписки нет — только карточка связи (`link_card.py`).
Вложение файлом — полномочие `export_pd` и строка журнала выгрузок (`exports.record_export`).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Final

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    invalid_transition,
    load_inquiry,
    not_found,
    require,
    sales_config,
)
from hospitality.modules.sales.exports import record_export
from hospitality.modules.sales.handover_schemas import ExportKind
from hospitality.modules.sales.mail_models import (
    MESSAGES_TABLE,
    AttachmentState,
    SalesMailboxState,
    SalesMessage,
    SalesMessageMove,
)
from hospitality.modules.sales.mail_schemas import (
    AttachmentRead,
    InquiryMail,
    MailboxStatus,
    MessageRead,
    MoveRead,
)
from hospitality.modules.sales.models import SalesInquiry
from hospitality.modules.sales.schemas import SalesActor
from hospitality.platform.config import TenantConfig
from hospitality.platform.field_encryption import decrypt_field, encrypt_field, field_aad
from hospitality.platform.files import StoredFile, read_file
from hospitality.platform.sales_access import SalesDepartment, SalesPermission
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.tenancy import current_tenant_id

SUBJECT_COLUMN: Final = "subject_ciphertext"
BODY_COLUMN: Final = "body_ciphertext"
_INBOX_LIMIT: Final = 300


def seal(value: str, row_id: uuid.UUID, column: str) -> bytes:
    return encrypt_field(value, field_aad(current_tenant_id(), MESSAGES_TABLE, row_id, column))


def unseal(blob: bytes | None, row_id: uuid.UUID, column: str) -> str | None:
    if blob is None:
        return None
    return decrypt_field(blob, field_aad(current_tenant_id(), MESSAGES_TABLE, row_id, column))


def require_live_feed(inquiry: SalesInquiry) -> None:
    """Лента обезличена по сроку или стиранием — новое письмо в неё не ложится (002): повторно
    проход её не обезличит, и письмо пережило бы срок. Ответ клиента ждёт во «Входящих»."""
    if inquiry.anonymized_at is not None:
        raise invalid_transition("Inquiry feed is anonymized")


def message_read(row: SalesMessage) -> MessageRead:
    return MessageRead(
        id=row.id,
        inquiry_id=row.inquiry_id,
        department=row.department,
        channel=row.channel,
        direction=row.direction,
        mailbox=row.mailbox,
        from_address=row.from_address,
        to_addresses=list(row.to_addresses),
        cc_addresses=list(row.cc_addresses),
        subject=unseal(row.subject_ciphertext, row.id, SUBJECT_COLUMN),
        text=unseal(row.body_ciphertext, row.id, BODY_COLUMN),
        attachments=[
            AttachmentRead(
                file_id=uuid.UUID(item["file_id"]) if item.get("file_id") else None,
                name=item.get("name"),
                state=AttachmentState(item["state"]),
            )
            for item in row.attachments
        ],
        occurred_at=row.occurred_at,
        delivery=row.delivery,
        delivered_at=row.delivered_at,
        dismissed_at=row.dismissed_at,
        created_by_user_id=row.created_by_user_id,
        anonymized=row.anonymized_at is not None,
    )


def silent_since(
    state: SalesMailboxState | None, config: TenantConfig, now: datetime
) -> datetime | None:
    """С какого времени ящик молчит дольше нормы; ещё не пробовали читать или норма не
    вышла — None."""
    if state is None:
        return None
    since = state.last_synced_at or state.created_at
    limit = timedelta(minutes=config.sales.mailbox_silence_minutes)
    return since if now - since > limit else None


async def mailbox_status(
    session: AsyncSession, config: TenantConfig, department: SalesDepartment
) -> MailboxStatus | None:
    box = config.sales.mailbox_of(department)
    if box is None:
        return None
    state = await session.get(SalesMailboxState, (current_tenant_id(), box.address))
    return MailboxStatus(
        department=department,
        address=box.address,
        last_synced_at=state.last_synced_at if state is not None else None,
        silent_since=silent_since(state, config, utc_now()),
    )


async def mailbox_statuses(actor: SalesActor) -> list[MailboxStatus]:
    """Ящики отделов, которые сотрудник видит, — для плашки «Почта не читается с …»."""
    config = await sales_config(actor)
    async with session_scope() as session:
        statuses = [
            await mailbox_status(session, config, department)
            for department in SalesDepartment
            if actor.can(SalesPermission.WORK, department)
        ]
    return [status for status in statuses if status is not None]


async def inquiry_mail(actor: SalesActor, inquiry_id: uuid.UUID) -> InquiryMail:
    """Переписка карточки запроса: письма, переносы в него и из него, ящик отдела."""
    config = await sales_config(actor)
    async with session_scope() as session:
        inquiry = await load_inquiry(session, actor, inquiry_id)
        require(actor, SalesPermission.WORK, inquiry.department)
        messages = list(
            await session.scalars(
                select(SalesMessage)
                .where(SalesMessage.inquiry_id == inquiry.id)
                .order_by(SalesMessage.occurred_at, SalesMessage.created_at)
            )
        )
        moves = await message_moves(session, inquiry.id)
        status = await mailbox_status(session, config, inquiry.department)
        return InquiryMail(
            messages=[message_read(row) for row in messages],
            moves=moves,
            mailbox=status,
            first_reply_at=inquiry.first_reply_at,
        )


async def message_moves(session: AsyncSession, inquiry_id: uuid.UUID) -> list[MoveRead]:
    rows = await session.scalars(
        select(SalesMessageMove)
        .where(
            or_(
                SalesMessageMove.from_inquiry_id == inquiry_id,
                SalesMessageMove.to_inquiry_id == inquiry_id,
            )
        )
        .order_by(SalesMessageMove.created_at)
    )
    moves = list(rows)
    ids = {i for move in moves for i in (move.from_inquiry_id, move.to_inquiry_id) if i}
    numbers = {
        row.id: row.number
        for row in await session.execute(
            select(SalesInquiry.id, SalesInquiry.number).where(SalesInquiry.id.in_(ids))
        )
    }
    return [
        MoveRead(
            id=move.id,
            message_id=move.message_id,
            from_inquiry_id=move.from_inquiry_id,
            from_number=numbers.get(move.from_inquiry_id) if move.from_inquiry_id else None,
            to_inquiry_id=move.to_inquiry_id,
            to_number=numbers.get(move.to_inquiry_id) if move.to_inquiry_id else None,
            by_user_id=move.by_user_id,
            on_behalf_of_user_id=move.on_behalf_of_user_id,
            created_at=move.created_at,
        )
        for move in moves
    ]


async def list_inbox(
    actor: SalesActor, department: SalesDepartment | None = None
) -> list[MessageRead]:
    """«Входящие без запроса» видимых отделов, старые сверху: «Не запрос» сюда не попадает."""
    await sales_config(actor)
    departments = [
        d for d in SalesDepartment if actor.can(SalesPermission.WORK, d) and department in (None, d)
    ]
    if not departments:
        return []
    async with session_scope() as session:
        rows = await session.scalars(
            select(SalesMessage)
            .where(
                SalesMessage.inquiry_id.is_(None),
                SalesMessage.dismissed_at.is_(None),
                # Стёртое по обращению человека письмо ждёт срока «Входящих» без текста.
                SalesMessage.anonymized_at.is_(None),
                SalesMessage.department.in_(departments),
            )
            .order_by(SalesMessage.occurred_at)
            .limit(_INBOX_LIMIT)
        )
        return [message_read(row) for row in rows]


async def get_message(actor: SalesActor, message_id: uuid.UUID) -> MessageRead:
    """Одно письмо: из запроса — если сотрудник видит запрос, без запроса — его отдел."""
    await sales_config(actor)
    async with session_scope() as session:
        row = await load_message(session, actor, message_id)
        return message_read(row)


async def load_message(
    session: AsyncSession, actor: SalesActor, message_id: uuid.UUID, *, for_update: bool = False
) -> SalesMessage:
    """Письмо, которое сотрудник видит; иначе 001 — как несуществующее."""
    statement = select(SalesMessage).where(SalesMessage.id == message_id)
    if for_update:
        statement = statement.with_for_update()
    row = await session.scalar(statement)
    if row is None:
        raise not_found("Message")
    department = row.department
    if row.inquiry_id is not None:
        department = (await load_inquiry(session, actor, row.inquiry_id)).department
    elif not actor.can_view(department):
        raise not_found("Message")
    require(actor, SalesPermission.WORK, department)
    return row


async def download_attachment(
    actor: SalesActor, message_id: uuid.UUID, file_id: uuid.UUID
) -> StoredFile:
    """Вложение письма файлом: `export_pd` в отделе и строка журнала выгрузок; файла нет
    у письма или он удалён по сроку — 001."""
    await sales_config(actor)
    async with session_scope() as session:
        row = await load_message(session, actor, message_id)
        department = row.department
        if row.inquiry_id is not None:
            inquiry = await session.get(SalesInquiry, row.inquiry_id)
            department = inquiry.department if inquiry is not None else department
        stored = {
            item["file_id"]
            for item in row.attachments
            if item.get("file_id") and item["state"] == AttachmentState.STORED
        }
    if str(file_id) not in stored:
        raise not_found("Attachment")
    await record_export(actor, ExportKind.ATTACHMENT, 1, department=department)
    return await read_file(file_id)
