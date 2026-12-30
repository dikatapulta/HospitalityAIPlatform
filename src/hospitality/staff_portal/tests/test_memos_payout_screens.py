"""Экраны записки о выплате (spec 0117 §3–§5, §9; #1894) по HTTP: менеджер задаёт порядки служб,
автор видит в черновике только свои, бухгалтер расчётов начисляет, касса выдаёт; посторонний и
менеджер без роли в порядке не видят ничего. Лист и архив — `test_memos_payout_paper.py`, правила —
тесты модуля.

F811 отключён на файл: фикстуры реимпортированы, и параметр теста обязан называться как они.
"""

# ruff: noqa: F811

from __future__ import annotations

import re
import uuid
from typing import Any

import pytest
from httpx import AsyncClient, Response

from hospitality.modules.memos import api as memos_api
from hospitality.staff_portal import memos_deposit_texts as dtexts
from hospitality.staff_portal import memos_execution_texts as etexts
from hospitality.staff_portal.tests.test_memos_execution_screens import (
    Desk,
    _config,
    _configure,
    _marked,
    _step,
    desk,  # noqa: F401  (фикстура для pytest)
    seen_payouts,
)
from hospitality.staff_portal.tests.test_memos_screens import (
    API,
    MEMOS,
    SAME_ORIGIN,
    RecordingPush,
    _confirmed,
    _phone,
    _pushes,
    app,  # noqa: F401  (фикстура для pytest)
    fake_push,  # noqa: F401  (фикстура для pytest)
    shared_redis,  # noqa: F401  (фикстура для pytest)
    stand,  # noqa: F401  (фикстура для pytest)
)
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура для pytest)
from tests.test_staff_auth import PASSWORD

pytestmark = pytest.mark.usefixtures("fake_file_storage")

PAYOUTS = f"{API}/templates/payouts"
ROOMS = "Экстра-выходы, бонусы, доплаты — гостиница"
FNB = "Экстра-выходы, бонусы, доплаты — рестораны"
BODY = "Кому: Тестов Тест. Сумма: 12 000 ₸"
SIGN = {"kind": "sign"}


def _route(
    title: str, author: uuid.UUID, *steps: dict[str, Any], **extra: object
) -> dict[str, Any]:
    return {
        "title": title,
        "body": etexts.DEFAULT_PAYOUT_BODY,
        "author_ids": [str(author)],
        "steps": list(steps),
        **extra,
    }


def _settings(desk: Desk, **changes: object) -> dict[str, Any]:
    ids = desk.ids
    hr, chief = _step("Отдел кадров", ids["signer"]), _step("Главный бухгалтер", ids["boss"])
    return {
        "routes": [_route(ROOMS, ids["author"], hr, chief), _route(FNB, ids["signer"], chief)],
        "payroll": [
            _step("Бухгалтер расчётов", ids["signer"]),
            _step("Касса", ids["signer"], document="cash_order"),
        ],
        "password": PASSWORD,
        **changes,
    }


async def _save(desk: Desk, who: str = "stranger", **changes: object) -> Response:
    """Сохранить со страницы, открытой только что: `seen` — нынешние ключи, если не дан свой."""
    changes.setdefault("seen", await seen_payouts(desk.hotel.tenant_id))
    return await desk[who].post(PAYOUTS, json=_settings(desk, **changes), headers=SAME_ORIGIN)


@pytest.fixture
async def payouts(desk: Desk) -> Desk:
    """Оба порядка сохранены вторым менеджером, который ни в одном не стоит."""
    await _configure(desk.hotel.tenant_id, memo_payout_routes_enabled=True)
    saved = await _save(desk)
    assert saved.status_code == 200, saved.text
    return desk


async def _keys(desk: Desk) -> dict[str, str]:
    """Заголовок порядка → его ключ."""
    config = await _config(desk.hotel.tenant_id)
    return {route.title or "": route.key for route in config.memo_routes}


async def _drafted(client: AsyncClient, key: str) -> Response:
    body = {"template_key": key, "title": "Тестову 12 000", "body": BODY}
    return await client.post(f"{API}/drafts", json=body, headers=SAME_ORIGIN)


async def test_manager_sets_the_payout_routes(desk: Desk) -> None:
    """Карточка с заготовкой по образцу; себя менеджер видит только среди подающих; отказы своими
    причинами; ключи порядков и шагов — в ответ и на страницу."""
    await _configure(desk.hotel.tenant_id, memo_payout_routes_enabled=True)
    me, mine = desk["stranger"], str(desk.ids["stranger"])
    page = (await me.get(f"{MEMOS}/templates")).text
    card = page[page.index("data-payout-list") :]
    assert etexts.PAYOUTS_NOT_READY in page and etexts.DEFAULT_PAYOUT_TITLE in card
    for title in (*etexts.DEFAULT_PAYOUT_SIGNING, "Бухгалтер расчётов", "Касса"):
        assert f'value="{title}"' in card, title
    assert re.search(rf'value="{mine}" data-route-author', card)
    assert not re.search(rf'value="{mine}" data-step-person', card)

    wrong = await _save(desk, password="wrong-password!")
    assert (wrong.status_code, wrong.json()["error"]["code"]) == (403, "ERR-AUTH-017")
    own = _route(ROOMS, desk.ids["author"], _step("Отдел кадров", desk.ids["stranger"]))
    nameless = {**_route(ROOMS, desk.ids["author"], _step("Шаг", desk.ids["boss"])), "title": " "}
    for routes, reason in (([own], "not_self"), ([nameless], None)):
        refused = await _save(desk, routes=routes)
        assert refused.status_code == 422, refused.text
        if reason is not None:
            assert refused.json()["error"]["details"][0]["reason"] == reason

    keys = (await _save(desk)).json()
    config = await _config(desk.hotel.tenant_id)
    assert keys == {
        "routes": [route.key for route in config.memo_routes],
        "payroll": [step.key for step in config.memo_execution_chains.payroll],
    }
    page = (await me.get(f"{MEMOS}/templates")).text
    assert etexts.PAYOUTS_NOT_READY not in page and FNB in page
    for key in (*keys["routes"], *keys["payroll"]):
        assert f'data-key="{key}"' in page


async def test_payout_card_needs_its_flag_and_a_manager(desk: Desk) -> None:
    """Флаг выплат свой: с одним флагом денежной записки ни карточки, ни маршрута, ни порядка в
    черновике; и наоборот — выплаты работают без вложений и без порядка денежной записки."""
    page = (await desk["stranger"].get(f"{MEMOS}/templates")).text
    assert "data-payout-list" not in page and "data-route-settings" in page
    assert (await _save(desk)).status_code == 404
    await _configure(
        desk.hotel.tenant_id,
        memo_payout_routes_enabled=True,
        memo_routes_enabled=False,
        memo_attachments_enabled=False,
    )
    assert (await _save(desk, "author")).status_code == 403
    assert (await _save(desk)).status_code == 200
    page = (await desk["stranger"].get(f"{MEMOS}/templates")).text
    # Карточек две: выплаты и банкеты — флаг у них один; денежной записки нет.
    kinds = re.findall(r'data-route-settings\s+data-kind="(\w+)"', page)
    assert kinds == ["payout", "banquet"] and "data-payout-list" in page
    assert ROOMS in (await desk["author"].get(f"{MEMOS}/new")).text


async def test_draft_offers_only_own_routes(payouts: Desk) -> None:
    """Автор видит свой порядок с шагами и заготовкой, чужого — нигде; не подаёт ничего — ничего.
    Порядок убрали — черновик остаётся запиской о выплате и говорит, почему её не отправить."""
    keys = await _keys(payouts)
    author = payouts["author"]
    form = (await author.get(f"{MEMOS}/new")).text
    assert re.search(rf'<option value="{keys[ROOMS]}"[^>]* data-payout>{ROOMS}</option>', form)
    route = "Порядок: Отдел кадров → Главный бухгалтер → Бухгалтер расчётов → Касса"
    assert route in form and etexts.PAYOUT_HINT in form
    assert FNB not in form and keys[FNB] not in form
    for other in ("boss", "stranger"):
        page = (await payouts[other].get(f"{MEMOS}/new")).text
        assert "data-payout" not in page and "memo_payout.js" not in page
        refused = await _drafted(payouts[other], keys[ROOMS])
        assert refused.json()["error"]["details"][0]["reason"] == "unknown_template"

    created = await _drafted(author, keys[ROOMS])
    assert created.status_code == 200, created.text
    edit = f"{MEMOS}/{created.json()['id']}/edit"
    form = (await author.get(edit)).text
    assert re.search(rf'<option value="{keys[ROOMS]}"[^>]* data-payout selected>', form)
    assert f'value="{ROOMS}"' in form and "Тестову 12 000" not in form
    kept = _route(FNB, payouts.ids["signer"], _step("Главный бухгалтер", payouts.ids["boss"]))
    assert (await _save(payouts, routes=[{**kept, "key": keys[FNB]}])).status_code == 200
    form = (await author.get(edit)).text
    assert re.search(rf'<option value="{keys[ROOMS]}"[^>]* data-payout selected>', form)
    assert etexts.PAYOUT_GONE in form
    assert "data-payout" not in (await author.get(f"{MEMOS}/new")).text


async def test_payout_text_never_reaches_the_model(payouts: Desk) -> None:
    """«Оформить» отказывает раньше согласия автора и раньше модели — и при снятом флаге тоже."""
    key = (await _keys(payouts))[ROOMS]
    body = {"text": BODY, "template_key": key}
    refused = await payouts["author"].post(f"{API}/format", json=body, headers=SAME_ORIGIN)
    assert refused.status_code == 422
    assert refused.json()["error"]["details"] == [
        {"field": "template_key", "reason": "not_for_payout"}
    ]


async def test_payout_from_draft_to_cash(payouts: Desk, fake_push: RecordingPush) -> None:
    """Отдел кадров подписывает первым; уведомления и списки — без фамилий и сумм; бухгалтер
    расчётов начисляет, касса вписывает ордер; менеджер без роли в порядке записки не видит."""
    author, clerk, chief = payouts["author"], payouts["signer"], payouts["boss"]
    for who in ("author", "signer"):
        payouts.phones[who] = await _phone(payouts.hotel.tenant_id, payouts.ids[who])
    memo_id = (await _drafted(author, (await _keys(payouts))[ROOMS])).json()["id"]
    assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"
    card = (await author.get(f"{MEMOS}/{memo_id}")).text
    assert "Отдел кадров" in card and "Этап" not in card
    for closed in (chief, payouts["stranger"]):
        assert (await closed.get(f"{MEMOS}/{memo_id}")).status_code == 404
    assert await _confirmed(clerk, memo_id, SIGN) == "signing"
    assert await _confirmed(chief, memo_id, SIGN) == "approved"

    waiting = (await clerk.get(f"{MEMOS}/waiting")).text
    assert ROOMS in waiting and "Согласовано · Бухгалтер расчётов: ждём<" in waiting
    assert "Тестов" not in waiting and "12 000" not in waiting
    card = (await clerk.get(f"{MEMOS}/{memo_id}")).text
    assert etexts.ASK_ACCRUAL in card and etexts.NUMBER_LABELS["cash_order"] not in card
    assert "Способ оплаты" not in card
    accrual, till = (await _config(payouts.hotel.tenant_id)).memo_execution_chains.payroll
    assert await _marked(clerk, memo_id, {"kind": "done", "step_key": accrual.key}) == "open"
    assert etexts.ASK["cash_order"] in (await clerk.get(f"{MEMOS}/{memo_id}")).text
    paid = {"kind": "done", "step_key": till.key, "number": "77"}
    assert await _marked(clerk, memo_id, paid) == "done"
    assert re.search(r"memo-status-approved\">Исполнено<", (await author.get(f"{MEMOS}/mine")).text)

    bodies = [
        push["body"]
        for who in ("author", "signer")
        for push in _pushes(fake_push, payouts.phones[who])
    ]
    assert any("ждёт исполнения" in body for body in bodies)
    assert not any(word in body for body in bodies for word in ("Тестов", "12 000", ROOMS))
    stranger = payouts["stranger"]
    for path in (memo_id, f"{memo_id}/print"):
        assert (await stranger.get(f"{MEMOS}/{path}")).status_code == 404
    assert ROOMS not in (await stranger.get(f"{MEMOS}/all")).text

    # На бумаге рукой подписывают отвечающие за операцию, а не все согласующие.
    sheet = (await author.get(f"{MEMOS}/{memo_id}/print")).text
    assert dtexts.PAPER_SIGNS in sheet and "Отдел кадров" in sheet
    hands = re.findall(r'memo-paper-hand"><span>([^<]+)</span>', sheet)
    assert hands == ["Главный бухгалтер Дана Главбух", "Кассир Марат Кассир", "Кассир Марат Кассир"]


def test_every_refusal_of_the_module_has_a_text() -> None:
    """Причина отказа настройки → слово карточки: без него менеджер увидит «не сохранилось»."""
    for reason in ("not-self", "own-step", "own-route", "member", "in-use", "stale", "invalid"):
        assert etexts.PAYOUTS_MESSAGES[reason]
    assert memos_api.ExecutionKind.DONE in etexts.PUSH_AUTHOR
