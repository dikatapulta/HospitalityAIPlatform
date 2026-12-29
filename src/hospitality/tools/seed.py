"""Сид демо-данных: тенант Demo Hotel, его категории заявок (Task 0011/0013) и
room service — конфиг, каталоги и стоковые фото товаров на staging (spec 0038, #794,
`tools/demo_room_service.py`),
вымышленный кодекс «Наставника» (spec 0048 §10, PR 3), выдуманный курс Welcome-тренинга, если
раздел у отеля включён (spec 0118, `tools/demo_welcome.py`), факт справочника «Нужен
АВР» (spec 0049 Р-12), выдуманный исполнитель черновика АВР (spec 0086 Р-4), город
погоды консьержа — Алматы (spec 0084 §4), выдуманные
рестораны брони столика с её фактом (spec 0064, `tools/demo_table_booking.py`),
вымышленное здание 3D-витрины со службами продаж и бронирования (spec 0069,
`tools/demo_showroom.py`), выдуманные работники и графики табеля (spec 0096,
`tools/demo_timesheet.py`); имена служб — языком отеля (#833);
под `STAGING_ALL_FEATURES` — все флаги разделов демо-отеля (#940). На гостевой копии
отеля — только тенант и его службы, без демо-разделов (#1053, `demo_sections_refusals`).

Композиционный entrypoint сида: `platform/seed.py` создаёт тенанта (kernel
не может импортировать доменные модули — направление слоёв R-5), а категории
заявок и каталоги — данные модулей requests и room_service, поэтому склейка
живёт здесь, в `tools/` (слой вне контрактов, как composition root).

Идемпотентен: повторный запуск не создаёт дубликатов — существующая
категория распознаётся по ERR-REQUESTS-004 (ключ занят) и пропускается
(прежнее имя по умолчанию на staging меняется на имя языком отеля, #833 —
`_rename_demo_categories`),
непустой каталог не заполняется, а кодекс засевается только тенанту без кодекса
(загруженный менеджером не трогается).
Кодекс засевается без векторов: деплой не платит модели, а векторы досчитает
первый вопрос, когда на staging включат `LLM_MODEL_MENTOR` (ADR-024 §2).

Запуск:

    make seed                          # локально (make dev поднят)
    python -m hospitality.tools.seed   # то же самое напрямую (так гоняет деплой)
"""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from typing import Final

from pydantic import ValidationError

from hospitality.integrations.file_storage import build_file_storage
from hospitality.integrations.time_clock import build_time_clock
from hospitality.modules.mentor import api as mentor_api
from hospitality.modules.requests.api import (
    ERR_REQUESTS_CATEGORY_KEY_TAKEN,
    RequestCategoryCreate,
    create_category,
    rename_category,
)
from hospitality.platform.config import (
    MAX_HOTEL_FACTS,
    MAX_HOTEL_FACTS_TOTAL_CHARS,
    ActExecutor,
    ConciergeCity,
    HotelFact,
    TenantConfig,
    hotel_facts_total_chars,
    load_tenant_config,
    mutate_tenant_config,
)
from hospitality.platform.config_values import LocalizedText
from hospitality.platform.prearrival_config import PrearrivalConfig
from hospitality.platform.seed import seed_demo_tenant
from hospitality.platform.shift_handover_config import ShiftHandoverConfig
from hospitality.platform.staff_services import ACCOUNTING_SERVICE_KEY
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import configure_logging, get_logger
from hospitality.shared.ports.file_storage import set_file_storage
from hospitality.shared.ports.time_clock import set_time_clock
from hospitality.shared.staging_features import staging_models_without_key
from hospitality.shared.tenancy import tenant_context
from hospitality.tools.demo_room_service import seed_demo_room_service
from hospitality.tools.demo_showcase import staging_refusals
from hospitality.tools.demo_showroom import DEMO_SHOWROOM_CATEGORIES, seed_demo_showroom
from hospitality.tools.demo_table_booking import seed_demo_table_booking
from hospitality.tools.demo_timesheet import seed_demo_timesheet
from hospitality.tools.demo_welcome import seed_demo_welcome

logger = get_logger(module=__name__)

# Стартовый набор категорий демо-отеля (DoD Task 0013: заявка создаётся
# curl-ом на staging — категория обязана существовать заранее). `fnb` и
# `supply` — службы каталогов room service (spec 0038 Р-1), `accounting` —
# «Бухгалтерия» формы реквизитов для АВР (spec 0049 Р-7). Имена — языком отеля
# (#833): так отделы зовут в отеле; гостю бот службу не называет.
DEMO_CATEGORIES = (
    RequestCategoryCreate(key="housekeeping", name="Хаускипинг"),
    RequestCategoryCreate(key="maintenance", name="Техническая неисправность"),
    RequestCategoryCreate(key="it-support", name="IT"),
    RequestCategoryCreate(key="fnb", name="F&B"),
    RequestCategoryCreate(key="supply", name="Снабжение"),
    RequestCategoryCreate(key=ACCOUNTING_SERVICE_KEY, name="Бухгалтерия"),
)

# Прежние имена по умолчанию (до #833) по ключу. Созданную службу сид не трогает,
# поэтому на staging демо-отеля имя меняется отдельным шагом — только если оно
# всё ещё прежнее: имя, поменянное руками, остаётся.
DEMO_CATEGORY_FORMER_NAMES: Final = {
    "housekeeping": "Уборка номера",
    "it-support": "Wi-Fi и ТВ",
    "fnb": "Ресторан и room service",
    "reservations": "Бронирование",
}

# «Нужен АВР» — данные, а не промпт (spec 0049 Р-12): бот отвечает фактом
# справочника. Сид добавляет факт, если темы нет; удалённый руками вернётся на
# следующем деплое — это демо-отель, справочник настоящего отеля сид не трогает.
DEMO_DOCUMENTS_FACT = HotelFact(
    topic="Закрывающие документы (АВР)",
    answer=(
        "Нажмите скрепку внизу и пришлите реквизиты вашей компании файлом или текстом. "
        "Бухгалтерия подготовит АВР и счёт-фактуру к выезду."
    ),
)

# Город погоды и курса консьержа (spec 0084 §4) — центр Алматы. Сид ставит его, только
# если города нет: заданный руками остаётся. Блок хода включает `ENABLE_CONCIERGE_CITY`.
DEMO_CONCIERGE_CITY = ConciergeCity(name="Almaty", latitude=43.2389, longitude=76.8897)

# Исполнитель черновика АВР (spec 0086 Р-4) — выдуманное юрлицо: без него «Сформировать
# АВР» на staging отвечает ERR-DOCUMENTS-008. Сид ставит его, только если исполнителя нет.
DEMO_ACT_EXECUTOR = ActExecutor(
    name="ТОО «Демо Отель» (выдуманное)",
    bin_iin="123456789012",
    address="г. Алматы, ул. Примерная, 1",
    contact="+7 700 000 00 00",
)

# `SENTRY_ENVIRONMENT` машины разработчика и CI — умолчание поля, `.env.example` и
# `ops/docker-compose.yml`. У копии отеля — `pilot`, а если строку забыли, `staging`
# из compose контура (#389), но не `dev`.
LOCAL_ENVIRONMENT: Final = "dev"

# Банки кассы передачи смены демо-отеля (spec 0103 §9): выдуманные — банки отеля задаёт
# суперадмин на его сервере, в репозитории их нет.
DEMO_HANDOVER_BANKS: Final = ("Демо-банк Север", "Демо-банк Юг", "Демо-банк Восток")
# Коды оплаты Opera демо-отеля (spec 0103 §7): выдуманные, по одному на банк — кнопка
# «Подтянуть из Opera» видна; отчёта у Fake staging нет, она отвечает «ещё не было».
DEMO_PMS_PAYMENT_CODES: Final = ("DEMO-N", "DEMO-S", "DEMO-E")

# «Что подготовить?» анкеты до заезда у демо-отеля (spec 0104 §3) — примеры из записи PR #1549.
DEMO_ARRIVAL_REQUESTS: Final = (
    LocalizedText(en="Early check-in", ru="Ранний заезд", kk="Ерте тіркелу"),
    LocalizedText(en="Baby cot", ru="Детская кроватка", kk="Балалар төсегі"),
    LocalizedText(
        en="Documents for a business trip",
        ru="Документы для командировки",
        kk="Іссапарға арналған құжаттар",
    ),
)
# Ящик ресепшена демо-отеля, от которого уходит письмо до заезда (spec 0101 §6): домен
# `.example` не существует — и при настоящей почте на контуре письму уйти некуда.
DEMO_RECEPTION_MAILBOX: Final = "reception@demo-hotel.example"
# Лента новостей города демо-отеля (spec 0100 §7): адреса нет, новости даёт Fake-адаптер.
DEMO_NEWS_SOURCES: Final = ("https://example.com/news/rss",)

# Вымышленный кодекс демо-отеля: разметка «Наставника» без данных настоящего
# отеля — репозиторий публичный.
DEMO_CODEX_PATH = Path(__file__).with_name("demo_codex.md")


async def seed_demo_data() -> None:
    """Создать/дозаполнить демо-тенанта, категории, room service, кодекс и бронь столика
    (идемпотентно). Демо-разделы — только на staging и у разработчика (#1053)."""
    tenant_id = await seed_demo_tenant()
    with tenant_context(tenant_id):
        for category in DEMO_CATEGORIES:
            try:
                await create_category(category)
            except AppError as error:
                if error.code != ERR_REQUESTS_CATEGORY_KEY_TAKEN:
                    raise
                logger.info("demo_category_seed_skipped", category_key=category.key)
    refusals = demo_sections_refusals()
    if refusals:
        logger.warning("demo_sections_seed_skipped", reasons=refusals)
        return
    with tenant_context(tenant_id):
        await _seed_demo_codex()
    await seed_demo_room_service(tenant_id)
    await seed_demo_table_booking(tenant_id)
    await seed_demo_showroom(tenant_id)
    await seed_demo_timesheet(tenant_id)
    with tenant_context(tenant_id):
        await _rename_demo_categories()
    async with platform_session_scope() as session:
        await mutate_tenant_config(session, tenant_id, _with_demo_defaults)
    await _enable_demo_sections(tenant_id)
    async with platform_session_scope() as session:
        config = await load_tenant_config(session, tenant_id)
    if config.mentor_welcome_enabled:
        with tenant_context(tenant_id):
            await seed_demo_welcome()


def demo_sections_refusals() -> list[str]:
    """Почему демо-разделы здесь не сеются; пустой список — машина разработчика или staging.

    Сид идёт на каждом деплое — и гостевой копии отеля (#1053): там у демо-тенанта —
    только тенант и службы, без кодекса, room service, брони столика, витрины и
    фактов демо. Список «где можно» закрытый — контур, не узнанный ни как машина
    разработчика, ни как staging по трём признакам, демо-разделов не получает.
    """
    settings = get_settings()
    if settings.sentry_environment == LOCAL_ENVIRONMENT:
        return []
    return staging_refusals(confirmed=True)


async def _enable_demo_sections(tenant_id: uuid.UUID) -> None:
    """Под `STAGING_ALL_FEATURES` — все разделы демо-отеля (#940, `shared/staging_features.py`).

    Вторая защита — защиты демо-инструментов (`staging_refusals`): выключатель по
    ошибке в `.env` копии отеля флаги её демо-тенанта всё равно не тронет.
    """
    settings = get_settings()
    if not settings.staging_all_features:
        return
    refusals = staging_refusals(confirmed=True)
    if refusals:
        logger.warning("staging_all_features_tenant_skipped", reasons=refusals)
        return
    for name in staging_models_without_key(settings):
        logger.warning("staging_all_features_model_without_key", setting=name.upper())
    async with platform_session_scope() as session:
        await mutate_tenant_config(
            session,
            tenant_id,
            lambda config: _with_review_replies(
                _with_sales_news(
                    _with_arrival_links(_with_shift_handover(_with_all_sections(config)))
                )
            ),
        )


def _with_review_replies(config: TenantConfig) -> TenantConfig:
    """«Ответы на отзывы» (spec 0111 §4): флаг — внутри блока, общий проход его не видит."""
    if config.review_replies.enabled:
        return config
    logger.info("staging_section_flag_enabled", flag="review_replies.enabled")
    return config.model_copy(
        update={"review_replies": config.review_replies.model_copy(update={"enabled": True})}
    )


def _with_sales_news(config: TenantConfig) -> TenantConfig:
    """Ленты «Новостей города» (spec 0100 §7): без них вкладка пишет, что ленты не подключены."""
    if config.sales.news_sources:
        return config
    logger.info("staging_section_flag_enabled", flag="sales.news_sources")
    return config.model_copy(
        update={"sales": config.sales.model_copy(update={"news_sources": DEMO_NEWS_SOURCES})}
    )


def _with_arrival_links(config: TenantConfig) -> TenantConfig:
    """Лестница самозаселения целиком: ссылки заезда и листки (spec 0101 §7) и анкета до заезда
    с блоком документа (spec 0104). Флаги — внутри блока `prearrival`, общий проход `*_enabled`
    их не видит. Ссылки стоят на чтении Opera, анкета — на письмах в `auto`: включаются и они.
    Файлов Opera сид не кладёт: их шлют на staging маршрутом загрузки, как отель; письма —
    через `MAILBOX_BACKEND`, на staging это Fake."""
    rules = config.prearrival
    enabled = {
        "links_enabled": True,
        "messages": "auto",
        "mailbox": rules.mailbox or DEMO_RECEPTION_MAILBOX,
        "form_enabled": True,
        "document_fields": True,
        "request_options": [
            option.as_json() for option in rules.request_options or DEMO_ARRIVAL_REQUESTS
        ],
    }
    if PrearrivalConfig.model_validate({**rules.model_dump(mode="json"), **enabled}) == rules:
        return config
    logger.info("staging_section_flag_enabled", flag="prearrival")
    return TenantConfig.model_validate(
        {
            **config.model_dump(mode="json"),
            "pms_source": "opera_report",
            "prearrival": {**rules.model_dump(mode="json"), **enabled},
        }
    )


def _with_shift_handover(config: TenantConfig) -> TenantConfig:
    """Касса передачи смены (spec 0103 §9), подписи смены в программе и подтверждение
    коллеги на общем экране (§6, #1564, #1565): флаги — внутри блока, общий проход
    `*_enabled` их не видит; без банков раздел не включается — демо-отелю выдуманные, как
    и коды оплаты Opera (§7) у демо-банков."""
    rules = config.shift_handover
    banks = rules.banks or DEMO_HANDOVER_BANKS
    codes = rules.pms_payment_codes
    if not codes and banks == DEMO_HANDOVER_BANKS:
        codes = dict(zip(DEMO_PMS_PAYMENT_CODES, banks, strict=True))
    flags = ("enabled", "signatures_enabled", "colleague_confirm_enabled")
    off = [flag for flag in flags if not getattr(rules, flag)]
    if not off and codes == rules.pms_payment_codes:
        return config
    enabled = ShiftHandoverConfig.model_validate(
        {
            **rules.model_dump(),
            **dict.fromkeys(flags, True),
            "banks": banks,
            "pms_payment_codes": codes,
        }
    )
    for flag in off:
        logger.info("staging_section_flag_enabled", flag=f"shift_handover.{flag}")
    return config.model_copy(update={"shift_handover": enabled})


def _with_all_sections(config: TenantConfig) -> TenantConfig:
    """Каждый флаг раздела `*_enabled` — включён, если его зависимости на месте.

    Зависимость флага — валидатор `TenantConfig` (у `guest_feedback_enabled` —
    служба эскалаций): не прошёл — флаг остаётся выключенным, причина — в логе
    деплоя; остальные разделы включаются.
    """
    for name, field in TenantConfig.model_fields.items():
        if not name.endswith("_enabled") or field.annotation is not bool or getattr(config, name):
            continue
        try:
            config = TenantConfig.model_validate({**config.model_dump(mode="json"), name: True})
        except ValidationError as error:
            reason = error.errors()[0]["msg"]
            logger.warning("staging_section_flag_skipped", flag=name, reason=reason)
            continue
        logger.info("staging_section_flag_enabled", flag=name)
    return config


async def _rename_demo_categories() -> None:
    """Прежние имена служб — на имена языком отеля (#833), только на staging демо-отеля
    (защиты демо-инструментов, `demo_showcase.staging_refusals`)."""
    if staging_refusals(confirmed=True):
        logger.info("demo_category_rename_skipped_not_staging")
        return
    names = {
        category.key: category.name for category in (*DEMO_CATEGORIES, *DEMO_SHOWROOM_CATEGORIES)
    }
    for key, former_name in DEMO_CATEGORY_FORMER_NAMES.items():
        await rename_category(key, expected_name=former_name, new_name=names[key])


def _with_demo_defaults(config: TenantConfig) -> TenantConfig:
    return _with_act_executor(_with_concierge_city(_with_documents_fact(config)))


def _with_act_executor(config: TenantConfig) -> TenantConfig:
    if config.act_executor is not None:
        return config
    return config.model_copy(update={"act_executor": DEMO_ACT_EXECUTOR})


def _with_concierge_city(config: TenantConfig) -> TenantConfig:
    if config.concierge_city is not None:
        return config
    return config.model_copy(update={"concierge_city": DEMO_CONCIERGE_CITY})


def _with_documents_fact(config: TenantConfig) -> TenantConfig:
    topics = {fact.topic.strip().casefold() for fact in config.hotel_facts}
    if DEMO_DOCUMENTS_FACT.topic.casefold() in topics:
        return config
    facts = [*config.hotel_facts, DEMO_DOCUMENTS_FACT]
    if len(facts) > MAX_HOTEL_FACTS or hotel_facts_total_chars(facts) > MAX_HOTEL_FACTS_TOTAL_CHARS:
        # Справочник заполнен руками до предела — не ломать деплой ради демо-факта.
        logger.info("demo_documents_fact_skipped_full")
        return config
    return config.model_copy(update={"hotel_facts": facts})


async def _seed_demo_codex() -> None:
    if await mentor_api.has_codex():
        logger.info("demo_codex_seed_skipped")
        return
    text = DEMO_CODEX_PATH.read_text(encoding="utf-8")
    await mentor_api.replace_codex(
        [mentor_api.CodexFile(name=DEMO_CODEX_PATH.name, text=text)],
        embeddings=None,
        embedding_model=None,
        uploaded_by_user_id=None,
    )


def main() -> None:  # pragma: no cover — точка входа; логика покрыта тестами сида
    settings = get_settings()
    configure_logging(settings.log_level)
    # Фото товаров демо-отеля (#794) идут каноном приёма файла — ему нужен
    # адаптер хранилища; кладёт его composition root, а сид запускается сам по себе.
    set_file_storage(build_file_storage(settings))
    # Отметки табеля демо-отеля (#1477) — файлом источника отметок, тоже через порт.
    set_time_clock(build_time_clock(settings))
    asyncio.run(seed_demo_data())


if __name__ == "__main__":  # pragma: no cover
    main()
