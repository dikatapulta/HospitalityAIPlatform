"""Список разделов кабинета: названия, порядок, группы и собственные выключатели (spec 0087).

Один на меню (`shell.nav_items`) и экран «Разделы отеля» (`hotel_sections.py`) — P-12. Здесь
нет прав: кому раздел показать, решает `shell.nav_items`, показывать ли его отелю вообще —
набор (`platform/cabinet_sections.py`). Собственный выключатель — флаг сервера (`ENABLE_*`,
адрес демо-ссылки) или флаг отеля; `switched_on` отвечает за все разом.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from hospitality.platform.cabinet_sections import CabinetSection
from hospitality.platform.config import TenantConfig
from hospitality.shared.config import get_settings
from hospitality.staff_portal import (
    budgets,
    catalog,
    complaint_rights,
    conversations,
    demo_data,
    floors,
    ideas,
    memos,
    mentor,
    report,
    reviews,
    room_board,
    sales,
    showroom,
    stats,
    timesheet,
    turnovers,
    welcome,
)


@dataclass(frozen=True)
class SectionEntry:
    """Раздел меню. `path` — хвост после /staff/{slug}; у ссылки на другой сайт его нет."""

    key: CabinetSection
    path: str
    title: str
    icon: str
    admin: bool = False  # группа «Управление»; остальные — «Работа»
    demo: bool = False
    external: bool = False


# Порядок — порядок меню.
SECTIONS: Final[tuple[SectionEntry, ...]] = (
    SectionEntry(CabinetSection.HOME, "", "Обзор", "grid"),
    SectionEntry(CabinetSection.REQUESTS, "/requests", "Очередь заявок", "inbox"),
    SectionEntry(CabinetSection.CHECKIN, "/checkin", "Заселение", "key"),
    # Переписка гостя с ботом (spec 0067 §2.5–§2.6).
    SectionEntry(CabinetSection.CONVERSATIONS, "/conversations", "Диалоги", "dialogs"),
    # Дела о жалобах гостей (spec 0119 §7) — службе жалоб и менеджеру.
    SectionEntry(CabinetSection.COMPLAINTS, "/complaints", complaint_rights.NAV_TITLE, "flag"),
    SectionEntry(CabinetSection.TURNOVERS, "/turnovers", "Выезды и уборка", "broom"),
    SectionEntry(CabinetSection.ROOMS, "/rooms", "Номера", "door"),
    SectionEntry(CabinetSection.FLOORS, "/floors", "Этажи", "layers"),
    # Забытые вещи (демо #604).
    SectionEntry(CabinetSection.LOST_FOUND, "/lost-found", "Забытые вещи", "tag", demo=True),
    # Касса — у стойки ресепшена, рядом с заселением и выездами (#606).
    SectionEntry(CabinetSection.HANDOVER, "/handover", "Передача смены", "handover"),
    SectionEntry(CabinetSection.CATALOG, "/catalog", "Товары и меню", "tray"),
    SectionEntry(CabinetSection.ACT_REQUESTS, "/act-requests", "Документы для АВР", "doc"),
    SectionEntry(CabinetSection.MENTOR, "/mentor", "Наставник", "chat"),
    # Курс новичка (spec 0118): у кого открыт «Наставник» — вкладкой в нём (`shell.nav_items`).
    SectionEntry(CabinetSection.WELCOME, "/welcome", welcome.NAV_TITLE, "user-plus"),
    # Демо-ссылки к показу 05.11 (#628): адрес — из настроек (`external_url`).
    SectionEntry(CabinetSection.MENTOR_LINK, "", "Наставник", "chat", demo=True, external=True),
    SectionEntry(CabinetSection.CODEX_LINK, "", "Кодекс отеля", "book", demo=True, external=True),
    # 3D-витрина (spec 0069 §2.2) и демо-ссылка на неё (#792).
    SectionEntry(CabinetSection.SHOWROOM, "/showroom", "3D-витрина", "cube"),
    SectionEntry(CabinetSection.MODEL_3D_LINK, "", "3D-модель", "cube", demo=True, external=True),
    # Раздел «Продажи» (spec 0098 §2) — только с отметкой доступа.
    SectionEntry(CabinetSection.SALES, "/sales", "Продажи", "trend"),
    # Лист заезда группы для служб-получателей (spec 0098 §6) — без отметки доступа к продажам.
    SectionEntry(CabinetSection.SALES_SHEETS, "/sales-sheets", sales.SHEETS_NAV_TITLE, "doc"),
    # Черновик ответа на отзыв с площадки (spec 0111 §4) — менеджеру и с отметкой доступа.
    SectionEntry(CabinetSection.REVIEWS, "/reviews", reviews.NAV_TITLE, "star"),
    # Идеи сотрудников разработчику (spec 0071 §2).
    SectionEntry(CabinetSection.IDEAS, "/ideas", ideas.NAV_TITLE, "bulb"),
    # Служебные записки и подпись (spec 0077 §5).
    SectionEntry(CabinetSection.MEMOS, "/memos", memos.NAV_TITLE, "pen"),
    # Табель из отметок терминалов (spec 0096 §6) — только с отметкой доступа.
    SectionEntry(CabinetSection.TIMESHEET, "/timesheet", timesheet.NAV_TITLE, "clock"),
    # Бюджеты подразделений (spec 0093 §8) — с отметкой доступа или подразделением.
    SectionEntry(CabinetSection.BUDGETS, "/budgets", budgets.NAV_TITLE, "wallet"),
    SectionEntry(CabinetSection.SUMMARY, "/summary", "Сводка дня", "chart"),
    SectionEntry(CabinetSection.KNOWLEDGE, "/knowledge", "Справочник отеля", "book", admin=True),
    SectionEntry(
        CabinetSection.CHAT_LOOK, "/chat-look", "Вид гостевого чата", "palette", admin=True
    ),
    SectionEntry(CabinetSection.CHANGES, "/changes", "Журнал изменений", "history", admin=True),
    # Итоги по сотруднику (spec 0065 §2.3–§2.4).
    SectionEntry(CabinetSection.STATS, "/stats", "Статистика", "trend", admin=True),
    # Лист руководства (spec 0083 §2.5).
    SectionEntry(CabinetSection.REPORT, "/report", "Отчёт", "doc", admin=True),
    SectionEntry(CabinetSection.TEAM, "/team", "Сотрудники", "people", admin=True),
    # Тестовые данные (#740) — только staging демо-отеля.
    SectionEntry(CabinetSection.DEMO_DATA, "/demo-data", "Тестовые данные", "upload", admin=True),
)


# Экран самого набора (`hotel_sections.py`) — не раздел: набором не скрывается, суперадмину.
SCREEN_KEY: Final = "hotel_sections"
SCREEN_PATH: Final = "/sections"
SCREEN_TITLE: Final = "Разделы отеля"


def is_demo(entry: SectionEntry, config: TenantConfig | None = None) -> bool:
    """Пометка «демо»; «Передача смены» — демо целиком или только ручной бланк (#469),
    а с флагом отеля `shift_handover.enabled` — касса модуля, не демо (spec 0103 §2)."""
    if entry.key is CabinetSection.HANDOVER:
        module = config is not None and config.shift_handover.enabled
        return get_settings().enable_demo_handover and not module
    return entry.demo


def external_url(section: CabinetSection) -> str:
    """Полный адрес `https://` раздела-ссылки на другой сайт; не задан — пустая строка."""
    settings = get_settings()
    urls = {
        CabinetSection.MENTOR_LINK: settings.demo_mentor_url,
        CabinetSection.CODEX_LINK: settings.demo_codex_url,
        CabinetSection.MODEL_3D_LINK: settings.demo_3d_url,
    }
    return urls[section]


def switched_on(config: TenantConfig | None, tenant_slug: str) -> frozenset[CabinetSection]:
    """Разделы, чей собственный выключатель включён: без роли вошедшего и без набора отеля."""
    settings = get_settings()
    switches: dict[CabinetSection, bool] = {
        CabinetSection.CONVERSATIONS: conversations.section_enabled(),
        CabinetSection.COMPLAINTS: complaint_rights.section_on(config),
        CabinetSection.TURNOVERS: turnovers.board_enabled(),
        CabinetSection.ROOMS: room_board.board_enabled(),
        CabinetSection.FLOORS: floors.section_enabled(),
        CabinetSection.LOST_FOUND: settings.enable_demo_lost_found,
        CabinetSection.HANDOVER: settings.enable_demo_handover
        or settings.enable_handover_manual
        or (config is not None and config.shift_handover.enabled),
        CabinetSection.CATALOG: catalog.room_service_on(config),
        CabinetSection.ACT_REQUESTS: settings.enable_guest_documents,
        CabinetSection.MENTOR: mentor.section_on(config),
        CabinetSection.WELCOME: welcome.section_on(config),
        # Демо-ссылки нет, когда у отеля включён настоящий раздел.
        CabinetSection.MENTOR_LINK: bool(settings.demo_mentor_url)
        and not mentor.section_on(config),
        CabinetSection.CODEX_LINK: bool(settings.demo_codex_url),
        CabinetSection.SHOWROOM: showroom.section_on(config),
        CabinetSection.MODEL_3D_LINK: bool(settings.demo_3d_url)
        and not showroom.section_on(config),
        CabinetSection.SALES: config is not None and config.sales_enabled,
        CabinetSection.SALES_SHEETS: config is not None and config.sales_enabled,
        CabinetSection.REVIEWS: reviews.section_on(config),
        CabinetSection.IDEAS: ideas.section_on(config),
        CabinetSection.MEMOS: memos.section_on(config),
        CabinetSection.TIMESHEET: timesheet.section_on(config),
        CabinetSection.BUDGETS: budgets.section_on(config),
        CabinetSection.STATS: stats.section_enabled(),
        CabinetSection.REPORT: report.section_enabled(),
        CabinetSection.DEMO_DATA: demo_data.contour_allows(tenant_slug),
    }
    # У остальных разделов («Обзор», «Очередь заявок», «Сотрудники», …) выключателя нет.
    return frozenset(section for section in CabinetSection if switches.get(section, True))
