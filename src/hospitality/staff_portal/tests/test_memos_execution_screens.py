"""Экраны денежной записки с порядком (spec 0117 §3–§5, §8, §11; #1883, PR 2б) по HTTP: менеджер
задаёт «Порядки подписи», автор выбирает, как платить, бухгалтерия отмечает «Исполнено», исправляет
номер и снимает отметку; уведомления, список, карточка и строки подписей рукой на печати.

Правила исполнения и настройки — тесты модуля (`test_execution.py`, `test_route_settings.py`),
лист против архива — `test_memos_execution_paper.py`.

F811 отключён на файл: фикстуры реимпортированы, и параметр теста обязан называться как они.
"""

# ruff: noqa: F811

from __future__ import annotations

import html
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, update

from hospitality.platform.config import (
    HotelProfile,
    TenantConfig,
    load_tenant_config,
    store_tenant_config,
)
from hospitality.platform.memo_routes_config import MemoRouteKind
from hospitality.platform.models import StaffAction, StaffActionLog, StaffRole, TenantMembership
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import memos_deposit_texts as dtexts
from hospitality.staff_portal import memos_execution_texts as etexts
from hospitality.staff_portal.tests.conftest import PortalHotel
from hospitality.staff_portal.tests.test_memos_attachments_paper import PDF
from hospitality.staff_portal.tests.test_memos_screens import (
    API,
    HOME,
    MEMOS,
    SAME_ORIGIN,
    RecordingPush,
    _confirmed,
    _member,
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

ROUTES = f"{API}/templates/routes"
SUBJECT = "Оплата ремонта кофемашины"
SIGN = {"kind": "sign"}


@dataclass
class Desk:
    """Автор, кассир с этапом 1, главный бухгалтер — менеджер, и второй кассир без этапа."""

    hotel: PortalHotel
    clients: dict[str, AsyncClient]
    ids: dict[str, uuid.UUID]
    phones: dict[str, str] = field(default_factory=dict)

    def __getitem__(self, who: str) -> AsyncClient:
        return self.clients[who]


async def _configure(tenant_id: uuid.UUID, **fields: object) -> None:
    config = TenantConfig.model_validate(
        {
            "profile": HotelProfile(city="Almaty", country_code="KZ"),
            "timezone": "Asia/Almaty",
            "default_language": "ru",
            "memos_enabled": True,
            "memo_attachments_enabled": True,
            "memo_routes_enabled": True,
            **fields,
        }
    )
    async with platform_session_scope() as session:
        await store_tenant_config(session, tenant_id, config)


async def _config(tenant_id: uuid.UUID) -> TenantConfig:
    async with platform_session_scope() as session:
        return await load_tenant_config(session, tenant_id)


@pytest.fixture
async def desk(stand: dict[str, AsyncClient], portal_hotel: PortalHotel) -> Desk:
    await _configure(portal_hotel.tenant_id)
    people = {
        "author": ("Айгуль Автор", StaffRole.STAFF, None, None),
        "signer": ("Марат Кассир", StaffRole.STAFF, 1, "Кассир"),
        "boss": ("Дана Главбух", StaffRole.MANAGER, 2, "Главный бухгалтер"),
        "stranger": ("Ерлан Второй", StaffRole.MANAGER, None, None),
    }
    ids = {}
    for who, (name, role, stage, title) in people.items():
        ids[who] = await _member(stand[who], portal_hotel, name, role)
        async with platform_session_scope() as session:
            await session.execute(
                update(TenantMembership)
                .where(TenantMembership.user_id == ids[who])
                .values(memo_stage=stage, job_title=title)
            )
    return Desk(portal_hotel, stand, ids)


def _step(title: str, *people: uuid.UUID, **extra: object) -> dict[str, Any]:
    return {"title": title, "people_ids": [str(user_id) for user_id in people], **extra}


def _settings(desk: Desk, **changes: object) -> dict[str, Any]:
    ids = desk.ids
    return {
        "steps": [_step("Главный бухгалтер", ids["boss"])],
        "cash": [
            _step("Касса", ids["signer"], document="cash_order"),
            _step("Авансовый отчёт", ids["signer"]),
        ],
        "invoice": [_step("Безналичные платежи", ids["signer"], document="payment_order")],
        "seen": [],
        "password": PASSWORD,
        **changes,
    }


async def seen_steps(tenant_id: uuid.UUID) -> list[str]:
    """Ключи шагов обеих цепочек — что страница, открытая сейчас, прислала бы в `seen`."""
    chains = (await _config(tenant_id)).memo_execution_chains
    return [step.key for step in (*chains.cash, *chains.invoice)]


async def seen_payouts(tenant_id: uuid.UUID) -> list[str]:
    """Ключи порядков выплат и их цепочки — что прислала бы страница выплат, открытая сейчас."""
    config = await _config(tenant_id)
    routes = [route.key for route in config.memo_routes if route.kind is MemoRouteKind.PAYOUT]
    return [*routes, *(step.key for step in config.memo_execution_chains.payroll)]


async def _saved(desk: Desk, who: str = "stranger", **changes: object) -> dict[str, list[str]]:
    """Сохранить со страницы, открытой только что: `seen` — нынешние ключи, если не дан свой."""
    changes.setdefault("seen", await seen_steps(desk.hotel.tenant_id))
    done = await desk[who].post(ROUTES, json=_settings(desk, **changes), headers=SAME_ORIGIN)
    assert done.status_code == 200, done.text
    keys: dict[str, list[str]] = done.json()
    return keys


async def _refused(client: AsyncClient, body: dict[str, Any]) -> dict[str, Any]:
    done = await client.post(ROUTES, json=body, headers=SAME_ORIGIN)
    assert done.status_code == 422, done.text
    detail: dict[str, Any] = done.json()["error"]["details"][0]
    return detail


async def _drafted(desk: Desk, method: str | None) -> str:
    body = {
        "title": SUBJECT,
        "body": "Счёт приложен.",
        "recipient_ids": [str(desk.ids["signer"])],
        "monetary": True,
        "payment_method": method,
    }
    created = await desk["author"].post(f"{API}/drafts", json=body, headers=SAME_ORIGIN)
    assert created.status_code == 200, created.text
    memo_id: str = created.json()["id"]
    attached = await desk["author"].post(
        f"{API}/{memo_id}/attachments",
        files={"file": ("счёт.pdf", PDF, "application/pdf")},
        headers=SAME_ORIGIN,
    )
    assert attached.status_code == 200, attached.text
    return memo_id


async def _approved(desk: Desk, method: str = "cash") -> str:
    memo_id = await _drafted(desk, method)
    assert await _confirmed(desk["author"], memo_id, {"kind": "send"}) == "signing"
    assert await _confirmed(desk["signer"], memo_id, SIGN) == "signing"
    assert await _confirmed(desk["boss"], memo_id, SIGN) == "approved"
    return memo_id


async def _mark(client: AsyncClient, memo_id: str, intent: Mapping[str, object]) -> Response:
    """Окно подтверждения отметки: отказ в начале — он и ответ."""
    begun = await client.post(
        f"{API}/{memo_id}/execution/begin", json={"intent": intent}, headers=SAME_ORIGIN
    )
    if begun.status_code != 200:
        return begun
    answer = {"challenge_id": begun.json()["challenge_id"], "password": PASSWORD}
    return await client.post(
        f"{API}/{memo_id}/execution/complete",
        json={"intent": intent, **answer},
        headers=SAME_ORIGIN,
    )


async def _marked(client: AsyncClient, memo_id: str, intent: Mapping[str, object]) -> str:
    done = await _mark(client, memo_id, intent)
    assert done.status_code == 200, done.text
    state: str = done.json()["state"]
    return state


async def test_manager_sets_the_route(desk: Desk) -> None:
    """Карточка с заготовкой, отказы своими причинами, пароль того, кто сохраняет, ключи в ответ и
    строка журнала; себя в списке людей нет."""
    me = desk["stranger"]
    page = (await me.get(f"{MEMOS}/templates")).text
    for shown in (etexts.SETTINGS_TITLE, etexts.SETTINGS_NOT_READY, etexts.SETTINGS_SELF):
        assert shown in page
    assert 'value="Авансовый отчёт"' in page and 'name="document"' in page
    card = page[page.index("data-route-settings") :]
    assert str(desk.ids["signer"]) in card and str(desk.ids["stranger"]) not in card

    for password in (None, "wrong-password!"):
        body = _settings(desk, password=password)
        refused = await me.post(ROUTES, json=body, headers=SAME_ORIGIN)
        assert (refused.status_code, refused.json()["error"]["code"]) == (403, "ERR-AUTH-017")
    own = [_step("Главный бухгалтер", desk.ids["stranger"])]
    assert (await _refused(me, _settings(desk, steps=own)))["reason"] == "not_self"
    no_document = [_step("Касса", desk.ids["signer"])]
    assert (await _refused(me, _settings(desk, cash=no_document)))["reason"] == "invalid"
    gone = [_step("Главный бухгалтер", uuid.uuid4())]
    assert (await _refused(me, _settings(desk, steps=gone)))["reason"] == "not_a_member"

    keys = await _saved(desk)
    chains = (await _config(desk.hotel.tenant_id)).memo_execution_chains
    assert keys == {
        "cash": [step.key for step in chains.cash],
        "invoice": [step.key for step in chains.invoice],
    }
    page = (await me.get(f"{MEMOS}/templates")).text
    assert etexts.SETTINGS_NOT_READY not in page and f'data-key="{keys["cash"][0]}"' in page
    with tenant_context(desk.hotel.tenant_id):
        async with session_scope() as session:
            actions = list(await session.scalars(select(StaffActionLog.action)))
    assert actions == [StaffAction.MEMO_ROUTES_SAVED] * 3  # подпись, наличные, счёт
    journal = html.unescape((await me.get(f"{HOME}/changes")).text)
    for line in (
        "Дана Главбух: нет → Денежная записка — 1. Главный бухгалтер",
        "Марат Кассир: нет → Исполнение «Наличные» — 1. Касса (расходный кассовый ордер), "
        "2. Авансовый отчёт",
        "Марат Кассир: нет → Исполнение «Счёт на оплату» — 1. Безналичные платежи "
        "(платёжное поручение)",
    ):
        assert line in journal

    # Записка ждёт авансового отчёта — убрать его нельзя: отказ называет шаг и сколько их.
    await _approved(desk)
    cash = [_step("Касса", desk.ids["signer"], document="cash_order", key=keys["cash"][0])]
    invoice = [{**_settings(desk)["invoice"][0], "key": keys["invoice"][0]}]
    seen = [*keys["cash"], *keys["invoice"]]
    busy = await _refused(me, _settings(desk, cash=cash, invoice=invoice, seen=seen))
    assert busy == {"field": keys["cash"][1], "reason": "step_in_use", "count": 1}


async def test_route_card_needs_the_flag_and_a_manager(desk: Desk) -> None:
    """Флаг снят — карточки и маршрута нет; не менеджер — отказ; без вложений — названо, что порядок
    не действует."""
    body = _settings(desk)
    refused = await desk["author"].post(ROUTES, json=body, headers=SAME_ORIGIN)
    assert refused.status_code == 403
    await _configure(desk.hotel.tenant_id, memo_attachments_enabled=False)
    page = (await desk["stranger"].get(f"{MEMOS}/templates")).text
    assert etexts.SETTINGS_NO_FILES in page
    await _configure(desk.hotel.tenant_id, memo_routes_enabled=False)
    page = (await desk["stranger"].get(f"{MEMOS}/templates")).text
    assert "data-route-settings" not in page
    off = await desk["stranger"].post(ROUTES, json=body, headers=SAME_ORIGIN)
    assert off.status_code == 404


async def test_author_chooses_how_to_pay(desk: Desk) -> None:
    """Порядка нет — нет и вопроса; есть — оба способа со своим порядком; без способа записку не
    отправить, причина своя; выбранный способ черновик помнит."""
    author = desk["author"]
    assert "data-memo-payment" not in (await author.get(f"{MEMOS}/new")).text
    await _saved(desk)
    form = (await author.get(f"{MEMOS}/new")).text
    assert "Порядок: подписи по этапам → Главный бухгалтер → Касса → Авансовый отчёт" in form
    assert "Порядок: подписи по этапам → Главный бухгалтер → Безналичные платежи" in form
    assert re.search(r"<fieldset[^>]*data-memo-payment[^>]*hidden", form)

    memo_id = await _drafted(desk, None)
    refused = await author.post(
        f"{API}/{memo_id}/begin", json={"intent": {"kind": "send"}}, headers=SAME_ORIGIN
    )
    assert refused.status_code == 422
    assert refused.json()["error"]["details"][0]["reason"] == "method_required"

    chosen = await _drafted(desk, "invoice")
    form = (await author.get(f"{MEMOS}/{chosen}/edit")).text
    assert re.search(r'value="invoice" checked', form)
    assert not re.search(r"<fieldset[^>]*data-memo-payment[^>]*hidden", form)
    assert "Способ оплаты: счёт на оплату" in (await author.get(f"{MEMOS}/{chosen}")).text


async def test_cash_memo_from_signature_to_done(desk: Desk, fake_push: RecordingPush) -> None:
    """Последняя подпись зовёт кассу; касса отмечает с номером, исправляет его и закрывает отчёт;
    автор видит шаги, номер и кто отметил, в списке — где записка, на печати — строки подписей."""
    await _saved(desk)
    cashier, author = desk["signer"], desk["author"]
    for who in ("author", "signer"):
        desk.phones[who] = await _phone(desk.hotel.tenant_id, desk.ids[who])
    memo_id = await _approved(desk)
    number = re.search(r"СЗ-\d+/\d+", (await author.get(f"{MEMOS}/{memo_id}")).text)
    assert number is not None

    def pushed(who: str) -> list[str]:
        return [push["body"] for push in _pushes(fake_push, desk.phones[who])]

    assert pushed("signer")[-1] == etexts.PUSH_EXECUTE.format(number=number[0])
    assert SUBJECT not in "".join(pushed("signer"))

    # Автор: у кого записка и «Напомнить»; кнопок бухгалтерии у него нет.
    seen = (await author.get(f"{MEMOS}/{memo_id}")).text
    assert re.search(r"Согласовано · Касса: ждём с \d\d\.\d\d<", seen)
    assert "Ждёт исполнения: Кассир · меньше часа" in seen and "data-memo-remind " in seen
    assert "data-execution-form" not in seen and etexts.STEP_WAITING in seen
    assert "Согласовано · Касса: ждём<" in (await author.get(f"{MEMOS}/mine")).text
    reminded = await author.post(f"{API}/{memo_id}/remind", json={}, headers=SAME_ORIGIN)
    assert reminded.status_code == 200
    assert pushed("signer")[-1] == f"Напоминание: {number[0]} ждёт исполнения"

    # Касса: записка в «Ждут меня», в панели — что сделать и номер ордера.
    assert SUBJECT in (await cashier.get(f"{MEMOS}/waiting")).text
    card = (await cashier.get(f"{MEMOS}/{memo_id}")).text
    for shown in (
        etexts.ASK["cash_order"],
        "Номер расходного кассового ордера",
        etexts.STEP_WAITING_YOU,
        etexts.CANCEL_BUTTON,
    ):
        assert shown in card
    kassa, report = (await _config(desk.hotel.tenant_id)).memo_execution_chains.cash
    done: dict[str, object] = {"kind": "done", "step_key": kassa.key}
    nameless = await _mark(cashier, memo_id, done)
    assert nameless.status_code == 422
    assert nameless.json()["error"]["details"][0]["reason"] == "number_required"
    assert await _marked(cashier, memo_id, {**done, "number": "118"}) == "open"
    assert pushed("author")[-1] == f"Записка {number[0]}: Касса — исполнено"
    # Кассир сам и на следующем шаге — ему о своей отметке не пишут.
    assert pushed("signer")[-1] == f"Напоминание: {number[0]} ждёт исполнения"

    fix = {"kind": "corrected", "step_key": kassa.key, "number": "181", "reason": "описка"}
    assert await _marked(cashier, memo_id, fix) == "open"
    assert pushed("author")[-1] == f"Записка {number[0]}: Касса — номер документа исправлен"
    card = (await cashier.get(f"{MEMOS}/{memo_id}")).text
    assert "Записка на шаге «Авансовый отчёт». Сделайте его и отметьте здесь." in card
    assert 'id="execution-corrected-' in card and 'id="execution-reopened-' in card
    assert "execution-cancelled-" not in card  # деньги выданы — снять с исполнения поздно
    assert await _marked(cashier, memo_id, {"kind": "done", "step_key": report.key}) == "done"

    seen = (await author.get(f"{MEMOS}/{memo_id}")).text
    for shown in (
        "Исполнено, расходный кассовый ордер № 181",
        "Марат Кассир, Кассир",
        etexts.HISTORY_TITLE,
        "Касса: исполнено, № 118 — Марат Кассир, Кассир",
        "Касса: номер исправлен, № 181 (описка)",
    ):
        assert shown in seen, shown
    assert re.search(r"Было № 118, исправил\(а\) Кассир \d\d\.\d\d: описка", seen)
    assert re.search(r"memo-status-approved\">Исполнено<", seen)
    assert "Ждёт исполнения" not in seen

    # Печать: «Статус» прежний, под «ИСПОЛНЕНИЕМ» — строки подписей рукой.
    sheet = (await cashier.get(f"{MEMOS}/{memo_id}/print")).text
    assert "Статус: Согласовано" in sheet and dtexts.PAPER_SIGNS in sheet
    hands = re.findall(r'memo-paper-hand"><span>([^<]+)</span>', sheet)
    assert hands == ["Главный бухгалтер Дана Главбух", "Кассир Марат Кассир", "Кассир Марат Кассир"]


async def test_mark_is_taken_back_and_memo_taken_off(desk: Desk, fake_push: RecordingPush) -> None:
    """Отметку сняли — второй кассир узнаёт, что шаг снова ждёт; записку сняли с исполнения — статус
    красный, на печати строк подписей рукой нет."""
    both = [_step("Касса", desk.ids["signer"], desk.ids["boss"], document="cash_order")]
    await _saved(desk, cash=both)
    cashier, colleague, author = desk["signer"], desk["boss"], desk["author"]
    memo_id = await _approved(desk)
    phone = await _phone(desk.hotel.tenant_id, desk.ids["boss"])
    [kassa] = (await _config(desk.hotel.tenant_id)).memo_execution_chains.cash
    sheet = (await author.get(f"{MEMOS}/{memo_id}/print")).text
    hands = re.findall(r'memo-paper-hand"><span>([^<]+)</span>', sheet)
    assert hands == ["Главный бухгалтер Дана Главбух", "Касса"]

    paid: dict[str, object] = {"kind": "done", "step_key": kassa.key, "number": "7"}
    assert await _marked(cashier, memo_id, paid) == "done"
    # Коллега открыл карточку раньше и опоздал: кто и когда — в `details`, `message` — в журнал.
    late = await _mark(colleague, memo_id, paid)
    assert late.status_code == 409
    error = late.json()["error"]
    [detail] = error["details"]
    assert re.fullmatch(r"\d\d\.\d\d в \d\d:\d\d", detail.pop("when"))
    assert detail == {"field": "step_key", "reason": "already_marked", "who": "Кассир"}
    assert "Кассир" not in error["message"]

    undo = {"kind": "reopened", "step_key": kassa.key, "reason": "не та записка"}
    assert await _marked(cashier, memo_id, undo) == "open"
    [push] = [p for p in _pushes(fake_push, phone) if "снова" in p["body"]]
    assert push["body"].endswith("снова ждёт исполнения: Касса")
    off = {"kind": "cancelled", "step_key": kassa.key, "reason": "купили дешевле"}
    assert await _marked(colleague, memo_id, off) == "cancelled"

    seen = (await author.get(f"{MEMOS}/{memo_id}")).text
    assert "Снята с исполнения: купили дешевле" in seen
    assert re.search(r'memo-status-withdrawn">Снята с исполнения<', seen)
    assert etexts.STATUS_CANCELLED in (await author.get(f"{MEMOS}/mine")).text
    sheet = (await author.get(f"{MEMOS}/{memo_id}/print")).text
    assert dtexts.PAPER_SIGNS not in sheet and "Снята с исполнения: купили дешевле" in sheet


async def test_execution_routes_are_closed_to_others(desk: Desk) -> None:
    """Посторонний, автор и чужой сайт отметить не могут; раздел выключен — 404."""
    await _saved(desk)
    memo_id = await _approved(desk)
    [kassa, _] = (await _config(desk.hotel.tenant_id)).memo_execution_chains.cash
    intent: dict[str, object] = {"kind": "done", "step_key": kassa.key, "number": "1"}
    for who in ("author", "stranger", "boss"):
        assert (await _mark(desk[who], memo_id, intent)).status_code == 404
    foreign = await desk["signer"].post(
        f"{API}/{memo_id}/execution/begin",
        json={"intent": intent},
        headers={"origin": "https://evil.example"},
    )
    assert foreign.status_code == 403
    await _configure(desk.hotel.tenant_id, memos_enabled=False)
    assert (await _mark(desk["signer"], memo_id, intent)).status_code == 404
