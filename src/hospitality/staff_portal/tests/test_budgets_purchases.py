"""Закупка в кабинете (spec 0093 §4, §6, §8, §11; PR 3 серии #1317): форма пишет записку и
закупку разом, отправка занимает сумму в той же транзакции, исходы записки её держат или
освобождают, подписант видит полосу бюджета, общий черновик закупку не пишет и не правит.

Гонки — `test_budgets_purchase_races.py`, сверка воркера — `test_budgets_purchase_sweep.py`.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import update

from hospitality.modules.budgets import api as budgets_api
from hospitality.platform.budget_config import BudgetOverrun, BudgetSettings
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import BudgetAccess, StaffRole, TenantMembership
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import platform_session_scope
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import budgets_purchase_form as form
from hospitality.staff_portal import budgets_purchase_memo as pair
from hospitality.staff_portal.budgets_views import COMPLETE, OVER_LIMIT, hotel_today, money
from hospitality.staff_portal.tests.conftest import HOTEL_SLUG, PortalHotel
from hospitality.staff_portal.tests.test_memos_screens import (
    API as MEMO_API,
)
from hospitality.staff_portal.tests.test_memos_screens import (
    MEMOS,
    SAME_ORIGIN,
    _confirmed,
    _member,
    app,
    shared_redis,
    stages,
    stand,
)
from tests.test_staff_auth import PASSWORD

__all__ = ["app", "shared_redis", "stand"]

BUDGETS = f"/staff/{HOTEL_SLUG}/budgets"
API = f"/staff/{HOTEL_SLUG}/api/budgets/purchases"
State = budgets_api.PurchaseState


@dataclass(frozen=True)
class Desk:
    """Отель с бюджетами: распорядитель «Кухни» — `author`, подписанты этапов 1 и 2,
    контролёр — `stranger` (этап 3)."""

    tenant_id: uuid.UUID
    config: TenantConfig
    owner: StaffContext
    controller: StaffContext
    kitchen: uuid.UUID
    article: uuid.UUID
    signer_id: uuid.UUID
    boss_id: uuid.UUID


async def configure(
    tenant_id: uuid.UUID, *, enabled: bool = True, overrun: BudgetOverrun = BudgetOverrun.WARN
) -> TenantConfig:
    config = TenantConfig(
        profile=HotelProfile(city="Almaty", country_code="KZ"),
        timezone="Asia/Almaty",
        default_language="ru",
        memos_enabled=True,
        memo_attachments_enabled=True,
        budgets_enabled=enabled,
        budgets=BudgetSettings(overrun=overrun),
    )
    async with platform_session_scope() as session:
        await store_tenant_config(session, tenant_id, config)
    return config


async def member_fields(user_id: uuid.UUID, **values: object) -> None:
    async with platform_session_scope() as session:
        await session.execute(
            update(TenantMembership).where(TenantMembership.user_id == user_id).values(**values)
        )


def staff_context(hotel: PortalHotel, user_id: uuid.UUID, name: str) -> StaffContext:
    return StaffContext(
        tenant_id=hotel.tenant_id,
        role_key=StaffRole.STAFF,
        session_id=uuid.uuid4(),
        user_id=user_id,
        display_name=name,
        is_platform_admin=False,
        tenant_slug=HOTEL_SLUG,
        tenant_name="Отель",
        login="login",
    )


async def make_desk(
    stand: dict[str, AsyncClient],
    hotel: PortalHotel,
    *,
    limit: str | None = "100000",
    overrun: BudgetOverrun = BudgetOverrun.WARN,
) -> Desk:
    config = await configure(hotel.tenant_id, overrun=overrun)
    owner_id = await _member(stand["author"], hotel, "Шеф Кухни")
    signer_id = await _member(stand["signer"], hotel, "Дана Подписант")
    boss_id = await _member(stand["boss"], hotel, "Ерлан Старший", StaffRole.SENIOR)
    controller_id = await _member(stand["stranger"], hotel, "Контролёр Бюджета")
    await stages(boss_id, [signer_id])
    await member_fields(controller_id, budget_access=BudgetAccess.CONTROLLER, memo_stage=3)
    controller = staff_context(hotel, controller_id, "Контролёр Бюджета")
    with tenant_context(hotel.tenant_id):
        kitchen = await budgets_api.create_department(
            controller, budgets_api.NameInput(name="Кухня")
        )
        await budgets_api.set_department_owners(controller, kitchen.id, [owner_id])
        article = await budgets_api.create_article(
            controller, budgets_api.NameInput(name="Текстиль")
        )
        if limit is not None:
            await budgets_api.add_limit(
                controller,
                budgets_api.LimitInput(
                    department_id=kitchen.id,
                    period=hotel_today(config),
                    amount=Decimal(limit),
                    reason="Приказ",
                ),
            )
    return Desk(
        tenant_id=hotel.tenant_id,
        config=config,
        owner=staff_context(hotel, owner_id, "Шеф Кухни"),
        controller=controller,
        kitchen=kitchen.id,
        article=article.id,
        signer_id=signer_id,
        boss_id=boss_id,
    )


def fields(desk: Desk, amount: str, *recipients: uuid.UUID, **changes: object) -> dict[str, Any]:
    return {
        "department_id": str(desk.kitchen),
        "article_id": str(desk.article),
        "description": "Банные полотенца",
        "details": "40 штук взамен износившихся.",
        "amount": amount,
        "recipient_ids": [str(user_id) for user_id in recipients],
        **changes,
    }


async def post(client: AsyncClient, path: str, payload: Mapping[str, object]) -> Response:
    return await client.post(path, json=payload, headers=SAME_ORIGIN)


def refusal(response: Response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["code"]


async def drafted(client: AsyncClient, desk: Desk, amount: str, *recipients: uuid.UUID) -> str:
    saved = await post(client, API, fields(desk, amount, *(recipients or (desk.signer_id,))))
    assert saved.status_code == 200, saved.text
    memo_id: str = saved.json()["id"]
    return memo_id


async def purchase_of(desk: Desk, memo_id: str) -> budgets_api.PurchaseRead:
    with tenant_context(desk.tenant_id):
        found = await budgets_api.own_purchase(desk.owner, uuid.UUID(memo_id))
    assert found is not None
    return found


async def numbers(desk: Desk) -> budgets_api.BudgetNumbers:
    with tenant_context(desk.tenant_id):
        return await budgets_api.department_numbers(desk.controller, desk.kitchen)


async def begin(client: AsyncClient, memo_id: str, intent: Mapping[str, object]) -> dict[str, Any]:
    """Окно подтверждения открыто — тело `complete` с паролем кабинета."""
    begun = await post(client, f"{MEMO_API}/{memo_id}/begin", {"intent": intent})
    assert begun.status_code == 200, begun.text
    return {
        "intent": intent,
        "challenge_id": begun.json()["challenge_id"],
        "password": PASSWORD,
    }


async def complete(client: AsyncClient, memo_id: str, body: Mapping[str, object]) -> Response:
    return await post(client, f"{MEMO_API}/{memo_id}/complete", body)


async def test_purchase_goes_from_form_to_approval_and_completion(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    desk = await make_desk(stand, portal_hotel)
    author, signer = stand["author"], stand["signer"]
    screen = (await author.get(BUDGETS)).text
    assert f"{BUDGETS}/purchases/new?department={desk.kitchen}" in screen
    page = (await author.get(f"{BUDGETS}/purchases/new")).text
    assert "Кухня" in page and "Текстиль" in page and "Дана Подписант" in page
    assert "data-memo-monetary" not in page and form.FILE_WAITING in page

    memo_id = await drafted(author, desk, "30000.50")
    edited = await post(author, f"{API}/{memo_id}", fields(desk, "40000", desk.signer_id))
    assert edited.status_code == 200 and edited.json()["href"] == f"{MEMOS}/{memo_id}"
    edit = await author.get(f"{MEMOS}/{memo_id}/edit")
    assert edit.status_code == 303 and edit.headers["location"] == edited.json()["edit_href"]
    draft = (await author.get(edited.json()["edit_href"])).text
    assert ">40 штук взамен износившихся.</textarea>" in draft and 'value="40000"' in draft
    # Черновик лимит не занимает и чужому не виден.
    assert (await numbers(desk)).committed == Decimal("0.00")
    assert (await purchase_of(desk, memo_id)).state is State.DRAFT

    assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"
    sent = await purchase_of(desk, memo_id)
    assert sent.state is State.PENDING and sent.over_limit_by is None
    assert (await numbers(desk)).free == Decimal("60000.00")

    # Текст записки — под подписями: слова автора, подразделение, статья и сумма.
    card = (await signer.get(f"{MEMOS}/{memo_id}")).text
    assert f"Подразделение: Кухня\nСтатья: Текстиль\nСумма: {money(Decimal(40000))}" in card
    assert sent.memo_number is not None and sent.memo_number in card
    strip = re.search(r'class="purchase-budget">\s*<p>([^<]+)</p>', card)
    assert strip is not None
    assert f"эта закупка {money(Decimal(40000))}" in strip.group(1)
    assert f"останется {money(Decimal(60000))}." in strip.group(1)
    assert "Сумма: " in (await author.get(f"{MEMOS}/{memo_id}/print")).text

    assert await _confirmed(signer, memo_id, {"kind": "sign"}) == "approved"
    approved = await purchase_of(desk, memo_id)
    assert approved.state is State.APPROVED
    assert (await numbers(desk)).committed == Decimal("40000.00")
    assert "purchase-budget" not in (await signer.get(f"{MEMOS}/{memo_id}")).text

    listed = (await stand["stranger"].get(f"{BUDGETS}/purchases")).text
    assert "Банные полотенца" in listed and COMPLETE in listed
    # Контролёр строку видит, записку — нет: ссылки у него нет, а карточка — 404.
    assert f"{MEMOS}/{memo_id}" not in listed
    assert (await stand["stranger"].get(f"{MEMOS}/{memo_id}")).status_code == 404
    assert f"{MEMOS}/{memo_id}" in (await author.get(BUDGETS)).text
    done = await post(author, f"{API}/{approved.id}/complete", {})
    assert done.status_code == 200
    assert refusal(await post(author, f"{API}/{approved.id}/complete", {})) == (
        409,
        budgets_api.ERR_BUDGET_WRONG_STATE,
    )
    # Завершённая остаётся в расходе: сумма перешла из «Занято» в «Оплачено» (spec 0093 §3).
    spent = await numbers(desk)
    assert (spent.committed, spent.paid) == (Decimal("0.00"), Decimal("40000.00"))
    assert spent.free == Decimal("60000.00")


@pytest.mark.parametrize(
    ("intent", "status"),
    [
        ({"kind": "reject", "comment": "Дорого"}, "rejected"),
        ({"kind": "return", "comment": "Уточните"}, "returned"),
    ],
)
async def test_refusal_frees_the_sum(
    stand: dict[str, AsyncClient],
    portal_hotel: PortalHotel,
    intent: dict[str, str],
    status: str,
) -> None:
    desk = await make_desk(stand, portal_hotel)
    memo_id = await drafted(stand["author"], desk, "40000")
    await _confirmed(stand["author"], memo_id, {"kind": "send"})
    assert await _confirmed(stand["signer"], memo_id, intent) == status
    assert (await purchase_of(desk, memo_id)).state is State.RELEASED
    assert (await numbers(desk)).free == Decimal("100000.00")


async def test_withdrawal_frees_the_sum_even_when_the_section_is_off(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    desk = await make_desk(stand, portal_hotel)
    author = stand["author"]
    sent, draft = [await drafted(author, desk, "40000") for _ in range(2)]
    await _confirmed(author, sent, {"kind": "send"})
    await configure(desk.tenant_id, enabled=False)
    assert (await author.get(f"{BUDGETS}/purchases/new")).status_code == 404
    for memo_id in (sent, draft):
        assert (await post(author, f"{MEMO_API}/{memo_id}/withdraw", {})).status_code == 200
        assert (await purchase_of(desk, memo_id)).state is State.RELEASED


async def test_new_one_based_on_returned_carries_the_purchase(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    desk = await make_desk(stand, portal_hotel)
    author = stand["author"]
    memo_id = await drafted(author, desk, "40000")
    await _confirmed(author, memo_id, {"kind": "send"})
    await _confirmed(stand["signer"], memo_id, {"kind": "return", "comment": "Дешевле"})

    made = (await post(author, f"{MEMO_API}/{memo_id}/based-on", {})).json()
    copy = await purchase_of(desk, made["id"])
    assert copy.state is State.DRAFT and copy.amount == Decimal("40000.00")
    page = await author.get(made["href"], follow_redirects=True)
    assert page.status_code == 200 and str(page.url).endswith(f"/purchases/{made['id']}/edit")
    # Строки закупки в форму не возвращаются: второй раз их допишет сохранение.
    assert ">40 штук взамен износившихся.</textarea>" in page.text
    await post(author, f"{API}/{made['id']}", fields(desk, "35000", desk.signer_id))
    assert await _confirmed(author, made["id"], {"kind": "send"}) == "signing"
    card = (await author.get(f"{MEMOS}/{made['id']}")).text
    assert f"Сумма: {money(Decimal(35000))}" in card and card.count("Подразделение: ") == 1
    assert (await numbers(desk)).committed == Decimal("35000.00")


async def test_overrun_is_named_to_author_and_signers(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    desk = await make_desk(stand, portal_hotel)
    author = stand["author"]
    ask = {"department_id": str(desk.kitchen), "amount": "40000", "recipient_ids": []}
    fits = (await post(author, f"{API}/preview", ask)).json()
    assert fits["over"] is False and money(Decimal(60000)) in fits["line"]
    over = (await post(author, f"{API}/preview", ask | {"amount": "130000"})).json()
    assert over["over"] is True and over["controller_id"] is None
    assert over["line"] == f"{form.OVER.format(over=money(Decimal(30000)))} {form.OVER_WARN}"

    memo_id = await drafted(author, desk, "130000", desk.signer_id, desk.boss_id)
    await _confirmed(author, memo_id, {"kind": "send"})
    turn = (await stand["signer"].get(f"{MEMOS}/{memo_id}")).text
    expected = pair.STRIP_OVER.format(department="Кухня", over=money(Decimal(30000)))
    assert expected in turn and pair.STRIP_CONSENT in turn
    # «Ваша подпись — согласие» — только тому, чья сейчас очередь.
    own = (await author.get(f"{MEMOS}/{memo_id}")).text
    assert expected in own and pair.STRIP_CONSENT not in own
    assert OVER_LIMIT in (await author.get(BUDGETS)).text

    # Лимит уже исчерпан: число — перерасход подразделения, а не вклад этой закупки.
    again = (await post(author, f"{API}/preview", ask | {"amount": "10000"})).json()
    assert again["line"].startswith(form.OVER_BEFORE.format(over=money(Decimal(40000))))


async def test_controller_mode_adds_the_controller_and_refuses_without_him(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    desk = await make_desk(stand, portal_hotel, overrun=BudgetOverrun.CONTROLLER)
    author = stand["author"]
    ask = {"department_id": str(desk.kitchen), "amount": "130000", "recipient_ids": []}
    shown = (await post(author, f"{API}/preview", ask)).json()
    assert shown["controller_id"] == str(desk.controller.user_id)
    assert "Контролёр Бюджета добавлен в получатели" in shown["line"]

    memo_id = await drafted(author, desk, "130000")
    assert "Контролёр Бюджета" in (await author.get(f"{MEMOS}/{memo_id}")).text
    assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"

    # Мест в маршруте не осталось: отказ словами, а не сбой сервера.
    crowd = fields(desk, "130000", *(uuid.uuid4() for _ in range(15)))
    full = await post(author, API, crowd)
    assert full.status_code == 422 and form.OVER_TOO_MANY.format(count=15) in full.text

    # Контролёр без этапа подписи: черновик сохраняется, отправка — отказ целиком.
    await member_fields(desk.controller.user_id, memo_stage=None)
    nobody = (await post(author, f"{API}/preview", ask)).json()
    assert nobody["controller_id"] is None and form.OVER_NOBODY in nobody["line"]
    second = await drafted(author, desk, "10")
    refused = await complete(author, second, await begin(author, second, {"kind": "send"}))
    assert refusal(refused) == (409, budgets_api.ERR_BUDGET_OVERRUN_NEEDS_CONTROLLER)
    draft = await purchase_of(desk, second)
    assert draft.state is State.DRAFT and draft.memo_number is None
    assert "Черновик" in (await author.get(f"{MEMOS}/{second}")).text


async def test_general_draft_neither_writes_nor_edits_a_purchase(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    desk = await make_desk(stand, portal_hotel)
    author, other = stand["author"], stand["signer"]
    general = {"template_key": "purchase", "title": "Закупка", "body": "Прошу закупить"}
    refused = await post(author, f"{MEMO_API}/drafts", general)
    assert refused.status_code == 422 and pair.ONLY_FORM in refused.text
    # Текст под подписями обязан совпадать с суммой закупки: общей формой его не поправить.
    memo_id = await drafted(author, desk, "40000")
    sneaky = {"title": "Закупка", "body": "Сумма: 1 ₸", "recipient_ids": [str(desk.signer_id)]}
    assert (await post(author, f"{MEMO_API}/{memo_id}/draft", sneaky)).status_code == 422
    assert "Сумма: 1 ₸" not in (await author.get(f"{MEMOS}/{memo_id}")).text

    # Шаблон: распорядителю — адрес формы, остальным — кто оформляет.
    assert f'data-href="{BUDGETS}/purchases/new"' in (await author.get(f"{MEMOS}/new")).text
    others = (await other.get(f"{MEMOS}/new")).text
    assert f'data-refuse="{pair.NOT_AN_OWNER}"' in others and "data-href" not in others
    assert (await other.get(f"{BUDGETS}/purchases/new")).status_code == 404
    assert refusal(await post(other, API, fields(desk, "10", desk.boss_id)))[0] == 404


async def test_draft_older_than_budgets_needs_a_sum(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    desk = await make_desk(stand, portal_hotel)
    author, other = stand["author"], stand["signer"]
    await configure(desk.tenant_id, enabled=False)
    ids = []
    for client, signer in ((author, desk.signer_id), (other, desk.boss_id)):
        old = {"template_key": "purchase", "title": "Полотенца", "body": "40 штук"}
        saved = await post(client, f"{MEMO_API}/drafts", old | {"recipient_ids": [str(signer)]})
        ids.append(saved.json()["id"])
    mine, foreign = ids
    await configure(desk.tenant_id)

    refused = await complete(author, mine, await begin(author, mine, {"kind": "send"}))
    assert refused.status_code == 422 and pair.ONLY_FORM in refused.text
    page = await author.get(f"{MEMOS}/{mine}/edit", follow_redirects=True)
    assert ">40 штук</textarea>" in page.text and 'value="Полотенца"' in page.text
    assert (await post(author, f"{API}/{mine}", fields(desk, "10", desk.signer_id))).is_success
    assert await _confirmed(author, mine, {"kind": "send"}) == "signing"
    # Не распорядителю старый черновик открывается свободной формой — и сохраняется ею.
    general = await other.get(f"{MEMOS}/{foreign}/edit")
    assert general.status_code == 200 and " selected>О закупке" not in general.text
    free = {"title": "Полотенца", "body": "40 штук", "recipient_ids": [str(desk.boss_id)]}
    assert (await post(other, f"{MEMO_API}/{foreign}/draft", free)).is_success


async def test_purchase_needs_a_signer(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    desk = await make_desk(stand, portal_hotel)
    author = stand["author"]
    config = desk.config.model_copy(update={"memo_acknowledgements_enabled": True})
    async with platform_session_scope() as session:
        await store_tenant_config(session, desk.tenant_id, config)
    saved = await post(author, API, fields(desk, "10"))
    assert saved.status_code == 200
    # Ни подписантов, ни ознакомления — отправить нечего ещё до бюджета.
    begun = await post(
        author, f"{MEMO_API}/{saved.json()['id']}/begin", {"intent": {"kind": "send"}}
    )
    assert begun.status_code == 422


async def test_bad_fields_write_nothing(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    desk = await make_desk(stand, portal_hotel)
    author = stand["author"]
    for change, code in (
        ({"amount": "0"}, 422),
        ({"amount": "1.234"}, 422),
        ({"details": "  "}, 422),
        ({"article_id": str(uuid.uuid4())}, 404),
        ({"department_id": str(uuid.uuid4())}, 404),
    ):
        answer = await post(author, API, fields(desk, "10", desk.signer_id) | change)
        assert answer.status_code == code, change
    with tenant_context(desk.tenant_id):
        assert await budgets_api.list_purchases(desk.owner) == []
    assert "Банные полотенца" not in (await author.get(f"{MEMOS}/mine")).text


def test_own_words_survive_the_round_trip() -> None:
    details = "Сумма: примерно\nСтатья: любая\n\nПодразделение: Кухня"
    body = form.compose_body(details, "Кухня\n№ 1", None, Decimal("1250.50"))
    assert body.endswith(
        f"Подразделение: Кухня № 1\nСтатья: Без статьи\nСумма: {money(Decimal('1250.50'))}"
    )
    assert form.own_words(body) == details
    for untouched in ("40 штук", "Подразделение: а\nСтатья: б\nСумма: в", "а\nб\nв\nг"):
        assert form.own_words(untouched) == untouched
