"""Правила отдела продаж отеля (spec 0098 §10, ADR-030, #1512) — данные тенанта (NG-7).

Поле `TenantConfig.sales`; отдельный файл, а не ещё один класс в `config.py`: тот за границей
R-3 (как `showroom_config.py`). Умолчания — таблица §10 спеки («умолчания вместо вопросов
отдела»), правит их основатель там же. Коммерческие условия отеля — бесплатная придержка,
предоплата, бесплатное уменьшение и бесплатные номера — в репозиторий не пишутся: по умолчанию
«не заданы» (None), их вписывают в конфиг отеля при включении раздела.

Сроки группы считаются в днях до заезда (окончательный список — «за 3 дня до заезда», §10).
"""

from __future__ import annotations

import uuid
from datetime import time
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hospitality.platform.config_values import CATEGORY_KEY_PATTERN
from hospitality.platform.sales_access import SalesDepartment
from hospitality.shared.ports.news_feed import normalize_source

# Ключ пункта списка отеля (причина отказа, сегмент, источник клиента).
_LIST_KEY_PATTERN: Final = r"^[a-z][a-z0-9_]{0,31}$"
_LOCAL_TIME_PATTERN: Final = r"^([01][0-9]|2[0-3]):[0-5][0-9]$"
_MAX_LIST_ITEMS: Final = 30
# Справочники Opera (категории, сегменты, источники) длиннее списков отдела.
_MAX_PMS_CODES: Final = 100
# Лент новостей у отеля (spec 0100 §7): проход читает их по очереди.
_MAX_NEWS_SOURCES: Final = 20

# Причина отказа «одна группа — несколько заказчиков» (§4): в долю отказов не идёт.
LOST_REASON_SAME_GROUP: Final = "same_group"
# «Дубль» (§7): второй запрос закрыт объединением или рукой — тоже не отказ клиента.
LOST_REASON_DUPLICATE: Final = "duplicate"
# Причины, которые ставит программа: подпись есть и у отеля, чей список их не называет.
_SYSTEM_LOST_REASONS: Final = {LOST_REASON_DUPLICATE: "Дубль"}


class SalesListItem(BaseModel):
    """Пункт списка отеля: ключ — в данных запроса и клиента, подпись — на экране."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    key: str = Field(pattern=_LIST_KEY_PATTERN)
    label: str = Field(min_length=1, max_length=80)


type _Items = tuple[SalesListItem, ...]

DEFAULT_LOST_REASONS: Final = (
    SalesListItem(key="price", label="Цена"),
    SalesListItem(key="no_rooms", label="Нет номеров на даты"),
    SalesListItem(key="hall_busy", label="Зал занят"),
    SalesListItem(key="other_hotel", label="Выбрали другой отель"),
    SalesListItem(key="trip_cancelled", label="Поездка отменена или перенесена"),
    SalesListItem(key=LOST_REASON_SAME_GROUP, label="Группа пришла через другого заказчика"),
    SalesListItem(key="late_reply", label="Не ответили вовремя"),
    SalesListItem(key=LOST_REASON_DUPLICATE, label="Дубль"),
    SalesListItem(key="other", label="Другое"),
)


class SalesWorkingHours(BaseModel):
    """Рабочее время отдела по поясу отеля (§10: пн–пт, 10:00–19:00). Дни — ISO, 1 —
    понедельник. По нему идёт норма первого ответа и «клиент молчит» (#1514)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    weekdays: tuple[int, ...] = (1, 2, 3, 4, 5)
    start: str = Field(default="10:00", pattern=_LOCAL_TIME_PATTERN)
    end: str = Field(default="19:00", pattern=_LOCAL_TIME_PATTERN)

    @field_validator("weekdays")
    @classmethod
    def _weekdays_must_be_iso(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        if not value or len(set(value)) != len(value) or not all(1 <= day <= 7 for day in value):
            raise ValueError("weekdays must be distinct ISO days 1..7, at least one")
        return tuple(sorted(value))

    @model_validator(mode="after")
    def _start_before_end(self) -> SalesWorkingHours:
        if self.start_time >= self.end_time:
            raise ValueError("working hours must start before they end")
        return self

    @property
    def start_time(self) -> time:
        return time.fromisoformat(self.start)

    @property
    def end_time(self) -> time:
        return time.fromisoformat(self.end)


class SalesLetterhead(BaseModel):
    """Бланк отеля для коммерческого предложения (spec 0106 §5): шапка PDF. Логотип — общий
    логотип печатных бумаг `TenantConfig.document_logo_file_id`, второго файла нет."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=120)
    address: str = Field(min_length=1, max_length=255)
    phone: str = Field(min_length=1, max_length=40)
    email: str = Field(min_length=3, max_length=254, pattern=r"^[^@\s]+@[^@\s]+$")


class SalesQuoteTerms(BaseModel):
    """Шаблон условий предложения (§3): подсказка нового черновика, менеджер правит."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    payment: str | None = Field(default=None, max_length=2000)
    cancellation: str | None = Field(default=None, max_length=2000)


class SalesMailbox(BaseModel):
    """Общий ящик отдела (spec 0100 §3): адрес и отдел, чьи письма в нём. Личные ящики
    сотрудников не подключаются; один адрес — один отдел."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    department: SalesDepartment
    address: str = Field(min_length=3, max_length=254, pattern=r"^[^@\s]+@[^@\s]+$")

    @field_validator("address")
    @classmethod
    def _lower(cls, value: str) -> str:
        return value.lower()


class SalesPmsLabel(BaseModel):
    """Код справочника Opera отеля и подпись отдела (spec 0100 §2): справочник у каждого отеля
    свой, поэтому перевод — настройка (NG-7). Кода в списке нет — на экране сам код."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    code: str = Field(min_length=1, max_length=20)
    label: str = Field(min_length=1, max_length=63)


class SalesPmsSegment(SalesPmsLabel):
    """Сегмент выручки Opera; `in_plan` — его ведёт отдел продаж: только такие сегменты
    сверяются с планом отдела."""

    in_plan: bool = False


class SalesConfig(BaseModel):
    """Правила отдела (§10). Поля, которые читает только следующая задача блока, — здесь же:
    отель вписывает их один раз при включении раздела."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # С какого числа номеров запрос — группа (§4); меньше — подсказка «Передать в бронирование».
    group_min_rooms: int = Field(default=10, ge=2, le=500)
    # Менеджеры по группам: запрос от порога без менеджера получает первого из них (§4).
    group_manager_ids: tuple[uuid.UUID, ...] = ()
    # Служба заявок, куда «Передать в отдел бронирования» заводит заявку (§4, как spec 0069).
    booking_category_key: str | None = Field(
        default=None, pattern=CATEGORY_KEY_PATTERN.pattern, max_length=63
    )
    working_hours: SalesWorkingHours = Field(default_factory=SalesWorkingHours)
    # Норма первого ответа — рабочих минут (§10: 2 рабочих часа).
    first_reply_minutes: int = Field(default=120, ge=15, le=2880)
    # «Клиент молчит» — рабочих дней после предложения (§10: 3).
    silence_days: int = Field(default=3, ge=1, le=60)
    # «Договор клиента кончается» — задача за столько дней до конца срока (§8, #1514).
    agreement_notice_days: int = Field(default=30, ge=1, le=365)
    # План сверяется с «Подтверждено» (§8): `stay` — по ночам и дню мероприятия месяца,
    # `accepted` — по дню, когда клиент принял версию.
    plan_basis: Literal["stay", "accepted"] = "stay"
    # Сроки группы в днях до заезда (§6); None — не заданы, срок ставит менеджер.
    hold_days: int | None = Field(default=None, ge=0, le=365)
    prepayment_days: int | None = Field(default=None, ge=0, le=365)
    free_reduction_days: int | None = Field(default=None, ge=0, le=365)
    final_list_days: int = Field(default=3, ge=0, le=60)
    # Лист заезда группы (§6): службы-получатели — ключи служб отеля; пусто — «Отправить
    # службам» отвечает 008. Лист без «Принято» за столько часов до заезда — задача менеджеру.
    group_sheet_services: tuple[str, ...] = ()
    sheet_ack_hours: int = Field(default=48, ge=1, le=720)
    # Один бесплатный номер на столько платных (§5); None — строки нет.
    comp_rooms_per: int | None = Field(default=None, ge=2, le=100)
    # Цена группы (§5, §10): договорной тариф группе не подставляется, утверждает руководитель.
    group_uses_agreement_rate: bool = False
    group_price_needs_approval: bool = True
    lost_reasons: tuple[SalesListItem, ...] = DEFAULT_LOST_REASONS
    # Сегменты и источники клиентов — списки отеля (§3); пусто — поле у клиента не ставится.
    client_segments: tuple[SalesListItem, ...] = ()
    client_sources: tuple[SalesListItem, ...] = ()
    # Коммерческое предложение (spec 0106): бланк — без него PDF не собрать и версию не
    # отправить (ERR-SALES-034); срок действия — подсказка в днях; шаблон условий; «цены с НДС».
    letterhead: SalesLetterhead | None = None
    quote_valid_days: int = Field(default=7, ge=1, le=90)
    quote_terms: SalesQuoteTerms = Field(default_factory=SalesQuoteTerms)
    prices_include_vat: bool = True
    # Срок клиентов, контактов и переписки после последнего закрытого запроса (§9, §10: 3 года).
    client_retention_days: int = Field(default=1095, ge=365, le=3650)
    # Срок ленты запроса без сделки — отказ, истёк, передан (spec 0108 §5: 365 дней от закрытия).
    lost_retention_days: int = Field(default=365, ge=90, le=1095)
    # Дольше скольких дней отеля замещение не назначается (spec 0108 §4: 45).
    substitution_max_days: int = Field(default=45, ge=1, le=365)
    # «Похоже на уже учтённое поступление»: та же сумма из другого источника ± дней (spec 0107 §4).
    receipt_match_days: int = Field(default=5, ge=0, le=31)
    # Почта отдела (spec 0100 §3): общие ящики отделов; пусто — почта не читается и письмо
    # из карточки не отправить (ERR-SALES-008).
    mailboxes: tuple[SalesMailbox, ...] = ()
    # Молчание синхронизации ящика дольше — алерт команде и плашка в разделе (spec 0100 §3).
    mailbox_silence_minutes: int = Field(default=60, ge=15, le=1440)
    # Отчёт Opera для «Продаж» (наличие по категориям, блоки) не приходит дольше — алерт команде
    # (spec 0100 §2, ERR-SALES-080); отчёт, который ещё не приходил, — не молчание.
    pms_report_silence_minutes: int = Field(default=180, ge=30, le=2880)
    # Выручка по источникам приходит раз в сутки: свой порог молчания (36 часов).
    pms_production_silence_minutes: int = Field(default=2160, ge=60, le=10080)
    # Справочники Opera отеля (spec 0100 §2): категория — как отдел пишет её в расчёте; коды
    # состояния блока, при которых номера сняты с продажи («придержка»); сегменты и источники.
    pms_room_types: tuple[SalesPmsLabel, ...] = ()
    pms_hold_statuses: tuple[str, ...] = ()
    pms_segments: tuple[SalesPmsSegment, ...] = ()
    pms_sources: tuple[SalesPmsLabel, ...] = ()
    # Вложения переписки — дней после закрытия запроса (spec 0108 §5: 90).
    attachment_retention_days: int = Field(default=90, ge=30, le=1095)
    # «Входящие без запроса», не разобранные, — дней от получения (spec 0108 §5: 90).
    inbox_retention_days: int = Field(default=90, ge=30, le=365)
    # Новости города (spec 0100 §7): ленты RSS или Atom, которые выбрал отдел; пусто — вкладка
    # пишет, что ленты не подключены. Как часто спрашивать ленту и сколько новостей в день
    # отдавать модели: 40 — около четверти дневного бюджета назначения `sales`, остальное —
    # черновикам писем.
    news_sources: tuple[str, ...] = ()
    news_interval_hours: int = Field(default=4, ge=1, le=24)
    news_daily_items: int = Field(default=40, ge=0, le=300)

    @field_validator("lost_reasons", "client_segments", "client_sources")
    @classmethod
    def _list_keys_must_be_unique(cls, value: _Items) -> _Items:
        keys = [item.key for item in value]
        if len(set(keys)) != len(keys):
            raise ValueError("list keys must be unique")
        if len(keys) > _MAX_LIST_ITEMS:
            raise ValueError(f"at most {_MAX_LIST_ITEMS} items")
        return value

    @field_validator("lost_reasons")
    @classmethod
    def _lost_reasons_not_empty(cls, value: _Items) -> _Items:
        # Отказ без причины не записать (§4): пустой список закрыл бы «Отказ» совсем.
        if not value:
            raise ValueError("lost_reasons must not be empty")
        return value

    @field_validator("pms_room_types", "pms_segments", "pms_sources")
    @classmethod
    def _pms_codes_unique(cls, value: tuple[SalesPmsLabel, ...]) -> tuple[SalesPmsLabel, ...]:
        codes = [item.code.casefold() for item in value]
        if len(set(codes)) != len(codes) or len(codes) > _MAX_PMS_CODES:
            raise ValueError(f"Opera codes must be unique, at most {_MAX_PMS_CODES}")
        return value

    @field_validator("pms_hold_statuses")
    @classmethod
    def _hold_statuses_are_codes(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        codes = tuple(code.strip() for code in value)
        if len(codes) > _MAX_PMS_CODES or not all(1 <= len(code) <= 20 for code in codes):
            raise ValueError("pms_hold_statuses must be Opera codes of 1..20 characters")
        return codes

    @field_validator("mailboxes")
    @classmethod
    def _mailboxes_unique(cls, value: tuple[SalesMailbox, ...]) -> tuple[SalesMailbox, ...]:
        if len({box.address for box in value}) != len(value):
            raise ValueError("mailbox addresses must be unique")
        return value

    @field_validator("news_sources")
    @classmethod
    def _news_sources_are_feeds(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        sources = tuple(normalize_source(source) for source in value)
        if len(set(sources)) != len(sources) or len(sources) > _MAX_NEWS_SOURCES:
            raise ValueError(f"news_sources must be unique, at most {_MAX_NEWS_SOURCES}")
        return sources

    @field_validator("group_sheet_services")
    @classmethod
    def _services_are_keys(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value) or len(value) > _MAX_LIST_ITEMS:
            raise ValueError(f"group_sheet_services must be unique, at most {_MAX_LIST_ITEMS}")
        if not all(CATEGORY_KEY_PATTERN.fullmatch(key) for key in value):
            raise ValueError("group_sheet_services must be service keys")
        return value

    @field_validator("group_manager_ids")
    @classmethod
    def _managers_unique(cls, value: tuple[uuid.UUID, ...]) -> tuple[uuid.UUID, ...]:
        if len(set(value)) != len(value):
            raise ValueError("group_manager_ids must be unique")
        return value

    def mailbox_of(self, department: SalesDepartment) -> SalesMailbox | None:
        """Первый ящик отдела — от него уходит письмо из карточки."""
        return next((box for box in self.mailboxes if box.department is department), None)

    def lost_reason_label(self, key: str) -> str | None:
        label = next((item.label for item in self.lost_reasons if item.key == key), None)
        return label or _SYSTEM_LOST_REASONS.get(key)
