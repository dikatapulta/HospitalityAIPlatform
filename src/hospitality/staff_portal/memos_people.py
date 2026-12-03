"""Сотрудники отеля для экранов «Служебных записок» (spec 0077 §3.1, §6, §8; #936).

Имя и службы участника — всем уровням (§8): лист подписей, реестр, выбор получателей
по этапам, адресата объяснительной и сотрудника, у которого требуют объяснение.
Суперадмина в списке нет. Кого предлагать — подсказка формы: право проверяет модуль
`memos` ещё раз (`route.plan_route`, `access.check_addressee`, `access.check_demand_target`).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Final

from hospitality.modules.requests import api as requests_api
from hospitality.platform import staff_team
from hospitality.platform.models import MembershipStatus, StaffRole, UserStatus
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal.team import role_label, services_label

ADDRESSEE_ROLES: Final = (StaffRole.SENIOR, StaffRole.MANAGER)
# Ушедший из отеля участник остаётся в листе; имени нет — учётку стёрли (spec 0044 §5).
GONE_NAME: Final = "Бывший сотрудник"


@dataclass(frozen=True)
class Person:
    name: str
    services: str
    role: StaffRole
    active: bool
    service_keys: frozenset[str] = frozenset()
    # Должность из «Сотрудников» — только на печатный лист (§5.1); None — не указана.
    job_title: str | None = None
    # Этап подписи записок и «обязательный» (§3.0, #1278); None — получателем не бывает.
    memo_stage: int | None = None
    memo_stage_required: bool = False


async def directory(staff: StaffContext) -> dict[uuid.UUID, Person]:
    """Сотрудники отеля по id: имя и службы — всем уровням (§8). Суперадмина нет."""
    members = await staff_team.list_tenant_members(staff.tenant_id)
    names = {category.key: category.name for category in await requests_api.list_categories()}
    return {
        member.user_id: Person(
            name=member.display_name,
            services=services_label(member.service_keys, names),
            role=member.role_key,
            active=member.membership_status is MembershipStatus.ACTIVE
            and member.user_status is UserStatus.ACTIVE,
            service_keys=frozenset(member.service_keys),
            job_title=member.job_title,
            memo_stage=member.memo_stage,
            memo_stage_required=member.memo_stage_required,
        )
        for member in members
        if not member.is_platform_admin
    }


def person_name(people: dict[uuid.UUID, Person], user_id: uuid.UUID | None) -> str:
    """Имя участника; None — участника нет (адресат записки, §3) — пусто."""
    if user_id is None:
        return ""
    person = people.get(user_id)
    return person.name if person else GONE_NAME


def position(people: dict[uuid.UUID, Person], user_id: uuid.UUID) -> str:
    """Должность на печатном листе (§5.1); не указана — уровень и службы, у стёртого — пусто."""
    person = people.get(user_id)
    if person is None:
        return ""
    if person.job_title:
        return person.job_title
    return " · ".join(part for part in (role_label(person.role), person.services) if part)


def titled_name(people: dict[uuid.UUID, Person], user_id: uuid.UUID) -> str:
    """Строка «Кому» и «От» печатного листа: должность и имя, как записано в «Сотрудниках».

    Имя не сокращается до «Фамилия И.»: оно хранится одной строкой, и где в ней фамилия,
    программа не знает. Без должности — имя, уровень и службы в скобках."""
    person = people.get(user_id)
    if person is None:
        return GONE_NAME
    if person.job_title:
        return f"{person.job_title} {person.name}"
    return f"{person.name} ({position(people, user_id)})"


def others(staff: StaffContext, people: dict[uuid.UUID, Person]) -> list[tuple[uuid.UUID, Person]]:
    """Действующие сотрудники отеля, кроме вошедшего, по имени (выбор в формах)."""
    return sorted(
        (
            (user_id, person)
            for user_id, person in people.items()
            if person.active and user_id != staff.user_id
        ),
        key=lambda item: item[1].name.casefold(),
    )


def option(user_id: uuid.UUID, person: Person) -> dict[str, str]:
    return {"id": str(user_id), "name": person.name, "services": person.services}


def addressees(staff: StaffContext, people: dict[uuid.UUID, Person]) -> list[dict[str, str]]:
    """Кому можно адресовать объяснительную без требования: `senior` и `manager` (§6)."""
    return [
        option(user_id, person)
        for user_id, person in others(staff, people)
        if person.role in ADDRESSEE_ROLES
    ]


def can_demand(staff: StaffContext) -> bool:
    """Требовать объяснение — `senior` и `manager`, не суперадмин (§6, §8)."""
    return not staff.is_platform_admin and staff.role_key in ADDRESSEE_ROLES


def demand_targets(staff: StaffContext, people: dict[uuid.UUID, Person]) -> list[dict[str, str]]:
    """У кого вошедший может требовать объяснение: `manager` — у любого, `senior` — у
    `staff` и `senior` своих служб (то же условие, что `access.check_demand_target`)."""
    if not can_demand(staff):
        return []
    return [
        option(user_id, person)
        for user_id, person in others(staff, people)
        if staff.role_key is StaffRole.MANAGER
        or (person.role is not StaffRole.MANAGER and staff.service_keys & person.service_keys)
    ]


def recipient_groups(
    staff: StaffContext, people: dict[uuid.UUID, Person], chosen: set[uuid.UUID]
) -> list[dict[str, object]]:
    """Выпадающий список «Получатели» (§3.1): сотрудники с этапом по группам «Этап N».
    Обязательные выше этапа автора отмечены и не снимаются — то же правило, что у
    `route.plan_route`; `chosen` — уже выбранные."""
    own = people.get(staff.user_id)
    own_stage = own.memo_stage if own is not None else None
    groups: dict[int, list[dict[str, object]]] = {}
    for user_id, person in others(staff, people):
        if person.memo_stage is None:
            continue
        locked = person.memo_stage_required and (own_stage is None or person.memo_stage > own_stage)
        groups.setdefault(person.memo_stage, []).append(
            {
                **option(user_id, person),
                "position": position(people, user_id),
                "required": locked,
                "checked": locked or user_id in chosen,
            }
        )
    return [{"stage": stage, "people": groups[stage]} for stage in sorted(groups)]
