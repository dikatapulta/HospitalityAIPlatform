"""Исправление закрытой передачи (spec 0103 §4, ADR-034 §2): старший ресепшена или менеджер,
с подтверждением и причиной.

Подтверждение — канон `platform/staff_confirm.py`, как у закрытия месяца табеля: предмет —
отель, передача, действие `handover_correct` и хэш последней замороженной редакции, то есть
ровно то, что исправляют. `begin_correction` открывает окно, `complete_correction` принимает
ключ устройства или пароль и под замком передачи проверяет снова: передача всё ещё закрыта,
и последней замороженной осталась та же редакция. Итог — черновик следующей редакции копией
прежней, с причиной и доказательством шифртекстом и отметкой `after_close`; передача остаётся
`closed`, новых подписей смены не требуется. Пометка «исправлено после закрытия» в списке
прошлых смен — постоянная: её держит сама редакция (`history.py`).
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Final

from hospitality.modules.shift_handover.access import load_desk
from hospitality.modules.shift_handover.blank import clean_text
from hospitality.modules.shift_handover.errors import bad_value, not_found, wrong_state
from hospitality.modules.shift_handover.models import HandoverStatus, ShiftHandover
from hospitality.modules.shift_handover.reading import aad, latest_revision
from hospitality.modules.shift_handover.schemas import (
    MAX_REASON_CHARS,
    HandoverRead,
    PasskeyAnswer,
    PasswordAnswer,
)
from hospitality.modules.shift_handover.store import copy_revision, locked, read_in_session
from hospitality.platform.field_encryption import encrypt_field
from hospitality.platform.staff_confirm import (
    ConfirmationProof,
    ConfirmationRequest,
    ConfirmationSubject,
    begin_confirmation,
    confirm_with_passkey,
    confirm_with_password,
)
from hospitality.shared.db import session_scope
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_shift_handover

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

ACTION_CORRECT: Final = "handover_correct"


def correction_subject(
    tenant_id: uuid.UUID, handover_id: uuid.UUID, content_sha256: str
) -> ConfirmationSubject:
    return ConfirmationSubject(
        tenant_id=tenant_id,
        record_id=handover_id,
        action=ACTION_CORRECT,
        content_sha256=content_sha256,
    )


async def _closed_sha(handover_id: uuid.UUID) -> str:
    """Хэш последней замороженной редакции закрытой передачи без черновика исправления."""
    async with session_scope() as session:
        handover = await session.get(ShiftHandover, handover_id)
        if handover is None:
            raise not_found()
        revision = await latest_revision(session, handover_id)
        if handover.status is not HandoverStatus.CLOSED or revision.content_sha256 is None:
            raise wrong_state()
        return revision.content_sha256


async def begin_correction(staff: StaffContext, handover_id: uuid.UUID) -> ConfirmationRequest:
    """Окно подтверждения исправления; не старший — ERR-HANDOVER-005, передача не закрыта
    или исправление уже открыто — ERR-HANDOVER-002."""
    (await load_desk(staff)).require_senior()
    sha = await _closed_sha(handover_id)
    return await begin_confirmation(staff, correction_subject(staff.tenant_id, handover_id, sha))


async def complete_correction(
    staff: StaffContext,
    handover_id: uuid.UUID,
    reason: str,
    answer: PasskeyAnswer | PasswordAnswer,
) -> HandoverRead:
    """Принять подтверждение и открыть черновик исправления. Причины нет — ERR-HANDOVER-004
    (`reason_required`); отказ подтверждения — ERR-AUTH-017 (бюджет пароля — ERR-AUTH-006);
    передачу за это время уже исправляют — ERR-HANDOVER-002, подтверждение израсходовано."""
    desk = await load_desk(staff)
    desk.require_senior()
    text = clean_text(reason, MAX_REASON_CHARS)
    if not text:
        raise bad_value("reason_required")
    sha = await _closed_sha(handover_id)
    proof = await confirm_answer(
        staff, correction_subject(staff.tenant_id, handover_id, sha), answer
    )
    async with session_scope() as session:
        handover = await locked(session, handover_id)
        frozen = await latest_revision(session, handover_id)
        if handover.status is not HandoverStatus.CLOSED or frozen.content_sha256 != sha:
            raise wrong_state()
        revision = await copy_revision(
            session, frozen, staff.user_id, reason=text, after_close=True
        )
        revision.proof_ciphertext = encrypt_field(
            proof.model_dump_json(), aad(revision, "proof_ciphertext")
        )
        result = await read_in_session(session, desk, handover)
    record_shift_handover("corrected_after_close")
    logger.info(
        "shift_handover.corrected_after_close",
        handover_id=str(handover_id),
        revision=revision.number,
        method=proof.method.value,
        actor_user_id=str(staff.user_id),
    )
    return result


async def confirm_answer(
    staff: StaffContext, subject: ConfirmationSubject, answer: PasskeyAnswer | PasswordAnswer
) -> ConfirmationProof:
    """Ответ окна подтверждения — ключ устройства или пароль; его же принимает подпись смены."""
    if isinstance(answer, PasskeyAnswer):
        return await confirm_with_passkey(
            staff, subject, challenge_id=answer.challenge_id, credential_json=answer.credential_json
        )
    return await confirm_with_password(
        staff,
        subject,
        challenge_id=answer.challenge_id,
        password=answer.password,
        client_ip=answer.client_ip,
        device_token=answer.device_token,
    )
