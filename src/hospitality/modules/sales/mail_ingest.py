"""Чтение общих ящиков отделов — шаг воркера (spec 0098 §7, spec 0100 §3).

Раз в `worker_mailbox_sync_interval_seconds` воркер зовёт `sync_mailboxes`. Механика — канон
`timesheet/sync.py`: тенанты — платформенной сессией, работа — в `tenant_context` каждого (P-4),
сбой одного ящика не останавливает остальных (ERR-SALES-050). Читаются ящики отеля
с включённым разделом и заданными `TenantConfig.sales.mailboxes`.

Пачка из порта: письма, которых ещё нет (ключ — ящик и `Message-ID`), получают вложения через
`platform/files.store_upload` с антивирусом (spec 0075) — негодное и заражённое ложится строкой
«вложение отклонено»; затем письмо пишется в ленту и разбирается (`mail_routing.py`), а курсор
сохраняется той же транзакцией: оборванный проход повторит пачку, повторы мимо по ключу (P-8).
Антивирус или хранилище не ответили — пачка не пишется и курсор стоит: письмо не теряет
вложений, следующий проход повторит. Порт опрашивается вне транзакции.

Молчание: ящик не читается дольше `mailbox_silence_minutes` — один алерт команде на эпизод
(ERR-SALES-051) и плашка в разделе (`mail_feed.silent_since`); удачное чтение эпизод закрывает.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Final

import structlog
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.events import SalesMailReceived
from hospitality.modules.sales.mail_feed import BODY_COLUMN, SUBJECT_COLUMN, seal, silent_since
from hospitality.modules.sales.mail_models import (
    AttachmentState,
    MessageChannel,
    MessageDirection,
    SalesMailboxState,
    SalesMessage,
)
from hospitality.modules.sales.mail_routing import route
from hospitality.modules.sales.models import SalesInquiry
from hospitality.platform.config import TenantConfig, list_configured_tenant_ids, load_tenant_config
from hospitality.platform.file_antivirus import ERR_FILE_INFECTED
from hospitality.platform.file_content import FilePurpose
from hospitality.platform.file_rejections import ERR_FILE_MACROS, ERR_FILE_TOO_LARGE, ERR_FILE_TYPE
from hospitality.platform.files import delete_file, store_upload
from hospitality.platform.sales_config import SalesMailbox
from hospitality.shared.alerting import NO_CORRELATION_ID, AlertSender, format_alert
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.events import publish
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import (
    record_sales_inquiry,
    record_sales_mailbox_sync,
    set_sales_mailbox_sync_ages,
)
from hospitality.shared.ports.mailbox import (
    IncomingMail,
    MailBatch,
    UnknownCursorError,
    get_mailbox,
)
from hospitality.shared.tenancy import tenant_context

logger = get_logger(module=__name__)

# Коды каталога ошибок (docs/runbooks/errors.md, R-8; spec 0100 §3).
ERR_SALES_MAIL_SYNC_FAILED: Final = "ERR-SALES-050"
ERR_SALES_MAILBOX_SILENT: Final = "ERR-SALES-051"
# Пачек за проход у одного ящика: первый проход после простоя не держит воркер.
MAX_BATCHES_PER_PASS: Final = 20
_REJECTED_CODES: Final = frozenset(
    {ERR_FILE_TOO_LARGE, ERR_FILE_TYPE, ERR_FILE_MACROS, ERR_FILE_INFECTED}
)
_MAX_NAME: Final = 255


@dataclass(frozen=True)
class _Prepared:
    mail: IncomingMail
    attachments: list[dict[str, Any]]

    @property
    def file_ids(self) -> list[uuid.UUID]:
        return [uuid.UUID(item["file_id"]) for item in self.attachments if item["file_id"]]


async def sync_mailboxes(*, alert_sender: AlertSender | None = None) -> int:
    """Один проход по ящикам всех отелей с разделом; вернуть число новых писем."""
    with structlog.contextvars.bound_contextvars(correlation_id=uuid.uuid4().hex):
        async with platform_session_scope() as session:
            tenant_ids = await list_configured_tenant_ids(session)
        stored = 0
        for tenant_id in tenant_ids:
            config = await _mail_config(tenant_id)
            if config is None:
                continue
            with (
                tenant_context(tenant_id),
                structlog.contextvars.bound_contextvars(tenant_id=str(tenant_id)),
            ):
                for box in config.sales.mailboxes:
                    stored += await _sync_one(tenant_id, box, config, alert_sender)
        return stored


async def _sync_one(
    tenant_id: uuid.UUID, box: SalesMailbox, config: TenantConfig, alert_sender: AlertSender | None
) -> int:
    stored = 0
    try:
        stored = await _sync_mailbox(tenant_id, box, config)
    except Exception:
        # Ящик не ответил или мигнула база: остальные ящики и отели читаются дальше.
        record_sales_mailbox_sync("failed")
        logger.error(
            "sales.mailbox_sync_failed",
            error_code=ERR_SALES_MAIL_SYNC_FAILED,
            department=box.department.value,
            exc_info=True,
        )
    else:
        record_sales_mailbox_sync("ok")
    try:
        await _watch_silence(tenant_id, box, config, alert_sender)
    except Exception:
        logger.error(
            "sales.mailbox_silence_check_failed",
            error_code=ERR_SALES_MAILBOX_SILENT,
            department=box.department.value,
            exc_info=True,
        )
    return stored


async def _sync_mailbox(tenant_id: uuid.UUID, box: SalesMailbox, config: TenantConfig) -> int:
    async with session_scope() as session:
        await session.execute(
            insert(SalesMailboxState)
            .values(tenant_id=tenant_id, mailbox=box.address, created_at=utc_now())
            .on_conflict_do_nothing(index_elements=["tenant_id", "mailbox"])
        )
        cursor = await session.scalar(
            select(SalesMailboxState.cursor).where(SalesMailboxState.mailbox == box.address)
        )
    fetched = stored = 0
    for _ in range(MAX_BATCHES_PER_PASS):
        batch = await _fetch(tenant_id, box, cursor)
        stored += await _store_batch(box, batch, config)
        fetched += len(batch.messages)
        if batch.cursor == cursor:
            break  # пустая пачка с новым курсором — письма пропущены адаптером, за ними есть ещё
        cursor = batch.cursor
    logger.info(
        "sales.mailbox_synced", department=box.department.value, fetched=fetched, stored=stored
    )
    return stored


async def _fetch(tenant_id: uuid.UUID, box: SalesMailbox, cursor: str | None) -> MailBatch:
    """Пачка после курсора; курсор не признан (ящик сменили) — читать с начала: повторы
    писем мимо по `Message-ID`."""
    try:
        return await get_mailbox().fetch_messages(tenant_id, box.address, cursor=cursor)
    except UnknownCursorError:
        if cursor is None:
            raise
    logger.warning("sales.mailbox_cursor_reset", department=box.department.value)
    return await get_mailbox().fetch_messages(tenant_id, box.address, cursor=None)


async def _store_batch(box: SalesMailbox, batch: MailBatch, config: TenantConfig) -> int:
    async with session_scope() as session:
        known = set(
            await session.scalars(
                select(SalesMessage.external_id).where(
                    SalesMessage.mailbox == box.address,
                    SalesMessage.external_id.in_([m.message_id for m in batch.messages]),
                )
            )
        )
    fresh = list({m.message_id: m for m in batch.messages if m.message_id not in known}.values())
    prepared: list[_Prepared] = []
    try:
        for mail in fresh:
            prepared.append(_Prepared(mail, await _attachments(mail)))
    except Exception:
        await _drop([file_id for item in prepared for file_id in item.file_ids])
        raise
    created: list[SalesInquiry] = []
    orphaned: list[uuid.UUID] = []
    stored = 0
    try:
        async with session_scope() as session:
            for item in prepared:
                inserted, inquiry = await _store(session, box, item, config)
                stored += inserted
                if not inserted:
                    orphaned.extend(item.file_ids)
                if inquiry is not None:
                    created.append(inquiry)
            await _save_cursor(session, box.address, batch.cursor)
    except Exception:
        # Транзакция откатилась: строк писем нет, курсор прежний — следующий проход положит
        # вложения заново, а эти без строки не нашёл бы ни один срок хранения.
        await _drop([file_id for item in prepared for file_id in item.file_ids])
        raise
    await _drop(orphaned)
    for inquiry in created:
        record_sales_inquiry(inquiry.department.value, inquiry.source.value)
        logger.info(
            "sales.inquiry_created",
            inquiry_id=str(inquiry.id),
            number=inquiry.number,
            department=inquiry.department.value,
            kind=inquiry.kind.value,
            source=inquiry.source.value,
            actor_user_id=None,
            on_behalf_of_user_id=None,
        )
    return stored


async def _attachments(mail: IncomingMail) -> list[dict[str, Any]]:
    """Вложения письма в `platform/files`: негодные и заражённые — строкой «отклонено»;
    антивирус или хранилище не ответили — исключение, пачка повторится."""
    result: list[dict[str, Any]] = []
    for attachment in mail.attachments:
        name = attachment.filename.strip()[:_MAX_NAME] or None
        try:
            stored = await store_upload(
                FilePurpose.SALES_ATTACHMENT, attachment.data, attachment.filename
            )
        except AppError as exc:
            if exc.code not in _REJECTED_CODES:
                raise
            result.append({"file_id": None, "name": name, "state": AttachmentState.REJECTED})
            continue
        result.append(
            {
                "file_id": str(stored.id),
                "name": stored.original_name,
                "state": AttachmentState.STORED,
            }
        )
    return result


async def _store(
    session: AsyncSession, box: SalesMailbox, item: _Prepared, config: TenantConfig
) -> tuple[bool, SalesInquiry | None]:
    """Письмо в ленту и его запрос; уже есть (гонка двух проходов) — `False`."""
    mail, row_id = item.mail, uuid.uuid4()
    inserted = await session.scalar(
        insert(SalesMessage)
        .values(
            id=row_id,
            department=box.department,
            channel=MessageChannel.MAIL,
            direction=MessageDirection.IN,
            mailbox=box.address,
            external_id=mail.message_id,
            thread_ids=list(mail.thread_ids),
            from_address=mail.from_address,
            to_addresses=list(mail.to_addresses),
            cc_addresses=list(mail.cc_addresses),
            subject_ciphertext=seal(mail.subject, row_id, SUBJECT_COLUMN),
            body_ciphertext=seal(mail.text, row_id, BODY_COLUMN),
            attachments=[{**entry, "state": str(entry["state"])} for entry in item.attachments],
            occurred_at=mail.received_at,
            created_at=utc_now(),
        )
        .on_conflict_do_nothing(constraint="uq_sales_messages_external_id")
        .returning(SalesMessage.id)
    )
    if inserted is None:
        return False, None
    inquiry_id, created = await route(session, box, mail, config.sales)
    if inquiry_id is not None:
        row = await session.get(SalesMessage, row_id)
        assert row is not None  # вставлена этой же транзакцией
        row.inquiry_id = inquiry_id
        await publish(session, SalesMailReceived(message_id=row_id, inquiry_id=inquiry_id))
    logger.info(
        "sales.mail_received",
        message_id=str(row_id),
        department=box.department.value,
        inquiry_id=str(inquiry_id) if inquiry_id else None,
        new_inquiry=created is not None,
        attachments=len(item.attachments),
    )
    return True, created


async def _save_cursor(session: AsyncSession, mailbox: str, cursor: str | None) -> None:
    now = utc_now()
    state = await session.scalar(
        select(SalesMailboxState).where(SalesMailboxState.mailbox == mailbox).with_for_update()
    )
    assert state is not None  # строку завёл `_sync_mailbox` до пачки
    state.cursor = cursor
    state.last_synced_at = now
    state.silence_alerted_at = None


async def _drop(file_ids: list[uuid.UUID]) -> None:
    for file_id in file_ids:
        try:
            await delete_file(file_id)
        except AppError:
            logger.warning("sales.mail_attachment_drop_failed", file_id=str(file_id))


async def _mail_config(tenant_id: uuid.UUID) -> TenantConfig | None:
    """Конфиг отеля с разделом и ящиками; выключен, без ящиков или не читается — None."""
    try:
        async with platform_session_scope() as session:
            config = await load_tenant_config(session, tenant_id)
    except AppError as error:
        logger.warning("sales.mailbox_config_unavailable", error_code=error.code)
        return None
    return config if config.sales_enabled and config.sales.mailboxes else None


async def _watch_silence(
    tenant_id: uuid.UUID, box: SalesMailbox, config: TenantConfig, alert_sender: AlertSender | None
) -> None:
    now = utc_now()
    async with session_scope() as session:
        state = await session.scalar(
            select(SalesMailboxState)
            .where(SalesMailboxState.mailbox == box.address)
            .with_for_update()
        )
        since = silent_since(state, config, now)
        if state is None or since is None or state.silence_alerted_at is not None:
            return
        state.silence_alerted_at = now
    minutes = int((now - since).total_seconds() // 60)
    logger.warning(
        "sales.mailbox_silent",
        error_code=ERR_SALES_MAILBOX_SILENT,
        department=box.department.value,
        silent_minutes=minutes,
    )
    if alert_sender is None:
        return
    settings = get_settings()
    correlation_id = structlog.contextvars.get_contextvars().get("correlation_id")
    text = format_alert(
        error_code=ERR_SALES_MAILBOX_SILENT,
        title=f"Почта отдела продаж не читается {minutes} мин",
        detail="отдел видит плашку «Почта не читается» и проверяет ящик сам",
        environment=settings.sentry_environment,
        runbook_url=settings.alert_runbook_url,
        emoji="📭",
        tenant=str(tenant_id),
        correlation_id=str(correlation_id or NO_CORRELATION_ID),
    )
    try:
        await alert_sender(text)
    except Exception:
        logger.error(
            "sales.mailbox_alert_failed", error_code=ERR_SALES_MAILBOX_SILENT, exc_info=True
        )


async def refresh_mailbox_sync_age_metrics() -> None:
    """Секунды с последнего удачного чтения ящиков — в `/metrics` (spec 0100 §3).

    Обновлятор scrape: подключает `app.py` (`register_scrape_refresher`).
    """
    async with platform_session_scope() as session:
        tenant_ids = await list_configured_tenant_ids(session)
    now = utc_now()
    ages: dict[tuple[str, str], float] = {}
    for tenant_id in tenant_ids:
        config = await _mail_config(tenant_id)
        if config is None:
            continue
        with tenant_context(tenant_id):
            async with session_scope() as session:
                synced = {
                    row.mailbox: row.last_synced_at
                    for row in await session.execute(
                        select(SalesMailboxState.mailbox, SalesMailboxState.last_synced_at)
                    )
                }
        for box in config.sales.mailboxes:
            if (synced_at := synced.get(box.address)) is not None:
                ages[(str(tenant_id), box.department.value)] = (now - synced_at).total_seconds()
    set_sales_mailbox_sync_ages(ages)
