"""Конфигурация тенанта (Task 0011, FOUNDATION §6, ADR-003).

CANONICAL: канон конфигурации тенанта — различия отелей живут здесь как
данные, а не как ветки кода (P-11).

- Хранение — JSONB-колонка `tenants.config`; `NULL` = тенант создан, но
  онбординг не завершён. Форму задаёт Pydantic-схема `TenantConfig` (P-7),
  в корне — `schema_version` (§6).
- Чтение и запись — только через `load_tenant_config` / `store_tenant_config`
  (P-12): это единственный путь, на котором конфиг гарантированно проходит
  схему. Прямая работа с колонкой разрешена только внутри модуля `platform`.
- Эволюция схемы (§6): новое НЕобязательное поле со значением по умолчанию
  не повышает `schema_version`; несовместимое изменение — повышение версии +
  скрипт миграции конфигов всех тенантов с той же дисциплиной, что Alembic
  для БД. Первый такой скрипт появится вместе с первым несовместимым
  изменением.
- Строгость к именам полей — на записи, а не на чтении (#387). Новое поле пишет
  новый образ, и после отката образа старый код находит в БД поле, которого не
  знает. Чтение его пропускает (WARNING `tenant_config_unknown_fields_ignored`),
  запись сохраняет незнакомые поля верхнего уровня — иначе откат с одной правкой
  в кабинете стёр бы настройку нового образа. Опечатку ловит запись: каждый
  путь записи строит `TenantConfig`, а у схемы `extra="forbid"`.

Не путать с `shared/config.py`: там — настройки ОКРУЖЕНИЯ процесса
(переменные окружения, одни на инсталляцию), здесь — настройки ТЕНАНТА
(строка в БД, у каждого отеля свои).

Отображаемое имя отеля живёт в `tenants.name` (единственный источник),
в конфиг оно не дублируется.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Sequence
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Annotated, Any, Final, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_core import ErrorDetails
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.platform import config_cache
from hospitality.platform.config_values import CATEGORY_KEY_PATTERN
from hospitality.platform.config_values import (
    LOCALIZED_TEXT_LANGUAGES as LOCALIZED_TEXT_LANGUAGES,
)
from hospitality.platform.config_values import (
    MAX_LOCALIZED_TEXT_LENGTH as MAX_LOCALIZED_TEXT_LENGTH,
)
from hospitality.platform.config_values import LocalizedText as LocalizedText
from hospitality.platform.guest_chat_look import GuestChatLook
from hospitality.platform.hotel_rooms import HotelRoom, ensure_valid_hotel_rooms
from hospitality.platform.memo_config import (
    DEFAULT_MEMO_DIGEST_LOCAL_TIME,
    DEFAULT_MEMO_RETENTION_DAYS,
    DEFAULT_MEMO_TEMPLATES,
    MAX_MEMO_RETENTION_DAYS,
    MIN_MEMO_RETENTION_DAYS,
    MemoTemplate,
    ensure_valid_holidays,
    ensure_valid_memo_templates,
)
from hospitality.platform.memo_deposit_config import DepositRefundTemplate
from hospitality.platform.models import Tenant
from hospitality.platform.service_quotas import ServiceQuota, ensure_unique_quota_keys
from hospitality.platform.showroom_config import ShowroomConfig
from hospitality.platform.table_booking_config import TableBookingConfig
from hospitality.shared.db import utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

# Версия структуры конфига (§6). Повышается только при несовместимом
# изменении схемы — вместе со скриптом миграции конфигов всех тенантов.
TENANT_CONFIG_SCHEMA_VERSION: Final = 1

# Коды каталога ошибок (docs/runbooks/errors.md, R-8).
TENANT_NOT_FOUND_ERROR_CODE = "ERR-PLATFORM-004"
TENANT_NOT_CONFIGURED_ERROR_CODE = "ERR-PLATFORM-005"
TENANT_CONFIG_INVALID_ERROR_CODE = "ERR-PLATFORM-006"

# Границы срока напоминания о невзятой заявке (spec 0028): минута — нижний
# осмысленный предел (0 означал бы «мгновенно», то есть шум вместо сигнала),
# неделя — верхний (всё, что больше, — опечатка, а не настройка отеля).
_MIN_REMINDER_MINUTES: Final = 1
_MAX_REMINDER_MINUTES: Final = 7 * 24 * 60

# Платформенный срок напоминания по умолчанию (spec 0028): отель, который
# ничего не настроил, обязан получать защиту — сегодняшняя тишина и есть
# дефект, ради которого заведена issue #57. Выключение — явный `null`.
DEFAULT_REQUEST_REMINDER_MINUTES: Final = 30

# С какого напоминания гостя заявка поднимается к ресепшену и менеджеру
# (spec 0070 §6): со второго — первое бывает простым вопросом «как там?».
DEFAULT_GUEST_REMINDER_RAISE_AFTER: Final = 2
MAX_GUEST_REMINDER_RAISE_AFTER: Final = 10

# Запас автовыезда после расчётного часа по умолчанию (spec 0043 §2.1): к 14:00,
# обычному часу заезда, комната свободна для следующего гостя. Чат гостя гаснет
# ещё в расчётный час (ADR-008 Q8), поэтому длинный запас гостю ничего не даёт.
DEFAULT_STAY_AUTO_CHECKOUT_GRACE_HOURS: Final = 2
# Пределы запаса: трое суток — верхний (больше — опечатка, а не настройка отеля).
_MIN_STAY_AUTO_CHECKOUT_GRACE_HOURS: Final = 1
_MAX_STAY_AUTO_CHECKOUT_GRACE_HOURS: Final = 72

# Расчётный час по умолчанию, локальное время отеля (spec 0058 §3): кабинет, CLI
# `tools/checkin` и сверка с PMS ставят срок Stay на этот час дня выезда.
DEFAULT_STAY_CHECKOUT_HOUR: Final = 12
# Интервал выгрузки снимка PMS, минуты (spec 0058 §2.6): умолчание и пределы.
DEFAULT_PMS_SNAPSHOT_INTERVAL_MINUTES: Final = 5
_MIN_PMS_SNAPSHOT_INTERVAL_MINUTES: Final = 3
_MAX_PMS_SNAPSHOT_INTERVAL_MINUTES: Final = 10
# Экзамен «Наставника» (spec 0048 §12): вопросов в попытке и порог сдачи, %. Умолчание —
# просьба пилотного отеля 03.11 (10 вопросов, порог 70 %); предел вопросов — длина
# одной сдачи на смене, не бюджет: вопрос и проверка — доли цента (spec 0048 §8).
DEFAULT_MENTOR_EXAM_QUESTION_COUNT: Final = 10
_MAX_MENTOR_EXAM_QUESTION_COUNT: Final = 50
DEFAULT_MENTOR_EXAM_PASS_PERCENT: Final = 70

PmsSource = Literal["manual", "opera_report"]

# Время утренней рассылки сводки дня по умолчанию (spec 0035 §8, решение
# основателя от 21.08.2026): 09:00 по часовому поясу отеля — менеджер читает её
# в начале смены. Переставляется полем конфига, без кода.
DEFAULT_DAILY_SUMMARY_LOCAL_TIME: Final = "09:00"

# Формат `daily_summary_local_time`: строго "HH:MM" 24-часовые. Паттерн, а не
# разбор в валидаторе: он же документирует формат в схеме конфига.
_DAILY_SUMMARY_TIME_PATTERN: Final = r"^([01][0-9]|2[0-3]):[0-5][0-9]$"

# Ключ раздела кабинета (spec 0087): `handover`, `model_3d_link`.
_SECTION_KEY_PATTERN: Final = re.compile(r"[a-z][a-z0-9_]{0,39}")

# Предел длины подсказки категории (issue #123): подсказка уходит в описание
# инструмента КАЖДЫМ ходом диалога, то есть оплачивается токенами постоянно.
# Это короткий список типовых предметов, а не должностная инструкция службы.
MAX_CATEGORY_HINT_LENGTH: Final = 300

# Пределы справочника отеля (spec 0036 §3). Живут в СХЕМЕ, а не на странице
# кабинета: конфиг правит и `psql`, и онбординг, а предел, живущий в форме,
# защищает только форму. Числа — не вкус, а бюджет промпта (§4): справочник
# уходит в системный промпт КАЖДОГО хода, и 3000 знаков ≈ 1500 токенов ≈
# $0,0045 за ход, то есть почти удвоение цены хода до включения кэша (#138).
MAX_HOTEL_FACTS: Final = 30
MAX_HOTEL_FACT_TOPIC_LENGTH: Final = 40
MAX_HOTEL_FACT_ANSWER_LENGTH: Final = 300
MAX_HOTEL_FACTS_TOTAL_CHARS: Final = 3000

# Разрыв строки в теме или ответе факта (#341) — всё, чем режет текст
# `str.splitlines`: модель видит перенос не только в `\n` и `\r`, но и в U+2028.
# Одно определение на схему (схлопывает) и страницу кабинета (отказывает, §8.1).
HOTEL_FACT_LINE_BREAK: Final = re.compile(r"[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]+")

# Потолок сервисного сбора room service, % (spec 0038 §3): больше — опечатка.
MAX_ROOM_SERVICE_CHARGE_PERCENT: Final = 30


class HotelProfile(BaseModel):
    """Профиль отеля — описательная часть конфигурации (§6).

    Phase 0 — минимум для демо-тенанта; адрес, контакты и прочее добавляются
    необязательными полями по мере надобности (см. «эволюция схемы» выше).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    city: str = Field(min_length=1, max_length=100)
    # ISO 3166-1 alpha-2: "KZ", а не "Казахстан" — коды не требуют перевода.
    country_code: str = Field(pattern=r"^[A-Z]{2}$")


class ActExecutor(BaseModel):
    """Исполнитель в черновике АВР — юрлицо отеля (spec 0086 Р-4).

    Поля формы Р-1: «полное наименование, адрес, данные о средствах связи» и
    ИИН/БИН. Источник — файл профиля отеля при онбординге.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=300)
    bin_iin: str = Field(pattern=r"^[0-9]{12}$")
    address: str = Field(min_length=1, max_length=300)
    contact: str = Field(default="", max_length=100)


class ConciergeCity(BaseModel):
    """Город отеля для погоды консьержа (spec 0084 Р-4): имя в блоке хода и точка прогноза.

    Координаты — центр города или сам отель; адаптер округлит их до 4 знаков.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=100)
    latitude: float = Field(ge=-90, le=90, allow_inf_nan=False)
    longitude: float = Field(ge=-180, le=180, allow_inf_nan=False)


# Виды уведомлений гостю, у которых в WhatsApp бывает шаблон (spec 0097 §4.3). Те же
# значения, что `channels/common/guest_push.GuestNoticeKind`: ядро не импортирует
# каналы (R-5), совпадение сверяет тест канала.
WHATSAPP_TEMPLATE_KINDS: Final = frozenset(
    {"request_done", "request_done_partial", "request_cancelled", "request_reopened"}
)


class WhatsAppTemplate(BaseModel):
    """Одобренный Meta шаблон уведомления гостю, молчащему больше суток (spec 0097 §4.3).

    `languages` — коды языков, на которых шаблон одобрен (`ru`, `kk`, `en`, `en_US`);
    первый — запасной, когда языка гостя среди них нет. Параметр `{{1}}` — суть заявки.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(pattern=r"^[a-z0-9_]{1,512}$")
    languages: tuple[Annotated[str, Field(pattern=r"^[a-z]{2,3}(_[A-Z]{2})?$")], ...] = Field(
        min_length=1
    )


class DataOwner(BaseModel):
    """Собственник базы данных гостей — юрлицо отеля (spec 0029 §11).

    Наименование и БИН/ИИН собственника — обязательная часть согласия гостя
    (Закон РК № 94-V, ст. 8 п. 4 пп. 1): страница политики отеля подставляет их
    в §1. Значение ПУБЛИКУЕТСЯ на странице без входа. Источник — файл профиля
    отеля при онбординге.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=300)
    bin_iin: str = Field(pattern=r"^[0-9]{12}$")


class HotelFact(BaseModel):
    """Факт об отеле — одна строка справочника (spec 0036 §3, GLOSSARY).

    НЕ `KnowledgeBase`: то — версионируемые документы для RAG, это — одна
    строка ответа, написанная самим отелем и уходящая в промпт как есть (§4).
    Идентичность факта — его `topic` (уникальность — в `TenantConfig` ниже);
    отдельного `id` нет намеренно: конфиг обязан читаться глазами того, кто
    открыл строку в `psql`.

    `valid_until` — только у временных фактов («бассейн закрыт до 15.08»).
    Дата в ПРОШЛОМ здесь не отвергается, и это не упущение: просроченный факт
    остаётся в конфиге (молча стирать написанное отелем нельзя), а схема,
    отвергающая прошлое, перестала бы пропускать такой конфиг — бот отеля
    замолчал бы с ERR-PLATFORM-006 на следующий день после срока. Опечатку в
    годе ловит страница кабинета в момент сохранения (§7, §8.1).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    topic: str = Field(min_length=1, max_length=MAX_HOTEL_FACT_TOPIC_LENGTH)
    answer: str = Field(min_length=1, max_length=MAX_HOTEL_FACT_ANSWER_LENGTH)
    valid_until: date | None = None

    @field_validator("topic", "answer")
    @classmethod
    def _one_line(cls, value: str) -> str:
        # Факт — ровно одна строка блока «Hotel facts» (§4, #341): вторая строка
        # ответа встала бы в промпт самостоятельным текстом — `- …` модель читает
        # как ещё один факт, `# …` как заголовок системного промпта. Схлопывается,
        # а не отвергается, по той же причине, что и дата в прошлом выше: форма
        # кабинета до #341 переносы принимала, и отказ схемы сделал бы такой конфиг
        # нечитаемым (ERR-PLATFORM-006) — бот отеля замолчал бы целиком. Менеджеру
        # перенос отказывает страница своей надписью (§8.1). Пробел не удлиняет
        # текст: пределы знаков, уже пройденные фактом, замена не нарушит.
        return HOTEL_FACT_LINE_BREAK.sub(" ", value)

    @field_validator("topic")
    @classmethod
    def _topic_must_be_a_heading(cls, value: str) -> str:
        # Пробельная тема прошла бы `min_length`, но идентичностью факта быть не
        # может: два таких факта неразличимы ни в справочнике, ни в промпте.
        if not value.strip():
            raise ValueError("empty hotel fact topic")
        # «/» — не про URL (тема едет телом запроса, §7), а про жанр: тема —
        # заголовок в одно-два слова, «Обмен валюты / банкомат» пишется как
        # «Обмен валюты и банкомат».
        if "/" in value:
            raise ValueError(f"hotel fact topic must not contain '/': {value!r}")
        return value

    @field_validator("answer")
    @classmethod
    def _answer_must_not_be_blank(cls, value: str) -> str:
        # «Ответа у темы нет» выражают отсутствием факта, а не пустой строкой:
        # иначе в промпте появится тема с пустым ответом, и модель прочтёт её
        # как «про это в отеле ничего нет» (канон полей конфига, см. чаты служб).
        if not value.strip():
            raise ValueError("empty hotel fact answer")
        return value


def hotel_facts_total_chars(facts: Sequence[HotelFact]) -> int:
    """Занятый бюджет справочника в знаках (spec 0036 §3, §8.1).

    Единственное место арифметики (P-12): тем же числом меряет предел схема
    ниже и показывает счётчик на странице кабинета («Занято 1 240 из 3 000
    знаков»). Считаются тема и ответ — ровно то, что уходит в промпт строкой.
    """
    return sum(len(fact.topic) + len(fact.answer) for fact in facts)


# Каталоги room service (spec 0038 Р-1): ресторан и магазин отеля. Те же
# значения — `Catalog` модуля `room_service` (kernel его не импортирует, R-5;
# расхождение ловит тест модуля).
RoomServiceCatalogKey = Literal["restaurant", "shop"]


class RoomServiceCatalogConfig(BaseModel):
    """Каталог room service у отеля (spec 0038 Р-10): служба, сбор, заметка о доставке.

    Сбор — условие договора с отелем, а не строка меню: его задаёт оператор в
    файле профиля, а не служба в кабинете. Служба — ключ категории заявок: в неё
    уходит заказ (PR 5); что такая категория у отеля есть, проверяет онбординг.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    category_key: str = Field(pattern=CATEGORY_KEY_PATTERN.pattern, max_length=63)
    service_charge_percent: Decimal = Field(
        ge=0, le=MAX_ROOM_SERVICE_CHARGE_PERCENT, decimal_places=2
    )
    # «Готовим после оплаты, 30–40 мин» — под вкладкой каталога у гостя.
    delivery_note: LocalizedText | None = None


class RoomServiceConfig(BaseModel):
    """Room service отеля (spec 0038 Р-10): флаг, валюта, языки, каталоги.

    `enabled=False` — маршрутов гостя нет (404), кнопки в чате и пункта меню
    кабинета нет. «Принимаем заказы» сюда не входит: это строка БД модуля на
    каталог, её переключают службы каждый вечер.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = False
    currency: Literal["KZT"] = "KZT"
    # Языки страницы гостя и полей панели; `en` обязателен и первый (Р-6).
    languages: tuple[str, ...] = LOCALIZED_TEXT_LANGUAGES
    catalogs: dict[RoomServiceCatalogKey, RoomServiceCatalogConfig]

    @field_validator("languages")
    @classmethod
    def _languages_must_start_with_english(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value or value[0] != "en":
            raise ValueError(f"room service languages must start with 'en': {value!r}")
        unknown = [language for language in value if language not in LOCALIZED_TEXT_LANGUAGES]
        if unknown:
            raise ValueError(f"unsupported room service languages: {unknown!r}")
        if len(set(value)) != len(value):
            raise ValueError(f"duplicate room service languages: {value!r}")
        return value


class TenantConfig(BaseModel):
    """Схема конфигурации тенанта (§6): schema_version, профиль, пояс, язык.

    `extra="forbid"`: опечатка в имени поля — ошибка валидации, а не молча
    проигнорированная настройка. Это строгость записи: чтение из БД незнакомые
    поля пропускает (`_parse_config`, #387). `frozen=True`: конфиг — значение;
    менять — через `store_tenant_config` целиком.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = TENANT_CONFIG_SCHEMA_VERSION
    profile: HotelProfile
    # IANA-имя ("Asia/Almaty"): канон времени §9 — в БД UTC, локальное время
    # отеля вычисляется из этого пояса (свойство `tzinfo`).
    timezone: str
    # ISO 639-1 ("ru", "kk", "en"): язык ответов гостю по умолчанию.
    default_language: str = Field(pattern=r"^[a-z]{2}$")
    # Маршрутизация уведомлений по службам (spec 0026, issue #80):
    # `key` категории заявок → внешний id staff-чата канала уведомлений
    # (Phase 0 — Telegram `chat.id` строкой, как `Conversation.external_id`).
    # Пусто = всё в дефолтный чат инсталляции (`TELEGRAM_STAFF_CHAT_ID`) —
    # поведение до этой спеки. Поле аддитивное → `schema_version` остаётся 1 (§6).
    # `frozen=True` защищает поля модели, а не содержимое словаря; подмены
    # между чтениями это не даёт: `load_tenant_config` каждый раз валидирует
    # конфиг из JSONB (или его копии в кэше, #168) заново, то есть отдаёт новый словарь.
    staff_chats_by_category: dict[str, str] = Field(default_factory=dict)
    # Телефон ресепшена для статического auth-only ответа веб-чата (spec 0027
    # §3.1, ADR-008 Q7): показывается неавторизованному/выехавшему гостю.
    # Необязательное поле со значением по умолчанию → schema_version остаётся 1
    # (§6). Формат свободный (показывается как есть): «+7 727 …», добавочный и
    # т.п. — kernel не валидирует телефонные форматы мира.
    reception_phone: str | None = Field(default=None, max_length=32)
    # Что набрать на телефоне в номере, чтобы попасть на ресепшен («0»), — для
    # текста ЧП-перехвата (spec 0034 §3, #382). У каждого отеля своё, поэтому
    # в конфиге, а не в тексте (NG-7). Только цифры: строка встаёт в фразу
    # «наберите {…} с телефона в номере». Необязательное → schema_version 1 (§6).
    reception_room_dial: str | None = Field(default=None, pattern=r"^[0-9]{1,6}$")
    # Юрлицо отеля — собственник базы данных гостей (spec 0029 §11): страница
    # политики отеля называет его в §1. `None` — абзаца нет, и согласие гостя по
    # составу неполно (ст. 8 п. 4 пп. 1 Закона № 94-V). Источник — файл профиля;
    # нет ключа — прежнее значение. Аддитивно → версия 1 (§6).
    data_owner: DataOwner | None = None
    # Служба, в которой эскалация («гостю нужен человек»: ЧП, ИИ не ответил,
    # бот не смог оформить) заводит заявку (spec 0039 §2.3, #292). Одна на все
    # причины: «позовите человека» у отеля принимает одна служба. `None` —
    # только эскалация, без заявки: законно лишь при `escalation_telegram_only`
    # (#786). Ключ, а не id: тот же ключ, что у чатов служб.
    # Необязательное → schema_version 1 (§6).
    escalation_category_key: str | None = Field(
        default=None, pattern=CATEGORY_KEY_PATTERN.pattern, max_length=63
    )
    # Отель выбрал явно «эскалации — только в Telegram, без заявки» (spec 0039
    # §2.3, #786). `None` у ключа без этого выбора — дыра: кабинет показывает её
    # менеджеру плашкой, а онбординг такой конфиг не пишет. При заданном ключе
    # не действует. Пишет только онбординг (`--escalation-telegram-only`).
    escalation_telegram_only: bool = False
    # Срок, после которого невзятая заявка подсвечивается напоминанием в чат
    # службы (spec 0028, issue #57). Минуты, а не часы: одним полем выражаются
    # и «15 минут» для прорыва трубы, и «4 часа» для смены белья. `None` —
    # напоминания у этого отеля выключены. Пер-категорийный словарь ниже
    # переопределяет базовый срок для своих категорий (уборка ≠ прорыв трубы).
    # Оба поля необязательные → `schema_version` остаётся 1 (§6).
    request_reminder_after_minutes: int | None = Field(
        default=DEFAULT_REQUEST_REMINDER_MINUTES,
        ge=_MIN_REMINDER_MINUTES,
        le=_MAX_REMINDER_MINUTES,
    )
    request_reminder_minutes_by_category: dict[str, int] = Field(default_factory=dict)
    # Срок, после которого ВЗЯТАЯ и не закрытая заявка зовёт службу ещё раз
    # (spec 0028 §8, issue #120): отсчёт от взятия в работу. Та же пара полей
    # и те же границы, что у невзятой, но по умолчанию выключено (решение
    # основателя 27.07): долгая работа бывает нормой — починка кондиционера
    # идёт часами. Пишет только `tools/request_reminders --stalled`.
    request_stalled_after_minutes: int | None = Field(
        default=None, ge=_MIN_REMINDER_MINUTES, le=_MAX_REMINDER_MINUTES
    )
    request_stalled_minutes_by_category: dict[str, int] = Field(default_factory=dict)
    # С какого напоминания гостя о заявке она поднимается к ресепшену и менеджеру
    # (spec 0070 §6); просроченная — с первого. `None` — подъёма нет, счёт и метка
    # на карточке остаются. Пишет только `tools/request_reminders --guest-raise-after`.
    # Аддитивно → `schema_version` остаётся 1 (§6).
    guest_reminder_raise_after: int | None = Field(
        default=DEFAULT_GUEST_REMINDER_RAISE_AFTER, ge=1, le=MAX_GUEST_REMINDER_RAISE_AFTER
    )
    # Типовые предметы службы: `key` категории → короткий список («кофе в
    # пакетиках, чайник, вода, полотенца»). Уходит в описание enum'а
    # `create_service_request` (issue #123, живой случай 31.07: «2 пачки кофе»).
    # Зачем данные тенанта, а не колонка `request_categories`: адрес доставки
    # определяет не предмет, а его вид — кофе в пакетиках выдаёт housekeeping,
    # сваренный F&B, — и этот раздел у каждого отеля свой. Здесь же лежат
    # остальные пер-категорийные настройки тенанта (чаты, сроки) — одно место
    # правки (P-12), без миграции и без доменного смысла: подсказку читает
    # только AI-слой, домен о ней не знает. Один и тот же предмет НАМЕРЕННО
    # называется у двух служб: так модель видит неоднозначность сама и по
    # канону промпта спрашивает гостя, вместо того чтобы угадывать.
    # Поле аддитивное → `schema_version` остаётся 1 (§6).
    category_hints: dict[str, str] = Field(default_factory=dict)
    # Утреннее сообщение со сводкой дня (spec 0035 §8, issue #301): чат, куда
    # оно уходит, и локальное время рассылки. Оба поля необязательные со
    # значением по умолчанию → `schema_version` остаётся 1 (§6).
    # `None` = сводка этому отелю не уходит (страница кабинета при этом
    # работает). Пустая строка запрещена валидатором ниже — тем же правилом,
    # что у чатов служб: «выключено» выражают отсутствием значения, иначе
    # настройка выглядит заданной, а сообщение молча уходит в никуда.
    daily_summary_chat_id: str | None = Field(default=None, max_length=64)
    # "HH:MM" по поясу отеля. Строкой, а не `datetime.time`: конфиг лежит в
    # JSONB, и время в нём обязано читаться глазами того, кто открыл строку в
    # psql. Разбор в `time` — один раз, свойством `daily_summary_at`.
    daily_summary_local_time: str = Field(
        default=DEFAULT_DAILY_SUMMARY_LOCAL_TIME, pattern=_DAILY_SUMMARY_TIME_PATTERN
    )
    # Справочник отеля (spec 0036 §3, issue #211): «тема → ответ гостю», у
    # временных фактов — срок действия. Уходит блоком в системный промпт
    # каждого хода (§4), поэтому пределы выше — бюджетные, а не вкусовые.
    # СПИСОК, а не словарь «тема → ответ»: JSONB нормализует объекты и
    # переупорядочивает их ключи, а порядок здесь значим дважды — его
    # расставляет менеджер, и байт-в-байт одинаковый префикс промпта есть
    # условие окупаемости кэша (#138). Поле аддитивное → `schema_version`
    # остаётся 1 (§6): отель, который ничего не заполнил, ведёт себя как до
    # этой спеки — блока в промпте просто нет.
    hotel_facts: list[HotelFact] = Field(default_factory=list)
    # Справочник города в системном промпте гостя (spec 0085 §5, #952): `false` —
    # блока нет, промпт прежний байт в байт. Какой город — решает `profile`
    # (справочник для его города есть не всегда — тогда блока нет и при `true`).
    # Черновик: включают руками; на staging — сид под `STAGING_ALL_FEATURES`, на
    # копии отеля — по слову основателя. В профиле отеля поля нет — онбординг
    # переносит прежнее значение (класс #177). Аддитивно → версия 1 (§6).
    city_guide_enabled: bool = False
    # Автовыезд по сроку (spec 0043 §2.1, issue #225): Stay в `checked_in`
    # закрывается сам, когда с `check_out_at` (расчётный час уже внутри) прошло
    # столько часов. `None` — выключен (отель с выгрузкой из PMS, #122).
    # Источник — файл профиля отеля, как сроки напоминаний. Поле аддитивное →
    # `schema_version` остаётся 1 (§6).
    stay_auto_checkout_grace_hours: int | None = Field(
        default=DEFAULT_STAY_AUTO_CHECKOUT_GRACE_HOURS,
        ge=_MIN_STAY_AUTO_CHECKOUT_GRACE_HOURS,
        le=_MAX_STAY_AUTO_CHECKOUT_GRACE_HOURS,
    )
    # Room service — еда и магазин в номер (spec 0038 Р-10, #418). Источник —
    # файл профиля отеля: сбор — условие договора, числа пилота в репозиторий
    # не пишутся. `None` — у отеля room service не настроен. Поле аддитивное →
    # `schema_version` остаётся 1 (§6).
    room_service: RoomServiceConfig | None = None
    # Раздел кабинета «Наставник» (spec 0048 §2): `false` — пункта меню нет,
    # маршруты отвечают 404. Включают его руками у отеля, где кодекс загружен и
    # на деплойменте задана модель наставника (`LLM_MODEL_MENTOR`, ADR-024). В
    # профиле отеля его нет — онбординг переносит прежнее значение (класс #177).
    # Поле аддитивное → `schema_version` остаётся 1 (§6).
    mentor_enabled: bool = False
    # Экзамен «Наставника» (spec 0048 §12): вопросов в попытке и порог сдачи, %.
    # В профиле отеля их нет — онбординг переносит прежние значения (класс #177).
    # Поля аддитивные → `schema_version` остаётся 1 (§6).
    mentor_exam_question_count: int = Field(
        default=DEFAULT_MENTOR_EXAM_QUESTION_COUNT, ge=1, le=_MAX_MENTOR_EXAM_QUESTION_COUNT
    )
    mentor_exam_pass_percent: int = Field(default=DEFAULT_MENTOR_EXAM_PASS_PERCENT, ge=1, le=100)
    # Раздел кабинета «Предложить идею» (spec 0071 §2): `false` — пункта меню нет,
    # маршруты отвечают 404. Независим от `mentor_enabled` — кодекс не нужен.
    # Включают руками по подписанному допсоглашению и уведомлению сотрудников (§10) на
    # деплойменте с моделью `LLM_MODEL_IDEAS`. В профиле отеля его нет — онбординг
    # переносит прежнее значение (класс #177). Поле аддитивное → `schema_version` 1.
    ideas_enabled: bool = False
    # Гость оценивает выполненную заявку в веб-чате (spec 0076 §4.4): `false` —
    # виджета нет, маршруты отвечают 404 ERR-FEEDBACK-001. Палец вниз заводит
    # карточку в службе эскалаций — без неё «передадим сотрудникам» гостю было бы
    # неправдой, поэтому включить без `escalation_category_key` нельзя (валидатор
    # ниже). Включают руками по слову основателя (§7); в профиле отеля поля нет —
    # онбординг переносит прежнее значение (класс #177). Аддитивно → версия 1.
    guest_feedback_enabled: bool = False
    # Раздел кабинета «Служебные записки» (spec 0077 §2, #936): `false` — пункта меню нет.
    # Включают руками по подписанному допсоглашению, приказу и листам ознакомления (§10). Шаблоны,
    # срок хранения и праздники (§6–§8) — `memo_config.py`. В профиле отеля их нет —
    # онбординг переносит все четыре поля (класс #177). Аддитивно → версия 1.
    memos_enabled: bool = False
    memo_templates: tuple[MemoTemplate, ...] = DEFAULT_MEMO_TEMPLATES
    memo_retention_days: int = Field(
        default=DEFAULT_MEMO_RETENTION_DAYS, ge=MIN_MEMO_RETENTION_DAYS, le=MAX_MEMO_RETENTION_DAYS
    )
    holidays: tuple[date, ...] = ()
    # «На ознакомление» в служебных записках (spec 0077 §13.7, #1371): `false` — блока в
    # черновике нет и модуль ознакомляемых не принимает; выданные записки отмечаются и при
    # выключенном. Включают руками после подписанной строки Перечня. В профиле отеля поля
    # нет — онбординг переносит прежнее значение (класс #177). Аддитивно → версия 1.
    memo_acknowledgements_enabled: bool = False
    # Утреннее уведомление «Вас ждут N записок» (§14.3, #1381): "HH:MM" по поясу отеля, в рабочие
    # дни (пн–пт минус `holidays`). Онбординг переносит (класс #177). Аддитивно → версия 1.
    memo_digest_local_time: str = Field(
        default=DEFAULT_MEMO_DIGEST_LOCAL_TIME, pattern=_DAILY_SUMMARY_TIME_PATTERN
    )
    # Приём вложений к служебным запискам (spec 0077 §5.2, #1369): `false` — в черновике нет
    # «Прикрепить файл», прикрепление отвечает как выключенный раздел. Держит только приём:
    # приложенные файлы видны, проверяются и уходят в архив и при снятом флаге. Включают
    # руками по слову основателя после подписанной строки 4 Перечня в новой редакции —
    # отдельно от `memos_enabled`. В профиле отеля поля нет — онбординг переносит прежнее
    # значение (класс #177). Аддитивно → версия 1.
    memo_attachments_enabled: bool = False
    # Архив записок по допсоглашению № 1 (spec 0088 §3, §3.1, #1396): «Выгрузка» за период
    # с отбором и до пяти хранителей вместо двух. `false` — выгрузки нет, предел — два. Включают
    # руками по слову основателя после подписанной новой редакции строки 4 Перечня. В профиле
    # отеля поля нет — онбординг переносит прежнее значение (класс #177). Аддитивно → версия 1.
    memo_archive_selection_enabled: bool = False
    # Шаблон «Возврат депозита за банкет» (spec 0095 §3, #1397): флаг и настройка — правила
    # удержания и люди на шагах (`memo_deposit_config.py`). Шаблон есть в черновике, когда флаг
    # включён, настройка задана и в ней есть хотя бы одно правило. Включают руками по слову
    # основателя после подписанной новой редакции положения и строки 4 Перечня. В профиле
    # отеля полей нет — онбординг переносит оба (класс #177). Аддитивно → версия 1.
    memo_deposit_refund_enabled: bool = False
    memo_deposit_refund: DepositRefundTemplate | None = None
    # Логотип печатных бумаг отеля (spec 0077 §5.1): строка `uploaded_files` назначения
    # `document_logo`, грузит менеджер; `None` — нет. Гостю не виден — знак чата живёт в
    # `guest_chat_look`. Онбординг переносит (класс #177). Аддитивно → версия 1.
    document_logo_file_id: uuid.UUID | None = None
    # «Помощник» кабинета персонала (spec 0094 §2): `false` — кнопки нет, вопрос отвечает 404.
    # Ставит суперадмин на «Разделах отеля» (раздел включает Исполнитель по договору); в
    # профиле отеля поля нет — онбординг переносит (класс #177). Аддитивно → версия 1.
    staff_help_enabled: bool = False
    # Кнопка «Оформить» в черновике записки (spec 0077 §7, spec 0094 §2): `true` — кнопка там,
    # где задана модель `LLM_MODEL_MEMOS`, как до переключателя, и выкат её не выключает.
    # Ставит суперадмин на «Разделах отеля»; онбординг переносит (класс #177). Аддитивно → 1.
    memo_format_enabled: bool = True
    # Набор разделов кабинета (spec 0087, #1215): ключи разделов, которые отель показывает;
    # `None` — все. Правила — `cabinet_sections.py`, здесь только форма ключа: незнакомый
    # ключ чтение не роняет (#387). Пишет `tools/cabinet_sections`; в профиле отеля поля
    # нет — онбординг переносит прежнее значение (класс #177). Аддитивно → версия 1 (§6).
    cabinet_sections: tuple[str, ...] | None = None

    @field_validator("cabinet_sections")
    @classmethod
    def _cabinet_sections_must_be_keys(
        cls, value: tuple[str, ...] | None
    ) -> tuple[str, ...] | None:
        for key in value or ():
            if not _SECTION_KEY_PATTERN.fullmatch(key):
                raise ValueError(f"not a cabinet section key: {key!r}")
        return value

    @field_validator("memo_templates")
    @classmethod
    def _memo_templates_must_be_valid(
        cls, value: tuple[MemoTemplate, ...]
    ) -> tuple[MemoTemplate, ...]:
        return ensure_valid_memo_templates(value)

    @field_validator("holidays")
    @classmethod
    def _holidays_must_be_valid(cls, value: tuple[date, ...]) -> tuple[date, ...]:
        return ensure_valid_holidays(value)

    # Квоты бесплатного (spec 0056 §3, #124): норма на гостя в день и платное
    # сверх. Источник — файл профиля отеля; норма и цена пилота — только в
    # `*.local`. Пусто — квот нет, заявки как до spec 0056. Поле аддитивное →
    # `schema_version` остаётся 1 (§6).
    service_quotas: tuple[ServiceQuota, ...] = ()
    # Бронь столика (spec 0064 §2.6, #702): рестораны отеля и их часы. Источник —
    # файл профиля отеля; нет ключа в профиле — прежнее значение. `None` — у отеля
    # брони нет. Поле аддитивное → `schema_version` остаётся 1 (§6).
    table_booking: TableBookingConfig | None = None
    # 3D-витрина (spec 0069 §2.5, #799): режимы, службы запросов, код доступа. Источник —
    # файл профиля, кроме кода (его ставит команда `showroom_access_code`); нет ключа —
    # прежнее значение. `None` — витрины у отеля нет. Аддитивно → версия 1 (§6).
    showroom: ShowroomConfig | None = None
    # Расчётный час отеля, 0…23 по поясу отеля (spec 0058 §3): срок Stay — этот час
    # дня выезда. Источник — файл профиля; нет ключа — прежнее значение.
    stay_checkout_hour: int = Field(default=DEFAULT_STAY_CHECKOUT_HOUR, ge=0, le=23)
    # Откуда Stay (spec 0058 §2.1): `manual` — только кабинет и CLI; `opera_report` —
    # ещё и сверка со снимком Opera (PR 3 серии #122). Ставится по слову основателя
    # (spec 0058 §4); нет ключа в профиле — прежнее значение. Аддитивно → версия 1.
    pms_source: PmsSource = "manual"
    # Как часто отель шлёт снимок, минуты: три интервала без снимка — «устарел» (§2.6).
    pms_snapshot_interval_minutes: int = Field(
        default=DEFAULT_PMS_SNAPSHOT_INTERVAL_MINUTES,
        ge=_MIN_PMS_SNAPSHOT_INTERVAL_MINUTES,
        le=_MAX_PMS_SNAPSHOT_INTERVAL_MINUTES,
    )
    # Номера отеля для доски «Номера» (spec 0061 §2): порядок внутри этажа — порядок
    # списка (JSONB переупорядочил бы ключи объекта). Источник — файл профиля, номера
    # пилота — только в `*.local`; пусто — доска знает только номера с гостями и
    # уборкой. Аддитивно → версия 1.
    hotel_rooms: tuple[HotelRoom, ...] = ()

    @field_validator("hotel_rooms")
    @classmethod
    def _hotel_rooms_must_be_unique(cls, value: tuple[HotelRoom, ...]) -> tuple[HotelRoom, ...]:
        return ensure_valid_hotel_rooms(value)

    # Вид гостевого чата (spec 0066 §3, #761): выбирает менеджер в кабинете, в профиле
    # отеля его нет — онбординг переносит прежнее значение. Аддитивно → версия 1.
    guest_chat_look: GuestChatLook = Field(default_factory=GuestChatLook)
    # Исполнитель черновика АВР (spec 0086 Р-4): юрлицо отеля. Источник — файл профиля;
    # нет ключа — прежнее значение. `None` — акт не формируется (ERR-DOCUMENTS-008).
    # Аддитивно → версия 1 (§6).
    act_executor: ActExecutor | None = None
    # Город для погоды и курса в ходе гостя (spec 0084 §4). `None` — блока нет и при
    # включённом `ENABLE_CONCIERGE_CITY`. Источник — файл профиля; нет ключа —
    # прежнее значение. Аддитивно → версия 1.
    concierge_city: ConciergeCity | None = None
    # Шаблоны WhatsApp (spec 0097 §4.3): вид уведомления → одобренный Meta шаблон.
    # Вида нет — гостю, молчащему больше суток, оно не уходит, служба получает «⚠️».
    # Пишет основатель по docs/runbooks/whatsapp.md, шаг 5. Аддитивно → версия 1.
    whatsapp_templates: dict[str, WhatsAppTemplate] = Field(default_factory=dict)

    @field_validator("whatsapp_templates")
    @classmethod
    def _whatsapp_template_kinds_must_be_known(
        cls, value: dict[str, WhatsAppTemplate]
    ) -> dict[str, WhatsAppTemplate]:
        # Опечатка в виде молча оставила бы уведомление без шаблона.
        unknown = sorted(set(value) - WHATSAPP_TEMPLATE_KINDS)
        if unknown:
            raise ValueError(f"unknown whatsapp template kinds: {unknown}")
        return value

    @field_validator("service_quotas")
    @classmethod
    def _service_quota_keys_must_be_unique(
        cls, value: tuple[ServiceQuota, ...]
    ) -> tuple[ServiceQuota, ...]:
        return ensure_unique_quota_keys(value)

    @field_validator("hotel_facts")
    @classmethod
    def _hotel_facts_must_be_well_formed(cls, value: list[HotelFact]) -> list[HotelFact]:
        """Пределы справочника целиком: число фактов, сумма знаков, дубль темы.

        Последняя линия обороны для путей мимо страницы кабинета (`psql`,
        онбординг): страница проверяет то же раньше и своими надписями (§8.1).
        """
        if len(value) > MAX_HOTEL_FACTS:
            raise ValueError(f"hotel facts limit is {MAX_HOTEL_FACTS}, got {len(value)}")
        seen: set[str] = set()
        for fact in value:
            # Идентичность факта — тема без учёта регистра и крайних пробелов
            # (§3): «Wi-Fi» и «wi-fi » — одна тема, и второй такой факт молча
            # спорил бы с первым в промпте.
            key = fact.topic.strip().casefold()
            if key in seen:
                raise ValueError(f"duplicate hotel fact topic: {fact.topic!r}")
            seen.add(key)
        total_chars = hotel_facts_total_chars(value)
        if total_chars > MAX_HOTEL_FACTS_TOTAL_CHARS:
            raise ValueError(
                f"hotel facts budget is {MAX_HOTEL_FACTS_TOTAL_CHARS} characters, got {total_chars}"
            )
        return value

    @field_validator("daily_summary_chat_id")
    @classmethod
    def _daily_summary_chat_must_not_be_blank(cls, value: str | None) -> str | None:
        # Пробельная строка прошла бы `max_length`, выглядела бы заданной
        # настройкой и давала бы `sendMessage` в несуществующий чат каждое утро.
        if value is not None and not value.strip():
            raise ValueError(
                "daily_summary_chat_id пуст: выключение — это null, а не пустая строка"
            )
        return value

    @field_validator("category_hints")
    @classmethod
    def _category_hints_must_be_well_formed(cls, value: dict[str, str]) -> dict[str, str]:
        for category_key, hint in value.items():
            if not CATEGORY_KEY_PATTERN.match(category_key):
                raise ValueError(f"not a category key: {category_key!r}")
            # Пустая подсказка — это «подсказки у службы нет», и выражается она
            # отсутствием ключа: иначе в описании инструмента появится пустая
            # строка, которую модель прочтёт как «сюда ничего не относится».
            if not hint.strip():
                raise ValueError(f"empty hint for category {category_key!r}")
            if len(hint) > MAX_CATEGORY_HINT_LENGTH:
                raise ValueError(
                    f"hint for category {category_key!r} is longer than "
                    f"{MAX_CATEGORY_HINT_LENGTH} characters: {len(hint)}"
                )
        return value

    @field_validator("request_reminder_minutes_by_category", "request_stalled_minutes_by_category")
    @classmethod
    def _reminder_minutes_must_be_well_formed(cls, value: dict[str, int]) -> dict[str, int]:
        for category_key, minutes in value.items():
            if not CATEGORY_KEY_PATTERN.match(category_key):
                raise ValueError(f"not a category key: {category_key!r}")
            # Те же границы, что у базового поля: правило одно, мест два —
            # словарь Pydantic сам не валидирует по границам ключа-значения.
            if not _MIN_REMINDER_MINUTES <= minutes <= _MAX_REMINDER_MINUTES:
                raise ValueError(
                    f"reminder minutes for category {category_key!r} must be "
                    f"between {_MIN_REMINDER_MINUTES} and {_MAX_REMINDER_MINUTES}: {minutes}"
                )
        return value

    @field_validator("staff_chats_by_category")
    @classmethod
    def _staff_chats_must_be_well_formed(cls, value: dict[str, str]) -> dict[str, str]:
        for category_key, chat_id in value.items():
            if not CATEGORY_KEY_PATTERN.match(category_key):
                raise ValueError(f"not a category key: {category_key!r}")
            # Пустой адрес — это «уведомления службы выключены» молча; такую
            # настройку выражают удалением ключа, а не пустой строкой.
            if not chat_id.strip():
                raise ValueError(f"empty staff chat id for category {category_key!r}")
        return value

    @field_validator("timezone")
    @classmethod
    def _timezone_must_be_iana(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"not an IANA timezone name: {value!r}") from exc
        return value

    @model_validator(mode="after")
    def _guest_feedback_needs_escalation_category(self) -> TenantConfig:
        # spec 0076 §4.4: карточку пальца вниз заводить некуда — оценки не включить.
        if self.guest_feedback_enabled and self.escalation_category_key is None:
            raise ValueError("guest_feedback_enabled requires escalation_category_key")
        return self

    @property
    def tzinfo(self) -> ZoneInfo:
        """Часовой пояс отеля для слоя представления (§9: в БД — только UTC)."""
        return ZoneInfo(self.timezone)

    @property
    def escalation_choice_missing(self) -> bool:
        """Служба эскалаций не выбрана и «только Telegram» не выбрано явно (#786).

        Одно правило на онбординг (отказ) и кабинет (плашка менеджеру):
        гость, которому нужен человек, тогда виден только в Telegram.
        """
        return self.escalation_category_key is None and not self.escalation_telegram_only

    @property
    def daily_summary_at(self) -> time:
        """Локальное время утренней сводки (spec 0035 §8) — разбор "HH:MM" один раз.

        Формат гарантирован паттерном поля, поэтому разбор здесь без защиты:
        конфиг с иным значением не проходит схему и до этого места не доживает.
        """
        hour, _, minute = self.daily_summary_local_time.partition(":")
        return time(hour=int(hour), minute=int(minute))

    def active_hotel_facts(self, *, now: datetime | None = None) -> tuple[HotelFact, ...]:
        """Факты, которые сегодня видит гость (spec 0036 §4) — в порядке хранения.

        Единственное место правила «просрочен» (P-12, как `staff_chat_for`):
        по нему AI-слой собирает блок промпта, а страница кабинета отделяет
        живые факты от помеченных «срок истёк — гости этого не видят».

        Просрочен = `valid_until` строго раньше сегодняшней даты ПО ПОЯСУ ОТЕЛЯ
        (§9 FOUNDATION), то есть последний день включительно: факт «до 15.08»
        работает весь день 15 августа. Пояс не косметика: в Алматы день
        наступает на пять часов раньше UTC, и по UTC факт умирал бы посреди
        дня. `now` подставляют тесты; бизнес-код зовёт без него.
        """
        today = (now or utc_now()).astimezone(self.tzinfo).date()
        return tuple(
            fact
            for fact in self.hotel_facts
            if fact.valid_until is None or fact.valid_until >= today
        )

    def room_service_catalog(self, catalog: str) -> RoomServiceCatalogConfig | None:
        """Настройки каталога room service; None — room service выключен или каталога нет.

        Единственное место правила «каталог открыт» (P-12, spec 0038 Р-10): по
        нему модуль `room_service` отвечает ERR-ROOMSERVICE-002, а кабинет и чат
        гостя прячут пункт меню и кнопку.
        """
        if self.room_service is None or not self.room_service.enabled:
            return None
        for key, settings in self.room_service.catalogs.items():
            if key == catalog:
                return settings
        return None

    def staff_chat_for(self, category_key: str | None, *, default: str) -> str:
        """Чат службы для категории; нет маппинга (или категории) — `default`.

        Единственное место правила фолбэка (P-12, spec 0026): им пользуются и
        подписчики-уведомления, и всё, что появится за ними (SLA Phase 1).
        """
        if category_key is None:
            return default
        return self.staff_chats_by_category.get(category_key, default)

    def staff_chat_ids(self, *, default: str) -> frozenset[str]:
        """Все чаты персонала тенанта: дефолтный, чаты служб, чат сводки (spec 0026).

        Граница «кто персонал» (`channels/telegram/service.py`): входящее из
        этих чатов — команды сотрудника, любое другое — реплика гостя. Поэтому
        множество строк со СТРОГИМ равенством, а не сравнение с одной строкой:
        подстрочные совпадения id тут недопустимы. Пустые значения отсеиваются —
        ненастроенный дефолт не делает персоналом чат с пустым id.

        `daily_summary_chat_id` — тоже персонал, хотя уведомлений о заявках в
        него никто не шлёт: чтобы отправить туда утреннюю сводку, бота заводят в
        группу руководства (docs/runbooks/tenant-onboarding.md), а Telegram в
        privacy mode доставляет боту реплаи на его собственные сообщения. Реплай
        менеджера на сводку — ожидаемый ход, и без этой строки он попадал бы в
        гостевую ветку: экран согласия гостя в группе руководства и разговор с
        консьержем, с оплатой токенов за каждый ход (ревью PR #329).
        """
        chats = {default, *self.staff_chats_by_category.values()}
        if self.daily_summary_chat_id is not None:
            chats.add(self.daily_summary_chat_id)
        return frozenset(chat_id for chat_id in chats if chat_id)

    def reminder_delay_for(self, category_key: str | None) -> timedelta | None:
        """Срок ожидания до напоминания для категории; None — напоминаний нет.

        Единственное место правила (P-12, spec 0028), как `staff_chat_for`:
        пер-категорийный срок переопределяет базовый, его отсутствие — базовый.
        Заявка с незнакомой категорией (`None`) получает базовый срок: она
        реальна, даже если категория не резолвится.
        """
        return _delay_for(
            category_key,
            self.request_reminder_after_minutes,
            self.request_reminder_minutes_by_category,
        )

    def min_reminder_delay(self) -> timedelta | None:
        """Самый ранний срок напоминания тенанта; None — напоминания выключены.

        Граница выборки кандидатов одним запросом (spec 0028 §4): заявки моложе
        неё не просрочены ни по одному сроку этого отеля. Точный срок каждой —
        уже `reminder_delay_for` по её категории.
        """
        return _min_delay(
            self.request_reminder_after_minutes, self.request_reminder_minutes_by_category
        )

    def stalled_delay_for(self, category_key: str | None) -> timedelta | None:
        """Сколько взятая заявка может быть в работе до сигнала; None — сигнала нет.

        То же правило, что `reminder_delay_for` (spec 0028 §8): срок категории
        переопределяет базовый.
        """
        return _delay_for(
            category_key,
            self.request_stalled_after_minutes,
            self.request_stalled_minutes_by_category,
        )

    def min_stalled_delay(self) -> timedelta | None:
        """Самый ранний срок «долго в работе» тенанта; None — выключено у всех служб."""
        return _min_delay(
            self.request_stalled_after_minutes, self.request_stalled_minutes_by_category
        )

    def stay_auto_checkout_grace(self) -> timedelta | None:
        """Запас автовыезда после `check_out_at`; None — автовыезд выключен (spec 0043)."""
        if self.stay_auto_checkout_grace_hours is None:
            return None
        return timedelta(hours=self.stay_auto_checkout_grace_hours)


def _delay_for(
    category_key: str | None, base_minutes: int | None, minutes_by_category: dict[str, int]
) -> timedelta | None:
    """Срок категории, иначе базовый; None — выключено.

    Заявка с незнакомой категорией (`None`) получает базовый срок: она реальна,
    даже если категория не резолвится. Срок категории работает и при выключенном
    базовом: «зовём только про инженерию» — валидная настройка.
    """
    if category_key is not None:
        minutes = minutes_by_category.get(category_key)
        if minutes is not None:
            return timedelta(minutes=minutes)
    return None if base_minutes is None else timedelta(minutes=base_minutes)


def _min_delay(base_minutes: int | None, minutes_by_category: dict[str, int]) -> timedelta | None:
    """Самый короткий из заданных сроков; None — не задан ни один."""
    candidates = list(minutes_by_category.values())
    if base_minutes is not None:
        candidates.append(base_minutes)
    return timedelta(minutes=min(candidates)) if candidates else None


async def load_tenant_config(session: AsyncSession, tenant_id: uuid.UUID) -> TenantConfig:
    """Прочитать конфигурацию тенанта (канонический путь чтения, P-12).

    Ожидаемые ошибки — `AppError` с кодами каталога: тенант не найден (404),
    конфиг не задан — онбординг не завершён (409), конфиг в БД не проходит
    схему — дрейф данных, см. статью ERR-PLATFORM-006 (500).

    Колонку читает через кэш с коротким сроком жизни (`config_cache.py`, #168):
    правка из другого процесса видна не позже чем через
    `TENANT_CONFIG_CACHE_TTL_SECONDS`, правка этого процесса — сразу.
    """
    cached = config_cache.lookup(session, tenant_id)
    if cached is not None:
        return _parse_config(cached.raw, tenant_id)
    started = config_cache.read_started()
    # populate_existing: строка, уже лежащая в сессии, могла устареть до начала
    # чтения, а в кэш ложится только прочитанное из базы после `started`.
    tenant = await session.get(Tenant, tenant_id, populate_existing=True)
    if tenant is None:
        raise AppError(
            code=TENANT_NOT_FOUND_ERROR_CODE,
            message="Тенант не найден",
            status_code=404,
        )
    config_cache.remember(session, tenant_id, tenant.config, started=started)
    return _parse_config(tenant.config, tenant_id)


def _parse_config(raw: dict[str, Any] | None, tenant_id: uuid.UUID) -> TenantConfig:
    """Колонка `tenants.config` → схема; ожидаемые отказы — коды каталога.

    Одно место разбора на оба пути чтения (`load_tenant_config` и
    `mutate_tenant_config`): «конфиг не задан» и «конфиг дрейфнул» обязаны
    называться одними и теми же кодами независимо от того, читают его ради
    показа или ради правки.

    Незнакомые поля, на любой глубине, — не дрейф (#387): их записал образ новее
    этого кода. Сначала строгая проверка — обычный случай, один проход; отказ —
    второй проход без них, и WARNING называет пропущенные поля: правку колонки
    руками с опечаткой в имени видно в журнале. Любое другое нарушение схемы
    по-прежнему ERR-PLATFORM-006; его причину — путь поля и тип нарушения —
    называет WARNING `tenant_config_invalid` (#23): обработчик `AppError` её не
    пишет, а воркер и онбординг до него не доходят. Значений в нём нет — `msg`
    валидатора может их цитировать.
    """
    if raw is None:
        raise AppError(
            code=TENANT_NOT_CONFIGURED_ERROR_CODE,
            message="Конфигурация тенанта не задана: онбординг не завершён",
            status_code=409,
        )
    try:
        return TenantConfig.model_validate(raw)
    except ValidationError as strict_error:
        ignored = [
            _error_path(error)
            for error in strict_error.errors()
            if error["type"] == "extra_forbidden"
        ]
        try:
            config = TenantConfig.model_validate(raw, extra="ignore")
        except ValidationError as exc:
            logger.warning(
                "tenant_config_invalid",
                tenant_id=str(tenant_id),
                errors=[
                    {"field": _error_path(error), "type": error["type"]} for error in exc.errors()
                ],
            )
            raise AppError(
                code=TENANT_CONFIG_INVALID_ERROR_CODE,
                message="Конфигурация тенанта не соответствует схеме",
                status_code=500,
            ) from exc
    logger.warning("tenant_config_unknown_fields_ignored", tenant_id=str(tenant_id), fields=ignored)
    return config


def _error_path(error: ErrorDetails) -> str:
    """Путь поля из нарушения схемы: `profile.district`, `hotel_facts.0.topic`."""
    return ".".join(str(part) for part in error["loc"])


def _with_unknown_fields_kept(
    config: TenantConfig, stored: dict[str, Any] | None
) -> dict[str, Any]:
    """`config` к записи в колонку + поля верхнего уровня из БД, которых этот код не знает.

    Их записал образ новее этого кода (#387): стереть их значило бы потерять
    настройку при возврате на новый образ. Знакомые поля пишутся из `config`
    целиком, как раньше. Незнакомое поле внутри раздела (`room_service`, факт
    справочника) не сохраняется: раздел пишется целиком из `config`.
    """
    kept = {
        key: value for key, value in (stored or {}).items() if key not in TenantConfig.model_fields
    }
    return {**kept, **config.model_dump(mode="json")}


async def load_tenant_name(session: AsyncSession, tenant_id: uuid.UUID) -> str:
    """Отображаемое имя отеля (`tenants.name` — единственный источник, см. шапку).

    Отдельная функция, а не чтение колонки на местах: имя нужно поверхностям,
    которые говорят с гостем от лица отеля (приветствие консьержа, issue #39),
    и «где живёт имя» обязано решаться один раз (P-12). `session` —
    платформенная (`platform_session_scope`): `tenants` — реестр, а не
    тенантная таблица.
    """
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise AppError(
            code=TENANT_NOT_FOUND_ERROR_CODE,
            message="Тенант не найден",
            status_code=404,
        )
    return tenant.name


async def list_tenant_ids(session: AsyncSession) -> list[uuid.UUID]:
    """ВСЕ тенанты реестра — обход задачами, не зависящими от онбординга.

    Отличие от `list_configured_tenant_ids`: конфиг не требуется. Ретеншн
    гостевых текстов (issue #42, spec 0032 §3) обязан пройти и по тенанту без
    завершённого онбординга — данные (и юр-обязанность их удалить) у него есть,
    а настройки задачи он не даёт: срок — свойство инсталляции.

    `session` — платформенная (`platform_session_scope`): `tenants` — реестр,
    а не тенантная таблица.
    """
    rows = await session.scalars(select(Tenant.id).order_by(Tenant.created_at, Tenant.id))
    return list(rows)


async def list_configured_tenant_ids(session: AsyncSession) -> list[uuid.UUID]:
    """Тенанты с завершённым онбордингом (конфиг задан) — обход фоновыми задачами.

    Фоновая задача не имеет входящего запроса и обязана сама обойти тенантов:
    берёт этот список платформенной сессией, а дальше работает под
    `tenant_context` каждого (P-4 — кросс-тенантных запросов к бизнес-таблицам
    не появляется). Тенант без конфига пропускается: у него не из чего взять
    ни срок, ни адресат (§6: `NULL` = онбординг не завершён).

    `session` — платформенная (`platform_session_scope`): `tenants` — реестр,
    а не тенантная таблица.
    """
    rows = await session.scalars(
        select(Tenant.id).where(Tenant.config.is_not(None)).order_by(Tenant.created_at, Tenant.id)
    )
    return list(rows)


async def store_tenant_config(
    session: AsyncSession, tenant_id: uuid.UUID, config: TenantConfig
) -> None:
    """Записать конфигурацию тенанта целиком (канонический путь записи, P-12).

    Тип аргумента гарантирует валидность: в колонку попадает только
    `model_dump` уже прошедшей схему модели — и поля, которых этот код не
    знает, если они уже лежали в БД (`_with_unknown_fields_kept`, #387).
    """
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise AppError(
            code=TENANT_NOT_FOUND_ERROR_CODE,
            message="Тенант не найден",
            status_code=404,
        )
    config_cache.forget_on_write(session, tenant_id)
    tenant.config = _with_unknown_fields_kept(config, tenant.config)


async def mutate_tenant_config(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    mutate: Callable[[TenantConfig], TenantConfig],
) -> TenantConfig:
    """Атомарно изменить конфигурацию тенанта (канон правки, P-12; spec 0036 §7).

    Единственный примитив правки: блокирует строку тенанта `SELECT … FOR
    UPDATE`, применяет `mutate` к прочитанному конфигу, пишет и возвращает
    результат. Пара `load` + `store` для правки не годится — конфиг пишется
    ЦЕЛИКОМ, и два менеджера, открывшие справочник отеля одновременно, затирают
    правку друг друга молча. Здесь второй вызов ждёт на блокировке и читает уже
    обновлённую строку (READ COMMITTED перечитывает её под `FOR UPDATE`), то
    есть правки становятся последовательными.

    `mutate` — чистая функция «конфиг → конфиг»: она исполняется под
    блокировкой. Проверки, которым нужно АКТУАЛЬНОЕ состояние («тема уже есть»,
    «места нет»), делаются именно в ней — только там видно то же состояние, что
    и записи; отказ поднимается `AppError`, транзакция откатывается.

    Блокировка живёт до конца транзакции вызывающей стороны — держать
    `session_scope()` вокруг одной правки и есть правильное употребление.
    Ошибки — те же коды, что у `load_tenant_config` (404 / 409 / 500).
    """
    tenant = await session.scalar(
        select(Tenant)
        .where(Tenant.id == tenant_id)
        .with_for_update()
        # populate_existing: если строка уже лежит в identity map сессии,
        # SQLAlchemy по умолчанию отдал бы её прежние атрибуты, и правка легла
        # бы поверх устаревшего конфига — при том что блокировка взята.
        .execution_options(populate_existing=True)
    )
    if tenant is None:
        raise AppError(
            code=TENANT_NOT_FOUND_ERROR_CODE,
            message="Тенант не найден",
            status_code=404,
        )
    updated = mutate(_parse_config(tenant.config, tenant_id))
    config_cache.forget_on_write(session, tenant_id)
    tenant.config = _with_unknown_fields_kept(updated, tenant.config)
    # Явный flush: UPDATE уходит внутри окна блокировки, а ошибки БД всплывают
    # здесь, а не на выходе из scope, где их уже некому объяснить.
    await session.flush()
    return updated
