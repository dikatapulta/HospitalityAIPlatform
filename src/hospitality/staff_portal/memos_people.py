"""Сотрудники отеля для экранов «Служебных записок» (spec 0077 §3.1, §6, §8; #936).

Имя и службы участника — всем уровням (§8): лист подписей, реестр, выбор получателей
по этапам, адресата объяснительной и сотрудника, у которого требуют объяснение.
Суперадмин в справочнике есть — автор записки назван по имени с уровнем «Суперадмин», а не
«Бывший сотрудник» (sec#35), — но выбрать его нельзя: он не `active`. Кого предлагать —
подсказка формы: право проверяет модуль `memos` ещё раз (`route.plan_route`,
`access.check_addressee`, `access.check_demand_target`).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from hospitality.modules.memos import api as memos_api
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
    # Отметка «Руководство» (§6, #1394) — кого предлагать в «Затребовать объяснение».
    memo_leadership: bool = False
    # Суперадмин (spec 0044): назван, но не выбирается — `active` у него всегда False.
    platform_admin: bool = False


async def directory(staff: StaffContext) -> dict[uuid.UUID, Person]:
    """Сотрудники отеля по id: имя и службы — всем уровням (§8). Суперадмин — с
    `active=False`: формы выбора (`others`, настройка шаблона) его не предлагают."""
    members = await staff_team.list_tenant_members(staff.tenant_id)
    names = {category.key: category.name for category in await requests_api.list_categories()}
    return {
        member.user_id: Person(
            name=member.display_name,
            services=services_label(member.service_keys, names),
            role=member.role_key,
            active=member.membership_status is MembershipStatus.ACTIVE
            and member.user_status is UserStatus.ACTIVE
            and not member.is_platform_admin,
            service_keys=frozenset(member.service_keys),
            job_title=member.job_title,
            memo_stage=member.memo_stage,
            memo_stage_required=member.memo_stage_required,
            memo_leadership=member.memo_leadership,
            platform_admin=member.is_platform_admin,
        )
        for member in members
    }


def person_name(people: dict[uuid.UUID, Person], user_id: uuid.UUID | None) -> str:
    """Имя участника; None — участника нет (адресат записки, §3) — пусто."""
    if user_id is None:
        return ""
    person = people.get(user_id)
    return person.name if person else GONE_NAME


def _level_and_services(person: Person | None) -> str:
    if person is None:
        return ""
    level = role_label(person.role, platform_admin=person.platform_admin)
    return " · ".join(part for part in (level, person.services) if part)


def position(people: dict[uuid.UUID, Person], user_id: uuid.UUID) -> str:
    """Должность на печатном листе (§5.1); не указана — уровень и службы, у стёртого — пусто."""
    person = people.get(user_id)
    if person is not None and person.job_title:
        return person.job_title
    return _level_and_services(person)


def _titled(name: str, job_title: str | None, fallback: str) -> str:
    if job_title:
        return f"{job_title} {name}"
    return f"{name} ({fallback})" if fallback else name


def titled_name(people: dict[uuid.UUID, Person], user_id: uuid.UUID) -> str:
    """Строка «Кому» и «От» печатного листа: должность и имя, как записано в «Сотрудниках».

    Имя не сокращается до «Фамилия И.»: оно хранится одной строкой, и где в ней фамилия,
    программа не знает. Без должности — имя, уровень и службы в скобках."""
    person = people.get(user_id)
    if person is None:
        return GONE_NAME
    return _titled(person.name, person.job_title, _level_and_services(person))


# Подписанная строка листа хранит имя и должность на момент подписи (§5.1, #1335): карточка,
# печать и архив называют подписавшего снимком, не ответившего — нынешним именем. Строка листа
# ознакомления (§13.5) — так же: отметившего — снимком на момент отметки.
SheetRow = memos_api.SignatureRead | memos_api.AcknowledgementRead


def row_name(people: dict[uuid.UUID, Person], row: SheetRow) -> str:
    """Имя строки листа: снимок подписи, а без него — нынешнее имя."""
    if row.signer_name is not None:
        return row.signer_name
    return person_name(people, row.user_id)


def row_position(people: dict[uuid.UUID, Person], row: SheetRow) -> str:
    """Должность строки листа: на день подписи; не была указана — нынешние уровень и службы."""
    if row.signer_name is None:
        return position(people, row.user_id)
    return row.signer_job_title or _level_and_services(people.get(row.user_id))


def row_titled_name(people: dict[uuid.UUID, Person], row: SheetRow) -> str:
    """Должность и имя строки листа на бумаге: снимок на день подписи, без него — нынешние."""
    if row.signer_name is None:
        return titled_name(people, row.user_id)
    fallback = _level_and_services(people.get(row.user_id))
    return _titled(row.signer_name, row.signer_job_title, fallback)


def signed_row(
    signatures: Sequence[memos_api.SignatureRead], user_id: uuid.UUID
) -> memos_api.SignatureRead | None:
    """Подписанная строка участника (автор — отправкой, получатель — ответом); нет — None."""
    return next(
        (row for row in signatures if row.user_id == user_id and row.signer_name is not None),
        None,
    )


def participant_name(
    people: dict[uuid.UUID, Person],
    signatures: Sequence[memos_api.SignatureRead],
    user_id: uuid.UUID | None,
) -> str:
    """Имя участника на документе: подписал — снимком, нет — нынешнее (`person_name`)."""
    row = signed_row(signatures, user_id) if user_id is not None else None
    return row_name(people, row) if row is not None else person_name(people, user_id)


def participant_titled_name(
    people: dict[uuid.UUID, Person],
    signatures: Sequence[memos_api.SignatureRead],
    user_id: uuid.UUID,
) -> str:
    """«Кому» и «От» печатного листа: подписал — должность и имя на день подписи."""
    row = signed_row(signatures, user_id)
    if row is None:
        return titled_name(people, user_id)
    assert row.signer_name is not None  # `signed_row` берёт только строки со снимком
    return _titled(row.signer_name, row.signer_job_title, _level_and_services(people.get(user_id)))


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


def _demand_party(
    role: StaffRole, keys: frozenset[str], person: Person | None
) -> memos_api.DemandParty:
    return memos_api.DemandParty(
        role=role,
        service_keys=keys,
        memo_stage=person.memo_stage if person is not None else None,
        leadership=person.memo_leadership if person is not None else False,
    )


def demand_targets(staff: StaffContext, people: dict[uuid.UUID, Person]) -> list[dict[str, str]]:
    """У кого вошедший может требовать объяснение: `manager` — у любого, `senior` — у
    `staff` и `senior` своих служб, у отмеченных «Руководство» — только из руководства
    с этапом выше. Правило одно — `memos_api.demand_refusal`, его же держит API."""
    if not can_demand(staff):
        return []
    demander = _demand_party(staff.role_key, staff.service_keys, people.get(staff.user_id))
    return [
        option(user_id, person)
        for user_id, person in others(staff, people)
        if memos_api.demand_refusal(
            demander, _demand_party(person.role, person.service_keys, person)
        )
        is None
    ]


def search_key(*parts: str) -> str:
    """Строка поиска сотрудника в браузере (#1368): строчными, «ё» как «е» — так же
    static/memo_people_search.js приводит запрос."""
    return " ".join(part for part in parts if part).lower().replace("ё", "е")


def picker_row(
    people: dict[uuid.UUID, Person], user_id: uuid.UUID, person: Person
) -> dict[str, str]:
    """Строка выбора сотрудника (#1368): должность — основной строкой, имя под ней; без
    должности — имя, под ним уровень и службы; `search` — для поиска в браузере."""
    return {
        **option(user_id, person),
        "main": person.job_title or person.name,
        "sub": person.name if person.job_title else _level_and_services(person),
        "search": search_key(position(people, user_id), person.name),
    }


def recipient_groups(
    staff: StaffContext, people: dict[uuid.UUID, Person], chosen: set[uuid.UUID]
) -> list[dict[str, object]]:
    """Выпадающий список «Получатели» (§3.1): сотрудники с этапом по группам «Этап N»,
    должность — основной строкой, имя под ней (`main`, `sub`; #1368). Обязательные выше
    этапа автора отмечены и не снимаются — то же правило, что у `route.plan_route`;
    `chosen` — уже выбранные."""
    own = people.get(staff.user_id)
    own_stage = own.memo_stage if own is not None else None
    groups: dict[int, list[dict[str, object]]] = {}
    for user_id, person in others(staff, people):
        if person.memo_stage is None:
            continue
        locked = person.memo_stage_required and (own_stage is None or person.memo_stage > own_stage)
        groups.setdefault(person.memo_stage, []).append(
            {
                **picker_row(people, user_id, person),
                "required": locked,
                "checked": locked or user_id in chosen,
            }
        )
    return [{"stage": stage, "people": groups[stage]} for stage in sorted(groups)]
