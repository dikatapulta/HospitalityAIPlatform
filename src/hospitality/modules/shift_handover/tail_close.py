"""Закрытие хвоста с исходом и стирание его текста (spec 0103 §5, §8; P-9).

- «Оплачено» — вошедший, без подтверждения: деньги проходят через кассу и видны в сверке.
- «Возвращено гостю» — с подтверждением того, кто выдал деньги: ключ устройства или пароль
  в своей сессии либо пароль выдавшего на общем экране (`colleague.py`, #1565).
- «Списано» — только старший ресепшена или менеджер, с подтверждением.
- «Внесено по ошибке» — у хвоста, у которого суммы не было никогда, любой сотрудник; у хвоста
  с суммой (`had_amount`: убрать сумму перед закрытием не помогает) — по правилам «Списано».

Подтверждение — канон `platform/staff_confirm.py`, как у исправления кассы (`correction.py`):
предмет — отель, хвост, действие `tail_<исход>` и хэш того, что закрывают (номер, вид, сумма,
время последней правки). `complete_tail_close` под замком хвоста проверяет снова: хвост открыт
и не менялся. Доказательство — шифртекстом в строке истории «закрыт».

«Стереть текст» по обращению гостя — старший ресепшена или менеджер: суть и тексты истории
уходят, суммы и факты остаются (§8).
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import select

from hospitality.modules.shift_handover.access import Desk, load_desk
from hospitality.modules.shift_handover.correction import confirm_answer
from hospitality.modules.shift_handover.errors import bad_value, not_found, wrong_state
from hospitality.modules.shift_handover.schemas import PasskeyAnswer, PasswordAnswer
from hospitality.modules.shift_handover.tail_models import (
    ShiftTail,
    TailEventKind,
    TailOutcome,
)
from hospitality.modules.shift_handover.tail_retention import erase_texts
from hospitality.modules.shift_handover.tail_schemas import TailRead
from hospitality.modules.shift_handover.tail_store import (
    add_event,
    locked_tail,
    money_text,
    read_one,
    refresh_open_gauge,
)
from hospitality.platform.staff_confirm import (
    ConfirmationProof,
    ConfirmationRequest,
    ConfirmationSubject,
    begin_confirmation,
    content_sha256,
)
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)


def needs_senior(tail: ShiftTail, outcome: TailOutcome) -> bool:
    return outcome is TailOutcome.WRITTEN_OFF or (
        outcome is TailOutcome.MISTAKE and tail.had_amount
    )


def needs_confirmation(tail: ShiftTail, outcome: TailOutcome) -> bool:
    return outcome is TailOutcome.RETURNED or needs_senior(tail, outcome)


def _check(desk: Desk, tail: ShiftTail, outcome: TailOutcome) -> None:
    if tail.outcome is not None:
        raise wrong_state()
    if needs_senior(tail, outcome):
        desk.require_senior()


def _tail_sha(tail: ShiftTail) -> str:
    return content_sha256(
        str(tail.id),
        tail.rooms,
        tail.kind.value,
        money_text(tail.amount, tail.currency) or "",
        tail.updated_at.isoformat(),
    )


def _subject(tail: ShiftTail, outcome: TailOutcome) -> ConfirmationSubject:
    return ConfirmationSubject(
        tenant_id=tail.tenant_id,
        record_id=tail.id,
        action=f"tail_{outcome.value}",
        content_sha256=_tail_sha(tail),
        # На общем экране — только возврат денег гостю (spec 0103 §6): списание — своим входом.
        shared_screen=outcome is TailOutcome.RETURNED,
    )


async def write_close(
    actor_user_id: uuid.UUID,
    desk: Desk,
    tail_id: uuid.UUID,
    outcome: TailOutcome,
    *,
    proof: ConfirmationProof | None,
    sha: str | None,
) -> TailRead:
    """Закрыть под замком хвоста; `actor_user_id` — вошедший либо подтвердивший (§3).

    Правила исхода проверяются здесь же, а не до замка: сумма, вписанная коллегой между
    проверкой и записью, не даст закрыть без подтверждения."""
    async with session_scope() as session:
        tail = await locked_tail(session, tail_id)
        _check(desk, tail, outcome)
        if proof is None and needs_confirmation(tail, outcome):
            raise bad_value("confirmation")
        if sha is not None and _tail_sha(tail) != sha:
            raise wrong_state()
        now = utc_now()
        tail.outcome = outcome
        tail.closed_at = now
        tail.closed_by_user_id = actor_user_id
        tail.updated_at = now
        add_event(
            session,
            tail,
            actor_user_id,
            TailEventKind.CLOSED,
            outcome=outcome,
            proof_json=proof.model_dump_json() if proof is not None else None,
        )
        result = await read_one(session, tail)
        await refresh_open_gauge(session)
    logger.info(
        "shift_tail.closed",
        tail_id=str(tail_id),
        outcome=outcome.value,
        method=proof.method.value if proof is not None else None,
        actor_user_id=str(actor_user_id),
    )
    return result


async def close_tail(staff: StaffContext, tail_id: uuid.UUID, outcome: TailOutcome) -> TailRead:
    """Закрыть без подтверждения: «Оплачено» и «Внесено по ошибке» у хвоста без суммы.
    Исходу нужно подтверждение — ERR-HANDOVER-004 (`confirmation`), не старший у «Списано» —
    ERR-HANDOVER-005, хвост уже закрыт — ERR-HANDOVER-002."""
    desk = await load_desk(staff)
    return await write_close(staff.user_id, desk, tail_id, outcome, proof=None, sha=None)


async def subject_for(desk: Desk, tail_id: uuid.UUID, outcome: TailOutcome) -> ConfirmationSubject:
    async with session_scope() as session:
        tail = await session.scalar(select(ShiftTail).where(ShiftTail.id == tail_id))
        if tail is None:
            raise not_found()
        _check(desk, tail, outcome)
        if not needs_confirmation(tail, outcome):
            raise bad_value("outcome")
        return _subject(tail, outcome)


async def begin_tail_close(
    staff: StaffContext, tail_id: uuid.UUID, outcome: TailOutcome
) -> ConfirmationRequest:
    """Окно подтверждения «Возвращено», «Списано» и «Внесено по ошибке» у хвоста с суммой."""
    desk = await load_desk(staff)
    subject = await subject_for(desk, tail_id, outcome)
    return await begin_confirmation(staff, subject)


async def complete_tail_close(
    staff: StaffContext,
    tail_id: uuid.UUID,
    outcome: TailOutcome,
    answer: PasskeyAnswer | PasswordAnswer,
) -> TailRead:
    """Принять подтверждение и закрыть; отказ — ERR-AUTH-017 (бюджет пароля — ERR-AUTH-006),
    хвост за это время закрыли или изменили — ERR-HANDOVER-002, подтверждение израсходовано."""
    desk = await load_desk(staff)
    subject = await subject_for(desk, tail_id, outcome)
    proof = await confirm_answer(staff, subject, answer)
    return await write_close(
        staff.user_id, desk, tail_id, outcome, proof=proof, sha=subject.content_sha256
    )


async def erase_tail_text(staff: StaffContext, tail_id: uuid.UUID) -> TailRead:
    """«Стереть текст» по обращению гостя (§8): суть и тексты истории; старший — иначе
    ERR-HANDOVER-005. Повтор только дописывает строку истории."""
    (await load_desk(staff)).require_senior()
    async with session_scope() as session:
        tail = await locked_tail(session, tail_id)
        await erase_texts(session, [tail.id])
        add_event(session, tail, staff.user_id, TailEventKind.TEXT_ERASED)
        await session.refresh(tail)
        result = await read_one(session, tail)
    logger.info("shift_tail.text_erased", tail_id=str(tail_id), actor_user_id=str(staff.user_id))
    return result
