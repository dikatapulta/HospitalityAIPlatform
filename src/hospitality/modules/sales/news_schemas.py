"""Схемы границ новостей города (spec 0100 §7, #1524): новость для модели и её оценка, новость
глазами сотрудника, список вкладки, «Создать запрос» из новости."""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from hospitality.modules.sales.news_models import MAX_RATING_TEXT
from hospitality.platform.sales_access import SalesDepartment


class NewsShow(enum.StrEnum):
    """Отбор вкладки: «Полезные» и «Все»."""

    USEFUL = "useful"
    ALL = "all"


class NewsToRate(BaseModel):
    """Что видит модель: заголовок и аннотация. Ссылки и источника в запросе нет."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    title: str
    summary: str


class NewsRating(BaseModel):
    """Оценка модели: полезно ли продажам, какому отделу, почему и что можно сделать."""

    model_config = ConfigDict(frozen=True)

    useful: bool
    department: SalesDepartment | None = None
    why: str = Field(min_length=1, max_length=MAX_RATING_TEXT)
    action: str | None = Field(default=None, max_length=MAX_RATING_TEXT)


class NewsRead(BaseModel):
    """Новость на вкладке. `useful` — вердикт модели (None — без оценки); `inquiry_number` —
    запрос из этой новости, `inquiry_id` — только когда сотрудник видит его отдел."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    title: str
    link: str
    source: str
    summary: str
    published_at: datetime | None
    created_at: datetime
    useful: bool | None
    department: SalesDepartment | None
    why: str | None
    action: str | None
    marked_useful: bool
    inquiry_id: uuid.UUID | None = None
    inquiry_number: int | None = None


class NewsFeedFailure(BaseModel):
    """Лента, которая сейчас не читается: чинит её отдел — адресом в настройках."""

    model_config = ConfigDict(frozen=True)

    host: str
    since: datetime


class NewsList(BaseModel):
    """Вкладка «Новости города». `rating_deferred` — на сегодня оценка исчерпана (дневной предел
    или бюджет), и часть новостей показана без неё."""

    model_config = ConfigDict(frozen=True)

    items: list[NewsRead]
    useful_count: int
    all_count: int
    unrated_count: int
    rating_deferred: bool
    failures: list[NewsFeedFailure]


class NewsInquiry(BaseModel):
    """«Создать запрос» из новости: какому отделу."""

    model_config = ConfigDict(extra="forbid")

    department: SalesDepartment
