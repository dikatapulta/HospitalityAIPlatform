"""Отправка и вход в веб-чате (#1687): починки находок `docs/later/`, заметных гостю.

Без БД и браузера: скрипт страницы — статический текст, собранный при импорте (`page._JS`);
поведение в Chromium проверено руками при починке (тело PR #1687).
"""

from __future__ import annotations

from hospitality.channels.web import page
from hospitality.channels.web.schemas import SendMessageBody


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


def test_reload_during_a_turn_shows_typing_until_the_reply() -> None:
    """Гость обновил страницу, пока ход идёт: «печатает» не показывалось, и гость слал то же
    ещё раз — второй оплаченный ход. Точки — пока последнее сообщение его и моложе минуты;
    снимает их ответ отеля из опроса или минута, но не чужая отправка в полёте."""
    start = page._JS.rsplit("(async () => {", 1)[1]
    assert 'last.direction === "inbound" && Date.now() - new Date(last.created_at) < 6e4' in start
    assert "typing(true); setTimeout(() => send.disabled || typing(false), 6e4);" in start
    poll = _between("async function poll() {", "\nconst enter")
    assert 'if (div && m.direction === "outbound" && !send.disabled) typing(false);' in poll


def test_go_key_in_code_field_leads_to_the_consent_button() -> None:
    """У поля кода `enterkeyhint="go"`, а Enter не слушался: «Перейти» ничего не делало, кнопка
    — ниже экрана под согласием. Enter ведёт к ней, но не входит сам: кнопка — согласие."""
    assert 'id="code"' in page.render() and 'enterkeyhint="go"' in page.render()
    handler = _between('$("code").addEventListener("keydown", (e) => {', "\n});")
    assert 'e.key === "Enter"' in handler
    assert 'enter.focus(); enter.scrollIntoView({block: "center"});' in handler
    assert "enter.click()" not in handler and "/session" not in handler


def test_message_field_stops_at_the_schema_limit() -> None:
    """Длиннее предела схемы — 422, и страница писала «Не доставлено, попробуйте ещё раз»,
    хотя повтор не поможет никогда. Поле не берёт больше: до предела гость получает вежливый
    ответ о длине (`MESSAGE_TOO_LONG_REPLY`), а не ложное «попробуйте ещё раз»."""
    limit = next(
        rule.max_length
        for rule in SendMessageBody.model_fields["text"].metadata
        if hasattr(rule, "max_length")
    )
    assert f'<input id="text" autocomplete="off" enterkeyhint="send" maxlength="{limit}">' in (
        page.render()
    )
