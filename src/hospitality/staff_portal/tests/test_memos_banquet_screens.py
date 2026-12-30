"""Экраны банкета (spec 0117 §3, §6, §9; #1897) по HTTP: менеджер задаёт порядки и предлагает
стандарты, утверждает названный в настройке, автор вводит мероприятие один раз и отправляет три
записки по очереди; отказ одной назван на остальных; посторонний не видит ничего. Лист и архив —
`test_memos_banquet_paper.py`, правила — тесты модуля.

F811 отключён на файл: фикстуры реимпортированы, и параметр теста обязан называться как они.
"""

# ruff: noqa: F811

from __future__ import annotations

import html
import re
from typing import Any

import pytest
from httpx import AsyncClient, Response

from hospitality.staff_portal import memos_banquet_texts as btexts
from hospitality.staff_portal import memos_execution_texts as etexts
from hospitality.staff_portal.tests.test_memos_execution_screens import (
    Desk,
    _config,
    _configure,
    _marked,
    _saved,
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

SETTINGS = f"{API}/templates/banquets"
BANQUETS = f"{API}/banquets"
STANDARDS = f"{BANQUETS}/standards"
SIGN = {"kind": "sign"}
SEND = {"kind": "send"}
EVENT = "Юбилей компании"
NBSP = "\N{NO-BREAK SPACE}"
RULES: tuple[dict[str, Any], ...] = (
    {
        "kind": "banquet_service",
        "waiters": {"guests_per_person": 10, "rate": "12000"},
        "dishwashers": {"guests_per_person": 50, "rate": "9000"},
    },
    {"kind": "banquet_kitchen", "cooks": {"guests_per_person": 40, "rate": "20000"}},
    {"kind": "banquet_supply", "percent": "12.5", "base": "cost"},
)


async def _post(client: AsyncClient, path: str, body: dict[str, Any]) -> Response:
    return await client.post(path, json=body, headers=SAME_ORIGIN)


def _settings(desk: Desk, **changes: object) -> dict[str, Any]:
    """Каждую записку подписывает кассир, за ним главный бухгалтер; стандарт утверждает он же."""
    ids = desk.ids
    steps = [_step("Первая подпись", ids["signer"]), _step("Главный бухгалтер", ids["boss"])]
    return {
        "routes": [
            {"kind": kind.value, "title": title, "body": body, "steps": steps}
            for kind, (title, body, _) in btexts.DEFAULT_ROUTES.items()
        ],
        "author_ids": [str(ids["author"])],
        "standard_approver_id": str(ids["boss"]),
        "calendar_shows_pending": False,
        "password": PASSWORD,
        **changes,
    }


async def _approved(client: AsyncClient, standard_id: str) -> Response:
    path, intent = f"{STANDARDS}/{standard_id}", {"kind": "approve"}
    begun = await _post(client, f"{path}/begin", {"intent": intent})
    assert begun.status_code == 200, begun.text
    answer = {"challenge_id": begun.json()["challenge_id"], "password": PASSWORD}
    return await _post(client, f"{path}/complete", {"intent": intent, **answer})


@pytest.fixture
async def hall(desk: Desk) -> Desk:
    """Отель, где банкеты действуют: порядки и цепочки сохранил второй менеджер."""
    await _configure(desk.hotel.tenant_id, memo_payout_routes_enabled=True)
    await _saved(desk)
    ids = desk.ids
    payroll = [
        _step("Бухгалтер расчётов", ids["signer"]),
        _step("Касса", ids["signer"], document="cash_order"),
    ]
    seen = await seen_payouts(desk.hotel.tenant_id)
    paid = {"routes": [], "payroll": payroll, "seen": seen, "password": PASSWORD}
    assert (await _post(desk["stranger"], f"{API}/templates/payouts", paid)).status_code == 200
    saved = await _post(desk["stranger"], SETTINGS, _settings(desk))
    assert saved.status_code == 200, saved.text
    return desk


@pytest.fixture
async def ready(hall: Desk) -> Desk:
    """Стандарты предложил автор, утвердил главный бухгалтер."""
    for rules in RULES:
        proposed = await _post(hall["author"], STANDARDS, {"rules": rules})
        assert proposed.status_code == 200, proposed.text
        assert (await _approved(hall["boss"], proposed.json()["id"])).status_code == 200
    return hall


def _event(**changes: object) -> dict[str, Any]:
    return {
        "title": EVENT,
        "day": "2027-02-14",
        "start": "18:00",
        "hall": "Большой <зал>",
        "guests": 101,
        "amount": "1000000",
        "amount_base": "cost",
        "supply_method": "cash",
        **changes,
    }


async def _created(desk: Desk) -> list[str]:
    """Три черновика в порядке отправки — по ссылкам страницы первого."""
    done = await _post(desk["author"], BANQUETS, _event())
    assert done.status_code == 200, done.text
    first = done.json()["href"].removesuffix("/edit").rsplit("/", 1)[1]
    page = (await desk["author"].get(f"{MEMOS}/{first}/edit")).text
    others = re.findall(rf'<li><a href="{MEMOS}/([0-9a-f-]+)/edit">', page)
    assert len(others) == 2
    return [first, *others]


async def test_manager_sets_the_banquet_routes(desk: Desk) -> None:
    """Карточка с заготовкой трёх порядков; себя менеджер видит только среди ведущих банкеты; без
    цепочек соседних карточек она говорит, где их задать."""
    await _configure(desk.hotel.tenant_id, memo_payout_routes_enabled=True)
    me, mine = desk["stranger"], str(desk.ids["stranger"])
    page = (await me.get(f"{MEMOS}/templates")).text
    card = page[page.index('data-kind="banquet"') :]
    assert html.escape(btexts.SETTINGS_NO_CHAINS, quote=False) in card
    for title, _, steps in btexts.DEFAULT_ROUTES.values():
        for word in (title, *steps):
            assert f'value="{word}"' in card, word
    assert re.search(rf'value="{mine}" data-route-author', card)
    assert not re.search(rf'<option value="{mine}"', card)
    assert "data-kind" not in (await desk["author"].get(f"{MEMOS}/new")).text

    for changes, code in (
        ({"password": "wrong-password!"}, 403),
        ({"standard_approver_id": mine}, 422),
        ({"routes": _settings(desk)["routes"][:2]}, 422),
    ):
        assert (await _post(me, SETTINGS, _settings(desk, **changes))).status_code == code
    assert (await _post(desk["author"], SETTINGS, _settings(desk))).status_code == 403
    assert (await _post(me, SETTINGS, _settings(desk))).status_code == 200
    config = await _config(desk.hotel.tenant_id)
    assert config.memo_banquets.standard_approver_id == desk.ids["boss"]
    page = (await me.get(f"{MEMOS}/templates")).text
    chosen = rf'<option value="{desk.ids["boss"]}" selected>'
    assert re.search(chosen, page) and btexts.SETTINGS_NOT_READY not in page
    await _configure(desk.hotel.tenant_id)
    assert (await _post(me, SETTINGS, _settings(desk))).status_code == 404


async def test_standard_is_proposed_and_approved(hall: Desk, fake_push: RecordingPush) -> None:
    """До «Утвердить» форма банкета закрыта; утверждает только названный — о новой версии ему
    приходит уведомление без чисел; прежние версии остаются на странице."""
    hall.phones["boss"] = await _phone(hall.hotel.tenant_id, hall.ids["boss"])
    author, boss = hall["author"], hall["boss"]
    blocked = (await author.get(f"{MEMOS}/banquets/new")).text
    assert "официанты и посудомойщицы, повара, снабжение" in blocked
    assert "data-banquet-new" not in blocked

    ids = [(await _post(author, STANDARDS, {"rules": rules})).json()["id"] for rules in RULES]
    pushed = {push["body"] for push in _pushes(fake_push, hall.phones["boss"])}
    assert pushed == {btexts.PUSH_STANDARD}
    page = (await author.get(f"{MEMOS}/banquets")).text
    assert "Ждёт утверждения. Предложил(а) Айгуль Автор" in page
    assert f"1 на 10 гостей, 12{NBSP}000,00{NBSP}₸ за выход" in page
    assert "12,5 % от стоимости банкета" in page and "Утвердит Дана Главбух." in page
    assert "data-standard-approve" not in page and btexts.NONE_YET in page
    page = (await boss.get(f"{MEMOS}/banquets")).text
    assert [f'data-id="{one}"' in page for one in ids] == [True] * 3

    refused = await _post(author, f"{STANDARDS}/{ids[0]}/begin", {"intent": {"kind": "approve"}})
    assert refused.status_code == 404
    for one in ids:
        assert (await _approved(boss, one)).status_code == 200
    page = (await author.get(f"{MEMOS}/banquets")).text
    assert "утвердил(а) Главный бухгалтер" in page and btexts.NONE_YET not in page
    assert "data-banquet-new" in (await author.get(f"{MEMOS}/banquets/new")).text

    same = await _post(author, STANDARDS, {"rules": RULES[1]})
    assert same.json()["error"]["details"][0]["reason"] == "unchanged"
    richer = {"kind": "banquet_kitchen", "cooks": {"guests_per_person": 30, "rate": "25000"}}
    newer = (await _post(hall["stranger"], STANDARDS, {"rules": richer})).json()["id"]
    assert (await _approved(boss, newer)).status_code == 200
    page = (await author.get(f"{MEMOS}/banquets")).text
    assert "Действовала с" in page and "Версия 2" in page and 'value="25000"' in page


async def test_one_form_three_memos_one_after_another(ready: Desk) -> None:
    """Форма считает по мере ввода, создаёт три черновика, отправка ведёт к следующему; в черновике
    нет ни выбора шаблона, ни получателей, ни «Оформить»."""
    author = ready["author"]
    assert btexts.NEW in (await author.get(f"{MEMOS}/mine")).text
    form = (await author.get(f"{MEMOS}/banquets/new")).text
    assert 'data-base="cost"' in form and "Стоимость банкета, ₸" in form
    counted = (await _post(author, f"{BANQUETS}/calc", {"guests": 100, "amount": None})).json()
    assert [kind["name"] for kind in counted["kinds"]] == ["Официанты и посудомойщицы", "Повара"]
    label, line = counted["kinds"][0]["rows"][0]
    assert (label, line) == (
        "Официанты",
        f"1 на 10 гостей — 10 чел. × 12{NBSP}000,00{NBSP}₸ = 120{NBSP}000,00{NBSP}₸",
    )
    memos = await _created(ready)
    titles = [title for title, *_ in btexts.DEFAULT_ROUTES.values()]
    for place, memo_id in enumerate(memos, start=1):
        page = (await author.get(f"{MEMOS}/{memo_id}/edit")).text
        assert f"Отправить на подпись ({place} из 3)" in page
        assert f'value="{titles[place - 1]} · 14.02.2027"' in page
        assert "Большой &lt;зал&gt;" in page and "14.02.2027, 18:00" in page
        assert page.count("<option value=") == 1 and "data-memo-format" not in page
        assert "data-ack-block" not in page and "data-memo-payment" not in page
        # С первой и второй ведёт дальше, с последней — на её карточку.
        found = re.findall(rf'data-next-href="{MEMOS}/([0-9a-f-]+)/edit"', page)
        assert found == memos[place : place + 1]
        body = {"template_key": None, "title": "Тестову 90 000", "body": f"Текст {place}"}
        saved = await _post(author, f"{API}/{memo_id}/draft", body)
        assert saved.status_code == 200, saved.text
        assert await _confirmed(author, memo_id, SEND) == "signing"
    card = (await author.get(f"{MEMOS}/{memos[1]}")).text
    assert "Текст 2" in card and "Тестову" not in card
    assert f'<li><a href="{MEMOS}/{memos[0]}">' in card and "(эта записка)" in card
    assert "Стоимость банкета" not in card  # повара стоимости не показывают
    supply = (await author.get(f"{MEMOS}/{memos[2]}")).text
    assert "Способ оплаты: наличные" in supply and f"12,5 % = 125{NBSP}000,00{NBSP}₸" in supply


async def test_refusal_is_shown_to_the_other_two(ready: Desk) -> None:
    """Снабжению отказали: автор, подписант и бухгалтерия видят это на карточке, в списке и рядом с
    «Исполнено»; две другие доходят до кассы. Соседних записок посторонним не называют."""
    author, clerk, chief = ready["author"], ready["signer"], ready["boss"]
    memos = await _created(ready)
    for memo_id in memos:
        assert await _confirmed(author, memo_id, SEND) == "signing"
    reject = {"kind": "reject", "comment": "Продукты есть"}
    assert await _confirmed(clerk, memos[2], reject) == "rejected"
    found = re.search(r"СЗ-\d+/\d+", (await author.get(f"{MEMOS}/{memos[2]}")).text)
    assert found is not None
    line = btexts.REJECTED.format(numbers=found.group())
    for memo_id in memos:
        assert line in (await author.get(f"{MEMOS}/{memo_id}")).text
    assert await _confirmed(clerk, memos[0], SIGN) == "signing"
    assert await _confirmed(chief, memos[0], SIGN) == "approved"
    assert (await clerk.get(f"{MEMOS}/waiting")).text.count(line) == 2
    card = (await clerk.get(f"{MEMOS}/{memos[0]}")).text
    assert card.count(line) >= 2 and etexts.ASK_ACCRUAL in card
    assert btexts.MEMOS_TITLE not in card and memos[1] not in card.split("memo-leaf", 1)[1]
    accrual, till = (await _config(ready.hotel.tenant_id)).memo_execution_chains.payroll
    assert await _marked(clerk, memos[0], {"kind": "done", "step_key": accrual.key}) == "open"
    paid = {"kind": "done", "step_key": till.key, "number": "77"}
    assert await _marked(clerk, memos[0], paid) == "done"
    sheet = (await author.get(f"{MEMOS}/{memos[0]}/print")).text
    assert line in sheet and "memo-paper-banquet" in sheet
    hands = re.findall(r'memo-paper-hand"><span>([^<]+)</span>', sheet)
    assert hands == ["Главный бухгалтер Дана Главбух", "Кассир Марат Кассир", "Кассир Марат Кассир"]


async def test_withdrawn_memo_is_written_again(ready: Desk) -> None:
    """Отозвал поваров — на карточке «на основе этой»; новая открывается своим черновиком, а у
    прежней кнопки больше нет."""
    author = ready["author"]
    memos = await _created(ready)
    assert await _confirmed(author, memos[1], SEND) == "signing"
    path = f"{API}/{memos[1]}"
    assert (await _post(author, f"{path}/withdraw", {})).status_code == 200
    assert 'data-path="/based-on"' in (await author.get(f"{MEMOS}/{memos[1]}")).text
    made = (await _post(author, f"{path}/based-on", {})).json()
    page = (await author.get(made["href"])).text
    assert "Записка 2 из 3: повара" in page and "Отправить на подпись (2 из 3)" in page
    assert 'data-path="/based-on"' not in (await author.get(f"{MEMOS}/{memos[1]}")).text
    assert (await _post(author, f"{path}/based-on", {})).json() == made


async def test_strangers_get_nothing(ready: Desk) -> None:
    """Вкладка и форма — только своим; записки — никому, кроме порядка; числа — тоже."""
    memos = await _created(ready)
    for memo_id in memos:
        assert await _confirmed(ready["author"], memo_id, SEND) == "signing"
    clerk, manager = ready["signer"], ready["stranger"]
    assert (await clerk.get(f"{MEMOS}/banquets")).status_code == 404
    assert (await manager.get(f"{MEMOS}/banquets")).status_code == 200  # менеджер предлагает нормы
    for client in (clerk, manager):
        assert (await client.get(f"{MEMOS}/banquets/new")).status_code == 404
        assert (await _post(client, BANQUETS, _event())).status_code == 404
        assert (await _post(client, f"{BANQUETS}/calc", {"guests": 5})).status_code == 404
        assert btexts.NEW not in (await client.get(f"{MEMOS}/mine")).text
    for memo_id in memos:
        for path in (memo_id, f"{memo_id}/print"):
            assert (await manager.get(f"{MEMOS}/{path}")).status_code == 404
    listed = (await manager.get(f"{MEMOS}/all")).text
    assert "Банкет:" not in listed and EVENT not in (await clerk.get(f"{MEMOS}/all")).text
    await _configure(ready.hotel.tenant_id)  # флаг выплат сняли — раздела нет ни у кого
    for path in ("banquets", "banquets/new"):
        assert (await ready["author"].get(f"{MEMOS}/{path}")).status_code == 404


async def test_banquet_text_never_reaches_the_model(ready: Desk) -> None:
    config = await _config(ready.hotel.tenant_id)
    for route in config.memo_routes[1:]:
        body = {"text": "Смета", "template_key": route.key}
        refused = await _post(ready["author"], f"{API}/format", body)
        assert refused.json()["error"]["details"][0]["reason"] == "not_for_payout"


async def test_changed_base_is_refused_in_words(ready: Desk) -> None:
    refused = await _post(ready["author"], BANQUETS, _event(amount_base="prime_cost"))
    assert refused.status_code == 422
    assert refused.json()["error"]["details"][0]["reason"] == "base_changed"
