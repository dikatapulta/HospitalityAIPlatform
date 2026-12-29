"""Вкладка «Новости города» (spec 0100 §7, #1524): страница, строки и заготовки форм из новости.

Данные — `modules/sales/api.py`; здесь — строки экрана по-русски. Видит каждый с доступом к
разделу, кнопки — у того, кто ведёт запросы. «Создать запрос» — действие (`sales_news_api.py`);
«Создать клиента» и «Поручить менеджеру» открывают обычные формы раздела с `?news=<id>`: что
записать и кому, решает менеджер (P-9). Заголовок, аннотация и слова модели — чужой текст: шаблон
их экранирует, ссылка ведёт только на http(s) (проверяет порт). Выключатель `ENABLE_SALES_NEWS`
выключен — вкладки нет, страница — 404. Надписи — записи founder-review 16.12 (PR #1501) и PR
этой задачи.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse

from hospitality.modules.sales import api as sales_api
from hospitality.platform.config import TenantConfig
from hospitality.shared.config import get_settings
from hospitality.shared.errors import AppError
from hospitality.staff_portal import pages, sales
from hospitality.staff_portal.sales_views import TAB_NEWS, base_path, moment, page_context

router = APIRouter(tags=["staff-portal"])

INTRO: Final = (
    "События и новости, из которых может получиться продажа. Модель отбирает их и объясняет "
    "почему. Писать организатору или нет, решает менеджер."
)
TRAINING: Final = "Учебный режим: новости на этой вкладке выдуманы."
NO_FEEDS: Final = "Ленты новостей не подключены: отдел продаж ещё не назвал издания."
FEED_FAILED: Final = "Лента {host} не читается с {since} — новостей оттуда пока нет."
SHOWS: Final = {sales_api.NewsShow.USEFUL: "Полезные", sales_api.NewsShow.ALL: "Все"}
# Оценки нет: на «Всех» новости показаны без неё, на «Полезных» их не видно — туда и отсылка.
DEFERRED: Final = {
    sales_api.NewsShow.ALL: "Оценка новостей на сегодня исчерпана — показаны без неё.",
    sales_api.NewsShow.USEFUL: (
        "Оценка новостей на сегодня исчерпана — новости без оценки смотрите во «Всех»."
    ),
}
RATING_OFF: Final = {
    sales_api.NewsShow.ALL: "Оценка новостей выключена — показаны без неё.",
    sales_api.NewsShow.USEFUL: "Оценка новостей выключена — все новости смотрите во «Всех».",
}
EMPTY: Final = {
    sales_api.NewsShow.ALL: "Новостей пока нет.",
    sales_api.NewsShow.USEFUL: "Полезных новостей пока нет.",
}
USEFUL: Final = "Полезно для продаж"
NOT_USEFUL: Final = "Не для продаж"
UNRATED: Final = "Без оценки"
MARKED: Final = "Отмечена полезной"
SEEN: Final = "увидели {when}"
OTHER_DEPARTMENT: Final = "Запрос {label} ведёт другой отдел"
HIDE_CONFIRM: Final = "Скрыть новость? Её не увидит и остальной отдел."
FROM_NEWS: Final = "Новость: {title}"


def _show(value: str | None) -> sales_api.NewsShow:
    try:
        return sales_api.NewsShow(value or "")
    except ValueError:
        return sales_api.NewsShow.USEFUL


def _badge(read: sales_api.NewsRead) -> tuple[str, str]:
    if read.marked_useful:
        return MARKED, "badge-guest"
    if read.useful is None:
        return UNRATED, ""
    return (USEFUL, "badge-guest") if read.useful else (NOT_USEFUL, "")


def _row(
    read: sales_api.NewsRead,
    config: TenantConfig,
    base: str,
    departments: list[sales_api.SalesDepartment],
) -> dict[str, Any]:
    badge, badge_class = _badge(read)
    when = (
        moment(read.published_at, config)
        if read.published_at is not None
        else SEEN.format(when=moment(read.created_at, config))
    )
    label = f"П-{read.inquiry_number}" if read.inquiry_number is not None else None
    return {
        "id": str(read.id),
        "title": read.title,
        "link": read.link,
        "meta": f"{sales_api.news_host(read.source)} · {when}",
        "summary": read.summary,
        "badge": badge,
        "badge_class": badge_class,
        "department": sales.DEPARTMENT_LABELS[read.department] if read.department else "",
        "why": read.why or "",
        "action": read.action or "",
        "can_mark": not read.useful and not read.marked_useful,
        "inquiry": {"label": f"Запрос {label}", "href": f"{base}/inquiries/{read.inquiry_id}"}
        if read.inquiry_id is not None
        else None,
        "other_inquiry": OTHER_DEPARTMENT.format(label=label)
        if label is not None and read.inquiry_id is None
        else "",
        "departments": [
            {
                "value": d.value,
                "label": sales.DEPARTMENT_LABELS[d],
                "current": d is read.department,
            }
            for d in departments
        ],
    }


def _notices(news: sales_api.NewsList, show: sales_api.NewsShow, config: TenantConfig) -> list[str]:
    settings = get_settings()
    notices = [TRAINING] if settings.news_feed_backend == "fake" else []
    if not config.sales.news_sources:
        return [*notices, NO_FEEDS]
    if not settings.llm_model_sales:
        notices.append(RATING_OFF[show])
    elif news.rating_deferred:
        notices.append(DEFERRED[show])
    notices += [
        FEED_FAILED.format(host=feed.host, since=moment(feed.since, config))
        for feed in news.failures
    ]
    return notices


@router.get(
    "/{tenant_slug}/sales/news",
    response_class=HTMLResponse,
    summary="«Продажи»: «Новости города» — ленты изданий с оценкой модели (spec 0100 §7)",
)
async def sales_news_page(request: Request, tenant_slug: str, show: str | None = None) -> Response:
    del tenant_slug
    result = await pages.page_context(request, pages.any_role)
    if isinstance(result, Response):
        return result
    config = await sales.require_view(result)
    if not sales_api.news_enabled():
        raise HTTPException(status_code=404)
    actor = await sales.actor_of(result)
    chosen = _show(show)
    news = await sales_api.list_news(actor, chosen)
    base = base_path(result)
    departments = [d for d in sales_api.SalesDepartment if actor.can_edit(d)]
    counts = {
        sales_api.NewsShow.USEFUL: news.useful_count,
        sales_api.NewsShow.ALL: news.all_count,
    }
    context = page_context(result, actor, config, TAB_NEWS)
    context.update(
        news_intro=INTRO,
        news_notices=_notices(news, chosen, config),
        news_filters=[
            {
                "title": title,
                "count": counts[key],
                "current": key is chosen,
                "href": f"{base}/news?show={key.value}",
            }
            for key, title in SHOWS.items()
        ],
        news_rows=[_row(read, config, base, departments) for read in news.items],
        news_empty=EMPTY[chosen],
        can_assign=any(
            actor.can(sales_api.SalesPermission.ASSIGN, d) for d in sales_api.SalesDepartment
        ),
        hide_confirm=HIDE_CONFIRM,
    )
    return await pages.hotel_page(result, "sales.html", **context)


async def news_text(actor: sales_api.SalesActor, value: str | None, limit: int) -> str | None:
    """Текст новости для формы клиента или дела (`?news=<id>`): заголовок и ссылка, а когда они
    не помещаются — один заголовок. Новости нет или вкладка выключена — None, форма пустая."""
    try:
        news_id = uuid.UUID(value or "")
        read = await sales_api.get_news(actor, news_id)
    except ValueError:
        return None
    except AppError as error:
        if error.code != sales_api.ERR_SALES_NOT_FOUND:
            raise
        return None
    title = FROM_NEWS.format(title=read.title)
    full = f"{title}\n{read.link}"
    return full if len(full) <= limit else title[:limit]
