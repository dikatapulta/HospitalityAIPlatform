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
«Жалобы» (spec 0119) — службе жалоб и менеджеру, когда у отеля назначена служба жалоб.
«Продажи» (spec 0098) — при `TenantConfig.sales_enabled` и только с отметкой доступа
`sales_access` на членстве (`sales.py`). «Ответы на отзывы» (spec 0111) — при
`TenantConfig.review_replies.enabled` менеджеру и с отметкой `reviews_access`
(`reviews.py`). «Бюджеты» (spec 0093) — при
`TenantConfig.budgets_enabled` с отметкой `budget_access` или распорядителю подразделения:
это база модуля, поэтому флаг (`budgets.nav_open`) передаёт вызывающий.
Демо-ссылки «Наставник» и «Кодекс отеля» (#628) — всем, если задан адрес;
открываются в новой вкладке, и «Наставник»-ссылки нет, когда у отеля включён
настоящий раздел; демо-ссылка «3D-модель» (#792) — так же, но только менеджеру и
пока у отеля нет раздела «3D-витрина» (spec 0069: менеджеру и службам продаж и
бронирования, при `TenantConfig.showroom.enabled`).
Названия, порядок и выключатели разделов — `section_list.py`, здесь — права (`_rights`).
Поверх всего — набор разделов отеля (`TenantConfig.cabinet_sections`, spec 0087):
раздел вне набора не показывается никому, а прямой адрес закрывает `sections.py`;
экран набора «Разделы отеля» — только суперадмину и при любом наборе
(`hotel_sections.py`).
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
from hospitality.staff_portal import (
    act_requests,
    catalog,
    complaint_rights,
    conversations,
    demo_data,
    floors,
    ideas,
    mentor,
    new_request,
    reviews,
    sales,
    scope,
    section_list,
    showroom,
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
    "arrival_slips.html": "checkin",
    "prearrival_form.html": "checkin",
    "conversations.html": "conversations",
    "conversation.html": "conversations",
    "complaints.html": "complaints",
    "complaint_report.html": "complaints",
    "complaint.html": "complaints",
    "complaint_new.html": "complaints",
    "turnovers.html": "turnovers",
    "floors.html": "floors",
    "catalog.html": "catalog",
    "act_requests.html": "act_requests",
    "mentor_chat.html": "mentor",
    "mentor_codex.html": "mentor",
    "mentor_stats.html": "mentor",
    "mentor_results.html": "mentor",
    "mentor_lesson.html": "mentor",
    "mentor_lesson_results.html": "mentor",
    "welcome.html": "welcome",
    "welcome_start.html": "welcome",
    "welcome_step.html": "welcome",
    "welcome_test.html": "welcome",
    "welcome_week.html": "welcome",
    "welcome_manage.html": "welcome",
    "welcome_manage_week.html": "welcome",
    "welcome_manage_course.html": "welcome",
    "welcome_manage_people.html": "welcome",
    "welcome_manage_translation.html": "welcome",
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
    "memo_archive.html": "memos",
    "memo_assignments.html": "memos",
    "memo_banquets.html": "memos",
    "memo_banquet_new.html": "memos",
    "memo_banquet_event.html": "memos",
    "memo_calendar.html": "memos",
    "demo_handover.html": "handover",
    "handover.html": "handover",
    "handover_print.html": "handover",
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
    "sales.html": "sales",
    "sales_inquiry.html": "sales",
    "sales_client.html": "sales",
    "sales_sheets.html": "sales_sheets",
    "reviews.html": "reviews",
    "review_settings.html": "reviews",
    "budgets.html": "budgets",
    "budget_purchase.html": "budgets",
    "hotel_sections.html": section_list.SCREEN_KEY,
}

# Вложенные страницы (#1428): в приложении кабинета (`display: standalone`) на компьютере
# и iPhone своей «назад» у браузера нет — каркас рисует стрелку в раздел меню страницы
# (`_ACTIVE_BY_TEMPLATE`). Ссылка на раздел, а не `history.back()`: со ссылки уведомления
# истории нет. Верхние разделы и их вкладки — без стрелки: там меню и нижняя панель.
_NESTED_TEMPLATES: Final = frozenset(
    {
        "new_request.html",
        "arrival_slips.html",
        "prearrival_form.html",
        "conversation.html",
        "complaint.html",
        "complaint_new.html",
        "memo_card.html",
        "memo_draft.html",
        "memo_print.html",
        "memo_demand.html",
        "memo_demand_new.html",
        "memo_explanation.html",
        "memo_banquet_new.html",
        "memo_banquet_event.html",
        "handover_print.html",
        "sales_inquiry.html",
        "sales_client.html",
        "budget_purchase.html",
    }
)


def _rights(
    staff: StaffContext, config: TenantConfig | None, *, budgets: bool
) -> dict[CabinetSection, bool]:
    """Кому раздел положен по уровню, службе и согласию. Строка есть у каждого раздела:
    новый без неё — `KeyError` на любой странице, а не пункт у всех молча. `budgets` —
    у сотрудника есть «Бюджеты» (отметка или подразделение, `budgets.nav_open`): это база
    модуля, а не членство, поэтому его спрашивает вызывающий."""
    is_reception = can_check_in(staff)
    is_manager = staff.role_key is StaffRole.MANAGER
    # Сводка и журнал старшего — по его службам (spec 0045 §3).
    is_senior = is_manager or staff.role_key is StaffRole.SENIOR
    # Выезды и уборка — ресепшен, хаускипинг и менеджер (spec 0046 §4).
    can_see_turnovers = turnovers.rights_for(staff).can_view
    return {
        CabinetSection.HOME: True,
        CabinetSection.REQUESTS: True,
        CabinetSection.CHECKIN: is_reception,
        CabinetSection.CONVERSATIONS: conversations.can_view(staff),
        # Жалобы (spec 0119 §3) — служба жалоб и менеджер; ресепшен — нет: жалуются и на стойку.
        CabinetSection.COMPLAINTS: complaint_rights.can_read(staff, config),
        CabinetSection.TURNOVERS: can_see_turnovers,
        CabinetSection.ROOMS: can_see_turnovers,
        # Этажи — те же ресепшен, хаускипинг и менеджер (spec 0053 §5).
        CabinetSection.FLOORS: floors.rights_for(staff).can_view,
        # Находку пишет горничная, ищет ресепшен (#604).
        CabinetSection.LOST_FOUND: True,
        CabinetSection.HANDOVER: is_reception,
        CabinetSection.CATALOG: bool(catalog.editable_catalogs(staff, config)),
        CabinetSection.ACT_REQUESTS: act_requests.nav_visible(staff),
        # ИИ-разделы — ещё и с отметкой согласия сотрудника на их получателя (spec 0082).
        CabinetSection.MENTOR: mentor.open_for(staff, config),
        # Курс новичка (spec 0118 §5) открыть можно всем и всегда: модели и отметки в нём нет.
        CabinetSection.WELCOME: True,
        CabinetSection.MENTOR_LINK: True,
        CabinetSection.CODEX_LINK: True,
        CabinetSection.IDEAS: ideas.open_for(staff, config),
        # 3D-витрина (spec 0069 §2.2) — менеджеру и службам продаж и бронирования.
        CabinetSection.SHOWROOM: showroom.nav_visible(staff, config),
        CabinetSection.MODEL_3D_LINK: is_manager,
        # «Продажи» (spec 0098 §9) — только с отметкой доступа: уровень прав не даёт.
        CabinetSection.SALES: staff.sales_access.has_any,
        # «Листы для служб» (spec 0098 §6) — службы-получатели листа и менеджер.
        CabinetSection.SALES_SHEETS: sales.sheets_recipient(staff, config),
        # «Ответы на отзывы» (spec 0111 §4) — менеджеру; остальным — с отметками доступа и
        # согласия.
        CabinetSection.REVIEWS: reviews.nav_visible(staff),
        CabinetSection.MEMOS: True,
        # Табель — только с отметкой `timesheet_access` (spec 0096 §8): уровень прав не даёт.
        CabinetSection.TIMESHEET: staff.timesheet_access is not None,
        # Бюджеты — с отметкой `budget_access` или распорядителю подразделения (spec 0093 §6).
        CabinetSection.BUDGETS: budgets,
        CabinetSection.SUMMARY: is_senior,
        CabinetSection.KNOWLEDGE: is_manager,
        CabinetSection.CHAT_LOOK: is_manager,
        CabinetSection.CHANGES: is_senior,
        CabinetSection.STATS: is_senior,
        CabinetSection.REPORT: is_manager,
        CabinetSection.TEAM: is_manager,
        CabinetSection.DEMO_DATA: demo_data.nav_visible(staff),
    }


def nav_items(
    staff: StaffContext, config: TenantConfig | None, *, budgets: bool = False
) -> list[dict[str, Any]]:
    """Разделы, открытые роли, в порядке меню (`section_list.SECTIONS`).

    `config` — конфиг отеля (None до онбординга): «Товары и меню» есть, только
    пока каталог room service открыт и сотрудник вправе его править; раздел вне
    набора отеля не показывается никому (spec 0087). Экран самого набора — мимо
    него и только суперадмину: иначе набор нельзя было бы вернуть.
    """
    base = f"/staff/{staff.tenant_slug}"
    open_keys = cabinet_sections.open_sections(config)
    on_keys = section_list.switched_on(config, staff.tenant_slug)
    rights = _rights(staff, config, budgets=budgets)
    items = [
        {
            "key": entry.key.value,
            "href": section_list.external_url(entry.key) if entry.external else base + entry.path,
            "title": entry.title,
            "icon": entry.icon,
            "demo": section_list.is_demo(entry, config),
            "group": "admin" if entry.admin else "work",
            # Внешний сайт: новая вкладка, значок ↗, подсветки текущего нет.
            "external": entry.external,
        }
        for entry in section_list.SECTIONS
        if entry.key in open_keys and entry.key in on_keys and rights[entry.key]
    ]
    if any(item["key"] == "mentor" for item in items):
        # Welcome-тренинг живёт внутри «Наставника» — вкладкой (`mentor.build_page`); своим
        # пунктом он только там, где «Наставника» нет.
        items = [item for item in items if item["key"] != "welcome"]
    if staff.role_key is StaffRole.MANAGER and staff.is_platform_admin:
        items.append(
            {
                "key": section_list.SCREEN_KEY,
                "href": base + section_list.SCREEN_PATH,
                "title": section_list.SCREEN_TITLE,
                "icon": "eye",
                "demo": False,
                "group": "admin",
                "external": False,
            }
        )
    return items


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
    "welcome": "Тренинг",
    "conversations": "Диалоги",
    "complaints": "Жалобы",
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


def count_label(count: int) -> str | None:
    """Число для значка и подписи; нечего считать — None."""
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
    tails_departed: int = 0,
    several_hotels: bool = False,
    budgets: bool = False,
) -> dict[str, Any]:
    """Контекст каркаса для `layout.html`: меню, текущий пункт, карточка вошедшего,
    нижняя панель телефона, стрелка в раздел у вложенной страницы. `several_hotels` —
    ссылка «Сменить отель» на выбор (`/staff/`, как на главной до #635); при одном
    членстве её нет."""
    items = nav_items(staff, config, budgets=budgets)
    active = _ACTIVE_BY_TEMPLATE.get(template)
    by_key = {item["key"]: item for item in items}
    if active == "welcome" and "mentor" in by_key:
        active = "mentor"
    labels = _SET_BOTTOM_LABELS if cabinet_sections.has_set(config) else _BOTTOM_LABELS
    bottom_keys = [key for key in labels if key in by_key][:_BOTTOM_SLOTS]
    rest = [item for item in items if item["key"] not in bottom_keys]
    name = staff.display_name.strip()
    can_open_request = "requests" in by_key and template != "new_request.html"
    # Раздела нет в меню роли или набора отеля — нет и стрелки: она не ведёт в «нет доступа».
    parent = by_key.get(active) if active is not None and template in _NESTED_TEMPLATES else None
    return {
        "tenant_name": staff.tenant_name,
        "tenant_initial": (staff.tenant_name.strip()[:1] or "·").upper(),
        "several_hotels": several_hotels,
        "work": [item for item in items if item["group"] == "work"],
        "admin": [item for item in items if item["group"] == "admin"],
        "active": active,
        "open_count": count_label(open_requests),
        # «Ждут меня» служебных записок (spec 0077 §5) — тем же значком.
        "memos_count": count_label(memos_waiting),
        # Хвосты выехавших гостей (spec 0103 §5) — у «Передачи смены» тем же значком.
        "tails_count": count_label(tails_departed),
        "bottom": [{**by_key[key], "short": labels[key]} for key in bottom_keys],
        "more_work": [item for item in rest if item["group"] == "work"],
        "more_admin": [item for item in rest if item["group"] == "admin"],
        # «Ещё» подсвечен, когда открыт раздел из него.
        "more_active": active is not None and active not in bottom_keys,
        # Стрелка «← <раздел>» вверху вложенной страницы (#1428); None — верхний раздел.
        "back": {"href": parent["href"], "label": parent["title"]} if parent else None,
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
        # Свой логин под именем (#1816): вошедший по «Запомнить меня» его забывает.
        # Учётка без логина — None, строки нет. PII: только в разметку, не в логи.
        "user_login": staff.login,
        "role_label": team.role_label(staff.role_key, platform_admin=staff.is_platform_admin),
    }
