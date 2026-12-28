"""Записка о выплате (spec 0117 §3–§4, §9; #1894) против `live`: карточка выплат и черновик автора.

Порядок службы из образца, ключи после сохранения, заголовок из порядка и то, чего у выплаты в
черновике нет, делает только скрипт страницы — тест сервера их не видит.
"""

from __future__ import annotations

import json
import uuid

import pytest

from hospitality.modules.memos import api as memos_api
from hospitality.platform.config import TenantConfig, load_tenant_config
from hospitality.platform.config_cache import clear_tenant_config_cache
from hospitality.platform.memo_routes_config import (
    ExecutionChains,
    ExecutionDocument,
    ExecutionStep,
    MemoRoute,
    MemoRouteKind,
    MemoRouteStep,
)
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import platform_session_scope
from hospitality.staff_portal import memos_execution_texts as etexts
from tests.browser.chrome import Tab
from tests.browser.live import Live
from tests.browser.test_memo_execution import _click, _open, _staff, _switch, _text

pytestmark = pytest.mark.browser

CARD = '[data-route-settings][data-kind="payout"]'
STATUS = f"{CARD} [data-route-status]"
TITLE = "Экстра-выходы, бонусы, доплаты"


def _item(place: int) -> str:
    return f"{CARD} [data-payout-item]:nth-child({place})"


def _row(scope: str, name: str, place: int) -> str:
    return f'{scope} [data-list="{name}"] [data-route-row]:nth-child({place})'


def _pick(tab: Tab, scope: str, attribute: str, user_id: uuid.UUID) -> None:
    _click(tab, f'{scope} [{attribute}][value="{user_id}"]')


def _submit(tab: Tab) -> str:
    _click(tab, f"{CARD} button[type=submit]")
    tab.wait(f"!document.querySelector('{STATUS}').hidden")
    return _text(tab, STATUS)


def _saved(tab: Tab, live: Live) -> None:
    tab.eval(f"document.querySelector('{CARD} [name=password]').value = ''; 1")
    tab.type(f"{CARD} [name=password]", live.staff[0]["password"])
    assert _submit(tab) == "Порядки сохранены."


def test_manager_builds_payout_routes(tab: Tab, live: Live) -> None:
    """Заготовка → люди, второй порядок из образца → сохранено; второе сохранение ничего не заводит
    заново, убранный порядок уходит. Карточка денежной записки рядом — своя форма."""

    async def prepare() -> list[StaffContext]:
        await _switch(
            live,
            memo_payout_routes_enabled=True,
            memo_routes=(),
            memo_execution_chains=ExecutionChains(),
        )
        names = ("Алма Кадрова", "Бауыржан Замов", "Гульнара Директор", "Жанна Главбух")
        return [await _staff(live, name) for name in names]

    async def config() -> TenantConfig:
        clear_tenant_config_cache()  # сохраняет другой процесс — приложение
        async with platform_session_scope() as session:
            return await load_tenant_config(session, live.tenant_id)

    people = live.check(prepare)
    _open(tab, live, "memos/templates", CARD)
    assert tab.eval("document.querySelectorAll('[data-route-settings]').length") == 3
    assert _submit(tab) == etexts.PAYOUTS_MESSAGES["fill"]

    first = _item(1)
    _pick(tab, first, "data-route-author", people[1].user_id)
    assert _submit(tab) == etexts.PAYOUTS_MESSAGES["fill-steps"]
    for place, person in enumerate(people, start=1):
        _pick(tab, _row(first, "steps", place), "data-step-person", person.user_id)
    for place in (1, 2):
        row = _row(CARD, "payroll", place)
        _pick(tab, row, "data-step-person", people[3].user_id)
    assert "Алма Кадрова" in _text(tab, f"{_row(first, 'steps', 1)} [data-people-chips]")

    # Второй порядок — из образца: свои люди, шаг убран, поиск и плашки в нём работают.
    _click(tab, "[data-payout-add]")
    second = _item(2)
    tab.eval(f"document.querySelector('{second} [name=route_title]').value = 'Рестораны'; 1")
    _pick(tab, second, "data-route-author", people[0].user_id)
    _click(tab, f"{_row(second, 'steps', 2)} [data-route-delete]")
    for place, person in enumerate((people[0], people[2], people[2]), start=1):
        _pick(tab, _row(second, "steps", place), "data-step-person", person.user_id)
    assert _submit(tab) == etexts.PAYOUTS_MESSAGES["twice"]
    last = _row(second, "steps", 3)
    _pick(tab, last, "data-step-person", people[2].user_id)
    _pick(tab, last, "data-step-person", people[3].user_id)
    assert _submit(tab) == "Введите свой пароль."
    _saved(tab, live)
    assert tab.eval(f"document.querySelector('{CARD} [data-route-warning]').hidden")

    before = live.check(config)
    assert [(route.title, len(route.steps)) for route in before.memo_routes] == [
        (TITLE, 4),
        ("Рестораны", 3),
    ]
    chain = before.memo_execution_chains
    assert [step.title for step in chain.payroll] == ["Бухгалтер расчётов", "Касса"]
    assert chain.cash == () and chain.invoice == ()

    _click(tab, f"{first} [data-payout-delete]")
    _saved(tab, live)
    after = live.check(config)
    assert after.memo_routes == before.memo_routes[1:]
    assert after.memo_execution_chains == chain


def test_author_writes_a_payout_draft(tab: Tab, live: Live) -> None:
    """Порядок в «Шаблоне» подставляет заголовок и заготовку, прячет получателей, ознакомление и
    отметку «Денежная записка» и ничего из них не шлёт; другой шаблон возвращает всё, как было."""
    author, chief = (uuid.UUID(person["user_id"]) for person in live.staff[:2])
    step = MemoRouteStep(title="Главный бухгалтер", people_ids=(chief,))
    till = ExecutionStep(
        key="till", title="Касса", people_ids=(chief,), document=ExecutionDocument.CASH_ORDER
    )
    route = MemoRoute(
        key="payout_rooms",
        kind=MemoRouteKind.PAYOUT,
        title=TITLE,
        body="Кому: …",
        author_ids=(author,),
        steps=(step,),
    )

    async def prepare() -> None:
        await _switch(
            live,
            memo_payout_routes_enabled=True,
            memo_acknowledgements_enabled=True,
            memo_routes=(route,),
            memo_execution_chains=ExecutionChains(payroll=(till,)),
        )

    def hidden(selector: str) -> bool:
        found: bool = tab.eval(f"document.querySelector({json.dumps(selector)}).hidden")
        return found

    def choose(value: str) -> None:
        tab.eval(
            "(() => { const list = document.querySelector('[data-template]');"
            f" list.value = {json.dumps(value)};"
            " list.dispatchEvent(new Event('change')); return 1; })()"
        )

    live.check(prepare)
    _open(tab, live, "memos/new", "[data-payout-fields]")
    parts = ("[data-recipients-block]", "[data-ack-block]", "[data-files-money]")
    assert hidden("[data-payout-fields]") and not any(hidden(part) for part in parts)
    tab.type("#memo-title", "Свой заголовок")
    _click(tab, "[data-memo-monetary]")
    _click(tab, f'[data-ack-person][value="{chief}"]')

    choose("payout_rooms")
    assert not hidden("[data-payout-fields]") and all(hidden(part) for part in parts)
    assert tab.eval("document.querySelector('#memo-title').value") == TITLE
    assert tab.eval("document.querySelector('#memo-title').readOnly")
    assert tab.eval("document.querySelector('#memo-body').value") == "Кому: …"
    shown = _text(tab, '[data-payout-route="payout_rooms"]')
    assert shown == "Порядок: Главный бухгалтер → Касса"
    assert _text(tab, "[data-draft-send]") == "Отправить на подпись"

    choose("")
    assert hidden("[data-payout-fields]") and not any(hidden(part) for part in parts)
    assert tab.eval("document.querySelector('#memo-title').value") == "Свой заголовок"
    assert not tab.eval("document.querySelector('#memo-title').readOnly")

    # Отметки остались на странице, но с выплатой не уходят — иначе сервер отказал бы.
    choose("payout_rooms")
    tab.eval("window.NecturnMemoDraft.save().then((saved) => { window.__id = saved.id; }); 1")
    memo_id = uuid.UUID(tab.wait("window.__id"))

    async def stored() -> memos_api.MemoCard:
        staff = StaffContext(
            tenant_id=live.tenant_id,
            role_key=(await _staff(live, "x")).role_key,
            session_id=uuid.uuid4(),
            user_id=author,
            display_name="x",
            is_platform_admin=False,
            tenant_slug=live.slug,
            tenant_name=live.slug,
            login="x",
        )
        return await memos_api.get_memo(staff, memo_id)

    draft = live.check(stored)
    assert (draft.payout, draft.monetary, draft.title) == (True, False, TITLE)
    assert draft.ack_user_ids == [] and draft.recipient_ids == []
