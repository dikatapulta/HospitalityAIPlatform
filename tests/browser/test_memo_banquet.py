"""Банкет одним вводом (spec 0117 §6, #1897) против `live`: порядки трёх записок, стандарты, форма с
расчётом и отправка записок по очереди — на ширине телефона и компьютера.

Сбор карточки настройки, расчёт по мере ввода, числа «12 000,50» и переход от записки к записке
делает только скрипт страницы — тест сервера их не видит. Подтверждению нужен Redis, а у `live`
его нет: стандарты утверждают функции модуля, ответы окна подменены.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from decimal import Decimal

import pytest

from hospitality.modules.memos import api as memos_api
from hospitality.platform.config import TenantConfig, load_tenant_config
from hospitality.platform.config_cache import clear_tenant_config_cache
from hospitality.platform.memo_routes_config import (
    BANQUET_KINDS,
    ExecutionChains,
    ExecutionDocument,
    ExecutionStep,
    MemoBanquetSettings,
    MemoRoute,
    MemoRouteStep,
)
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import platform_session_scope
from hospitality.staff_portal import memos_banquet_texts as btexts
from tests.browser.chrome import Tab
from tests.browser.live import Live
from tests.browser.test_memo_execution import _click, _open, _staff, _switch, _text
from tests.conftest import FakeRateLimitRedis
from tests.test_staff_auth import PASSWORD

pytestmark = pytest.mark.browser

CARD = '[data-route-settings][data-kind="banquet"]'
STATUS = f"{CARD} [data-route-status]"
WIDTHS = (390, 1280)
# Окно подтверждения паролем: сервер отвечает «отправлена», записка по-настоящему не уходит.
CONFIRMED = """
const real = window.fetch;
const answer = (body) => Promise.resolve(new Response(JSON.stringify(body),
    {status: 200, headers: {"Content-Type": "application/json"}}));
window.fetch = (url, options) => {
    if (/\\/begin$/.test(url)) return answer({challenge_id: "c", options: null});
    if (/\\/complete$/.test(url)) {
        sessionStorage.setItem("sent", (sessionStorage.getItem("sent") || "") + url + " ");
        return answer({status: "signing"});
    }
    return real(url, options);
};
"""


@pytest.fixture
def hall(live: Live, monkeypatch: pytest.MonkeyPatch) -> Iterator[Live]:
    """`live` с поддельным Redis у процесса теста; порядки и флаг выплат потом сняты: отель у
    прогона общий, и карточки банкетов помешали бы соседним файлам."""
    redis = FakeRateLimitRedis()
    monkeypatch.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: redis)
    yield live
    live.check(
        lambda: _switch(
            live,
            memo_payout_routes_enabled=False,
            memo_routes=(),
            memo_execution_chains=ExecutionChains(),
            memo_banquets=MemoBanquetSettings(),
        )
    )


def _chains(person: uuid.UUID) -> ExecutionChains:
    order, payment = ExecutionDocument.CASH_ORDER, ExecutionDocument.PAYMENT_ORDER

    def step(key: str, title: str, document: ExecutionDocument | None = None) -> ExecutionStep:
        return ExecutionStep(key=key, title=title, people_ids=(person,), document=document)

    return ExecutionChains(
        cash=(step("kassa", "Касса", order), step("report", "Авансовый отчёт")),
        invoice=(step("bank", "Безналичные платежи", payment),),
        payroll=(step("accrual", "Бухгалтер расчётов"), step("till", "Касса", order)),
    )


def _routes(signer: uuid.UUID) -> tuple[MemoRoute, ...]:
    return tuple(
        MemoRoute(
            key=f"r_{kind.value}",
            kind=kind,
            title=btexts.DEFAULT_ROUTES[kind][0],
            body=btexts.DEFAULT_ROUTES[kind][1],
            steps=(MemoRouteStep(title="Генеральный менеджер", people_ids=(signer,)),),
        )
        for kind in BANQUET_KINDS
    )


def _fits(tab: Tab) -> None:
    """Страницу не распирает ни на телефоне, ни на компьютере."""
    for width in WIDTHS:
        tab.send(
            "Emulation.setDeviceMetricsOverride",
            {"width": width, "height": 844, "deviceScaleFactor": 1, "mobile": width < 1000},
        )
        tab.sleep(0.2)
        assert tab.eval("document.documentElement.scrollWidth <= window.innerWidth"), width
    tab.send(
        "Emulation.setDeviceMetricsOverride",
        {"width": WIDTHS[0], "height": 844, "deviceScaleFactor": 1, "mobile": True},
    )


def _value(tab: Tab, selector: str, text: str) -> None:
    """Вписать в поле вместо прежнего — с `input`, как пальцем."""
    tab.eval(f"document.querySelector({json.dumps(selector)}).value = ''; 1")
    tab.type(selector, text)


def _submit(tab: Tab) -> str:
    _click(tab, f"{CARD} button[type=submit]")
    tab.wait(f"!document.querySelector('{STATUS}').hidden")
    return _text(tab, STATUS)


def test_manager_builds_three_routes(tab: Tab, hall: Live) -> None:
    """Заготовка → люди у каждой записки → кто ведёт и кто утверждает → сохранено одной кнопкой."""

    async def prepare() -> list[StaffContext]:
        people = [await _staff(hall, name) for name in ("Алма Банкетова", "Гульнара Директор")]
        await _switch(
            hall,
            memo_payout_routes_enabled=True,
            memo_routes=(),
            memo_execution_chains=_chains(people[0].user_id),
        )
        return people

    async def config() -> TenantConfig:
        clear_tenant_config_cache()  # сохраняет другой процесс — приложение
        async with platform_session_scope() as session:
            return await load_tenant_config(session, hall.tenant_id)

    lead, director = hall.check(prepare)
    _open(tab, hall, "memos/templates", CARD)
    _fits(tab)
    assert _text(tab, f"{CARD} [data-route-warning]") == btexts.SETTINGS_NOT_READY
    assert _submit(tab) == btexts.SETTINGS_MESSAGES["fill-steps"]
    for kind in BANQUET_KINDS:
        item = f'{CARD} [data-banquet-item][data-kind="{kind.value}"]'
        for place, person in enumerate((lead, director, lead), start=1):
            row = f'{item} [data-list="steps"] [data-route-row]:nth-child({place})'
            _click(tab, f'{row} [data-step-person][value="{person.user_id}"]')
        if kind is BANQUET_KINDS[0]:
            continue
        _click(tab, f'{item} [data-list="steps"] [data-route-row]:nth-child(3) [data-route-delete]')
    assert _submit(tab) == btexts.SETTINGS_MESSAGES["twice"]
    first = f'{CARD} [data-banquet-item]:nth-child(1) [data-list="steps"]'
    _click(tab, f"{first} [data-route-row]:nth-child(3) [data-route-delete]")
    _click(tab, f'{CARD} [data-route-author][value="{lead.user_id}"]')
    tab.eval(
        f"document.querySelector('{CARD} [name=standard_approver_id]').value"
        f" = '{director.user_id}'; 1"
    )
    _click(tab, f"{CARD} [name=calendar_shows_pending]")
    service = tab.eval(f"document.querySelector('{CARD} [data-calendar-service]').value")
    _click(tab, f"{CARD} [data-calendar-service]")
    tab.type(f"{CARD} [name=password]", hall.staff[0]["password"])
    assert _submit(tab) == btexts.SETTINGS_MESSAGES["saved"]
    assert tab.eval(f"document.querySelector('{CARD} [data-route-warning]').hidden")

    saved = hall.check(config)
    assert [(route.kind, len(route.steps)) for route in saved.memo_routes] == [
        (kind, 2) for kind in BANQUET_KINDS
    ]
    assert saved.memo_banquets == MemoBanquetSettings(
        author_ids=(lead.user_id,),
        standard_approver_id=director.user_id,
        calendar_service_keys=(service,),
        calendar_shows_pending=True,
    )


def test_one_input_leads_through_three_memos(tab: Tab, hall: Live) -> None:
    """Стандарты предлагают со страницы; форма считает, пока её заполняют, и создаёт три записки;
    «Отправить на подпись» ведёт к следующей, а с последней — на карточку."""
    author = uuid.UUID(hall.staff[0]["user_id"])

    async def prepare() -> StaffContext:
        director = await _staff(hall, "Гульнара Директор")
        await _switch(
            hall,
            memo_payout_routes_enabled=True,
            memo_routes=_routes(director.user_id),
            memo_execution_chains=_chains(director.user_id),
            memo_banquets=MemoBanquetSettings(
                author_ids=(author,), standard_approver_id=director.user_id
            ),
        )
        return director

    director = hall.check(prepare)
    _open(tab, hall, "memos/banquets", "[data-banquet-standards]")

    def propose(kind: str, **fields: str) -> None:
        form = f'[data-standard-form][data-kind="{kind}"]'
        _click(tab, f'[data-standard-kind="{kind}"] details:has(form) summary')
        for name, text in fields.items():
            _value(tab, f'{form} [name="{name.replace("_", "-")}"]', text)
        before = tab.eval("document.querySelectorAll('.memo-banquet-pending').length")
        _click(tab, f"{form} button[type=submit]")
        tab.wait(
            f"document.querySelectorAll('.memo-banquet-pending').length === {before + 1}"
            " && document.readyState === 'complete'"
        )

    kitchen = '[data-standard-form][data-kind="banquet_kitchen"]'
    _click(tab, f"{kitchen} button[type=submit]")
    assert _text(tab, f"{kitchen} [data-standard-status]") == btexts.STANDARD_MESSAGES["fill"]
    propose(
        "banquet_service",
        norm_waiters="10",
        rate_waiters="12 000",
        norm_dishwashers="50",
        rate_dishwashers="9 000,50",
    )
    propose("banquet_kitchen", norm_cooks="40", rate_cooks="20 000")
    propose("banquet_supply", percent="12,5")
    assert not tab.eval("Boolean(document.querySelector('[data-standard-approve]'))")
    _fits(tab)

    async def approve() -> None:
        async with platform_session_scope() as session:
            config = await load_tenant_config(session, hall.tenant_id)
        for rows in (await memos_api.list_standards(director, config)).standards.values():
            request = await memos_api.begin_standard_approval(director, rows[0].id)
            answer = memos_api.PasswordAnswer(
                challenge_id=request.challenge_id, password=PASSWORD, client_ip="browser"
            )
            await memos_api.complete_standard_approval(director, rows[0].id, answer)

    hall.check(approve)
    tab.init_script(CONFIRMED)
    tab.goto(f"{hall.base}/staff/{hall.slug}/memos/banquets/new")
    hint = _text(tab, "[data-banquet-calc]")
    assert hint == btexts.CALC_HINT
    tab.type("[name=guests]", "101")
    tab.wait("document.querySelectorAll('[data-banquet-calc] h3').length === 2")
    tab.type("[name=amount]", "1 000 000,10")
    tab.wait("document.querySelectorAll('[data-banquet-calc] h3').length === 3")
    shown = _text(tab, "[data-banquet-calc]").replace("\N{NO-BREAK SPACE}", " ")
    assert "1 на 10 гостей — 11 чел. × 12 000,00 ₸ = 132 000,00 ₸" in shown
    assert "12,5 % = 125 000,01 ₸" in shown
    _click(tab, "[data-banquet-new] button[type=submit]")
    assert _text(tab, "[data-banquet-status]") == btexts.NEW_MESSAGES["fill"]
    tab.type("[name=title]", "Юбилей компании")
    tab.eval(
        "document.querySelector('[name=day]').value = '2027-02-14';"
        " document.querySelector('[name=start]').value = '18:00'; 1"
    )
    tab.type("[name=hall]", "Большой зал")
    _click(tab, "[name=supply_method][value=cash]")
    _fits(tab)
    _click(tab, "[data-banquet-new] button[type=submit]")

    addresses = []
    for place in (1, 2, 3):
        button = f"Отправить на подпись ({place} из 3)"
        tab.wait(
            "(document.querySelector('[data-draft-send]') || {textContent: ''})"
            f".textContent === {json.dumps(button)} && document.readyState === 'complete'"
        )
        addresses.append(tab.eval("location.pathname"))
        assert not tab.eval("document.querySelector('[data-recipients-block]').offsetHeight")
        assert tab.eval("document.querySelector('#memo-title').readOnly")
        _fits(tab)
        _value(tab, "#memo-body", f"Дополнение {place}")
        _click(tab, "[data-draft-send]")
        tab.wait("document.querySelector('[data-memo-confirm]').open")
        tab.wait("!document.querySelector('[data-confirm-password-box]').hidden")
        tab.type("[data-confirm-password]", "x")
        _click(tab, "[data-confirm-form] button[type=submit]")
        if place < 3:
            tab.wait(f"location.pathname !== {json.dumps(addresses[-1])}")
    assert len(set(addresses)) == 3
    sent = tab.eval("sessionStorage.getItem('sent')").split()
    assert [url.split("/")[-2] for url in sent] == [path.split("/")[-2] for path in addresses]

    async def bodies() -> list[Decimal | str]:
        staff = StaffContext(
            tenant_id=hall.tenant_id,
            role_key=StaffRole.MANAGER,
            session_id=uuid.uuid4(),
            user_id=author,
            display_name="x",
            is_platform_admin=False,
            tenant_slug=hall.slug,
            tenant_name=hall.slug,
            login="x",
        )
        cards = [
            await memos_api.get_memo(staff, uuid.UUID(path.split("/")[-2])) for path in addresses
        ]
        calcs = [card.banquet.calc.total for card in cards if card.banquet and card.banquet.calc]
        return [*(card.body for card in cards), *calcs]

    assert hall.check(bodies) == [
        "Дополнение 1",
        "Дополнение 2",
        "Дополнение 3",
        Decimal("159001.50"),
        Decimal(60000),
        Decimal("125000.01"),
    ]
