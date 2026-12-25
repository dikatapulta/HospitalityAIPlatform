"""Состав смены — кто сдаёт и кто принимает (spec 0103 §6, #1564).

При включённых подписях в программе (`shift_handover.signatures_enabled`) строки «Смену сдал»
и «Смену принял» черновика — выбор из списка, а не имя текстом: поле `out.2` несёт id
сотрудника, строка пуста — пустое значение. В список входят действующие сотрудники отеля
со службой ресепшена любого уровня и менеджеры; суперадмина в нём нет. Один человек стоит
в составе один раз: на обеих сторонах или дважды на одной — ERR-HANDOVER-004 (`signer_twice`).

Имена — снимком в тексты редакции (шифртекст, `reading.Texts`): их печатает бланк. «Сдают»
по умолчанию те, кто принял прошлую смену: новый черновик получает их сразу. Фиксация
(`seal_roster`) требует хотя бы одного сдающего и одного принимающего (`roster`), сверяет, что
все ещё в списке (`signer`), и обновляет снимок имён; состав входит в хэш редакции.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select

from hospitality.modules.shift_handover.blank import SIGNER_SIDES
from hospitality.modules.shift_handover.errors import bad_value
from hospitality.modules.shift_handover.models import HandoverRevision, ShiftHandover
from hospitality.modules.shift_handover.reading import Texts, store_texts, texts_of
from hospitality.modules.shift_handover.signature_reading import (
    empty_roster,
    roster_read,
    signable_revision,
)
from hospitality.modules.shift_handover.signature_schemas import SignerOption
from hospitality.platform.models import MembershipStatus, StaffRole, UserStatus
from hospitality.platform.shift_handover_config import ShiftHandoverConfig
from hospitality.platform.staff_services import has_reception
from hospitality.platform.staff_team import list_tenant_members
from hospitality.shared.tenancy import current_tenant_id

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def eligible_signers() -> dict[uuid.UUID, SignerOption]:
    """Кого можно поставить в состав смены этого отеля — по имени."""
    members = [
        member
        for member in await list_tenant_members(current_tenant_id())
        if member.membership_status is MembershipStatus.ACTIVE
        and member.user_status is UserStatus.ACTIVE
        and not member.is_platform_admin
        and (member.role_key is StaffRole.MANAGER or has_reception(member.service_keys))
    ]
    members.sort(key=lambda member: member.display_name.casefold())
    return {
        member.user_id: SignerOption(
            user_id=member.user_id, name=member.display_name, job_title=member.job_title
        )
        for member in members
    }


def _parse(value: str) -> uuid.UUID | None:
    text = value.strip()
    if not text:
        return None
    try:
        return uuid.UUID(text)
    except ValueError:
        raise bad_value("signer") from None


async def save_slot(revision: HandoverRevision, side: str, index: int, value: str) -> None:
    """Строка состава черновика: id из списка или пусто; имя — снимком в тексты."""
    user_id = _parse(value)
    signer = None
    if user_id is not None:
        signer = (await eligible_signers()).get(user_id)
        if signer is None:
            raise bad_value("signer")
    roster = revision.roster or empty_roster()
    if user_id is not None and any(
        slot == str(user_id) and (other, position) != (side, index)
        for other in SIGNER_SIDES
        for position, slot in enumerate(roster[other])
    ):
        raise bad_value("signer_twice")
    updated = {key: list(slots) for key, slots in roster.items()}
    updated[side][index] = str(user_id) if user_id is not None else None
    revision.roster = updated
    name = signer.name if signer is not None else ""
    store_texts(revision, texts_of(revision).with_signer(side, index, name))


async def seal_roster(revision: HandoverRevision, texts: Texts) -> Texts:
    """Проверить состав при фиксации и вернуть тексты со свежим снимком имён."""
    roster = roster_read(revision)
    if roster is None or not any(roster.out) or not any(roster.into):
        raise bad_value("roster")
    chosen = [user_id for user_id in (*roster.out, *roster.into) if user_id is not None]
    if len(set(chosen)) != len(chosen):
        raise bad_value("signer_twice")
    signers = await eligible_signers()
    if any(user_id not in signers for user_id in chosen):
        raise bad_value("signer")

    def names(side: tuple[uuid.UUID | None, ...]) -> tuple[str, ...]:
        return tuple(signers[user_id].name if user_id is not None else "" for user_id in side)

    return Texts(note=texts.note, out=names(roster.out), into=names(roster.into))


def shift_before(
    config: ShiftHandoverConfig, shift_date: date, shift_key: str
) -> tuple[date, str] | None:
    """Смена перед этой по сменам конфига: предыдущая сегодня или последняя вчерашняя."""
    keys = [shift.key for shift in config.shifts]
    if shift_key not in keys:
        return None
    index = keys.index(shift_key)
    if index > 0:
        return shift_date, keys[index - 1]
    return shift_date - timedelta(days=1), keys[-1]


async def prefill(
    config: ShiftHandoverConfig,
    shift_date: date,
    shift_key: str,
    session: AsyncSession,
    revision: HandoverRevision,
) -> None:
    """Новый черновик: «Сдают» — те, кто принял прошлую смену и всё ещё в списке."""
    revision.roster = empty_roster()
    before = shift_before(config, shift_date, shift_key)
    if before is None:
        return
    previous = await session.scalar(
        select(ShiftHandover).where(
            ShiftHandover.shift_date == before[0], ShiftHandover.shift_key == before[1]
        )
    )
    signed = await signable_revision(session, previous) if previous is not None else None
    roster = roster_read(signed) if signed is not None else None
    if roster is None:
        return
    signers = await eligible_signers()
    accepted = [signers[user_id] for user_id in roster.into if user_id in signers]
    if not accepted:
        return
    out = [str(signer.user_id) for signer in accepted]
    revision.roster = {
        "out": out + [None] * (len(roster.out) - len(out)),
        "in": [None] * len(roster.into),
    }
    names = tuple(signer.name for signer in accepted)
    store_texts(revision, Texts(out=names + ("",) * (len(roster.out) - len(names))))
