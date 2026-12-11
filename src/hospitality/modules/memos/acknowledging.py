"""«Ознакомлен(а)» и «Напомнить» (spec 0077 §13.4–13.5, #1371).

Отметка — тем же окном подтверждения, что подпись (`staff_confirm`): своё действие
`memo_acknowledge`, предмет — отель, запись и хэш содержимого с маршрутом, списком
ознакомляемых и вложениями (байты читаются заново, как у подписи). Два шага, как у подписи
(`signing.py`): `begin_acknowledgement` открывает вызов, `acknowledge` принимает ответ ключа
или пароль и под блокировкой записи сверяет, что подтверждённое не изменилось. Образец
подписи не нужен: линейный сотрудник отмечает и без «Моей подписи». Флаг отеля отметку
не держит — выданные записки отмечаются и при выключенном (§13.7).

«Напомнить» — только автор, не чаще раза в час на записку: время последнего —
`memos.ack_reminded_at`, проверка под блокировкой записи. Пуши шлёт кабинет.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Final

from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.memos.access import (
    ack_ids,
    acks_issued,
    load_sheet,
    not_found,
    require_author,
    wrong_state,
)
from hospitality.modules.memos.attachments import memo_attachments
from hospitality.modules.memos.codec import ACTION_ACKNOWLEDGE, seal_ack_proof, subject
from hospitality.modules.memos.editions import Frame, editions, revision_rows
from hospitality.modules.memos.models import MemoAcknowledgement, MemoStatus
from hospitality.modules.memos.route import route_of
from hospitality.modules.memos.schemas import PasskeyAnswer, PasswordAnswer
from hospitality.modules.memos.signing import confirm_answer
from hospitality.platform.staff_confirm import (
    ConfirmationRequest,
    ConfirmationSubject,
    begin_confirmation,
)
from hospitality.platform.staff_job_titles import signer_identity
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

# «Напомнить» — не чаще раза в час на записку (§13.5); кабинет по нему гасит кнопку.
ACK_REMIND_INTERVAL: Final = timedelta(hours=1)


async def _own_open_row(
    session: AsyncSession, staff: StaffContext, memo_id: uuid.UUID, *, lock: bool = False
) -> tuple[ConfirmationSubject, MemoAcknowledgement]:
    """Что подтверждает отметка и строка сотрудника. Нет строки или список не выдан —
    ERR-MEMO-001 (записки он не видит); уже отметил — ERR-MEMO-002."""
    memo, rows, acks = await load_sheet(session, staff, memo_id, lock=lock)
    own = next((row for row in acks if row.user_id == staff.user_id), None)
    if own is None or not acks_issued(memo):
        raise not_found()
    if own.acknowledged_at is not None:
        raise wrong_state()
    # Ознакомляются с последней редакцией (spec 0095 §5); без редакций — с записью.
    frame = Frame(route_of(rows), ack_ids(acks), await memo_attachments(session, memo))
    chain = editions(memo, frame, (await revision_rows(session, [memo.id]))[memo.id])
    return subject(memo, ACTION_ACKNOWLEDGE, chain[-1].hash), own


async def begin_acknowledgement(staff: StaffContext, memo_id: uuid.UUID) -> ConfirmationRequest:
    """Открыть окно подтверждения «Ознакомлен(а)»: проверки — до вызова."""
    async with session_scope() as session:
        confirmed, _ = await _own_open_row(session, staff, memo_id)
    return await begin_confirmation(staff, confirmed)


async def acknowledge(
    staff: StaffContext, memo_id: uuid.UUID, answer: PasskeyAnswer | PasswordAnswer
) -> datetime:
    """Принять подтверждение и отметить ознакомление; вернуть время отметки.

    Отказ подтверждения — ERR-AUTH-017 (ERR-AUTH-006 — бюджет пароля); запись или отметка
    за это время изменились — ERR-MEMO-002, подтверждение при этом израсходовано."""
    async with session_scope() as session:
        confirmed, _ = await _own_open_row(session, staff, memo_id)
    proof = await confirm_answer(staff, confirmed, answer)
    async with session_scope() as session:
        again, row = await _own_open_row(session, staff, memo_id, lock=True)
        if again != confirmed:
            raise wrong_state()
        row.method = proof.method.value
        row.proof_ciphertext = seal_ack_proof(row, proof)
        row.acknowledged_at = proof.confirmed_at
        row.signer_name, row.signer_job_title = await signer_identity(
            session, staff.user_id, staff.tenant_id
        )
    logger.info("memo_acknowledged", memo_id=str(memo_id), method=proof.method.value)
    return proof.confirmed_at


async def remind_acknowledgements(staff: StaffContext, memo_id: uuid.UUID) -> list[uuid.UUID]:
    """«Напомнить» автора: кому пуш — выданные и не отметившие (§13.5). Не автору —
    ERR-MEMO-001; список не выдан, все отметили или час с прошлого не прошёл —
    ERR-MEMO-002."""
    async with session_scope() as session:
        memo, _, acks = await load_sheet(session, staff, memo_id, lock=True)
        require_author(memo, staff, MemoStatus.APPROVED, MemoStatus.ISSUED)
        waiting = [row.user_id for row in acks if row.acknowledged_at is None]
        now = utc_now()
        last = memo.ack_reminded_at
        if not waiting or (last is not None and now - last < ACK_REMIND_INTERVAL):
            raise wrong_state()
        memo.ack_reminded_at = now
    logger.info("memo_ack_reminded", memo_id=str(memo_id), waiting=len(waiting))
    return waiting
