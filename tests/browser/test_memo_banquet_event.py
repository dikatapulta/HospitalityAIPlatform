"""Изменить и отменить мероприятие, график и лист банкета (spec 0117 §6, §8, #1902) против `live` —
на ширине телефона и компьютера.

Собрать форму изменения, спросить причину отмены, увести туда, куда сказал ответ, и докрутить полосу
вкладок до открытой умеет только скрипт страницы, а уместить записку на лист — только браузер.
Подтверждению нужен Redis, а у `live` его нет: записки подписывают функции модуля, ответы окна
подменены.

F811 отключён на файл: фикстура реимпортирована, и параметр теста обязан называться как она.
"""

# ruff: noqa: F811

from __future__ import annotations

import json
import uuid
from datetime import date, time
from decimal import Decimal

import pytest

from hospitality.modules.memos import api as memos_api
from hospitality.platform.memo_routes_config import (
    BANQUET_KINDS,
    MemoBanquetSettings,
    MemoRoute,
    MemoRouteStep,
    PaymentMethod,
)
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_confirm import ConfirmationRequest
from hospitality.staff_portal import memos_banquet_texts as btexts
from hospitality.staff_portal import memos_texts as texts
from tests.browser.chrome import Tab
from tests.browser.live import Live
from tests.browser.test_memo_banquet import (
    _chains,
    _fits,
    _value,
    hall,  # noqa: F401  (фикстура для pytest)
)
from tests.browser.test_memo_execution import _click, _open, _staff, _switch, _text
from tests.browser.test_memo_print_files import NO_DIALOG, _paper
from tests.browser.test_memo_print_files import _text as _page_text
from tests.test_staff_auth import PASSWORD

pytestmark = pytest.mark.browser

STROKES = memos_api.SignatureStrokes(strokes=(((10, 10), (200, 180), (400, 90)),))
FORM = "[data-banquet-new]"
CANCEL = "[data-banquet-cancel]"
RULES: tuple[memos_api.BanquetRules, ...] = (
    memos_api.ServiceRules(
        waiters=memos_api.StaffNorm(guests_per_person=10, rate=Decimal(12000)),
        dishwashers=memos_api.StaffNorm(guests_per_person=50, rate=Decimal(9000)),
    ),
    memos_api.KitchenRules(cooks=memos_api.StaffNorm(guests_per_person=40, rate=Decimal(20000))),
    memos_api.SupplyRules(percent=Decimal("12.5")),
)
# Окно подтверждения паролем: намерение остаётся в sessionStorage, ответ уводит на график.
CONFIRMED = """
const real = window.fetch;
const answer = (body) => Promise.resolve(new Response(JSON.stringify(body),
    {status: 200, headers: {"Content-Type": "application/json"}}));
window.fetch = (url, options) => {
    if (/\\/banquet\\/begin$/.test(url)) return answer({challenge_id: "c", options: null});
    if (/\\/banquet\\/complete$/.test(url)) {
        sessionStorage.setItem("closed", options.body);
        return answer({status: "changed", href: "%s"});
    }
    return real(url, options);
};
"""


def _author(hall: Live) -> StaffContext:
    """Менеджер сида — тот, кем вошёл браузер."""
    return StaffContext(
        tenant_id=hall.tenant_id,
        role_key=StaffRole.MANAGER,
        session_id=uuid.uuid4(),
        user_id=uuid.UUID(hall.staff[0]["user_id"]),
        display_name="x",
        is_platform_admin=False,
        tenant_slug=hall.slug,
        tenant_name=hall.slug,
        login=hall.staff[0]["login"],
    )


def _answer(request: ConfirmationRequest, password: str) -> memos_api.PasswordAnswer:
    return memos_api.PasswordAnswer(
        challenge_id=request.challenge_id, password=password, client_ip="browser"
    )


async def _approved(hall: Live) -> list[uuid.UUID]:
    """Банкет ведёт менеджер сида; подписи — трое по очереди, все три записки утверждены."""
    author, own = _author(hall), hall.staff[0]["password"]
    signers = [
        await _staff(hall, name)
        for name in ("Алма Банкетова", "Гульнара Директор", "Дана Бухгалтерова")
    ]
    names = ("Администратор банкетов", "Генеральный менеджер", "Главный бухгалтер")
    steps = tuple(
        MemoRouteStep(title=title, people_ids=(staff.user_id,))
        for title, staff in zip(names, signers, strict=True)
    )
    await _switch(
        hall,
        memo_payout_routes_enabled=True,
        memo_routes=tuple(
            MemoRoute(
                key=f"r_{kind.value}",
                kind=kind,
                title=btexts.DEFAULT_ROUTES[kind][0],
                body=btexts.DEFAULT_ROUTES[kind][1],
                steps=steps,
            )
            for kind in BANQUET_KINDS
        ),
        memo_execution_chains=_chains(signers[0].user_id),
        memo_banquets=MemoBanquetSettings(
            author_ids=(author.user_id,), standard_approver_id=signers[1].user_id
        ),
    )
    known = await memos_api.form_standards(author)  # отель у прогона общий: утвердил сосед
    for rules in (rules for rules in RULES if rules.kind not in known):
        standard = await memos_api.propose_standard(author, rules)
        request = await memos_api.begin_standard_approval(signers[1], standard)
        await memos_api.complete_standard_approval(signers[1], standard, _answer(request, PASSWORD))
    for staff in (author, *signers):
        await memos_api.set_signature_sample(staff, STROKES)
    event = memos_api.BanquetInput(
        title="Юбилей компании",
        day=date(2027, 2, 14),
        start=time(18),
        hall="Большой зал",
        guests=101,
        amount=Decimal(1_000_000),
        amount_base=memos_api.SupplyBase.COST,
        supply_method=PaymentMethod.CASH,
    )
    memos = await memos_api.create_banquet(author, event)
    send, sign = memos_api.SendIntent(), memos_api.SignIntent()
    for memo_id in memos:
        request = await memos_api.begin_action(author, memo_id, send)
        await memos_api.complete_action(author, memo_id, send, _answer(request, own))
        for staff in signers:
            request = await memos_api.begin_action(staff, memo_id, sign)
            await memos_api.complete_action(staff, memo_id, sign, _answer(request, PASSWORD))
    return memos


def _confirm(tab: Tab) -> dict[str, object]:
    """Подтвердить паролем в окне и прочитать, что ушло на сервер."""
    tab.wait("document.querySelector('[data-memo-confirm]').open")
    tab.wait("!document.querySelector('[data-confirm-password-box]').hidden")
    tab.type("[data-confirm-password]", "x")
    _click(tab, "[data-confirm-form] button[type=submit]")
    tab.wait("location.pathname.endsWith('/calendar') && document.readyState === 'complete'")
    intent: dict[str, object] = json.loads(tab.eval("sessionStorage.getItem('closed')"))["intent"]
    return intent


def test_author_changes_and_cancels_the_event(tab: Tab, hall: Live) -> None:
    """С карточки — на форму с нынешними данными и готовым расчётом; ушло новое целиком. Отмена без
    причины не уходит; ответ уводит на график, и его вкладка на телефоне видна целиком."""
    memos = hall.check(lambda: _approved(hall))
    _open(tab, hall, f"memos/{memos[0]}", ".memo-banquet")
    calendar = f"/staff/{hall.slug}/memos/calendar"
    tab.init_script(CONFIRMED % calendar)
    _click(tab, f'.memo-banquet a[href$="{memos[0]}/banquet"]')
    tab.wait("document.querySelectorAll('[data-banquet-calc] h3').length === 3")
    shown = _text(tab, "[data-banquet-calc]").replace("\N{NO-BREAK SPACE}", " ")
    assert "11 чел." in shown and "12,5 % = 125 000,00 ₸" in shown
    _fits(tab)
    _value(tab, f"{FORM} [name=guests]", "150")
    tab.eval(f"document.querySelector('{FORM} [name=day]').value = '2027-02-21'; 1")
    _click(tab, f"{FORM} button[type=submit]")
    assert _confirm(tab) == {
        "kind": "change",
        "event": {
            "title": "Юбилей компании",
            "day": "2027-02-21",
            "start": "18:00",
            "hall": "Большой зал",
            "guests": 150,
            "amount": "1000000",
            "amount_base": "cost",
            "supply_method": "cash",
        },
    }
    inside = tab.eval(
        "(() => { const strip = document.querySelector('.tabs').getBoundingClientRect();"
        " const open = document.querySelector('.tabs [aria-current=page]').getBoundingClientRect();"
        " return open.left >= strip.left - 1 && open.right <= strip.right + 1; })()"
    )
    assert inside and tab.eval("window.scrollY") == 0
    _fits(tab)

    tab.goto(f"{hall.base}/staff/{hall.slug}/memos/{memos[1]}/banquet#cancel")
    _click(tab, f"{CANCEL} button[type=submit]")
    assert _text(tab, f"{CANCEL} [data-banquet-status]") == texts.MESSAGES["reason_required"]
    assert not tab.eval("document.querySelector('[data-memo-confirm]').open")
    tab.type(f"{CANCEL} [name=reason]", "Заказчик передумал")
    _click(tab, f"{CANCEL} button[type=submit]")
    assert _confirm(tab) == {"kind": "cancel", "reason": "Заказчик передумал"}


def test_banquet_memo_prints_on_one_sheet(tab: Tab, hall: Live) -> None:
    """Трое согласующих, два шага бухгалтерии и три подписи рукой — один лист; линия для подписи —
    45 мм, и между линиями есть где расписаться."""
    memos = hall.check(lambda: _approved(hall))
    tab.init_script(NO_DIALOG)
    _open(tab, hall, f"memos/{memos[0]}/print", ".memo-paper")
    [sheet] = _paper(tab)
    words = _page_text(sheet)
    assert "Статус: Согласовано" in words and "Распечатано" in words
    tab.send("Emulation.setEmulatedMedia", {"media": "print"})
    lines = tab.eval(
        "[...document.querySelectorAll('.memo-paper-line')].map((line) => {"
        " const box = line.getBoundingClientRect(); const mm = 25.4 / 96;"
        " return [box.width * mm, box.bottom * mm]; })"
    )
    assert len(lines) == 3 and all(abs(width - 45) < 1 for width, _ in lines)
    assert all(below[1] - above[1] > 8 for above, below in zip(lines, lines[1:], strict=False))
