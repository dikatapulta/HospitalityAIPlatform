"""`проверка.py` на редкой записке и испорченном архиве (#1700): ответ проверяющему, а не
трассировка или ложное «не читается». Подмена подписи — `test_memos_archive_verify_unit.py`."""

from __future__ import annotations

from hospitality.staff_portal import memos_archive_verify as verify


def test_title_or_text_starting_with_deposit_is_not_refund_fields() -> None:
    """Части «deposit:» — только хвост после маршрута: тема и текст с теми же буквами в начале
    поля возврата не дают (до #1700 — KeyError `rule`, «не читается» у исправной записки)."""
    memo = {"content": ["memo", "", "deposit: банкет 12.03", "deposit:rule:7:50", "", "", "1:x"]}
    assert verify.deposit_cells(memo) == []
