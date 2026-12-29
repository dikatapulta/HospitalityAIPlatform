"""Редакция передачи для печати (spec 0103 §8, #1563): что вправе уйти на бумагу.

Печатается последняя обычная редакция — под ней стоят подписи смены — и каждое исправление
после закрытия: оно идёт листом «Исправление к передаче» рядом с подписанным бланком, поэтому
несёт и редакцию, которую исправляет. Редакцию, которую до закрытия заменило «Исправить»,
не печатают: подпись под ней ничего не значит, а второй лист той же смены путал бы. Черновик
отдаётся как есть — плашку «ЧЕРНОВИК — не подписывать» ставит лист (`frozen_at` пуст).

Чтение ничего не создаёт: в отличие от открытия смены, черновика новой передачи здесь нет.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from hospitality.modules.shift_handover.access import load_desk
from hospitality.modules.shift_handover.errors import not_found
from hospitality.modules.shift_handover.models import HandoverRevision, ShiftHandover
from hospitality.modules.shift_handover.reading import (
    blank_of,
    handover_read,
    lines_of,
    revision_read,
)
from hospitality.modules.shift_handover.schemas import HandoverRead, RevisionRead
from hospitality.modules.shift_handover.signature_reading import signable_revision, signatures_of
from hospitality.shared.db import session_scope
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)


class HandoverPrint(BaseModel):
    """Печатаемая редакция (`handover.revision`); у исправления после закрытия — ещё
    исправленная ею редакция, кто и когда его подтвердил. `printable` — номера редакций
    передачи, у которых есть лист."""

    model_config = ConfigDict(frozen=True)

    handover: HandoverRead
    printable: tuple[int, ...]
    corrects: RevisionRead | None = None
    corrected_by_user_id: uuid.UUID | None = None
    corrected_at: datetime | None = None


async def print_handover(
    staff: StaffContext, handover_id: uuid.UUID, number: int | None = None
) -> HandoverPrint:
    """Лист передачи: без номера — последняя редакция; номер заменённой или чужой редакции,
    нет передачи или раздела — ERR-HANDOVER-001."""
    desk = await load_desk(staff)
    async with session_scope() as session:
        handover = await session.get(ShiftHandover, handover_id)
        if handover is None:
            raise not_found()
        revisions = list(
            await session.scalars(
                select(HandoverRevision)
                .where(HandoverRevision.handover_id == handover_id)
                .order_by(HandoverRevision.number)
            )
        )
        signed_by_shift = [revision for revision in revisions if not revision.after_close][-1]
        sheets = [signed_by_shift, *(revision for revision in revisions if revision.after_close)]
        numbers = [sheet.number for sheet in sheets]
        if number is not None and number not in numbers:
            raise not_found()
        index = numbers.index(number) if number is not None else len(sheets) - 1
        revision = sheets[index]
        signable = await signable_revision(session, handover)
        signed = (signable.number, await signatures_of(session, signable)) if signable else None
        read = handover_read(
            handover, revision, await lines_of(session, revision.id), desk.config, signed
        )
        corrects = None
        if revision.after_close:
            lines = await lines_of(session, sheets[index - 1].id)
            corrects = revision_read(sheets[index - 1], lines, blank_of(desk.config, lines))
    logger.info(
        "shift_handover.print_opened",
        handover_id=str(handover_id),
        revision=revision.number,
        after_close=revision.after_close,
        actor_user_id=str(staff.user_id),
    )
    return HandoverPrint(
        handover=read,
        printable=tuple(numbers),
        corrects=corrects,
        corrected_by_user_id=revision.created_by_user_id if corrects is not None else None,
        corrected_at=revision.created_at if corrects is not None else None,
    )
