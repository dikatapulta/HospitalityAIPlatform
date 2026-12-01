"""Каркас страниц отеля: меню, профиль, нижняя панель телефона (v3 — issue #635).

Вид — макет основателя кабинета v3 (02.11.2026; до него — `staff-dashboard-v2`,
#462): разделы группами «Работа» и «Управление», текущий подсвечен, у очереди —
число открытых заявок; внизу профиль с темой и выходом. На телефоне — нижняя
панель на четыре раздела роли и «Ещё» с остальными. Каркас рисует
`layout.html`, когда в контексте есть `shell`; кладёт его туда только
`pages.hotel_page` — на странице входа, приглашения и «нет доступа» меню
нет (сессии или членства там нет).

Видимость разделов — мини-матрица docs/RBAC.md, одна на меню и главную (P-12):
очередь — всем, заселение и «Передача смены» — ресепшену и менеджеру, «Выезды и
уборка» и «Этажи» — ещё и хаускипингу, «Товары и меню» — службе каталога room service и
менеджеру (`catalog.can_edit_catalog`, spec 0038 Р-9), «Документы для АВР» —
бухгалтерии, ресепшену и менеджеру (при `ENABLE_GUEST_DOCUMENTS`), «Наставник» —
всем уровням, если он включён у отеля (`TenantConfig.mentor_enabled`), «Предложить
идею» — всем уровням при `TenantConfig.ideas_enabled` (spec 0071) — оба ещё и только с
отметкой согласия сотрудника на их получателя (spec 0082), «Служебные записки» —
всем уровням при `TenantConfig.memos_enabled` (spec 0077), сводка,
журнал и «Статистика» (при `ENABLE_STAFF_STATS`) — старшему и менеджеру,
справочник отеля, вид гостевого чата (spec 0066) и сотрудники — менеджеру;
«Номера» — тем же, кто видит «Выезды и уборку», при своём выключателе (spec 0061
§7); демо-раздел «Забытые вещи» (#604) — всем при своём выключателе; «Тестовые
данные» (#740) — менеджеру и только на staging демо-отеля (`demo_data.nav_visible`).
Демо-ссылки «Наставник» и «Кодекс отеля» (#628) — всем, если задан адрес;
открываются в новой вкладке, и «Наставник»-ссылки нет, когда у отеля включён
настоящий раздел; демо-ссылка «3D-модель» (#792) — так же, но только менеджеру и
пока у отеля нет раздела «3D-витрина» (spec 0069: менеджеру и службам продаж и
бронирования, при `TenantConfig.showroom.enabled`).
Поверх всего — набор разделов отеля (`TenantConfig.cabinet_sections`, spec 0087):
раздел вне набора не показывается никому, а прямой адрес закрывает `sections.py`.
Меню лишь прячет ссылки: право проверяет сама страница (`pages.page_context`), и
ссылка, показанная по ошибке, дала бы «нет доступа», а не чужие данные.
"""

from __future__ import annotations

from typing import Any, Final

from hospitality.modules.requests import api as requests_api
from hospitality.platform import cabinet_sections
from hospitality.platform.cabinet_sections import CabinetSection
from hospitality.platform.config import TenantConfig
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.config import get_settings
from hospitality.staff_portal import (
    act_requests,
    catalog,
    conversations,
    demo_data,
    floors,
    ideas,
    memos,
    mentor,
    new_request,
    report,
    room_board,
    scope,
    showroom,
    stats,
    team,
    turnovers,
)


def can_check_in(staff: StaffContext) -> bool:
    """Заселение и касса: служба ресепшена любого уровня или менеджер (spec 0045 §2).

    То же условие, что `require_role(StaffRole.MANAGER, or_reception=True)` у
    самих страниц; здесь — чтобы меню и главная не вели в «нет доступа».
    """
    return staff.is_reception or staff.role_key is StaffRole.MANAGER


# Шаблон страницы → подсвеченный пункт меню. Форма новой заявки — часть
# очереди; страницы без пункта (их нет) просто ничего не подсвечивают.
_ACTIVE_BY_TEMPLATE: Final = {
    "home.html": "home",
    "queue.html": "requests",
    "new_request.html": "requests",
    "service_forbidden.html": "requests",
    "checkin.html": "checkin",
    "conversations.html": "conversations",
    "conversation.html": "conversations",
    "turnovers.html": "turnovers",
    "floors.html": "floors",
    "catalog.html": "catalog",
    "act_requests.html": "act_requests",
    "mentor_chat.html": "mentor",
    "mentor_codex.html": "mentor",
    "mentor_stats.html": "mentor",
    "mentor_results.html": "mentor",
    "ideas_chat.html": "ideas",
    "ideas_mine.html": "ideas",
    "ideas_all.html": "ideas",
    "memo_signature.html": "memos",
    "memo_list.html": "memos",
    "memo_card.html": "memos",
    "memo_draft.html": "memos",
    "memo_print.html": "memos",
    "memo_demand.html": "memos",
    "memo_demand_new.html": "memos",
    "memo_explanation.html": "memos",
    "memo_templates.html": "memos",
    "demo_handover.html": "handover",
    "room_board.html": "rooms",
    "demo_lost_found.html": "lost_found",
    "summary.html": "summary",
    "knowledge.html": "knowledge",
    "chat_look.html": "chat_look",
    "changes.html": "changes",
    "stats.html": "stats",
    "report.html": "report",
    "team.html": "team",
    "demo_data.html": "demo_data",
    "showroom.html": "showroom",
}


# Группа «Управление»; остальные разделы — «Работа».
_ADMIN_KEYS: Final = (
    "knowledge",
    "chat_look",
    "changes",
    "stats",
    "report",
    "team",
    "demo_data",
)

# Пункты-ссылки на другие сайты (#628, #792): `path` у них — полный адрес `https://`.
_EXTERNAL_KEYS: Final = ("mentor_link", "codex_link", "model_3d_link")


def nav_items(staff: StaffContext, config: TenantConfig | None) -> list[dict[str, Any]]:
    """Разделы, открытые роли, в порядке меню. `path` — хвост после /staff/{slug}.

    `config` — конфиг отеля (None до онбординга): «Товары и меню» есть, только
    пока каталог room service открыт и сотрудник вправе его править; раздел вне
    набора отеля не показывается никому (spec 0087).
    """
    settings = get_settings()
    is_reception = can_check_in(staff)
    is_manager = staff.role_key is StaffRole.MANAGER
    # Сводка и журнал старшего — по его службам (spec 0045 §3).
    is_senior = is_manager or staff.role_key is StaffRole.SENIOR
    # Касса — демо целиком или только ручной бланк (#469, без пометки «демо»).
    handover_on = settings.enable_demo_handover or settings.enable_handover_manual
    # Выезды и уборка — ресепшен, хаускипинг и менеджер (spec 0046 §4), если
    # раздел включён (§5, `ENABLE_TURNOVER_BOARD`).
    can_see_turnovers = turnovers.board_enabled() and turnovers.rights_for(staff).can_view
    # Этажи — те же ресепшен, хаускипинг и менеджер (spec 0053 §5), если раздел
    # включён (§7, `ENABLE_HOUSEKEEPING_FLOORS`).
    can_see_floors = floors.section_enabled() and floors.rights_for(staff).can_view
    candidates: list[tuple[bool, str, str, str, str, bool]] = [
        # (видно, ключ, путь, название, иконка, демо)
        (True, "home", "", "Обзор", "grid", False),
        (True, "requests", "/requests", "Очередь заявок", "inbox", False),
        (is_reception, "checkin", "/checkin", "Заселение", "key", False),
        # Переписка гостя с ботом (spec 0067 §2.5–§2.6) — при `ENABLE_STAFF_CONVERSATIONS`.
        (
            conversations.section_enabled() and conversations.can_view(staff),
            "conversations",
            "/conversations",
            "Диалоги",
            "dialogs",
            False,
        ),
        (can_see_turnovers, "turnovers", "/turnovers", "Выезды и уборка", "broom", False),
        (
            can_see_turnovers and room_board.board_enabled(),
            "rooms",
            "/rooms",
            "Номера",
            "door",
            False,
        ),
        (can_see_floors, "floors", "/floors", "Этажи", "layers", False),
        # Забытые вещи (демо #604) — все вошедшие: находку пишет горничная, ищет ресепшен.
        (
            settings.enable_demo_lost_found,
            "lost_found",
            "/lost-found",
            "Забытые вещи",
            "tag",
            True,
        ),
        # Касса — у стойки ресепшена, рядом с заселением и выездами (#606).
        (
            is_reception and handover_on,
            "handover",
            "/handover",
            "Передача смены",
            "handover",
            settings.enable_demo_handover,
        ),
        (
            bool(catalog.editable_catalogs(staff, config)),
            "catalog",
            "/catalog",
            "Товары и меню",
            "tray",
            False,
        ),
        (
            act_requests.nav_visible(staff),
            "act_requests",
            "/act-requests",
            "Документы для АВР",
            "doc",
            False,
        ),
        # ИИ-разделы — ещё и с отметкой согласия сотрудника на их получателя (spec 0082).
        (mentor.open_for(staff, config), "mentor", "/mentor", "Наставник", "chat", False),
        # Демо-ссылки к показу 05.11 (#628): путь — внешний адрес из настроек.
        (
            bool(settings.demo_mentor_url) and not mentor.section_on(config),
            "mentor_link",
            settings.demo_mentor_url,
            "Наставник",
            "chat",
            True,
        ),
        (
            bool(settings.demo_codex_url),
            "codex_link",
            settings.demo_codex_url,
            "Кодекс отеля",
            "book",
            True,
        ),
        # 3D-витрина (spec 0069 §2.2) — менеджеру и службам продаж и бронирования.
        (showroom.nav_visible(staff, config), "showroom", "/showroom", "3D-витрина", "cube", False),
        # Демо-ссылка на 3D-витрину (#792) — только менеджеру и пока раздела нет.
        (
            is_manager and bool(settings.demo_3d_url) and not showroom.section_on(config),
            "model_3d_link",
            settings.demo_3d_url,
            "3D-модель",
            "cube",
            True,
        ),
        # Идеи сотрудников разработчику (spec 0071 §2) — всем, если включено у отеля.
        (ideas.open_for(staff, config), "ideas", "/ideas", ideas.NAV_TITLE, "bulb", False),
        # Служебные записки и подпись (spec 0077 §5) — всем, если включено у отеля.
        (memos.section_on(config), "memos", "/memos", memos.NAV_TITLE, "pen", False),
        (is_senior, "summary", "/summary", "Сводка дня", "chart", False),
        (is_manager, "knowledge", "/knowledge", "Справочник отеля", "book", False),
        (is_manager, "chat_look", "/chat-look", "Вид гостевого чата", "palette", False),
        (is_senior, "changes", "/changes", "Журнал изменений", "history", False),
        # Итоги по сотруднику (spec 0065 §2.3–§2.4) — при `ENABLE_STAFF_STATS`.
        (is_senior and stats.section_enabled(), "stats", "/stats", "Статистика", "trend", False),
        # Лист руководства (spec 0083 §2.5) — менеджеру, при `ENABLE_MANAGER_REPORT`.
        (is_manager and report.section_enabled(), "report", "/report", "Отчёт", "doc", False),
        (is_manager, "team", "/team", "Сотрудники", "people", False),
        # Тестовые данные (#740) — только staging демо-отеля и менеджер.
        (
            demo_data.nav_visible(staff),
            "demo_data",
            "/demo-data",
            "Тестовые данные",
            "upload",
            False,
        ),
    ]
    open_keys = cabinet_sections.open_sections(config)
    return [
        {
            "key": key,
            "href": path if key in _EXTERNAL_KEYS else f"/staff/{staff.tenant_slug}{path}",
            "title": title,
            "icon": icon,
            "demo": demo,
            "group": "admin" if key in _ADMIN_KEYS else "work",
            # Внешний сайт: новая вкладка, значок ↗, подсветки текущего нет.
            "external": key in _EXTERNAL_KEYS,
        }
        for visible, key, path, title, icon, demo in candidates
        if visible and key in open_keys
    ]


# Нижняя панель телефона (#635): до четырёх разделов + «Ещё» — первые видимые
# роли в этом порядке, с короткими подписями (пятая часть ширины 390 px).
# Остальные разделы, тема и выход — в листе «Ещё».
_BOTTOM_LABELS: Final = {
    "home": "Обзор",
    "requests": "Заявки",
    "checkin": "Заселение",
    "turnovers": "Уборка",
    "floors": "Этажи",
    "rooms": "Номера",
}
# У отеля с набором разделов (spec 0087) места, которые освободил набор, занимают его же
# разделы: панель из одного «Обзора» бесполезна. Без набора панель прежняя.
_SET_BOTTOM_LABELS: Final = _BOTTOM_LABELS | {
    "handover": "Смена",
    "memos": "Записки",
    "ideas": "Идеи",
    "mentor": "Наставник",
    "conversations": "Диалоги",
    "summary": "Сводка",
    "team": "Сотрудники",
}
_BOTTOM_SLOTS: Final = 4
# Счётчик у «Очереди заявок»: больше — «99+»; столько же строк и читается.
OPEN_COUNT_CAP: Final = 99


async def open_requests_count(staff: StaffContext, config: TenantConfig | None) -> int:
    """Открытые заявки (`new` + `in_progress`) служб сотрудника — число у пункта
    «Очередь заявок». Тот же срез, что у ленты очереди (spec 0045 §5; горничной —
    и по этажам, spec 0053 §2); читается под RLS тенанта запроса. Больше
    `OPEN_COUNT_CAP` не считает: на значке «99+». Очередь вне набора отеля — 0."""
    if not cabinet_sections.is_open(config, CabinetSection.REQUESTS):
        return 0
    categories = None if staff.sees_all_services else await requests_api.list_categories()
    allowed = None if categories is None else scope.allowed_category_ids(staff, categories)
    floor_scope = (
        None if categories is None else await floors.floor_scope_for(staff, config, categories)
    )
    requests = await requests_api.list_open_requests(
        limit=OPEN_COUNT_CAP + 1, category_ids=allowed, floor_scope=floor_scope
    )
    return len(requests)


def _count_label(count: int) -> str | None:
    if count <= 0:
        return None
    return f"{OPEN_COUNT_CAP}+" if count > OPEN_COUNT_CAP else str(count)


def shell_context(
    staff: StaffContext,
    template: str,
    config: TenantConfig | None,
    *,
    open_requests: int = 0,
    memos_waiting: int = 0,
    several_hotels: bool = False,
) -> dict[str, Any]:
    """Контекст каркаса для `layout.html`: меню, текущий пункт, карточка вошедшего,
    нижняя панель телефона. `several_hotels` — ссылка «Сменить отель» на выбор
    (`/staff/`, как на главной до #635); при одном членстве её нет."""
    items = nav_items(staff, config)
    active = _ACTIVE_BY_TEMPLATE.get(template)
    by_key = {item["key"]: item for item in items}
    labels = _SET_BOTTOM_LABELS if cabinet_sections.has_set(config) else _BOTTOM_LABELS
    bottom_keys = [key for key in labels if key in by_key][:_BOTTOM_SLOTS]
    rest = [item for item in items if item["key"] not in bottom_keys]
    name = staff.display_name.strip()
    can_open_request = "requests" in by_key and template != "new_request.html"
    return {
        "tenant_name": staff.tenant_name,
        "tenant_initial": (staff.tenant_name.strip()[:1] or "·").upper(),
        "several_hotels": several_hotels,
        "work": [item for item in items if item["group"] == "work"],
        "admin": [item for item in items if item["group"] == "admin"],
        "active": active,
        "open_count": _count_label(open_requests),
        # «Ждут меня» служебных записок (spec 0077 §5) — тем же значком.
        "memos_count": _count_label(memos_waiting),
        "bottom": [{**by_key[key], "short": labels[key]} for key in bottom_keys],
        "more_work": [item for item in rest if item["group"] == "work"],
        "more_admin": [item for item in rest if item["group"] == "admin"],
        # «Ещё» подсвечен, когда открыт раздел из него.
        "more_active": active is not None and active not in bottom_keys,
        # Круглая «+» — новая заявка; на самой её странице и без очереди в наборе отеля
        # (spec 0087) кнопка не нужна.
        "new_request_href": (
            f"/staff/{staff.tenant_slug}/requests/new" if can_open_request else None
        ),
        # Окно «Новая заявка» (#636) — там же, где «+»; поля оно берёт при открытии.
        "new_request_dialog": (
            new_request.form_paths(staff.tenant_slug) if can_open_request else None
        ),
        "user_name": name,
        "user_initial": (name[:1] or "·").upper(),
        "role_label": team.role_label(staff.role_key),
    }
