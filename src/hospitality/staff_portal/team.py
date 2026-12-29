"""Данные страницы «Сотрудники» (spec 0033 §7, PR F серии #48; spec 0037 §5).

Собирает контекст `team.html`: список членств тенанта (имя, логин, уровень,
службы, статус, активность), форма приглашения с уровнем и службами (spec 0045
§6), ожидающие и недавно истёкшие приглашения с «Новой ссылкой» (spec 0037 §4) и
«как войти» — общий адрес входа, код отеля и прямая ссылка на кабинет. «Сбросить
пароль» — у сотрудника и старшего, под суперадмином — у всех, и «Стереть учётку»
(spec 0044 §4–§5, #944); галочки согласия на ИИ-разделы — при включённом разделе
(spec 0082). Действия — `team_api.py`; маршрут страницы — `management_pages.py`.
Здесь только чтение через `platform/` (R-5) и подписи для UI.

Здесь же живут подписи уровней всего кабинета (`role_label`): уровень — понятие
состава команды, а показывают его и выбор отеля, и главная, и этот список —
один словарь на все три места (P-12); суперадмину вместо уровня — «Суперадмин»
(#1332). Службы — категории заявок отеля (spec 0045 §2): их названия страница
берёт у модуля requests.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime, tzinfo
from typing import Any, Final

from hospitality.modules.requests import api as requests_api
from hospitality.platform import staff_invite_reissue, staff_invites, staff_push, staff_team
from hospitality.platform.models import (
    MAX_DISPLAY_NAME_CHARS,
    MAX_JOB_TITLE_CHARS,
    MAX_MEMO_STAGE,
    AiRecipient,
    MembershipStatus,
    StaffRole,
    UserStatus,
)
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_services import RECEPTION_SERVICE_KEY, normalize_service_keys
from hospitality.platform.staff_superadmin import MANAGER_RESETTABLE_ROLES
from hospitality.shared.config import get_settings
from hospitality.shared.db import utc_now
from hospitality.shared.ports.web_push import web_push_or_none
from hospitality.staff_portal import (
    ai_consent,
    budgets,
    memos,
    queue,
    reviews,
    sales,
    staff_help,
    timesheet,
)

# Часовой пояс отеля и формат локального времени — общий помощник кабинета
# (`checkin.py`): третьей копии правила «конфиг тенанта → пояс, иначе UTC»
# в пакете быть не должно.
from hospitality.staff_portal.checkin import format_local, hotel_zone

ROLE_LABELS: Final[dict[StaffRole, str]] = {
    StaffRole.STAFF: "Сотрудник",
    StaffRole.SENIOR: "Старший службы",
    StaffRole.MANAGER: "Менеджер отеля",
}

# Суперадмин входит с членством `manager` (spec 0044 §2), но под его именем — своя роль,
# а не «Менеджер отеля» (слово основателя 07.12, #1332). Только подпись: права — от членства.
SUPERADMIN_LABEL: Final = "Суперадмин"

# Что уровень открывает — подсказка под выбором в форме приглашения: менеджер
# выбирает уровень раз в жизни сотрудника и не обязан помнить матрицу
# docs/RBAC.md.
ROLE_DESCRIPTIONS: Final[dict[StaffRole, str]] = {
    StaffRole.STAFF: "заявки своих служб.",
    StaffRole.SENIOR: "заявки своих служб, сводка дня и журнал изменений по ним.",
    StaffRole.MANAGER: "все заявки, сотрудники, справочник и сводка.",
}

# «Изменить имя» (#1335; тексты — запись founder-review PR #1339). Порядок «Фамилия Имя» —
# по нему главная здоровается по имени (#1877).
NAME_LABEL: Final = "Фамилия и имя"
NAME_EXAMPLE: Final = "Иванова Анна"
NAME_HINT: Final = (
    "Так сотрудник подписан в кабинете и в новых записках. В подписанных раньше записках "
    "остаётся имя на день подписи. Новому человеку на ту же должность — новое приглашение, "
    "а не новое имя."
)
NAME_SAVE: Final = "Сохранить имя"
# Правка осталась в своей форме, а нажата другая кнопка (#1813; тексты — запись
# founder-review PR #1815).
NAME_UNSAVED: Final = f"Новое имя ещё не сохранено. Нажмите «{NAME_SAVE}»."
ACCESS_SAVE: Final = "Сохранить уровень и службы"
ACCESS_UNSAVED: Final = f"Уровень и службы ещё не сохранены. Нажмите «{ACCESS_SAVE}»."

# Должность для печати записок (spec 0077 §5.1; тексты — запись founder-review PR #1232).
JOB_TITLE_LABEL: Final = "Должность"
JOB_TITLE_HINT: Final = (
    "Печатается в служебных записках перед именем. Пусто — на печати уровень и службы."
)
JOB_TITLE_SAVE: Final = "Сохранить должность"
JOB_TITLE_UNSAVED: Final = f"Новая должность ещё не сохранена. Нажмите «{JOB_TITLE_SAVE}»."
JOB_TITLE_FAILED: Final = "Не получилось сохранить. Попробуйте ещё раз."

# Этап подписи записок (spec 0077 §3.0, #1278; тексты — founder-review PR #1280).
MEMO_STAGE_LABEL: Final = "Этап подписи записок"
MEMO_STAGE_NONE: Final = "—"
MEMO_STAGE_REQUIRED: Final = "Обязательный — сам добавляется в каждую записку"
MEMO_STAGE_HINT: Final = (
    "Записка идёт к получателям по возрастанию номера этапа. Без номера сотрудника нельзя "
    "выбрать получателем. Обязательный добавляется сам в записки тех, у кого этап ниже "
    "или нет этапа, и снять его нельзя."
)
MEMO_STAGE_SAVE: Final = "Сохранить этап"
MEMO_STAGE_UNSAVED: Final = f"Изменения этапа ещё не сохранены. Нажмите «{MEMO_STAGE_SAVE}»."
MEMO_STAGE_CHIP: Final = "этап {stage}"
MEMO_STAGE_CHIP_REQUIRED: Final = "этап {stage}, обязательный"
# Отметка «Руководство» у старшего (#1394; тексты — ответ основателя 10.12 через консультанта).
LEADERSHIP_LABEL: Final = "Руководство — объяснение требует только руководство"
LEADERSHIP_HINT: Final = (
    "Объяснение у отмеченного может затребовать менеджер или другой из руководства, у кого "
    "этап подписи выше. Остальные старшие его в списке не увидят."
)
LEADERSHIP_CHIP: Final = "руководство"

# Пароль того, кто действует, перед рычагами маршрута записок (sec#44; тексты — запись
# founder-review PR #1625): подсказка под полем «Ваш пароль».
_CONFIRM: Final = "Подтвердите своим паролем, что это делаете вы."
NAME_PASSWORD_HINT: Final = f"Имя стоит в маршруте записок и на печатном листе. {_CONFIRM}"
JOB_TITLE_PASSWORD_HINT: Final = (
    f"Должность стоит на печатном листе записки рядом с именем. {_CONFIRM}"
)
MEMO_STAGE_PASSWORD_HINT: Final = (
    f"Этап решает, чьи записки человек читает и подписывает. {_CONFIRM}"
)
SIGNATURE_RESET_PASSWORD_HINT: Final = (
    "Привязанные устройства и образец подписи удалятся — сотрудник настроит подпись заново. "
    f"{_CONFIRM}"
)
SIGNATURE_RESET_SUBMIT: Final = "Сбросить подпись"
SEAT_INVITE_PASSWORD_HINT: Final = (
    f"С должностью или этапом подписи человек сразу будет получать записки. {_CONFIRM}"
)
SEAT_REISSUE_PASSWORD_HINT: Final = (
    f"Кто откроет ссылку, войдёт с должностью и этапом подписи из приглашения. {_CONFIRM}"
)

# Хранитель архива записок (spec 0088 §3; тексты — запись founder-review PR #1238).
KEEPER_NOTE: Final = "хранитель архива записок"
KEEPER_SET: Final = "Сделать хранителем архива"
KEEPER_REMOVE: Final = "Снять с архива"
KEEPER_SET_CONFIRM: Final = (
    "Сделать хранителем архива: {name}? Каждый месяц этот сотрудник сможет скачать все "
    "завершённые записки отеля. Назначайте только по приказу отеля."
)
KEEPER_REMOVE_CONFIRM: Final = (
    "Снять с архива: {name}? Скачивать архив записок этот сотрудник больше не сможет."
)

# Кому напомнить включить уведомления на телефоне (#1362; тексты — founder-review PR #1364).
PUSH_ON: Final = "уведомления на телефоне: есть"
PUSH_OFF: Final = "уведомления на телефоне: нет"


def role_label(role: StaffRole, *, platform_admin: bool = False) -> str:
    if platform_admin:
        return SUPERADMIN_LABEL
    # Фолбэк на value: новый уровень без перевода не должен ронять страницу 500-кой.
    return ROLE_LABELS.get(role, role.value)


def role_choices() -> list[dict[str, str]]:
    """Уровни для формы приглашения и правки — в порядке возрастания прав."""
    return [
        {"key": role.value, "label": role_label(role), "description": ROLE_DESCRIPTIONS[role]}
        for role in (StaffRole.STAFF, StaffRole.SENIOR, StaffRole.MANAGER)
    ]


def service_choices(
    categories: list[requests_api.RequestCategoryRead],
) -> list[dict[str, str]]:
    """Службы отеля для галочек: ресепшен первым — у него особое право, остальные
    в порядке `list_categories` (по ключу), как чипсы очереди."""
    ordered = sorted(categories, key=lambda category: category.key != RECEPTION_SERVICE_KEY)
    return [{"key": category.key, "name": category.name} for category in ordered]


def services_label(service_keys: list[str], names: dict[str, str]) -> str:
    """«Уборка и бельё · Прачечная». Ключ без категории (её удалили руками)
    показывается как есть: менеджер должен увидеть, что служба странная."""
    return " · ".join(names.get(key, key) for key in service_keys)


async def normalized_service_keys(role: StaffRole, service_keys: list[str]) -> list[str]:
    """Службы из формы — к записи, по категориям ЭТОГО отеля (spec 0045 §6).

    Категории читает кабинет (контекст тенанта запроса), правило — у ядра
    (`staff_services.normalize_service_keys`, ERR-AUTH-015): ядро модуль
    requests не импортирует (R-5).
    """
    known = {category.key for category in await requests_api.list_categories()}
    return normalize_service_keys(role, service_keys, known_service_keys=known)


def _public_url(path: str) -> str:
    """Абсолютный URL кабинета (канон `checkin.bind_link_url`): ссылки
    менеджер пересылает сам — в них обязан быть полный адрес инсталляции."""
    return f"{get_settings().public_base_url.rstrip('/')}{path}"


def invite_url(token: str) -> str:
    return _public_url(f"/staff/invite/{token}")


def reset_url(token: str) -> str:
    """Ссылка нового пароля (spec 0044 §4) — абсолютная, как приглашение."""
    return _public_url(f"/staff/reset/{token}")


def _status_label(member: staff_team.TenantMemberView) -> str:
    """Одна подпись на две величины (членство и учётка) — см. `TenantMemberView`."""
    if member.user_status is not UserStatus.ACTIVE:
        return "отключён"
    if member.membership_status is not MembershipStatus.ACTIVE:
        return "доступ отозван"
    return "активен"


def _last_active_label(moment: datetime | None, now: datetime) -> str:
    """Активность крупными мазками: менеджеру важно «заходит / не заходит»,
    а не минуты (минутный возраст — у карточек очереди)."""
    if moment is None:
        return "не заходил"
    days = (now - moment).days
    if days <= 0:
        return "сегодня"
    if days == 1:
        return "вчера"
    return f"{days} дн назад"


def _member_row(
    member: staff_team.TenantMemberView,
    staff: StaffContext,
    now: datetime,
    service_names: dict[str, str],
    *,
    zone: tzinfo,
    memos_on: bool = False,
    timesheet_on: bool = False,
    budgets_on: bool = False,
    sales_on: bool = False,
    reviews_on: bool = False,
    ai_recipients: Sequence[AiRecipient] = (),
    push_members: frozenset[uuid.UUID] | None = None,
) -> dict[str, Any]:
    active = (
        member.membership_status is MembershipStatus.ACTIVE
        and member.user_status is UserStatus.ACTIVE
    )
    is_self = member.user_id == staff.user_id
    # Строку суперадмина не трогает никто (ERR-AUTH-013, spec 0044 §2); его
    # кнопки — у остальных строк и только под учёткой суперадмина.
    touchable = not is_self and not member.is_platform_admin
    superadmin = staff.is_platform_admin and touchable
    # Пароль менеджера, хранителя архива и того, у кого доступ к табелю или бюджетам,
    # сбрасывает только суперадмин (#944, spec 0088 §3, spec 0096 §8, spec 0093 §6).
    resettable = staff.is_platform_admin or (
        member.role_key in MANAGER_RESETTABLE_ROLES
        and not member.memo_archive_keeper
        and member.timesheet_access is None
        and member.budget_access is None
    )
    return {
        "user_id": str(member.user_id),
        "display_name": member.display_name,
        "login": member.login,
        "role_key": member.role_key.value,
        "role_label": role_label(member.role_key, platform_admin=member.is_platform_admin),
        "service_keys": member.service_keys,
        "services_label": services_label(member.service_keys, service_names),
        # Сотрудник и старший без служб — переходное состояние после миграции
        # 0033 (spec 0045 §7): с разделением очереди такой не увидит заявок.
        "needs_services": active
        and member.role_key is not StaffRole.MANAGER
        and not member.service_keys,
        "status_label": _status_label(member),
        "last_active_label": _last_active_label(member.last_active_at, now),
        # Карточка приглашения — пропуск на предъявителя (#1135): по времени принятия
        # менеджер сверяет, что вошёл тот, кому её дали.
        "invite_accepted_local": format_local(member.invite_accepted_at, zone)
        if member.invite_accepted_at is not None
        else None,
        # Зелёная точка строки — активен и уже входил; серая — не входил или отключён.
        "has_entered": member.last_active_at is not None,
        # Подписка телефона в этом отеле (#1362); пуша на контуре нет — отметки нет.
        "push_label": (PUSH_ON if member.user_id in push_members else PUSH_OFF)
        if active and push_members is not None
        else None,
        "active": active,
        "is_self": is_self,
        # Себя менеджер не трогает (ERR-AUTH-011): кнопок нет вовсе, чтобы
        # отказ не выглядел поломкой. Отключённого — тоже: реактивации в v1 нет.
        "can_manage": active and touchable,
        # Сбросить можно активному с логином, стереть — любого (spec 0044 §4–§5).
        "can_reset": touchable and resettable and active and member.login is not None,
        "can_erase": superadmin,
        # «Сбросить подпись» (spec 0077 §4): ключи устройств и образец — при включённых
        # записках; себе не нужно — свои устройства сотрудник отвязывает в «Моей подписи».
        "can_reset_signature": memos_on and active and touchable,
        # Должность (spec 0077 §5.1) — при включённых записках и у своей строки: прав не
        # даёт. Суперадмина в записках нет; у отключённого не меняется.
        "job_title": (member.job_title or "") if memos_on else "",
        "can_edit_job_title": memos_on and active and not member.is_platform_admin,
        # Имя (#1335) — у действующей строки, и у своей: прав не даёт; суперадмина — никто.
        "can_rename": active and not member.is_platform_admin,
        # Этап подписи записок (spec 0077 §3.0) — там же и по тем же правилам, что должность.
        "memo_stage": member.memo_stage if memos_on else None,
        "memo_stage_required": member.memo_stage_required,
        "memo_stage_chip": _stage_chip(member.memo_stage, member.memo_stage_required)
        if memos_on
        else None,
        # «Руководство» (#1394) — только у старшего: у других уровней отметка не действует.
        "can_mark_leadership": member.role_key is StaffRole.SENIOR,
        "memo_leadership": member.memo_leadership,
        "leadership_chip": LEADERSHIP_CHIP
        if memos_on and member.role_key is StaffRole.SENIOR and member.memo_leadership
        else None,
        # Хранитель архива записок (spec 0088 §3): пометку видят менеджеры, ставит и снимает
        # суперадмин; снять можно и с отключённого — назначить нельзя.
        "keeper_note": KEEPER_NOTE if active and member.memo_archive_keeper else None,
        "keeper_action": _keeper_action(member) if superadmin and memos_on else None,
        # Доступ к табелю (spec 0096 §8) — так же: пометку видят менеджеры, кнопки — суперадмину.
        "timesheet_note": timesheet.team_note(member, active=active),
        "timesheet_actions": timesheet.team_actions(member, section=timesheet_on)
        if superadmin
        else [],
        # Доступ к бюджетам (spec 0093 §6) — так же, как к табелю.
        "budget_note": budgets.team_note(member, active=active),
        "budget_actions": budgets.team_actions(member, section=budgets_on) if superadmin else [],
        # Доступ к «Продажам» (spec 0098 §9) ставит менеджер отеля — страница и так только его;
        # и себе: единственный менеджер, он же руководитель отдела, иначе ждал бы суперадмина.
        "sales_note": sales.team_note(member, active=active),
        "sales_actions": sales.team_actions(member, section=sales_on)
        if not member.is_platform_admin
        else [],
        # Доступ к «Ответам на отзывы» (spec 0111 §4) — тоже менеджер отеля.
        "reviews_note": reviews.team_note(member, active=active),
        "reviews_actions": reviews.team_actions(member, section=reviews_on)
        if not member.is_platform_admin
        else [],
        # Отметки согласия на ИИ-разделы (spec 0082 §2.2) — и у своей строки: это факт
        # бумаги, а не право. Суперадмину не нужны; у отключённого — не меняются.
        "ai_consents": [
            {
                "key": recipient.value,
                "label": ai_consent.RECIPIENT_CHIPS[recipient],
                "checked": recipient in member.ai_consents,
            }
            for recipient in ai_recipients
        ]
        if active and not member.is_platform_admin
        else [],
    }


def _stage_chip(stage: int | None, required: bool) -> str | None:
    """Пометка строки «этап 2» или «этап 2, обязательный» (#1278); без этапа — нет."""
    if stage is None:
        return None
    return (MEMO_STAGE_CHIP_REQUIRED if required else MEMO_STAGE_CHIP).format(stage=stage)


def _keeper_action(member: staff_team.TenantMemberView) -> dict[str, str] | None:
    if member.memo_archive_keeper:
        key, label, confirm = "keeper-remove", KEEPER_REMOVE, KEEPER_REMOVE_CONFIRM
    elif (
        member.membership_status is MembershipStatus.ACTIVE
        and member.user_status is UserStatus.ACTIVE
    ):
        key, label, confirm = "keeper-set", KEEPER_SET, KEEPER_SET_CONFIRM
    else:
        return None
    return {"key": key, "label": label, "confirm": confirm.format(name=member.display_name)}


def _invite_row(
    invite: staff_invites.PendingInviteView,
    zone: tzinfo,
    service_names: dict[str, str],
    *,
    expired: bool,
    memos_on: bool,
) -> dict[str, Any]:
    seat = staff_invites.carries_seat(invite.job_title, invite.memo_stage)
    return {
        "invite_id": str(invite.invite_id),
        # Истёкшее — с пометкой, «Новой ссылкой» и «Убрать» (spec 0037 §4).
        "expired": expired,
        "invited_name": invite.invited_name,
        "login": invite.login,
        "role_label": role_label(invite.role_key),
        # «Новая ссылка» уровня «Менеджер» (#970) и с местом в записках (sec#44) — с паролем
        # того, кто выдаёт; подсказка у места — своя.
        "reissue_password": invite.role_key is StaffRole.MANAGER or seat,
        "reissue_hint": SEAT_REISSUE_PASSWORD_HINT
        if seat and invite.role_key is not StaffRole.MANAGER
        else None,
        "services_label": services_label(invite.service_keys, service_names),
        "expires_local": format_local(invite.expires_at, zone),
        # Должность и этап из приглашения (#1328) — как у строки сотрудника, при записках.
        "job_title": (invite.job_title or "") if memos_on else "",
        "memo_stage_chip": _stage_chip(invite.memo_stage, invite.memo_stage_required)
        if memos_on
        else None,
    }


async def build_team_context(staff: StaffContext) -> dict[str, Any]:
    """Контекст страницы «Сотрудники» (уровень `manager`, docs/RBAC.md).

    Читает платформенные таблицы через `platform/` — они вне RLS (ADR-008 §6),
    тенантную границу держит явный `tenant_id` из `StaffContext`.
    """
    members = await staff_team.list_tenant_members(staff.tenant_id)
    invites = await staff_invites.list_pending_invites(staff.tenant_id)
    expired_invites = await staff_invite_reissue.list_expired_invites(staff.tenant_id)
    categories = await requests_api.list_categories()
    service_names = {category.key: category.name for category in categories}
    zone = await hotel_zone(staff)
    now = utc_now()
    config = await queue.tenant_config(staff)
    memos_on = memos.section_on(config)
    timesheet_on = timesheet.section_on(config)
    budgets_on = budgets.section_on(config)
    sales_on = sales.section_on(config)
    reviews_on = reviews.section_on(config)
    ai_recipients = ai_consent.team_recipients(config)
    push_members = await staff_push.subscribed_members() if web_push_or_none() else None
    return {
        "display_name": staff.display_name,
        "tenant_name": staff.tenant_name,
        "tenant_slug": staff.tenant_slug,
        "members": [
            _member_row(
                member,
                staff,
                now,
                service_names,
                zone=zone,
                memos_on=memos_on,
                timesheet_on=timesheet_on,
                budgets_on=budgets_on,
                sales_on=sales_on,
                reviews_on=reviews_on,
                ai_recipients=ai_recipients,
                push_members=push_members,
            )
            for member in members
        ],
        "ai_consent_texts": {
            "legend": ai_consent.TEAM_LEGEND,
            "hint": ai_consent.team_hint(ai_recipients),
            "saved": ai_consent.TEAM_SAVED,
            "failed": ai_consent.TEAM_FAILED,
        }
        if ai_recipients
        else None,
        # «ИИ-помощники» отеля (spec 0094 §2): ставит суперадмин, менеджер видит состояние —
        # строкой над галочками согласия, когда они у отеля есть.
        "ai_helpers_state": staff_help.team_state(config) if ai_recipients else None,
        "name_texts": {
            "max": MAX_DISPLAY_NAME_CHARS,
            "label": NAME_LABEL,
            "example": NAME_EXAMPLE,
            "hint": NAME_HINT,
            "password_hint": NAME_PASSWORD_HINT,
            "save": NAME_SAVE,
            "unsaved": NAME_UNSAVED,
            "failed": JOB_TITLE_FAILED,
        },
        "job_title_texts": {
            "max": MAX_JOB_TITLE_CHARS,
            "label": JOB_TITLE_LABEL,
            "hint": JOB_TITLE_HINT,
            "password_hint": JOB_TITLE_PASSWORD_HINT,
            "save": JOB_TITLE_SAVE,
            "unsaved": JOB_TITLE_UNSAVED,
            "failed": JOB_TITLE_FAILED,
        },
        "access_texts": {"save": ACCESS_SAVE, "unsaved": ACCESS_UNSAVED},
        "memo_stage_texts": {
            "label": MEMO_STAGE_LABEL,
            "none": MEMO_STAGE_NONE,
            "required": MEMO_STAGE_REQUIRED,
            "hint": MEMO_STAGE_HINT,
            "password_hint": MEMO_STAGE_PASSWORD_HINT,
            "save": MEMO_STAGE_SAVE,
            "unsaved": MEMO_STAGE_UNSAVED,
            "choices": list(range(1, MAX_MEMO_STAGE + 1)),
            "leadership": LEADERSHIP_LABEL,
            "leadership_hint": LEADERSHIP_HINT,
        },
        "invites": [
            _invite_row(invite, zone, service_names, expired=expired, memos_on=memos_on)
            for expired, group in ((False, invites), (True, expired_invites))
            for invite in group
        ],
        # Должность и этап в форме приглашения (#1328) — при записках, как у строки.
        "memos_on": memos_on,
        "seat_invite_password_hint": SEAT_INVITE_PASSWORD_HINT,
        "signature_reset_texts": {
            "password_hint": SIGNATURE_RESET_PASSWORD_HINT,
            "submit": SIGNATURE_RESET_SUBMIT,
        },
        "role_choices": role_choices(),
        "service_choices": service_choices(categories),
        "manager_role_key": StaffRole.MANAGER.value,
        "invite_ttl_hours": get_settings().staff_invite_ttl_hours,
        "is_superadmin": staff.is_platform_admin,
        "reset_ttl_hours": get_settings().staff_password_reset_ttl_hours,
        "actions_endpoint": f"/staff/{staff.tenant_slug}/api/team",
        # «Как войти» (spec 0037 §5): общий вход + код отеля и прямая ссылка —
        # без сессии она ведёт на вход отеля, с сессией — в кабинет.
        "staff_entry_url": _public_url("/staff"),
        "hotel_link": _public_url(f"/staff/{staff.tenant_slug}"),
    }
