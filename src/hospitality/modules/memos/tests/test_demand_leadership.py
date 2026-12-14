"""Отметка «Руководство» (spec 0077 §6, #1394) в правиле требования объяснения: у отмеченного
старшего требует только отмеченный с этапом подписи выше; равные этапы и без этапа — нельзя;
у других уровней отметка не действует; службы и менеджер — как раньше."""

from __future__ import annotations

import pytest

from hospitality.modules.memos.api import DemandParty, demand_refusal
from hospitality.platform.models import StaffRole

ADMIN = frozenset({"administration"})


def _senior(stage: int | None = None, *, leadership: bool = False) -> DemandParty:
    return DemandParty(StaffRole.SENIOR, ADMIN, memo_stage=stage, leadership=leadership)


MANAGER = DemandParty(StaffRole.MANAGER, frozenset())


@pytest.mark.parametrize(
    ("demander", "target", "reason"),
    [
        # Старший без отметки — у отмеченного нельзя, у неотмеченного — как раньше.
        (_senior(), _senior(8, leadership=True), "leadership"),
        (_senior(9), _senior(1, leadership=True), "leadership"),
        (_senior(), _senior(), None),
        # Отмеченный — у отмеченного только с меньшим номером этапа.
        (_senior(8, leadership=True), _senior(7, leadership=True), None),
        (_senior(7, leadership=True), _senior(8, leadership=True), "leadership"),
        (_senior(7, leadership=True), _senior(7, leadership=True), "leadership"),
        (_senior(None, leadership=True), _senior(7, leadership=True), "leadership"),
        (_senior(8, leadership=True), _senior(None, leadership=True), "leadership"),
        # Отмеченный у неотмеченного — как раньше.
        (_senior(1, leadership=True), _senior(9), None),
        # Отметка у сотрудника не действует (ставят её только старшему).
        (_senior(), DemandParty(StaffRole.STAFF, ADMIN, leadership=True), None),
        (DemandParty(StaffRole.STAFF, ADMIN, 9, True), _senior(1, leadership=True), "leadership"),
        # Службы и менеджер — как раньше: отметка их не обходит.
        (
            _senior(9, leadership=True),
            DemandParty(StaffRole.SENIOR, frozenset({"fnb"}), 1, True),
            "not_your_service",
        ),
        (_senior(9, leadership=True), MANAGER, "not_your_service"),
        (MANAGER, _senior(9, leadership=True), None),
    ],
)
def test_demand_refusal(demander: DemandParty, target: DemandParty, reason: str | None) -> None:
    assert demand_refusal(demander, target) == reason
