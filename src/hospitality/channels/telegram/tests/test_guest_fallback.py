"""Резерв на сбой перевода итога гостю: у каждого шаблона — три языка (#1689)."""

from __future__ import annotations

from hospitality.channels.telegram import guest_fallback, notifications
from hospitality.channels.telegram.reopen_notice import GUEST_REOPENED_TEXT


def test_every_guest_template_has_a_fallback() -> None:
    """Новый или изменённый русский шаблон без пары молча вернул бы гостю один русский."""
    templates = {
        *(template for template, _ in notifications._GUEST_CLOSE_TEXTS.values()),
        notifications.GUEST_DONE_PARTIAL_TEXT,
        *notifications._GUEST_CANCELLED_BY_REASON.values(),
        GUEST_REOPENED_TEXT,
    }
    assert templates == guest_fallback.known_templates()


def test_staff_note_stays_last_as_written() -> None:
    text = guest_fallback.trilingual(
        notifications.GUEST_DONE_PARTIAL_TEXT, summary="полотенца", staff_note="одно, второго нет"
    )
    assert text is not None
    assert text.splitlines()[1] == notifications.GUEST_DONE_PARTIAL_TEXT.format(summary="полотенца")
    assert text.endswith("\nОт персонала: одно, второго нет")


def test_unknown_template_has_no_fallback() -> None:
    assert guest_fallback.trilingual("Другой текст «{summary}»", summary="x") is None
