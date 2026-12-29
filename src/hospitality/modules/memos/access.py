"""Кто видит запись и кто может в ней участвовать (spec 0077 §5, §6, §8) и коды ошибок.

Видят запись только участники: черновик — автор; отправленную — автор, получатели
этапов, до которых она дошла (§3.5, #1278), адресат объяснительной, ознакомляемые —
после выдачи списка (§13.3: подписали все или подписантов нет) — и исполнители доработки
записки о возврате депозита — с поручения (spec 0095 §7), и бухгалтерия — исполнитель
согласованной денежной записки (`executors.py`, spec 0117 §9). «Отправленная» —
по `sent_at`, а не по статусу: черновик, отозванный до отправки, тоже видит только
автор (ревью PR #946). Реестра «весь отель» нет
ни у кого, у суперадмина и менеджера тоже: чужая запись отвечает ERR-MEMO-001, как
несуществующая. Исключение одно — файл завершённых записок месяца у хранителя архива
(`archive.py`, spec 0088 §3). Изоляцию отелей держит RLS (P-4).

Требование объяснения видят двое — затребовавший и сотрудник; у объяснительной по
требованию адресат — затребовавший, поэтому её видят автор и он. Требовать может
`manager` — у любого сотрудника отеля, `senior` — у `staff` и `senior` своих служб (§6, §8);
у старшего с отметкой «Руководство» — только отмеченный с этапом подписи выше (#1394).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.executors import is_executor
from hospitality.modules.memos.models import (
    Memo,
    MemoAcknowledgement,
    MemoDemand,
    MemoKind,
    MemoSignature,
    MemoStatus,
    SignatureRole,
)
from hospitality.modules.memos.revision_models import MemoRevisionAssignee
from hospitality.platform.models import MembershipStatus, StaffRole, UserStatus
from hospitality.platform.staff_auth import ERR_AUTH_FORBIDDEN
from hospitality.platform.staff_team import TenantMemberView, list_tenant_members
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

ERR_MEMO_NOT_FOUND: Final = "ERR-MEMO-001"
ERR_MEMO_WRONG_STATE: Final = "ERR-MEMO-002"
ERR_MEMO_NO_SIGNATURE_SAMPLE: Final = "ERR-MEMO-003"

ADDRESSEE_ROLES: Final = frozenset({StaffRole.SENIOR, StaffRole.MANAGER})
# Список «На ознакомление» выдан: записка закрыта подписью или ушла без подписантов (§13.3).
ACK_ISSUED_STATUSES: Final = (MemoStatus.APPROVED, MemoStatus.ISSUED)


def not_found() -> AppError:
    return AppError(code=ERR_MEMO_NOT_FOUND, message="Memo not found", status_code=404)


def wrong_state() -> AppError:
    # Повтор из второй вкладки или действие не по статусу (§3).
    return AppError(
        code=ERR_MEMO_WRONG_STATE,
        message="Memo has changed since the page was loaded — reload it",
        status_code=409,
    )


def outdated_revision() -> AppError:
    # Страница открыта на прежней редакции записки о возврате (spec 0095 §5): кабинет просит
    # обновить её и прочитать новую — по причине `outdated` он узнаёт этот случай.
    return AppError(
        code=ERR_MEMO_WRONG_STATE,
        message="Memo has a newer revision than the page shows — reload it",
        status_code=409,
        details=[{"field": "revision", "reason": "outdated"}],
    )


def no_signature_sample() -> AppError:
    return AppError(
        code=ERR_MEMO_NO_SIGNATURE_SAMPLE,
        message="No signature sample set up yet",
        status_code=409,
    )


def demand_forbidden() -> AppError:
    # Кнопки «Затребовать объяснение» у `staff` и суперадмина нет; кабинет не пустит раньше.
    return AppError(
        code=ERR_AUTH_FORBIDDEN,
        message="Only a senior or a manager can demand an explanation",
        status_code=403,
    )


def archive_forbidden() -> AppError:
    # Вкладки «Архив» у остальных нет, у менеджера и суперадмина тоже (spec 0088 §3).
    return AppError(
        code=ERR_AUTH_FORBIDDEN,
        message="Only the memo archive keeper can download the archive",
        status_code=403,
    )


def invalid_input(field: str, reason: str) -> AppError:
    return AppError(
        code=VALIDATION_ERROR_CODE,
        message="Request validation failed",
        status_code=422,
        details=[{"field": field, "reason": reason}],
    )


async def signature_rows(session: AsyncSession, memo_id: uuid.UUID) -> list[MemoSignature]:
    rows = await session.scalars(
        select(MemoSignature)
        .where(MemoSignature.memo_id == memo_id)
        # Автор, затем получатели по этапам — порядок листа (§5).
        .order_by(
            MemoSignature.stage.asc().nulls_first(), MemoSignature.created_at, MemoSignature.id
        )
    )
    return list(rows)


async def ack_rows(session: AsyncSession, memo_id: uuid.UUID) -> list[MemoAcknowledgement]:
    """Лист ознакомления по id сотрудника — так его части лежат в хэше (§13.2)."""
    rows = await session.scalars(
        select(MemoAcknowledgement)
        .where(MemoAcknowledgement.memo_id == memo_id)
        .order_by(MemoAcknowledgement.user_id)
    )
    return list(rows)


def ack_ids(acks: Collection[MemoAcknowledgement]) -> list[uuid.UUID]:
    return [row.user_id for row in acks]


def acks_issued(memo: Memo) -> bool:
    """Выдан ли список «На ознакомление» (§13.3)."""
    return memo.status in ACK_ISSUED_STATUSES


def recipient_ids(rows: Collection[MemoSignature]) -> list[uuid.UUID]:
    return [row.user_id for row in rows if row.role is SignatureRole.SIGNER]


def reached(memo: Memo, row: MemoSignature) -> bool:
    """Дошла ли записка до этапа этой строки (§3.5): получатель видит её с этого момента."""
    return (
        row.role is SignatureRole.SIGNER
        and row.stage is not None
        and memo.current_stage is not None
        and row.stage <= memo.current_stage
    )


def own_signer_row(
    memo: Memo, rows: Collection[MemoSignature], user_id: uuid.UUID
) -> MemoSignature | None:
    """Строка получателя для его действия: на нынешнем этапе, иначе первая. У шаблона с
    заданным порядком один человек стоит на двух шагах (spec 0095 §2) — две строки."""
    own = [row for row in rows if row.user_id == user_id and row.role is SignatureRole.SIGNER]
    current = [row for row in own if row.stage == memo.current_stage]
    found = current or own
    return found[0] if found else None


def is_acknowledger(memo: Memo, acks: Collection[MemoAcknowledgement], user_id: uuid.UUID) -> bool:
    """Ознакомляемый с выданным списком (§13.3); до выдачи записки он не видит."""
    return acks_issued(memo) and any(row.user_id == user_id for row in acks)


def is_signing_party(memo: Memo, rows: Collection[MemoSignature], user_id: uuid.UUID) -> bool:
    """Автор, адресат или получатель дошедшего этапа — участник хода записки."""
    if memo.author_id == user_id:
        return True
    if memo.sent_at is None:
        return False
    if memo.addressee_id == user_id:
        return True
    return any(row.user_id == user_id and reached(memo, row) for row in rows)


def can_see(
    memo: Memo,
    rows: Collection[MemoSignature],
    user_id: uuid.UUID,
    acks: Collection[MemoAcknowledgement] = (),
) -> bool:
    return is_signing_party(memo, rows, user_id) or is_acknowledger(memo, acks, user_id)


def archived_at(memo: Memo) -> datetime | None:
    """Когда записка завершена — её месяц в архиве (spec 0088 §4); None — в архив не входит:
    черновик, отзыв до отправки, решения ещё нет, объяснительная. `issued` завершена
    отправкой (§13.6)."""
    if memo.kind is not MemoKind.MEMO or memo.sent_at is None:
        return None
    if memo.status is MemoStatus.ISSUED:
        return memo.sent_at
    return memo.decided_at or memo.withdrawn_at


async def is_revision_assignee(
    session: AsyncSession, memo_id: uuid.UUID, user_id: uuid.UUID
) -> bool:
    """Поручали ли ему доработку этой записки — открытую или прошлую (spec 0095 §7): видит
    запись с поручения, как участник хода."""
    found = await session.scalar(
        select(MemoRevisionAssignee.id)
        .where(MemoRevisionAssignee.memo_id == memo_id, MemoRevisionAssignee.user_id == user_id)
        .limit(1)
    )
    return found is not None


async def open_assignees(session: AsyncSession, memo_id: uuid.UUID) -> list[MemoRevisionAssignee]:
    """Цепочка открытой доработки — по очереди, и сдавшие, и ещё не дошедшие (spec 0095 §5)."""
    rows = await session.scalars(
        select(MemoRevisionAssignee)
        .where(MemoRevisionAssignee.memo_id == memo_id, MemoRevisionAssignee.closed_at.is_(None))
        .order_by(MemoRevisionAssignee.position, MemoRevisionAssignee.id)
    )
    return list(rows)


async def load_sheet(
    session: AsyncSession, staff: StaffContext, memo_id: uuid.UUID, *, lock: bool = False
) -> tuple[Memo, list[MemoSignature], list[MemoAcknowledgement]]:
    """Запись, лист подписей и лист ознакомления — только участнику; иначе ERR-MEMO-001."""
    query = select(Memo).where(Memo.id == memo_id)
    if lock:
        query = query.with_for_update()
    memo = await session.scalar(query)
    if memo is None:
        raise not_found()
    rows = await signature_rows(session, memo.id)
    acks = await ack_rows(session, memo.id)
    if not can_see(memo, rows, staff.user_id, acks) and not (
        memo.sent_at is not None
        and (
            await is_revision_assignee(session, memo.id, staff.user_id)
            or await is_executor(session, memo, staff.user_id)
        )
    ):
        raise not_found()
    return memo, rows, acks


async def load_visible(
    session: AsyncSession, staff: StaffContext, memo_id: uuid.UUID, *, lock: bool = False
) -> tuple[Memo, list[MemoSignature]]:
    """Запись и её лист — только участнику; иначе ERR-MEMO-001."""
    memo, rows, _ = await load_sheet(session, staff, memo_id, lock=lock)
    return memo, rows


def require_author(memo: Memo, staff: StaffContext, *statuses: MemoStatus) -> None:
    # Действие автора не от автора — как чужая запись: ему этой кнопки нет.
    if memo.author_id != staff.user_id:
        raise not_found()
    if memo.status not in statuses:
        raise wrong_state()


async def active_members(tenant_id: uuid.UUID) -> dict[uuid.UUID, TenantMemberView]:
    """Действующие сотрудники отеля по id; суперадмина среди них нет."""
    return {
        member.user_id: member
        for member in await list_tenant_members(tenant_id)
        if member.membership_status is MembershipStatus.ACTIVE
        and member.user_status is UserStatus.ACTIVE
        and not member.is_platform_admin
    }


async def check_addressee(staff: StaffContext, addressee_id: uuid.UUID | None) -> None:
    """Адресат объяснительной без требования — действующий `senior` или `manager`, не автор
    (§6). У записки адресата нет: её получатели — маршрут по этапам (`route.py`)."""
    addressee = (
        None if addressee_id is None else (await active_members(staff.tenant_id)).get(addressee_id)
    )
    if addressee is None or addressee_id == staff.user_id:
        raise invalid_input("addressee_id", "not_a_member")
    if addressee.role_key not in ADDRESSEE_ROLES:
        raise invalid_input("addressee_id", "not_senior_or_manager")


async def check_explanation_addressee(staff: StaffContext, memo: Memo) -> None:
    """Адресат объяснительной перед подачей. По требованию — затребовавший: он мог
    с тех пор сменить уровень, но остаться в отеле обязан; иначе — `check_addressee`."""
    if memo.demand_id is None:
        await check_addressee(staff, memo.addressee_id)
        return
    if memo.addressee_id not in await active_members(staff.tenant_id):
        raise invalid_input("addressee_id", "not_a_member")


@dataclass(frozen=True)
class DemandParty:
    """Сторона требования объяснения (§6): уровень, службы, этап подписи, «Руководство»."""

    role: StaffRole
    service_keys: frozenset[str]
    memo_stage: int | None = None
    leadership: bool = False

    @property
    def is_leadership(self) -> bool:
        # Отметка действует только у `senior` (#1394): у остальных уровней её смысла нет.
        return self.leadership and self.role is StaffRole.SENIOR


def demand_refusal(demander: DemandParty, target: DemandParty) -> str | None:
    """Почему `senior` или `manager` не может требовать объяснение у сотрудника (§6); None —
    может. Одно правило для отказа API (`check_demand_target`) и списка формы кабинета.

    У отмеченного «Руководство» требует только отмеченный, у кого этап подписи выше; равные
    этапы и без этапа — нельзя. Номер этапа — не старшинство (цепочки бывают любыми), поэтому
    он решает только между отмеченными, которых отмечает менеджер."""
    if demander.role is StaffRole.MANAGER:
        return None
    if target.role is StaffRole.MANAGER or not demander.service_keys & target.service_keys:
        return "not_your_service"
    if not target.is_leadership:
        return None
    own, their = demander.memo_stage, target.memo_stage
    if demander.is_leadership and own is not None and their is not None and their < own:
        return None
    return "leadership"


def _party(member: TenantMemberView) -> DemandParty:
    return DemandParty(
        role=member.role_key,
        service_keys=frozenset(member.service_keys),
        memo_stage=member.memo_stage,
        leadership=member.memo_leadership,
    )


async def check_demand_target(staff: StaffContext, employee_id: uuid.UUID) -> None:
    """Может ли вошедший требовать объяснение у этого сотрудника (§6, §8)."""
    if staff.is_platform_admin or staff.role_key not in ADDRESSEE_ROLES:
        raise demand_forbidden()
    members = await active_members(staff.tenant_id)
    target = members.get(employee_id)
    if target is None or employee_id == staff.user_id:
        raise invalid_input("employee_id", "not_a_member")
    own = members.get(staff.user_id)
    demander = DemandParty(
        role=staff.role_key,
        service_keys=staff.service_keys,
        memo_stage=own.memo_stage if own is not None else None,
        leadership=own.memo_leadership if own is not None else False,
    )
    reason = demand_refusal(demander, _party(target))
    if reason is not None:
        raise invalid_input("employee_id", reason)


def can_see_demand(demand: MemoDemand, user_id: uuid.UUID) -> bool:
    return user_id in (demand.demanded_by_id, demand.employee_id)


async def load_demand(
    session: AsyncSession, staff: StaffContext, demand_id: uuid.UUID, *, lock: bool = False
) -> MemoDemand:
    """Требование — только затребовавшему и сотруднику; иначе ERR-MEMO-001."""
    query = select(MemoDemand).where(MemoDemand.id == demand_id)
    if lock:
        query = query.with_for_update()
    demand = await session.scalar(query)
    if demand is None or not can_see_demand(demand, staff.user_id):
        raise not_found()
    return demand
