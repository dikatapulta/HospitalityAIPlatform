"""«Исправить», «Подписано на бумаге», «Передана на бумаге» (spec 0103 §4, шаг 1).

- «Исправить» до закрытия — следующая редакция копией замороженной, передача снова `draft`;
  прежняя редакция остаётся как есть. Причина необязательна: до закрытия бумагу ещё не
  подписали.
- «Подписано на бумаге» — принимающая смена закрывает замороженную передачу, когда подписей
  в программе у отеля нет (§4, «Закрытие»); с ними (`signatures_enabled`) смену закрывают
  подписи (`signing.py`), и кнопки нет — ERR-HANDOVER-002.
- «Передана на бумаге» — старший ресепшена или менеджер отмечает смену, прошедшую мимо
  программы; ставится вместо незакрытой передачи, в том числе ещё не открытой.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import TYPE_CHECKING

from hospitality.modules.shift_handover.access import load_desk
from hospitality.modules.shift_handover.blank import clean_text
from hospitality.modules.shift_handover.errors import wrong_state
from hospitality.modules.shift_handover.models import HandoverStatus
from hospitality.modules.shift_handover.reading import latest_revision
from hospitality.modules.shift_handover.schemas import MAX_REASON_CHARS, HandoverRead
from hospitality.modules.shift_handover.service import checked_shift
from hospitality.modules.shift_handover.store import copy_revision, ensure, locked, read_in_session
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_shift_handover

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)


async def reopen(staff: StaffContext, handover_id: uuid.UUID, reason: str = "") -> HandoverRead:
    """«Исправить» замороженную незакрытую передачу; другое состояние — ERR-HANDOVER-002."""
    desk = await load_desk(staff)
    text = clean_text(reason, MAX_REASON_CHARS)
    async with session_scope() as session:
        handover = await locked(session, handover_id)
        frozen = await latest_revision(session, handover.id)
        if handover.status is not HandoverStatus.FROZEN or frozen.frozen_at is None:
            raise wrong_state()
        revision = await copy_revision(session, frozen, staff.user_id, reason=text or None)
        handover.status = HandoverStatus.DRAFT
        result = await read_in_session(session, desk, handover)
    logger.info(
        "shift_handover.reopened",
        handover_id=str(handover_id),
        revision=revision.number,
        actor_user_id=str(staff.user_id),
    )
    return result


async def sign_on_paper(staff: StaffContext, handover_id: uuid.UUID) -> HandoverRead:
    """«Подписано на бумаге»: замороженная передача закрыта; иначе ERR-HANDOVER-002."""
    desk = await load_desk(staff)
    async with session_scope() as session:
        handover = await locked(session, handover_id)
        if handover.status is not HandoverStatus.FROZEN or desk.config.signatures_enabled:
            raise wrong_state()
        handover.status = HandoverStatus.CLOSED
        handover.closed_at = utc_now()
        handover.closed_by_user_id = staff.user_id
        result = await read_in_session(session, desk, handover)
    record_shift_handover("signed_on_paper")
    logger.info(
        "shift_handover.closed", handover_id=str(handover_id), actor_user_id=str(staff.user_id)
    )
    return result


async def pass_on_paper(staff: StaffContext, shift_date: date, shift_key: str) -> HandoverRead:
    """«Передана на бумаге» (старший): смена без закрытой передачи отмечена; закрытую или уже
    отмеченную — ERR-HANDOVER-002, будущую — ERR-HANDOVER-004."""
    desk = await load_desk(staff)
    desk.require_senior()
    checked_shift(desk, shift_date, shift_key)
    async with session_scope() as session:
        handover = await ensure(session, staff, shift_date, shift_key)
        if handover.status not in (HandoverStatus.DRAFT, HandoverStatus.FROZEN):
            raise wrong_state()
        handover.status = HandoverStatus.PAPER
        handover.closed_at = utc_now()
        handover.closed_by_user_id = staff.user_id
        result = await read_in_session(session, desk, handover)
    record_shift_handover("passed_on_paper")
    logger.info(
        "shift_handover.passed_on_paper",
        handover_id=str(result.id),
        actor_user_id=str(staff.user_id),
    )
    return result
