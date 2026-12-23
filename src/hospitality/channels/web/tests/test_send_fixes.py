"""Отправка и вход в веб-чате (#1687): починки находок `docs/later/`, заметных гостю.

Без БД и браузера: скрипт страницы — статический текст, собранный при импорте (`page._JS`);
поведение в Chromium проверено руками при починке (тело PR #1687).
"""

from __future__ import annotations

from hospitality.channels.web import page


def _between(start: str, end: str) -> str:
    """Кусок скрипта страницы от `start` до ближайшего после него `end`."""
    return page._JS.split(start, 1)[1].split(end, 1)[0]


def test_request_has_a_deadline_so_send_button_never_hangs() -> None:
    """Повисший запрос держал кнопку выключенной и «печатает» до перезагрузки страницы:
    у `fetch` нет своего таймаута. Потолок — дольше хода с ожиданием замка (25 + 30 с)."""
    body = _between("async function api(", "const down")
    assert "const signal = AbortSignal.timeout && AbortSignal.timeout(9e4);" in body
    assert '{"Content-Type": "application/json"}, signal}' in body
    # обрыв по потолку — та же ветка «не доставлено», что и сеть без ответа
    assert body.index("AbortSignal.timeout(9e4)") < body.index("catch (e)")


def test_poll_clears_not_delivered_when_the_turn_went_through() -> None:
    """Ответ отправки оборвался, а опрос принёс сообщение гостя: пометка «Не доставлено» под
    ним снимается, и текст из поля не уходит новым ходом с новым ключом."""
    known = _between("function show(m) {", "shown.add(m.id);")
    branch = known.split("if (shown.has(m.client_message_id)) {", 1)[1]
    assert "retry && retry.cid === m.client_message_id" in branch
    assert 'retry.mine.classList.remove("failed"); retry.mine.nextSibling.remove();' in branch
    assert 'if (input.value === retry.text) input.value = "";' in branch
    assert "retry = null;" in branch and branch.rstrip().endswith("return;\n}")
