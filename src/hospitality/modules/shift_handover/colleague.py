"""Подтверждение коллеги на общем экране стойки (spec 0103 §5–§6, ADR-034 п. 4, #1565).

Две операции, которые модуль объявил допускающими общий экран
(`ConfirmationSubject.shared_screen`): подпись смены и «Возвращено гостю» по хвосту. Подписант
вводит свой пароль в сессии стойки (`platform/staff_confirm_colleague.py`): вошедший не
меняется, а подпись, закрытие и строка истории — на подписанте. Правила — те же, что у
подписи в своей сессии (`signing.py`) и закрытия хвоста (`tail_close.py`).

Включает второй способ флаг отеля `shift_handover.colleague_confirm_enabled` (подпись — ещё и
`signatures_enabled`); выключен — ERR-HANDOVER-001. Подписант — действующий сотрудник из
службы ресепшена или менеджер, как у своей подписи: права раздела он не теряет и не
приобретает от того, что сессия чужая. Уведомление подписанту шлёт кабинет: записано —
после ответа; пароль подошёл, а запись не удалась — до него, вызовом `unrecorded`.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from hospitality.modules.shift_handover.access import Desk, load_desk
from hospitality.modules.shift_handover.errors import not_found
from hospitality.modules.shift_handover.roster import eligible_signers
from hospitality.modules.shift_handover.schemas import HandoverRead
from hospitality.modules.shift_handover.signature_schemas import SignerOption
from hospitality.modules.shift_handover.signing import shown_target, write_signature
from hospitality.modules.shift_handover.tail_close import subject_for, write_close
from hospitality.modules.shift_handover.tail_models import TailOutcome
from hospitality.modules.shift_handover.tail_schemas import TailRead
from hospitality.platform.staff_confirm import ConfirmationRequest
from hospitality.platform.staff_confirm_colleague import (
    begin_colleague_confirmation,
    confirm_with_colleague_password,
)
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

# Сказать подписанту, что его пароль подошёл, а действие не записалось.
Unrecorded = Callable[[], Awaitable[None]]


async def _desk(staff: StaffContext, *, signatures: bool = False) -> Desk:
    desk = await load_desk(staff)
    config = desk.config
    if not config.colleague_confirm_enabled or (signatures and not config.signatures_enabled):
        raise not_found()
    return desk


async def _require_colleague(signer_user_id: uuid.UUID) -> None:
    if signer_user_id not in await eligible_signers():
        raise not_found()


async def _record[T](
    write: Awaitable[T],
    staff: StaffContext,
    signer_user_id: uuid.UUID,
    record_id: uuid.UUID,
    unrecorded: Unrecorded,
) -> T:
    """Записать действие, которое подписант уже подтвердил паролем. Не записалось — чем бы ни
    кончилась запись, он узнаёт об этом раньше, чем ответ увидит вошедший."""
    try:
        return await write
    except Exception:
        logger.warning(
            "shift_handover.colleague_confirmation_unrecorded",
            record_id=str(record_id),
            user_id=str(signer_user_id),
            session_user_id=str(staff.user_id),
        )
        await unrecorded()
        raise


async def colleague_options(staff: StaffContext) -> list[SignerOption]:
    """Кто может подтвердить возврат паролем в этой сессии: ресепшен и менеджеры, кроме
    вошедшего — у него своё подтверждение."""
    await _desk(staff)
    return [
        option for option in (await eligible_signers()).values() if option.user_id != staff.user_id
    ]


async def begin_colleague_signature(
    staff: StaffContext,
    handover_id: uuid.UUID,
    signer_user_id: uuid.UUID,
    revision: int,
    remark: str = "",
) -> ConfirmationRequest:
    """Вызов на подпись смены коллегой: не в составе редакции — ERR-HANDOVER-001, редакция
    другая или подпись уже стоит — ERR-HANDOVER-002, замечание сдающего — ERR-HANDOVER-004."""
    await _desk(staff, signatures=True)
    await _require_colleague(signer_user_id)
    target = await shown_target(signer_user_id, handover_id, revision, remark)
    return await begin_colleague_confirmation(staff, target.subject, signer_user_id)


async def complete_colleague_signature(
    staff: StaffContext,
    handover_id: uuid.UUID,
    signer_user_id: uuid.UUID,
    revision: int,
    remark: str,
    *,
    challenge_id: str,
    password: str,
    unrecorded: Unrecorded,
) -> HandoverRead:
    """Подпись смены паролем коллеги; отказ пароля — ERR-AUTH-017, бюджет — ERR-AUTH-006.
    Редакцию за это время исправили — ERR-HANDOVER-002, перед ним `unrecorded`."""
    desk = await _desk(staff, signatures=True)
    await _require_colleague(signer_user_id)
    shown = await shown_target(signer_user_id, handover_id, revision, remark)
    proof = await confirm_with_colleague_password(
        staff,
        shown.subject,
        signer_user_id=signer_user_id,
        challenge_id=challenge_id,
        password=password,
    )
    return await _record(
        write_signature(staff, desk, handover_id, shown, proof),
        staff,
        signer_user_id,
        handover_id,
        unrecorded,
    )


async def begin_colleague_return(
    staff: StaffContext, tail_id: uuid.UUID, signer_user_id: uuid.UUID
) -> ConfirmationRequest:
    """Вызов на «Возвращено гостю» паролем того, кто выдал деньги."""
    desk = await _desk(staff)
    await _require_colleague(signer_user_id)
    subject = await subject_for(desk, tail_id, TailOutcome.RETURNED)
    return await begin_colleague_confirmation(staff, subject, signer_user_id)


async def complete_colleague_return(
    staff: StaffContext,
    tail_id: uuid.UUID,
    signer_user_id: uuid.UUID,
    *,
    challenge_id: str,
    password: str,
    unrecorded: Unrecorded,
) -> TailRead:
    """Закрыть хвост «Возвращено гостю» от имени выдавшего; хвост за это время закрыли или
    изменили — ERR-HANDOVER-002, подтверждение израсходовано, перед отказом — `unrecorded`."""
    desk = await _desk(staff)
    await _require_colleague(signer_user_id)
    subject = await subject_for(desk, tail_id, TailOutcome.RETURNED)
    proof = await confirm_with_colleague_password(
        staff,
        subject,
        signer_user_id=signer_user_id,
        challenge_id=challenge_id,
        password=password,
    )
    write = write_close(
        signer_user_id,
        desk,
        tail_id,
        TailOutcome.RETURNED,
        proof=proof,
        sha=subject.content_sha256,
    )
    return await _record(write, staff, signer_user_id, tail_id, unrecorded)
