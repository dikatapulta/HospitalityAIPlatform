"""Набор разделов кабинета отеля (spec 0087, #1215): какие разделы отель показывает.

`TenantConfig.cabinet_sections` — ключи разделов; None — показываются все. Набор —
дополнительный фильтр поверх выключателей: раздел открыт, когда включён его собственный
выключатель (`ENABLE_*`, флаг тенанта) И он открыт набором. Меню, главную и нижнюю панель
режет `staff_portal/shell.nav_items`, прямые адреса — `staff_portal/sections.py`, сигнал и
пуш — `staff_portal/signal.build_signal`; все трое спрашивают `open_sections`.

Немого раздела не бывает (spec 0087 §3): раздел, куда включённая функция пишет работу для
людей (`required_sections`), набор не закрывает — ни сохранением (`with_sections` отказывает
с причинами), ни в обход него: правка колонки руками или функция, включённая позже набора,
открывают раздел сами при чтении. Иначе просьба гостя падала бы туда, куда никто не смотрит.

Ключ, которого код не знает, не открывает ничего и чтение не роняет: его записал образ
новее этого (#387).
"""

from __future__ import annotations

import enum
import uuid
from collections.abc import Collection
from typing import Final

from hospitality.platform.config import TenantConfig, mutate_tenant_config
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

# Код каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_SECTION_REQUIRED: Final = "ERR-PLATFORM-013"


class CabinetSection(enum.StrEnum):
    """Ключ раздела кабинета — тот же, что в `staff_portal/section_list.py`."""

    HOME = "home"
    REQUESTS = "requests"
    CHECKIN = "checkin"
    CONVERSATIONS = "conversations"
    COMPLAINTS = "complaints"
    TURNOVERS = "turnovers"
    ROOMS = "rooms"
    FLOORS = "floors"
    LOST_FOUND = "lost_found"
    HANDOVER = "handover"
    CATALOG = "catalog"
    ACT_REQUESTS = "act_requests"
    MENTOR = "mentor"
    WELCOME = "welcome"
    MENTOR_LINK = "mentor_link"
    CODEX_LINK = "codex_link"
    SHOWROOM = "showroom"
    MODEL_3D_LINK = "model_3d_link"
    SALES = "sales"
    SALES_SHEETS = "sales_sheets"
    REVIEWS = "reviews"
    IDEAS = "ideas"
    MEMOS = "memos"
    TIMESHEET = "timesheet"
    BUDGETS = "budgets"
    SUMMARY = "summary"
    KNOWLEDGE = "knowledge"
    CHAT_LOOK = "chat_look"
    CHANGES = "changes"
    STATS = "stats"
    REPORT = "report"
    TEAM = "team"
    DEMO_DATA = "demo_data"


# Набор их не закрывает: в «Обзор» входит сотрудник, в «Сотрудниках» — приглашения и
# отметки согласия (тело #1215, п. 5).
ALWAYS_OPEN: Final = frozenset({CabinetSection.HOME, CabinetSection.TEAM})

# «Выселить» и «Отметить выезд» в этих разделах заводят путь номера на доске выездов
# (spec 0046 §2, spec 0061 §4).
TURNOVER_WRITERS: Final = frozenset({CabinetSection.CHECKIN, CabinetSection.ROOMS})

# Названия разделов, которые бывают нужны функциям, — для текста отказа.
_REQUIRED_TITLES: Final[dict[CabinetSection, str]] = {
    CabinetSection.REQUESTS: "Очередь заявок",
    CabinetSection.COMPLAINTS: "Жалобы",
    CabinetSection.ACT_REQUESTS: "Документы для АВР",
    CabinetSection.TURNOVERS: "Выезды и уборка",
    CabinetSection.SALES_SHEETS: "Листы для служб",
}


def has_set(config: TenantConfig | None) -> bool:
    """Набор у отеля задан; нет — кабинет выглядит как до него."""
    return config is not None and config.cabinet_sections is not None


def open_sections(config: TenantConfig | None) -> frozenset[CabinetSection]:
    """Разделы, которые набор отеля не закрывает; конфига или набора нет — все."""
    if config is None or config.cabinet_sections is None:
        return frozenset(CabinetSection)
    chosen = _known(config.cabinet_sections)
    return chosen | ALWAYS_OPEN | required_sections(config).keys()


def is_open(config: TenantConfig | None, section: CabinetSection) -> bool:
    return section in open_sections(config)


def required_sections(config: TenantConfig) -> dict[CabinetSection, tuple[str, ...]]:
    """Разделы, куда включённые функции пишут работу для людей, и что именно пишут.

    Заявки заводят чат гостя, эскалации (и при выключенных заявках — ЧП, «нужен человек»),
    оценки, заказы в номер, столики, витрина и документы для АВР; выезд на доску — «Выселить».
    Новая функция, которая заводит работу для людей, дописывает строку сюда. Выключатели
    окружения читают app и воркер (пуш), поэтому строка compose нужна обоим.
    """
    settings = get_settings()
    room_service = config.room_service
    table_booking = config.table_booking
    showroom = config.showroom
    # Служба остаётся и после выключения: открытые дела доводят в «Жалобах», другой двери нет.
    has_complaints = config.complaints.service_key is not None
    queue = (
        (settings.enable_service_requests, "заявки гостей, которые бот оформляет в чате"),
        (config.escalation_category_key is not None, "обращения, где гостю нужен человек"),
        (config.guest_feedback_enabled, "оценки гостей"),
        (has_complaints, "жалобы гостей"),
        (room_service is not None and room_service.enabled, "заказы в номер"),
        (table_booking is not None and table_booking.is_open, "запросы столика"),
        (showroom is not None and showroom.enabled, "запросы 3D-витрины"),
        (settings.enable_guest_documents, "запросы документов для АВР"),
    )
    writers = {
        CabinetSection.REQUESTS: queue,
        CabinetSection.COMPLAINTS: ((has_complaints, "жалобы гостей"),),
        CabinetSection.ACT_REQUESTS: ((settings.enable_guest_documents, "документы гостей"),),
        CabinetSection.TURNOVERS: (
            (
                settings.enable_turnover_board and _writes_turnovers(config.cabinet_sections),
                "выезды, которые отмечает стойка",
            ),
        ),
        # Лист заезда группы службам-получателям (spec 0098 §6) и их «Принято».
        CabinetSection.SALES_SHEETS: (
            (
                config.sales_enabled and bool(config.sales.group_sheet_services),
                "листы заезда групп для служб",
            ),
        ),
    }
    reasons = {
        section: tuple(text for enabled, text in rows if enabled)
        for section, rows in writers.items()
    }
    return {section: texts for section, texts in reasons.items() if texts}


def with_sections(
    config: TenantConfig, sections: Collection[CabinetSection] | None
) -> TenantConfig:
    """Конфиг с новым набором; None — снова все разделы.

    Набор без раздела, который нужен включённой функции, — `ERR-PLATFORM-013` с причинами:
    сохранить галочку, которую чтение всё равно вернёт, значило бы соврать тому, кто её снял.
    """
    if sections is None:
        return config.model_copy(update={"cabinet_sections": None})
    chosen = frozenset(sections)
    # Порядок — порядок меню, а не аргументов: одинаковый набор — одинаковая строка в БД.
    keys = tuple(section.value for section in CabinetSection if section in chosen)
    updated = config.model_copy(update={"cabinet_sections": keys})
    refusals = [
        f"Нельзя скрыть «{_REQUIRED_TITLES[section]}»: туда приходят {', '.join(texts)}."
        for section, texts in required_sections(updated).items()
        if section not in chosen
    ]
    if refusals:
        raise AppError(code=ERR_SECTION_REQUIRED, message=" ".join(refusals), status_code=409)
    return updated


async def store_sections(
    tenant_id: uuid.UUID,
    sections: Collection[CabinetSection] | None,
    *,
    actor_user_id: uuid.UUID | None = None,
) -> TenantConfig:
    """Сохранить набор отеля (канон правки — `mutate_tenant_config`); вернуть новый конфиг.

    `actor_user_id` — кто нажал в кабинете; None — команда оператора на сервере.
    """
    before: tuple[str, ...] | None = None

    def mutate(config: TenantConfig) -> TenantConfig:
        nonlocal before
        before = config.cabinet_sections
        return with_sections(config, sections)

    async with platform_session_scope() as session:
        updated = await mutate_tenant_config(session, tenant_id, mutate)
    logger.info(
        "cabinet_sections_updated",
        tenant_id=str(tenant_id),
        user_id=str(actor_user_id) if actor_user_id is not None else None,
        before=before,
        after=updated.cabinet_sections,
    )
    return updated


def _known(keys: Collection[str]) -> frozenset[CabinetSection]:
    return frozenset(section for section in CabinetSection if section.value in keys)


def _writes_turnovers(keys: Collection[str] | None) -> bool:
    return keys is None or not TURNOVER_WRITERS.isdisjoint(_known(keys))
