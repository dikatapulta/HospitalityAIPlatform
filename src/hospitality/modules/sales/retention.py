"""Сроки хранения «Продаж» по виду данных (spec 0108 §5) — шаг общего прохода ретеншна
(`channels/common/retention_steps.py`, spec 0032 §3), по образцу spec 0105.

- **Лента закрытого запроса** — суть, контактное лицо, заметки преемнику, комментарии версий,
  названия строк сметы — обезличивается через `client_retention_days` после закрытия, если
  сделка была (запрос подтверждали или клиент принял версию), иначе через `lost_retention_days`.
  Номер, даты, суммы и отметки остаются отчётам.
- **Клиент** — контакты, «Что помнить», частный заказчик и плательщик-человек — через
  `client_retention_days` после последнего закрытого запроса, где он заказчик, плательщик или
  получатель, и пока открытых нет. Название и БИН компании — не ПД, бессрочно.
- **Поступление** запроса уходит с лентой запроса, с ИИН частного заказчика — вместе с ним;
  **без запроса** («Не наша оплата», не разобранное) — через `lost_retention_days` от
  получения: сделки по нему нет.
- **Запрос с 3D-витрины** — через срок политики витрины от запроса посетителя (`received_at`),
  без исключений до её новой редакции: и лента, и контакт или частный заказчик, заведённые
  по этому запросу (созданы не раньше него).
- **Замещение** — через `SUBSTITUTION_RETENTION_DAYS` после последнего дня.
- **Строки списка гостей** — как данные гостя, от выезда группы или дня отмены
  (`group_retention.py`); срок платформы, идёт всегда.
- **Задачи** (#1514): текст ручной задачи уходит с лентой её запроса или с клиентом (`scrub.py`);
  закрытая задача удаляется через `lost_retention_days` после «Готово» — рабочая пометка, не
  сделка.
- **План менеджера** — через `client_retention_days` после конца месяца плана (spec 0108 §5).
- **Новости города** — через `NEWS_RETENTION_DAYS` от дня, когда новость увидели (spec 0100 §7);
  запрос, созданный из новости, живёт своим сроком. Срок постоянный, идёт всегда.

Сроки отеля не читаются (конфиг не задан, дрейф) — шаги с ними пропускаются с WARNING: срок
неизвестен, короче него не стираем (канон `memos/retention.py`). Сроки витрины и замещений —
постоянные и идут всегда. Флаг раздела не важен: выключенный раздел данные хранит.

Срок от даты (выезд, получение денег, последний день замещения, месяц плана) считается днями
отеля (§9, #1761); конфиг не прочитан — днями UTC.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Final, NamedTuple

from sqlalchemy import ColumnElement, delete, exists, or_, select

from hospitality.modules.sales.client_models import SalesClient, SalesContact
from hospitality.modules.sales.group_retention import enforce_rooming_retention
from hospitality.modules.sales.mail_retention import enforce_mail_retention
from hospitality.modules.sales.models import SalesInquiry, SalesSubstitution
from hospitality.modules.sales.money_models import SalesReceipt, SalesReceiptAllocation
from hospitality.modules.sales.news_ingest import delete_old_news
from hospitality.modules.sales.quote_models import QuoteStatus, SalesQuote
from hospitality.modules.sales.scrub import (
    clear_remember,
    delete_contacts,
    inquiry_closed_at,
    rowcount,
    scrub_inquiries,
    scrub_private_clients,
    scrub_receipts,
)
from hospitality.modules.sales.steps import FINAL_STATUSES
from hospitality.modules.sales.task_models import SalesTarget, SalesTask
from hospitality.modules.showroom import api as showroom_api
from hospitality.platform.config import load_tenant_config
from hospitality.platform.config_schema import TenantConfig
from hospitality.platform.sales_config import SalesConfig
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

# Замещение — по сути период отсутствия работника; год после последнего дня хватает разобрать
# действие заместителя «за» отсутствующего (spec 0108 §5).
SUBSTITUTION_RETENTION_DAYS: Final = 365
_BATCH: Final = 500


class SalesRetention(NamedTuple):
    """Итог шага одного отеля — в лог `guest_text_retention_completed`."""

    inquiries_anonymized: int
    clients_anonymized: int
    contacts_deleted: int
    substitutions_deleted: int
    # Поступления без запроса по своему сроку; поступления запроса считаются в его ленте.
    receipts_anonymized: int
    # «Входящие» и «Не запрос» по своим срокам; письма запроса считаются в его ленте.
    messages_deleted: int
    # Файлы вложений переписки: срок после закрытия, удалённые письма «Входящих».
    attachments_deleted: int
    # Строки списков гостей групп (spec 0108 §5) — срок данных гостя.
    rooming_rows_deleted: int = 0
    # Закрытые задачи и планы менеджеров по своим срокам (#1514).
    tasks_deleted: int = 0
    targets_deleted: int = 0
    # Новости города (spec 0100 §7, #1524).
    news_deleted: int = 0


def _had_deal() -> ColumnElement[bool]:
    accepted = exists().where(
        SalesQuote.inquiry_id == SalesInquiry.id, SalesQuote.status == QuoteStatus.ACCEPTED
    )
    return or_(SalesInquiry.confirmed_at.is_not(None), accepted)


async def _config() -> TenantConfig | None:
    try:
        async with session_scope() as session:
            return await load_tenant_config(session, current_tenant_id())
    except AppError as exc:
        logger.warning("sales.retention_config_unavailable", error_code=exc.code)
        return None


def _hotel_day(moment: datetime, zone: tzinfo) -> date:
    return moment.astimezone(zone).date()


async def enforce_sales_retention(now: datetime) -> SalesRetention:
    """Шаг отеля под `tenant_context` вызывающего; повтор ничего не меняет (P-8)."""
    config = await _config()
    zone: tzinfo = config.tzinfo if config is not None else UTC
    showroom = await _showroom(now)
    inquiries = showroom.inquiries_anonymized
    clients, contacts = showroom.clients_anonymized, showroom.contacts_deleted
    receipts = messages = attachments = tasks = targets = 0
    if config is not None:
        rules = config.sales
        inquiries += await _closed_inquiries(now, rules)
        more_clients, more_contacts = await _clients(
            now - timedelta(days=rules.client_retention_days), now
        )
        clients += more_clients
        contacts += more_contacts
        receipts = await _receipts_without_inquiry(
            _hotel_day(now - timedelta(days=rules.lost_retention_days), zone)
        )
        messages, attachments = await enforce_mail_retention(now, rules)
        tasks, targets = await _tasks_and_targets(now, rules, zone)
    async with session_scope() as session:
        last_day = _hotel_day(now - timedelta(days=SUBSTITUTION_RETENTION_DAYS), zone)
        substitutions = await rowcount(
            session, delete(SalesSubstitution).where(SalesSubstitution.ends_on < last_day)
        )
    rooming = await enforce_rooming_retention(now, zone)
    return SalesRetention(
        inquiries,
        clients,
        contacts,
        substitutions,
        receipts,
        messages,
        attachments,
        rooming_rows_deleted=rooming,
        tasks_deleted=tasks,
        targets_deleted=targets,
        news_deleted=await delete_old_news(now),
    )


async def _tasks_and_targets(now: datetime, rules: SalesConfig, zone: tzinfo) -> tuple[int, int]:
    """Закрытые задачи — `lost_retention_days` после «Готово»; план — `client_retention_days`
    после конца своего месяца: месяц плана раньше месяца отсечки (строго — запас не короче)."""
    plan_cutoff = _hotel_day(now - timedelta(days=rules.client_retention_days), zone).replace(day=1)
    async with session_scope() as session:
        tasks = await rowcount(
            session,
            delete(SalesTask).where(
                SalesTask.done_at < now - timedelta(days=rules.lost_retention_days)
            ),
        )
        targets = await rowcount(
            session, delete(SalesTarget).where(SalesTarget.month < plan_cutoff)
        )
    return tasks, targets


async def _closed_inquiries(now: datetime, rules: SalesConfig) -> int:
    deal_cutoff = now - timedelta(days=rules.client_retention_days)
    lost_cutoff = now - timedelta(days=rules.lost_retention_days)
    closed_at = inquiry_closed_at()
    due = select(SalesInquiry.id).where(
        SalesInquiry.status.in_(FINAL_STATUSES),
        # Запрос открыли снова и закрыли позже обезличивания — новая лента, новый срок.
        or_(SalesInquiry.anonymized_at.is_(None), SalesInquiry.anonymized_at < closed_at),
        or_(
            _had_deal() & (closed_at < deal_cutoff),
            ~_had_deal() & (closed_at < lost_cutoff),
        ),
    )
    total = 0
    while True:
        async with session_scope() as session:
            ids = list(await session.scalars(due.limit(_BATCH)))
            total += await scrub_inquiries(session, ids, now)
        if len(ids) < _BATCH:
            return total


async def _receipts_without_inquiry(received_before: date) -> int:
    """«Не наша оплата» и не разобранное: ни запроса, ни распределения. Дата получения —
    день отеля, как и граница; строгое «раньше» — срок не короче."""
    allocated = exists().where(SalesReceiptAllocation.receipt_id == SalesReceipt.id)
    async with session_scope() as session:
        return await scrub_receipts(
            session,
            select(SalesReceipt.id).where(
                SalesReceipt.inquiry_id.is_(None),
                ~allocated,
                SalesReceipt.received_on < received_before,
            ),
        )


async def _showroom(now: datetime) -> SalesRetention:
    """Запрос посетителя витрины: срок политики, пока у неё нет новой редакции (spec 0108 §5)."""
    cutoff = now - timedelta(days=showroom_api.CONTACTS_RETENTION_DAYS)
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(
                    SalesInquiry.id,
                    SalesInquiry.received_at,
                    SalesInquiry.contact_id,
                    SalesInquiry.client_id,
                ).where(
                    SalesInquiry.showroom_request_id.is_not(None),
                    SalesInquiry.received_at < cutoff,
                    SalesInquiry.anonymized_at.is_(None),
                )
            )
        ).all()
        if not rows:
            return SalesRetention(0, 0, 0, 0, 0, 0, 0)
        contact_ids: set[uuid.UUID] = set()
        client_ids: set[uuid.UUID] = set()
        for _, received_at, contact_id, client_id in rows:
            # Заведённое по запросу витрины — не раньше него; прежний клиент отеля — не отсюда.
            if contact_id is not None:
                contact_ids.update(
                    await session.scalars(
                        select(SalesContact.id).where(
                            SalesContact.id == contact_id, SalesContact.created_at >= received_at
                        )
                    )
                )
            if client_id is not None:
                client_ids.update(
                    await session.scalars(
                        select(SalesClient.id).where(
                            SalesClient.id == client_id, SalesClient.created_at >= received_at
                        )
                    )
                )
        inquiries = await scrub_inquiries(session, [row[0] for row in rows], now)
        contacts = await delete_contacts(session, contact_ids)
        clients = await scrub_private_clients(session, client_ids, now)
    if inquiries:
        logger.info("sales.showroom_inquiries_anonymized", inquiries=inquiries, clients=clients)
    return SalesRetention(inquiries, clients, contacts, 0, 0, 0, 0)


def _role_of_client() -> ColumnElement[bool]:
    return or_(
        SalesInquiry.client_id == SalesClient.id,
        SalesInquiry.payer_client_id == SalesClient.id,
        SalesInquiry.recipient_client_id == SalesClient.id,
    )


async def _clients(cutoff: datetime, now: datetime) -> tuple[int, int]:
    """Клиенты без открытых запросов и без закрытых после `cutoff`, заведённые и правленные
    до него: с клиентом, чью карточку правят, ещё работают."""
    open_inquiry = exists().where(_role_of_client(), SalesInquiry.status.not_in(FINAL_STATUSES))
    recent = exists().where(_role_of_client(), inquiry_closed_at() >= cutoff)
    async with session_scope() as session:
        due = list(
            await session.scalars(
                select(SalesClient.id).where(
                    SalesClient.updated_at < cutoff, ~open_inquiry, ~recent
                )
            )
        )
        if not due:
            return 0, 0
        old_contacts = list(
            await session.scalars(
                select(SalesContact.id).where(
                    SalesContact.client_id.in_(due), SalesContact.created_at < cutoff
                )
            )
        )
        contacts = await delete_contacts(session, old_contacts)
        await clear_remember(session, due)
        fresh = await session.scalars(
            select(SalesClient.id).where(
                SalesClient.id.in_(due), SalesClient.anonymized_at.is_(None)
            )
        )
        clients = await scrub_private_clients(session, list(fresh), now)
    return clients, contacts
