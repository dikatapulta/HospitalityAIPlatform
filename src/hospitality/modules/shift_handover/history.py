"""Список прошлых смен для старшего ресепшена и менеджера (spec 0103 §4, §9).

Строка смены несёт итог проверок последней замороженной редакции; смена с остатком «не
объяснено» или расхождением по наличным — красная (§10: фиксации остаток не мешает, сигнал —
здесь). Исправление после закрытия — постоянная пометка с итогом проверок до него: прежнюю
редакцию никто не меняет, поэтому итог «до» читается из неё самой.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from typing import TYPE_CHECKING, Final

from sqlalchemy import select

from hospitality.modules.shift_handover.access import load_desk
from hospitality.modules.shift_handover.models import (
    HandoverRevision,
    HandoverStatus,
    ShiftHandover,
)
from hospitality.modules.shift_handover.schemas import HandoverSummary
from hospitality.modules.shift_handover.signature_models import HandoverSignature
from hospitality.shared.db import session_scope

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

DEFAULT_HISTORY_LIMIT: Final = 62  # месяц при двух сменах в сутки
MAX_HISTORY_LIMIT: Final = 400


async def list_handovers(
    staff: StaffContext, *, limit: int = DEFAULT_HISTORY_LIMIT
) -> list[HandoverSummary]:
    """Передачи отеля, новые сверху; не старший — ERR-HANDOVER-005."""
    desk = await load_desk(staff)
    desk.require_senior()
    labels = {shift.key: shift.label for shift in desk.config.shifts}
    async with session_scope() as session:
        handovers = list(
            await session.scalars(
                select(ShiftHandover)
                .order_by(ShiftHandover.shift_date.desc(), ShiftHandover.shift_key.desc())
                .limit(min(max(limit, 1), MAX_HISTORY_LIMIT))
            )
        )
        frozen: defaultdict[uuid.UUID, list[HandoverRevision]] = defaultdict(list)
        signed: set[uuid.UUID] = set()
        if handovers:
            for revision in await session.scalars(
                select(HandoverRevision)
                .where(
                    HandoverRevision.handover_id.in_([handover.id for handover in handovers]),
                    HandoverRevision.frozen_at.is_not(None),
                )
                .order_by(HandoverRevision.number)
            ):
                frozen[revision.handover_id].append(revision)
            revision_ids = [rev.id for revisions in frozen.values() for rev in revisions]
            signed = set(
                await session.scalars(
                    select(HandoverRevision.handover_id)
                    .join(HandoverSignature, HandoverSignature.revision_id == HandoverRevision.id)
                    .where(HandoverRevision.id.in_(revision_ids))
                    .distinct()
                )
            )
    return [
        _summary(handover, frozen[handover.id], labels, signed=handover.id in signed)
        for handover in handovers
    ]


def _summary(
    handover: ShiftHandover,
    revisions: list[HandoverRevision],
    labels: dict[str, str],
    *,
    signed: bool,
) -> HandoverSummary:
    last = revisions[-1] if revisions else None
    corrected = next((index for index, rev in enumerate(revisions) if rev.after_close), None)
    before = revisions[corrected - 1] if corrected else None
    card = last.card_unexplained if last else None
    cash = last.cash_difference if last else None
    return HandoverSummary(
        id=handover.id,
        shift_date=handover.shift_date,
        shift_key=handover.shift_key,
        shift_label=labels.get(handover.shift_key, handover.shift_key),
        status=handover.status,
        revision=last.number if last else None,
        card_unexplained=card,
        cash_difference=cash,
        red=bool(card) or bool(cash),
        corrected_after_close=corrected is not None,
        card_unexplained_before=before.card_unexplained if before else None,
        cash_difference_before=before.cash_difference if before else None,
        signed_in_program=signed and handover.status is HandoverStatus.CLOSED,
    )
