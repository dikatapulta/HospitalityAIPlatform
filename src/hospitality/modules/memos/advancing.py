"""Переход записки на следующий этап (spec 0077 §3.3): его делает последняя подпись этапа, а после
правки — и подтверждение утверждающего (spec 0095 §5.2, #1957).
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime

from hospitality.modules.memos.deposit import STEP_EXECUTE, is_deposit
from hospitality.modules.memos.execution_state import first_step
from hospitality.modules.memos.models import Memo, MemoSignature, MemoStatus
from hospitality.modules.memos.route import next_stage, stage_done


def advance_stage(
    memo: Memo, rows: Collection[MemoSignature], now: datetime, *, approvals_open: bool
) -> None:
    """Подписали все получатели этапа — записка у следующего, после последнего согласована.
    Пока утверждающий не подтвердил правку, сделанную после его подписи (`approvals_open`), она
    идёт по подписям, но не закрывается и на исполнение не попадает: у «Возврата депозита» шаг
    «На исполнение» — сам этап, у остальных он открывается согласованием."""
    stage = memo.current_stage
    assert stage is not None  # ответ или подтверждение бывают только у записки на этапе
    if not stage_done(rows, stage):
        return
    following = next_stage(rows, stage)
    closes = following is None or (is_deposit(memo) and following == STEP_EXECUTE)
    if closes and approvals_open:
        return
    if following is None:
        memo.status = MemoStatus.APPROVED
        memo.decided_at = now
        memo.execution_step = first_step(memo)  # дальше — «Исполнено» (spec 0117 §5)
    else:
        memo.current_stage = following
