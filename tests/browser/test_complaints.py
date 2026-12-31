"""«Жалобы» (spec 0119 §7, #1938) в браузере против настоящего приложения (`live`).

Путь целиком: записал со слов гостя — взял — сохранил меры — закрыл итогом — гость доволен.
Скрипт страницы, а не сервер, решает то, что проверено рядом: набранное не пропадает при
соседнем действии, без итога запрос не уходит, повтор после обрыва связи — та же жалоба.
Последним — гость в чате: кнопки под вопросом «Сейчас всё хорошо?» (§5, #1939).
Ширина — телефон 360 px и компьютер.
"""

from __future__ import annotations

import base64
import uuid

import pytest

from hospitality.channels.common.store import ensure_conversation
from hospitality.channels.telegram.complaint_question import ask_guest_after_outcome
from hospitality.channels.telegram.tests.conftest import RecordingSender
from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.guests import api as guests_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform.complaints_config import ComplaintsConfig
from hospitality.platform.config import mutate_tenant_config
from hospitality.platform.config_values import LocalizedText
from hospitality.shared.db import platform_session_scope
from tests.browser.chrome import Tab
from tests.browser.live import Live
from tests.browser.test_guest_paths import FAST_TIMERS, enter_chat, uuid_of
from tests.browser.test_memo_execution import _click, _open, _text

pytestmark = pytest.mark.browser

SERVICE = "guest-relations"
NEW_FORM = "[data-complaint-new]"
CASE = "[data-complaint]"
CLOSE_FORM = 'form[data-action="resolve"]'
ABOUT_FORM = "form[data-changed-only]"
WIDTHS = ((360, 780, True), (1280, 900, False))
MEASURES = "Починили кондиционер, извинились"
WORDS = "Кондиционер гудел всю ночь, а на звонки никто не ответил"


@pytest.fixture
def desk(live: Live) -> Live:
    """Служба жалоб у отеля сида и включённые жалобы; повтор — без второй службы."""

    async def prepare() -> None:
        keys = {category.key for category in await requests_api.list_categories()}
        if SERVICE not in keys:
            await requests_api.create_category(
                requests_api.RequestCategoryCreate(key=SERVICE, name="Работа с гостями")
            )
        places = (
            {"key": "lift", "names": LocalizedText(ru="Лифт", kk="Лифт", en="Lift").model_dump()},
        )
        block = ComplaintsConfig.model_validate(
            {"enabled": True, "service_key": SERVICE, "places": places}
        )
        async with platform_session_scope() as session:
            await mutate_tenant_config(
                session,
                live.tenant_id,
                lambda config: config.model_copy(update={"complaints": block}),
            )

    live.check(prepare)
    return live


def _size(tab: Tab, width: int, height: int, mobile: bool) -> None:
    tab.send(
        "Emulation.setDeviceMetricsOverride",
        {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": mobile},
    )


def _fits(tab: Tab) -> None:
    """Страница не шире экрана: вбок не листается."""
    assert tab.eval("document.documentElement.scrollWidth <= window.innerWidth")


def _cases(live: Live) -> list[feedback_api.ComplaintRead]:
    actor = requests_api.ActingUser(user_id=uuid.UUID(live.staff[0]["user_id"]), display_name="М")
    by = feedback_api.ComplaintStaff(actor=actor, is_manager=True)

    async def read() -> list[feedback_api.ComplaintRead]:
        found = [
            case
            for is_open in (True, False)
            for case in await feedback_api.list_complaints(by=by, is_open=is_open, limit=50)
        ]
        return sorted(found, key=lambda case: case.number)

    return live.check(read)


def _record(tab: Tab, live: Live, words: str) -> None:
    """«Записать жалобу» менеджером: форма уводит на само дело."""
    _open(tab, live, "complaints/new", NEW_FORM)
    tab.type(f"{NEW_FORM} [name=text]", words)
    _click(tab, f"{NEW_FORM} button[type=submit]")
    tab.wait(f"document.querySelector('{CASE}') && document.readyState === 'complete'")


@pytest.mark.parametrize(("width", "height", "mobile"), WIDTHS)
def test_recorded_taken_and_closed_with_measures_and_outcome(
    tab: Tab, desk: Live, width: int, height: int, mobile: bool
) -> None:
    _size(tab, width, height, mobile)
    before = len(_cases(desk))
    _open(tab, desk, "complaints/new", NEW_FORM)
    _fits(tab)
    # Пустую форму скрипт не шлёт.
    _click(tab, f"{NEW_FORM} button[type=submit]")
    assert _text(tab, "#complaint-text-error") == "Напишите, что сказал гость"
    assert tab.eval("document.activeElement.name") == "text"

    tab.type(f"{NEW_FORM} [name=text]", WORDS)
    tab.type(f"{NEW_FORM} [name=room_number]", "305")
    tab.eval(f"document.querySelector('{NEW_FORM} [name=cause]').value = 'long_wait'; 1")
    _click(tab, f"{NEW_FORM} [name=wants_person]")
    _click(tab, f"{NEW_FORM} button[type=submit]")
    tab.wait(f"document.querySelector('{CASE}') && document.readyState === 'complete'")
    _fits(tab)
    case = _cases(desk)[-1]
    assert _text(tab, "h1") == f"Жалоба №{case.number}"
    assert "Гость просит подойти" in _text(tab, ".complaint-badges")
    assert (case.text, case.room_number, case.cause.value) == (WORDS, "305", "long_wait")

    tab.tap('form[data-action="take"] button')
    tab.wait("document.querySelector('.complaint-badges')?.textContent.includes('В работе')")

    # Без итога дело не закрыть — запрос не уходит, поле названо.
    tab.type(f"{CLOSE_FORM} [name=measures]", MEASURES)
    _click(tab, f"{CLOSE_FORM} button[type=submit]")
    assert _text(tab, f"{CLOSE_FORM} [data-form-status]") == "Заполните поле «Чем закончилось»."
    # «Сохранить меры» страницу не перечитывает: набранный итог остаётся.
    tab.type(f"{CLOSE_FORM} [name=outcome]", "Гость доволен")
    _click(tab, f"{CLOSE_FORM} [data-stay]")
    tab.wait(f"!document.querySelector('{CLOSE_FORM} [data-form-saved]').hidden")
    assert (
        tab.eval(f"document.querySelector('{CLOSE_FORM} [name=outcome]').value") == "Гость доволен"
    )
    _click(tab, f"{CLOSE_FORM} button[type=submit]")
    tab.wait("document.querySelector('.complaint-badges')?.textContent.includes('Решена')")
    _fits(tab)

    tab.tap('form[data-action="answer"]:first-child button')
    tab.wait("!document.querySelector('form[data-action=answer]') && document.body")
    assert "Да, всё хорошо" in _text(tab, "[aria-labelledby=complaint-answer-title]")
    closed = _cases(desk)[-1]
    assert len(_cases(desk)) == before + 1
    assert (closed.measures, closed.outcome) == (MEASURES, "Гость доволен")
    assert closed.guest_answer is feedback_api.ComplaintAnswer.RESOLVED


def test_unsaved_measures_hold_other_actions(tab: Tab, desk: Live) -> None:
    """Набранные меры не пропадают: «Взять» и «Сохранить» рядом сначала просят сохранить их."""
    _record(tab, desk, "Долго несли полотенца")
    tab.type(f"{CLOSE_FORM} [name=measures]", "Принесли")
    for button in ('form[data-action="take"] button', f"{ABOUT_FORM} button"):
        tab.eval(f"document.querySelector('{ABOUT_FORM} [name=cause]').value = 'noise'; 1")
        _click(tab, button)
        tab.sleep(0.2)
        assert "Есть несохранённые изменения" in tab.eval("document.body.innerText")
        tab.eval(f"document.querySelector('{ABOUT_FORM} [name=cause]').value = 'other'; 1")
    case = _cases(desk)[-1]
    assert case.state is feedback_api.ComplaintState.NEW
    assert (case.measures, case.cause.value) == (None, "other")
    assert tab.eval(f"document.querySelector('{CLOSE_FORM} [name=measures]').value") == "Принесли"

    # Сохранили — та же правка уходит, и только изменённым полем: служба и тяжесть прежние.
    _click(tab, f"{CLOSE_FORM} [data-stay]")
    tab.wait(f"!document.querySelector('{CLOSE_FORM} [data-form-saved]').hidden")
    tab.eval(f"document.querySelector('{ABOUT_FORM} [name=cause]').value = 'loss'; 1")
    _click(tab, f"{ABOUT_FORM} button")
    tab.wait("document.querySelector('.complaint-badges')?.textContent.includes('Серьёзная')")
    saved = _cases(desk)[-1]
    assert (saved.measures, saved.cause.value) == ("Принесли", "loss")
    assert saved.severity is feedback_api.ComplaintSeverity.SERIOUS


def test_lost_answer_does_not_make_a_second_complaint(tab: Tab, desk: Live) -> None:
    """Ответ сервера потерялся: повтор той же формы — та же жалоба, исправленный текст — новая."""
    before = len(_cases(desk))
    _open(tab, desk, "complaints/new", NEW_FORM)
    tab.eval(
        """
        { const real = window.fetch; let lost = 0;
          window.fetch = async (url, options) => {
            const response = await real(url, options);
            if (String(url).endsWith("/api/complaints") && lost++ < 2) throw new TypeError("lost");
            return response;
          }; 1 }
        """
    )
    status = f"{NEW_FORM} [data-form-status]"
    tab.type(f"{NEW_FORM} [name=text]", "Холодный суп")
    for _ in range(2):
        _click(tab, f"{NEW_FORM} button[type=submit]")
        tab.wait(f"document.querySelector('{status}').textContent.startsWith('Нет связи')")
        tab.wait(f"!document.querySelector('{NEW_FORM} button[type=submit]').disabled")
    assert len(_cases(desk)) == before + 1
    tab.type(f"{NEW_FORM} [name=text]", " и долго несли")
    _click(tab, f"{NEW_FORM} button[type=submit]")
    tab.wait(f"document.querySelector('{CASE}') && document.readyState === 'complete'")
    assert [case.text for case in _cases(desk)[before:]] == [
        "Холодный суп",
        "Холодный суп и долго несли",
    ]


@pytest.mark.parametrize(("width", "height", "mobile"), WIDTHS)
def test_month_report_fits_and_leads_to_the_case(
    tab: Tab, desk: Live, width: int, height: int, mobile: bool
) -> None:
    """«Отчёт» с повтором: телефон не листается вбок, номер ведёт в дело, файл — этого месяца."""
    _size(tab, width, height, mobile)

    async def record() -> None:
        for room in ("305", "306", "Люкс 1201"):
            await feedback_api.open_complaint(
                feedback_api.ComplaintCreate(
                    source=feedback_api.ComplaintSource.QR_FORM,
                    client_key=uuid.uuid4().hex,
                    text=WORDS,
                    cause=feedback_api.ComplaintCause.LOSS,
                    room_number=room,
                )
            )

    desk.check(record)
    number = _cases(desk)[-1].number
    _open(tab, desk, "complaints/report", ".complaint-repeat")
    _fits(tab)
    assert _text(tab, ".tabs [aria-current=page]") == "Отчёт"
    assert "Пропажа или порча вещей" in _text(tab, ".complaint-repeat")
    assert WORDS not in tab.eval("document.body.innerText")
    status = tab.eval(
        """fetch(document.querySelector('a[href*="/report/export?month="]').href)
           .then((answer) => answer.status)"""
    )
    assert status == 200
    _click(tab, ".complaint-repeat-cases li:last-child a")
    tab.wait(f"document.querySelector('{CASE}') && document.readyState === 'complete'")
    assert _text(tab, "h1") == f"Жалоба №{number}"


def test_guest_answers_the_question_after_the_outcome(tab: Tab, desk: Live) -> None:
    """Вопрос приходит опросом с двумя кнопками, «Нет, не решено» открывает дело заново; ответ отеля
    — обычное сообщение, а после перезагрузки кнопок нет."""
    guest = desk.guests[0]
    _size(tab, 360, 780, True)
    tab.init_script(FAST_TIMERS)
    enter_chat(tab, desk, guest)
    actor = requests_api.ActingUser(user_id=uuid.UUID(desk.staff[0]["user_id"]), display_name="М")
    by = feedback_api.ComplaintStaff(actor=actor, is_manager=True)

    async def close_and_ask() -> int:
        [identity] = await guests_api.identities_in_room(guest["room"])
        case = await feedback_api.open_complaint(
            feedback_api.ComplaintCreate(
                source=feedback_api.ComplaintSource.GUEST_CHAT,
                client_key=uuid.uuid4().hex,
                text=WORDS,
                language="ru",
                stay_id=uuid_of(guest),
                conversation_id=await ensure_conversation(
                    "web", str(identity), guest_identity_id=identity
                ),
            )
        )
        await feedback_api.resolve_complaint(case.id, measures=MEASURES, outcome="тихо", by=by)
        await ask_guest_after_outcome(
            feedback_api.ComplaintResolved(complaint_id=case.id), sender=RecordingSender()
        )
        return case.number

    number = desk.check(close_and_ask)
    tab.wait("document.querySelectorAll('.cq-btn').length === 2")
    _fits(tab)
    log = "document.getElementById('log').textContent"
    assert tab.eval(f"{log}.includes('Мы занимались вашей жалобой №{number}. Сейчас всё хорошо?')")

    tab.tap('.cq-btn[data-answer="not_resolved"]', times=2)  # второе касание — пока первое в пути
    tab.wait("!document.querySelector('.cq-btn')")
    answer = "Передали ответственному, что вопрос не решён."
    tab.sleep(0.5)  # опрос успел прийти: сообщение не задвоилось
    assert tab.eval(f"{log}.split('{answer}').length") == 2
    case = next(case for case in _cases(desk) if case.number == number)
    assert (case.state, case.guest_answer) == (
        feedback_api.ComplaintState.NEW,
        feedback_api.ComplaintAnswer.NOT_RESOLVED,
    )
    tab.goto(f"{desk.base}/g/{desk.slug}/{guest['room']}")
    tab.wait(f"{log}.includes('{answer}')")
    tab.sleep(0.3)
    assert tab.eval("document.querySelectorAll('.cq-btn').length") == 0


def test_qr_sheets_fit_the_screen_and_print_two_on_a_page(tab: Tab, desk: Live) -> None:
    """Листы QR формы без кода (#1940): три места — две страницы A4, без шапки кабинета."""

    async def open_the_form() -> None:
        names = {"lift": "Лифт", "restaurant": "Ресторан", "spa": "Бассейн"}
        places = [
            {"key": key, "names": {"en": key.title(), "ru": name}} for key, name in names.items()
        ]
        block = ComplaintsConfig.model_validate(
            {"enabled": True, "form_enabled": True, "service_key": SERVICE, "places": places}
        )
        async with platform_session_scope() as session:
            await mutate_tenant_config(
                session,
                desk.tenant_id,
                lambda config: config.model_copy(update={"complaints": block}),
            )

    desk.check(open_the_form)
    tab.init_script("window.print = () => {};")  # страница зовёт печать сама
    _size(tab, 360, 780, True)
    _open(tab, desk, "complaints/qr", ".place-slip")
    assert tab.eval("document.querySelectorAll('.place-slip svg').length") == 3
    _fits(tab)
    # На узком экране подпись в три строки не вылезает из листа вверх.
    top = "document.querySelector({!r}).getBoundingClientRect().top"
    assert tab.eval(f"{top.format('.place-title')} > {top.format('.place-slip')}")

    printed = tab.send(
        "Page.printToPDF", {"paperWidth": 8.27, "paperHeight": 11.69, "preferCSSPageSize": True}
    )
    assert base64.b64decode(printed["data"]).count(b"/Type /Page\n") == 2
