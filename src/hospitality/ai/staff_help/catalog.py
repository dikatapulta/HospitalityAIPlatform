"""Каталог страниц «Помощника» — куда ведёт «Показать, где это» (spec 0094 §2, §4).

Ключ → маршрут внутри отеля, элемент `data-hint="…"` в шаблоне и правило доступа. Адрес
модель не пишет: она называет ключ из доступных сотруднику, ссылку собирает сервер —
`/staff/<slug>/<путь>#hint=<элемент>`. Правило — те же проверки, что у самой страницы:
уровень (`require_role` страницы), флаг раздела, набор разделов отеля (spec 0087),
хранитель архива; что они совпадают, сверяет тест по ответам самих страниц. Новый ключ —
строка здесь, элемент `data-hint` в шаблоне и строка `test_catalog.py`.
"""

from __future__ import annotations

import enum
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.memos import api as memos_api
from hospitality.platform import cabinet_sections
from hospitality.platform.cabinet_sections import CabinetSection
from hospitality.platform.config import TenantConfig
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.ports.web_push import web_push_or_none


class Access(enum.Enum):
    """Кому открыта страница — по её собственной проверке."""

    # `memos.any_role` + `memos.require_section`.
    MEMOS = enum.auto()
    # То же + `memos_people.can_demand`: старший и менеджер, не суперадмин.
    MEMOS_DEMAND = enum.auto()
    # То же + `memos.manages_templates`: менеджер.
    MEMOS_MANAGER = enum.auto()
    # То же + `memos_api.is_archive_keeper`: хранитель или суперадмин.
    MEMOS_KEEPER = enum.auto()
    # `pages.manager_role` страницы «Сотрудники».
    MANAGER = enum.auto()
    # Пункт «Уведомления» каркаса: пуш настроен на деплойменте.
    PUSH = enum.auto()
    # `welcome.require_section`: шаги — всем, дела новичков — старшему и менеджеру, остальные
    # экраны тренинга — менеджеру (spec 0118 §13).
    WELCOME = enum.auto()
    WELCOME_SENIOR = enum.auto()
    WELCOME_MANAGER = enum.auto()
    # `complaint_rights.recording_on`: любой сотрудник, пока жалобы у отеля включены (spec 0119).
    COMPLAINT_RECORD = enum.auto()
    # `complaint_rights.can_read`: служба жалоб и менеджер.
    COMPLAINTS = enum.auto()


@dataclass(frozen=True)
class CatalogPage:
    key: str
    # Путь внутри отеля, без ведущей «/»; пусто — главная.
    path: str
    hint: str
    # Подпись ссылки — что откроется.
    label: str
    # Что на странице — для модели.
    about: str
    access: Access
    section: CabinetSection | None


@dataclass(frozen=True)
class PageLink:
    href: str
    label: str


_M: Final = CabinetSection.MEMOS
_W: Final = CabinetSection.WELCOME
_C: Final = CabinetSection.COMPLAINTS
_WELCOME: Final = frozenset({Access.WELCOME, Access.WELCOME_SENIOR, Access.WELCOME_MANAGER})
# `memos_people.ADDRESSEE_ROLES`: кто требует объяснение.
_DEMAND_ROLES: Final = (StaffRole.SENIOR, StaffRole.MANAGER)
CATALOG: Final[tuple[CatalogPage, ...]] = (
    CatalogPage(
        "memos_waiting", "memos/waiting", "memos-tab-waiting", "«Ждут меня»",
        "Memos tab with what waits for this employee's signature or answer and demands to them.",
        Access.MEMOS, _M,
    ),
    CatalogPage(
        "memo_new", "memos", "memo-new", "«Новая записка»",
        "The «Новая записка» button that starts a new memo draft.",
        Access.MEMOS, _M,
    ),
    CatalogPage(
        "memos_mine", "memos/mine", "memos-tab-mine", "«Мои»",
        "Memos tab with the employee's own memos and drafts.",
        Access.MEMOS, _M,
    ),
    CatalogPage(
        "memos_all", "memos/all", "memos-tab-all", "«Все»",
        "Memos tab with every memo the employee takes part in, with search and filters.",
        Access.MEMOS, _M,
    ),
    CatalogPage(
        "memo_signature_sample", "memos/signature", "memo-signature-sample", "«Образец подписи»",
        "«Моя подпись»: the block where the employee draws or uploads the signature sample.",
        Access.MEMOS, _M,
    ),
    CatalogPage(
        "memo_signature_device", "memos/signature", "memo-signature-device",
        "«Устройство для подписи»",
        "«Моя подпись»: the block to bind this device for signing and to unbind devices.",
        Access.MEMOS, _M,
    ),
    CatalogPage(
        "memo_explanation_new", "memos", "memo-explanation-new", "«Новая объяснительная»",
        "The «Новая объяснительная» button: an explanation on the employee's own initiative.",
        Access.MEMOS, _M,
    ),
    CatalogPage(
        "memo_demand_new", "memos", "memo-demand-new", "«Затребовать объяснение»",
        "The «Затребовать объяснение» button: demand a written explanation from an employee.",
        Access.MEMOS_DEMAND, _M,
    ),
    CatalogPage(
        "memo_templates", "memos/templates", "memo-templates", "«Шаблоны»",
        "Memo templates and the print logo of the hotel.",
        Access.MEMOS_MANAGER, _M,
    ),
    CatalogPage(
        "memo_archive", "memos/archive", "memos-tab-archive", "«Архив»",
        "The monthly memo archive download.",
        Access.MEMOS_KEEPER, _M,
    ),
    CatalogPage(
        "team_invite", "team", "team-invite", "«Пригласить»",
        "«Сотрудники»: the «Пригласить» button that invites a new employee.",
        Access.MANAGER, CabinetSection.TEAM,
    ),
    CatalogPage(
        "team_members", "team", "team-members", "«Состав отеля»",
        "«Сотрудники»: the staff list — «Изменить», «Сбросить пароль», «Сбросить подпись», "
        "AI consent checkmarks.",
        Access.MANAGER, CabinetSection.TEAM,
    ),
    CatalogPage(
        "push", "", "push", "«Уведомления»",
        "The «Уведомления» item of the profile menu (on a phone — in «Ещё»): phone notifications.",
        Access.PUSH, None,
    ),
    CatalogPage(
        "welcome", "welcome", "welcome-page", "«Welcome-тренинг»",
        "Newcomer training: the employee's own steps, the check and the first week tasks.",
        Access.WELCOME, _W,
    ),
    CatalogPage(
        "welcome_week", "welcome/manage/week", "welcome-week", "«Первая неделя» новичков",
        "First week tasks of newcomers with the «Подтвердить» buttons.",
        Access.WELCOME_SENIOR, _W,
    ),
    CatalogPage(
        "welcome_newcomers", "welcome/manage", "welcome-newcomers", "«Новички»",
        "Who takes the newcomer training, on which step; assign it or take it off.",
        Access.WELCOME_MANAGER, _W,
    ),
    CatalogPage(
        "welcome_course", "welcome/manage/course", "welcome-course", "«Курс»",
        "Upload or replace the newcomer training course as one zip file.",
        Access.WELCOME_MANAGER, _W,
    ),
    CatalogPage(
        "welcome_people", "welcome/manage/people", "welcome-people", "«Люди»",
        "Names and photos on the training cards: change or remove a person.",
        Access.WELCOME_MANAGER, _W,
    ),
    CatalogPage(
        "welcome_translation", "welcome/manage/translation", "welcome-translation", "«Перевод»",
        "Kazakh text of the training next to Russian; mark it as checked.",
        Access.WELCOME_MANAGER, _W,
    ),
    CatalogPage(
        "complaint_new", "complaints/new", "complaint-text", "«Записать жалобу»",
        "Record a guest complaint in the guest's words; any employee can.",
        Access.COMPLAINT_RECORD, _C,
    ),
    CatalogPage(
        "complaints", "complaints", "complaints-list", "«Жалобы»",
        "Guest complaints, open and resolved: take a case, write measures and outcome, close it.",
        Access.COMPLAINTS, _C,
    ),
)  # fmt: skip
PAGES: Final[dict[str, CatalogPage]] = {page.key: page for page in CATALOG}

# Страница, на которой стоит сотрудник, → ключ (spec 0094 §3 п. 2): первый ключ пути, а
# «Служебные записки» без вкладки — это «Ждут меня». Путь "" у «Уведомлений» — лишь место
# кнопки в меню профиля: главная отеля своего ключа не имеет.
_CURRENT: Final[dict[str, str]] = {
    **{page.path: page.key for page in reversed(CATALOG) if page.path},
    "memos": "memos_waiting",
}


def hotel_allows(page: CatalogPage, config: TenantConfig) -> bool:
    """Часть правила, общая для всех сотрудников отеля: раздел включён и открыт набором."""
    if page.section is not None and not cabinet_sections.is_open(config, page.section):
        return False
    if page.access is Access.PUSH:
        return web_push_or_none() is not None
    if page.access is Access.MANAGER:
        return True
    if page.access in _WELCOME:
        return config.mentor_welcome_enabled
    if page.access is Access.COMPLAINT_RECORD:
        return config.complaints.enabled
    if page.access is Access.COMPLAINTS:
        return config.complaints.service_key is not None
    return config.memos_enabled


async def is_open(page: CatalogPage, staff: StaffContext, config: TenantConfig) -> bool:
    """Открыта ли страница этому сотруднику в этом отеле — как её собственная проверка."""
    if not hotel_allows(page, config):
        return False
    match page.access:
        case Access.MEMOS | Access.PUSH | Access.WELCOME | Access.COMPLAINT_RECORD:
            return True
        case Access.WELCOME_SENIOR:
            return staff.role_key in (StaffRole.SENIOR, StaffRole.MANAGER)
        case Access.MEMOS_DEMAND:
            return not staff.is_platform_admin and staff.role_key in _DEMAND_ROLES
        case Access.MEMOS_MANAGER | Access.MANAGER | Access.WELCOME_MANAGER:
            return staff.role_key is StaffRole.MANAGER
        case Access.COMPLAINTS:
            by = feedback_api.ComplaintStaff(
                actor=staff.actor(), is_manager=staff.role_key is StaffRole.MANAGER
            )
            return feedback_api.reads_complaints(config.complaints, by)
        case Access.MEMOS_KEEPER:
            return await memos_api.is_archive_keeper(staff)


async def available_pages(staff: StaffContext, config: TenantConfig) -> list[CatalogPage]:
    """Страницы каталога, открытые сотруднику, в порядке каталога."""
    return [page for page in CATALOG if await is_open(page, staff, config)]


def current_page_key(path: str, tenant_slug: str, available: Sequence[CatalogPage]) -> str | None:
    """Путь текущей страницы → ключ каталога; чужой отель, другая страница — None."""
    prefix = f"/staff/{tenant_slug}"
    clean = path.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    if clean != prefix and not clean.startswith(prefix + "/"):
        return None
    key = _CURRENT.get(clean[len(prefix) :].lstrip("/"))
    return key if key in {page.key for page in available} else None


def link(page: CatalogPage, tenant_slug: str) -> PageLink:
    """Ссылка «Показать, где это» для отеля сотрудника."""
    base = f"/staff/{tenant_slug}"
    href = f"{base}/{page.path}" if page.path else base
    return PageLink(href=f"{href}#hint={page.hint}", label=page.label)
