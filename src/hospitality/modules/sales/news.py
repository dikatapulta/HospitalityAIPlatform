"""Вкладка «Новости города» (spec 0100 §7, #1524): список и действия менеджера.

Видит каждый с доступом к разделу: новости публичные, данных клиентов в них нет. Действует тот,
кто ведёт хоть один отдел (`work`), — что делать с новостью, решает менеджер (P-9), модель только
подсказывает. «Полезные» — вердикт модели или «Отметить полезной»; «Скрыть» убирает новость у
всех. «Создать запрос» — запрос с источником «Новости», ведёт нажавший; второй раз из той же
новости запрос не создаётся (P-8). «Создать клиента» и «Поручить менеджеру» — обычные формы
раздела, заполненные из новости (кабинет), здесь только `get_news`.
Выключатель `ENABLE_SALES_NEWS`: выключен — всё отвечает 404 ERR-SALES-001.
"""

from __future__ import annotations

import uuid
from typing import Final

from sqlalchemy import ColumnElement, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.sales.access import (
    acting,
    invalid_transition,
    not_found,
    require_any_edit,
    require_edit,
    sales_config,
)
from hospitality.modules.sales.models import InquirySource, SalesInquiry
from hospitality.modules.sales.news_ingest import host_of, news_enabled
from hospitality.modules.sales.news_models import SalesNewsFeed, SalesNewsItem
from hospitality.modules.sales.news_rating import day_start, shown_at, waits_for_rating
from hospitality.modules.sales.news_schemas import (
    NewsFeedFailure,
    NewsInquiry,
    NewsList,
    NewsRead,
    NewsShow,
)
from hospitality.modules.sales.schemas import InquiryCreate, SalesActor
from hospitality.modules.sales.service import _insert, derive_kind
from hospitality.platform.config import TenantConfig
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_sales_inquiry

logger = get_logger(module=__name__)

NEWS_LIST_LIMIT: Final = 200
_NUMBER_CONSTRAINT: Final = "uq_sales_inquiries_number"
_MAX_NUMBER_ATTEMPTS: Final = 5


async def _news_config(actor: SalesActor) -> TenantConfig:
    if not news_enabled():
        raise not_found("News")
    return await sales_config(actor)


def _useful() -> ColumnElement[bool]:
    return or_(SalesNewsItem.useful.is_(True), SalesNewsItem.marked_useful_at.is_not(None))


def _read(actor: SalesActor, row: SalesNewsItem, inquiry: SalesInquiry | None) -> NewsRead:
    visible = inquiry is not None and actor.can_view(inquiry.department)
    return NewsRead(
        id=row.id,
        title=row.title,
        link=row.link,
        source=row.source,
        summary=row.summary,
        published_at=row.published_at,
        created_at=row.created_at,
        useful=row.useful,
        department=row.department,
        why=row.why,
        action=row.action,
        marked_useful=row.marked_useful_at is not None,
        inquiry_id=inquiry.id if inquiry is not None and visible else None,
        inquiry_number=inquiry.number if inquiry is not None else None,
    )


async def list_news(actor: SalesActor, show: NewsShow) -> NewsList:
    """Новости отбора, свежие сверху, не больше `NEWS_LIST_LIMIT`; скрытых нет."""
    config = await _news_config(actor)
    now = utc_now()
    live = SalesNewsItem.hidden_at.is_(None)
    query = (
        select(SalesNewsItem, SalesInquiry)
        .outerjoin(SalesInquiry, SalesInquiry.id == SalesNewsItem.inquiry_id)
        .where(live)
        .order_by(shown_at().desc(), SalesNewsItem.id)
        .limit(NEWS_LIST_LIMIT)
    )
    if show is NewsShow.USEFUL:
        query = query.where(_useful())
    async with session_scope() as session:
        rows = (await session.execute(query)).all()
        useful, total, unrated, deferred = (
            await session.execute(
                select(
                    func.count().filter(_useful()),
                    func.count(),
                    func.count().filter(SalesNewsItem.useful.is_(None)),
                    func.count().filter(
                        waits_for_rating(now),
                        SalesNewsItem.rating_deferred_at >= day_start(config, now),
                    ),
                ).where(live)
            )
        ).one()
        failed = await session.scalars(
            select(SalesNewsFeed)
            .where(
                SalesNewsFeed.failed_since.is_not(None),
                SalesNewsFeed.source.in_(config.sales.news_sources),
            )
            .order_by(SalesNewsFeed.failed_since)
        )
        return NewsList(
            items=[_read(actor, row, inquiry) for row, inquiry in rows],
            useful_count=useful,
            all_count=total,
            unrated_count=unrated,
            rating_deferred=deferred > 0,
            failures=[
                NewsFeedFailure(host=host_of(feed.source), since=feed.failed_since)
                for feed in failed
                if feed.failed_since is not None
            ],
        )


async def _load(
    session: AsyncSession, news_id: uuid.UUID, *, for_update: bool = False
) -> SalesNewsItem:
    query = select(SalesNewsItem).where(SalesNewsItem.id == news_id)
    row = await session.scalar(query.with_for_update() if for_update else query)
    if row is None:
        raise not_found("News")
    return row


async def get_news(actor: SalesActor, news_id: uuid.UUID) -> NewsRead:
    """Новость для формы клиента или дела; скрытая и чужая — 001."""
    await _news_config(actor)
    async with session_scope() as session:
        row = await _load(session, news_id)
        if row.hidden_at is not None:
            raise not_found("News")
        inquiry = await session.get(SalesInquiry, row.inquiry_id) if row.inquiry_id else None
        return _read(actor, row, inquiry)


async def mark_news_useful(actor: SalesActor, news_id: uuid.UUID) -> None:
    """«Отметить полезной»: новость попадает в «Полезные», что бы ни решила модель. Повтор
    ничего не меняет (P-8)."""
    await _news_config(actor)
    require_any_edit(actor)
    async with session_scope() as session:
        row = await _load(session, news_id, for_update=True)
        if row.hidden_at is not None:
            raise not_found("News")
        if row.marked_useful_at is not None:
            return
        row.marked_useful_at = utc_now()
        row.marked_useful_by_user_id = actor.user_id
    logger.info("sales.news_marked_useful", news_id=str(news_id), **acting(actor))


async def hide_news(actor: SalesActor, news_id: uuid.UUID) -> None:
    """«Скрыть»: новости нет ни в одном списке отдела. Повтор ничего не меняет (P-8)."""
    await _news_config(actor)
    require_any_edit(actor)
    async with session_scope() as session:
        row = await _load(session, news_id, for_update=True)
        if row.hidden_at is not None:
            return
        row.hidden_at = utc_now()
        row.hidden_by_user_id = actor.user_id
    logger.info("sales.news_hidden", news_id=str(news_id), **acting(actor))


async def create_inquiry_from_news(
    actor: SalesActor, news_id: uuid.UUID, data: NewsInquiry
) -> uuid.UUID:
    """«Создать запрос»: суть — заголовок новости, источник — «Новости», ведёт нажавший. Запрос
    из неё уже есть — его и вернуть; его ведёт отдел, которого сотрудник не видит, — 002."""
    config = await _news_config(actor)
    require_edit(actor, data.department)
    for attempt in range(_MAX_NUMBER_ATTEMPTS):
        try:
            async with session_scope() as session:
                row = await _load(session, news_id, for_update=True)
                if row.hidden_at is not None:
                    raise not_found("News")
                if row.inquiry_id is not None:
                    existing = await session.get(SalesInquiry, row.inquiry_id)
                    if existing is not None and actor.can_view(existing.department):
                        return existing.id
                    raise invalid_transition("The other department already has this inquiry")
                create = InquiryCreate(
                    department=data.department, source=InquirySource.NEWS, summary=row.title
                )
                kind = derive_kind(data.department, None, None, config.sales)
                inquiry = await _insert(session, actor, create, kind=kind, manager_id=actor.user_id)
                row.inquiry_id = inquiry.id
                inquiry_id, number = inquiry.id, inquiry.number
        except IntegrityError as error:
            if _NUMBER_CONSTRAINT not in str(error) or attempt == _MAX_NUMBER_ATTEMPTS - 1:
                raise
            continue
        record_sales_inquiry(data.department.value, InquirySource.NEWS.value)
        logger.info(
            "sales.inquiry_created_from_news",
            news_id=str(news_id),
            inquiry_id=str(inquiry_id),
            number=number,
            **acting(actor, data.department),
        )
        return inquiry_id
    raise AssertionError("unreachable: цикл выше либо возвращает, либо пробрасывает")
