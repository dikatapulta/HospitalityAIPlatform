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

Устройство (#340): этот файл — вход и путь чтения-записи; схема `TenantConfig` —
`config_schema.py`, её под-схемы и правила полей — в своих файлах рядом (таблица
«Состав» в README модуля). Снаружи всё берут отсюда: файл реэкспортирует схему,
её под-схемы и константы — импорты вызывающих от разреза не зависят.

Не путать с `shared/config.py`: там — настройки ОКРУЖЕНИЯ процесса
(переменные окружения, одни на инсталляцию), здесь — настройки ТЕНАНТА
(строка в БД, у каждого отеля свои).

Отображаемое имя отеля живёт в `tenants.name` (единственный источник),
в конфиг оно не дублируется.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

from pydantic import ValidationError
from pydantic_core import ErrorDetails
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.platform import config_cache
from hospitality.platform.config_schema import (
    DEFAULT_ERASED_STAFF_RETENTION_DAYS as DEFAULT_ERASED_STAFF_RETENTION_DAYS,
)
from hospitality.platform.config_schema import (
    DEFAULT_MENTOR_EXAM_PASS_PERCENT as DEFAULT_MENTOR_EXAM_PASS_PERCENT,
)
from hospitality.platform.config_schema import (
    DEFAULT_MENTOR_EXAM_QUESTION_COUNT as DEFAULT_MENTOR_EXAM_QUESTION_COUNT,
)
from hospitality.platform.config_schema import (
    DEFAULT_MENTOR_WELCOME_PASS_PERCENT as DEFAULT_MENTOR_WELCOME_PASS_PERCENT,
)
from hospitality.platform.config_schema import (
    DEFAULT_PMS_SNAPSHOT_INTERVAL_MINUTES as DEFAULT_PMS_SNAPSHOT_INTERVAL_MINUTES,
)
from hospitality.platform.config_schema import (
    DEFAULT_STAY_AUTO_CHECKOUT_GRACE_HOURS as DEFAULT_STAY_AUTO_CHECKOUT_GRACE_HOURS,
)
from hospitality.platform.config_schema import (
    DEFAULT_STAY_CHECKOUT_HOUR as DEFAULT_STAY_CHECKOUT_HOUR,
)
from hospitality.platform.config_schema import (
    MAX_ERASED_STAFF_RETENTION_DAYS as MAX_ERASED_STAFF_RETENTION_DAYS,
)
from hospitality.platform.config_schema import (
    MIN_ERASED_STAFF_RETENTION_DAYS as MIN_ERASED_STAFF_RETENTION_DAYS,
)
from hospitality.platform.config_schema import (
    TENANT_CONFIG_SCHEMA_VERSION as TENANT_CONFIG_SCHEMA_VERSION,
)
from hospitality.platform.config_schema import PmsSource as PmsSource
from hospitality.platform.config_schema import TenantConfig as TenantConfig
from hospitality.platform.config_values import (
    LOCALIZED_TEXT_LANGUAGES as LOCALIZED_TEXT_LANGUAGES,
)
from hospitality.platform.config_values import (
    MAX_LOCALIZED_TEXT_LENGTH as MAX_LOCALIZED_TEXT_LENGTH,
)
from hospitality.platform.config_values import LocalizedText as LocalizedText
from hospitality.platform.hotel_facts import HOTEL_FACT_LINE_BREAK as HOTEL_FACT_LINE_BREAK
from hospitality.platform.hotel_facts import (
    MAX_HOTEL_FACT_ANSWER_LENGTH as MAX_HOTEL_FACT_ANSWER_LENGTH,
)
from hospitality.platform.hotel_facts import (
    MAX_HOTEL_FACT_TOPIC_LENGTH as MAX_HOTEL_FACT_TOPIC_LENGTH,
)
from hospitality.platform.hotel_facts import MAX_HOTEL_FACTS as MAX_HOTEL_FACTS
from hospitality.platform.hotel_facts import (
    MAX_HOTEL_FACTS_TOTAL_CHARS as MAX_HOTEL_FACTS_TOTAL_CHARS,
)
from hospitality.platform.hotel_facts import HotelFact as HotelFact
from hospitality.platform.hotel_facts import hotel_facts_total_chars as hotel_facts_total_chars
from hospitality.platform.hotel_profile import ActExecutor as ActExecutor
from hospitality.platform.hotel_profile import ConciergeCity as ConciergeCity
from hospitality.platform.hotel_profile import DataOwner as DataOwner
from hospitality.platform.hotel_profile import HotelProfile as HotelProfile
from hospitality.platform.models import Tenant
from hospitality.platform.request_config import (
    DEFAULT_DAILY_SUMMARY_LOCAL_TIME as DEFAULT_DAILY_SUMMARY_LOCAL_TIME,
)
from hospitality.platform.request_config import (
    DEFAULT_GUEST_REMINDER_RAISE_AFTER as DEFAULT_GUEST_REMINDER_RAISE_AFTER,
)
from hospitality.platform.request_config import (
    DEFAULT_REQUEST_REMINDER_MINUTES as DEFAULT_REQUEST_REMINDER_MINUTES,
)
from hospitality.platform.request_config import MAX_CATEGORY_HINT_LENGTH as MAX_CATEGORY_HINT_LENGTH
from hospitality.platform.request_config import (
    MAX_GUEST_REMINDER_RAISE_AFTER as MAX_GUEST_REMINDER_RAISE_AFTER,
)
from hospitality.platform.request_config import MAX_REMINDER_MINUTES as MAX_REMINDER_MINUTES
from hospitality.platform.request_config import MIN_REMINDER_MINUTES as MIN_REMINDER_MINUTES
from hospitality.platform.room_service_config import (
    MAX_ROOM_SERVICE_CHARGE_PERCENT as MAX_ROOM_SERVICE_CHARGE_PERCENT,
)
from hospitality.platform.room_service_config import (
    RoomServiceCatalogConfig as RoomServiceCatalogConfig,
)
from hospitality.platform.room_service_config import RoomServiceCatalogKey as RoomServiceCatalogKey
from hospitality.platform.room_service_config import RoomServiceConfig as RoomServiceConfig
from hospitality.platform.whatsapp_config import (
    WHATSAPP_TEMPLATE_KINDS as WHATSAPP_TEMPLATE_KINDS,
)
from hospitality.platform.whatsapp_config import WhatsAppTemplate as WhatsAppTemplate
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

# Коды каталога ошибок (docs/runbooks/errors.md, R-8).
TENANT_NOT_FOUND_ERROR_CODE = "ERR-PLATFORM-004"
TENANT_NOT_CONFIGURED_ERROR_CODE = "ERR-PLATFORM-005"
TENANT_CONFIG_INVALID_ERROR_CODE = "ERR-PLATFORM-006"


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
            message="Tenant not found",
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
            message="Tenant config is not set: onboarding is not finished",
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
                message="Tenant config does not match the schema",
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
            message="Tenant not found",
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
            message="Tenant not found",
            status_code=404,
        )
    config_cache.forget_on_write(session, tenant_id)
    tenant.config = _with_unknown_fields_kept(config, tenant.config)


async def hold_tenant_config(session: AsyncSession, tenant_id: uuid.UUID) -> TenantConfig:
    """Конфигурация мимо кэша, которая не изменится до конца транзакции: `SELECT … FOR SHARE`.

    Для действия, снимающего с настройки копию: `mutate_tenant_config` ждёт его конца, и правка
    видит уже записанный снимок (шаг исполнения записки — `memos.route_settings`, #1883)."""
    tenant = await session.scalar(
        select(Tenant)
        .where(Tenant.id == tenant_id)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if tenant is None:
        raise AppError(
            code=TENANT_NOT_FOUND_ERROR_CODE,
            message="Tenant not found",
            status_code=404,
        )
    return _parse_config(tenant.config, tenant_id)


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
            message="Tenant not found",
            status_code=404,
        )
    updated = mutate(_parse_config(tenant.config, tenant_id))
    config_cache.forget_on_write(session, tenant_id)
    tenant.config = _with_unknown_fields_kept(updated, tenant.config)
    # Явный flush: UPDATE уходит внутри окна блокировки, а ошибки БД всплывают
    # здесь, а не на выходе из scope, где их уже некому объяснить.
    await session.flush()
    return updated
