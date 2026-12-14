"""Изменения редакции против предыдущей (spec 0095 §6; PR 4б серии #1397): по абзацам и словам,
удалённое — отдельно; проверка архива читает лист без зачёркнутого."""

from __future__ import annotations

from hospitality.staff_portal import memos_archive_verify as verify
from hospitality.staff_portal import memos_diff


def _text(paragraph: dict[str, object]) -> str:
    parts = paragraph["parts"]
    assert isinstance(parts, list)
    return "".join(text for kind, text in parts if kind != "del")


def test_words_keep_the_new_text_without_deleted() -> None:
    parts = memos_diff.words("Удержать половину суммы", "Удержать всю сумму сразу")
    assert parts[:3] == [("same", "Удержать "), ("del", "половину"), ("ins", "всю")]
    assert "".join(text for kind, text in parts if kind != "del") == "Удержать всю сумму сразу"


def test_paragraphs_follow_the_new_revision() -> None:
    old = "Заказчик: ТОО «Банкет».\n\nПричина: перенос.\nКуда вернуть: на карту."
    new = "Заказчик: ТОО «Банкет», договор № 7.\nКуда вернуть: на счёт.\nСумма сверена."
    result = memos_diff.paragraphs(old, new)
    kept = [paragraph for paragraph in result if not paragraph["gone"]]
    assert [_text(paragraph) for paragraph in kept] == memos_diff.lines(new)
    gone = [paragraph for paragraph in result if paragraph["gone"]]
    assert gone == [{"gone": True, "parts": [("del", "Причина: перенос.")]}]
    assert kept[-1]["parts"] == [("ins", "Сумма сверена.")]
    unchanged = memos_diff.paragraphs(new, new)
    assert all(
        paragraph["parts"] == [("same", line)]
        for paragraph, line in zip(unchanged, memos_diff.lines(new), strict=True)
    )


def test_sheet_parser_skips_struck_text() -> None:
    """Зачёркнутое на листе не входит в подписанный текст; удалённый абзац — не абзац."""
    html = (
        '<div class="memo-paper-text"><p>Удержать <del>половину</del><ins>всю</ins> сумму</p>'
        '<div class="memo-paper-gone"><del>Причина: перенос.</del></div><p>Сверено.</p></div>'
    )
    parser = verify._SheetParser()
    parser.feed(html)
    assert parser.found["text"] == ["Удержать всю сумму", "Сверено."]
