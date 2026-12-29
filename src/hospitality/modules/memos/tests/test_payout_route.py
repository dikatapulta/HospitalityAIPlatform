"""Записка о выплате (spec 0117 §4–§5, §9, §11; #1894): порядок службы от черновика до «Исполнено»,
кто её видит, запреты сведений о заработке — и прежние записки, которых всё это не касается."""

from __future__ import annotations

import json
import uuid

import pytest
from pydantic import ValidationError

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.access import signature_rows
from hospitality.modules.memos.codec import content_parts, memo_form, open_memo, seal_memo
from hospitality.modules.memos.execution_schemas import MemoForm
from hospitality.modules.memos.models import Memo
from hospitality.modules.memos.route import route_of
from hospitality.modules.memos.tests import payment
from hospitality.modules.memos.tests.conftest import Hotel, act, make_hotel, stage_of
from hospitality.modules.memos.tests.payment import (
    SEND,
    SIGN,
    card,
    execution,
    ids,
    mark,
    refusal,
    waiting_ids,
)
from hospitality.modules.memos.tests.payout import (
    ACCRUED,
    BODY,
    FNB,
    FNB_TITLE,
    PAID,
    ROOMS,
    ROOMS_TITLE,
    approved,
    draft,
    drafted,
    payout,
    payroll,
    routes,
    sent,
    set_up,
    signers,
)
from hospitality.platform.memo_routes_config import ExecutionChains, MemoRouteKind
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_confirm import ProofStatus
from hospitality.platform.staff_team import deactivate_member
from hospitality.shared.db import session_scope
from hospitality.shared.errors import VALIDATION_ERROR_CODE
from hospitality.shared.tenancy import tenant_context
from tests.passkey_authenticator import staff_member

NOT_FOUND = memos_api.ERR_MEMO_NOT_FOUND


@pytest.mark.parametrize(("key", "title"), [(ROOMS, ROOMS_TITLE), (FNB, FNB_TITLE)])
async def test_from_draft_to_done(hotel: Hotel, key: str, title: str) -> None:
    """Два порядка с разным числом шагов: подписывают по очереди, первым — отдел кадров, потом
    начисление и касса с номером ордера."""
    await set_up(hotel)
    author = hotel.author if key == ROOMS else hotel.signer_b
    memo_id = await sent(hotel, key, author)
    queue = signers(hotel, key)
    assert queue[0] == hotel.senior and len(queue) == (4 if key == ROOMS else 5)
    for place, staff in enumerate(queue):
        for other in queue:
            waits = memo_id in await waiting_ids(hotel, other)
            assert waits is (other == staff), (place, other.display_name)
        await act(hotel, staff, memo_id, SIGN)

    shown = await card(hotel, author, memo_id)
    assert (shown.status, shown.title, shown.payout) == (
        memos_api.MemoStatus.APPROVED,
        title,
        True,
    )
    assert shown.payment_method is None and not shown.monetary
    names = [step.title for route in routes(hotel) if route.key == key for step in route.steps]
    assert list(shown.route_titles.values()) == names
    assert memo_id in await waiting_ids(hotel, hotel.signer_b)
    assert memo_id not in await waiting_ids(hotel, hotel.outsider)
    await mark(hotel, hotel.signer_b, memo_id, ACCRUED)
    assert memo_id in await waiting_ids(hotel, hotel.outsider)
    outcome = await mark(hotel, hotel.outsider, memo_id, PAID)
    assert outcome.state is memos_api.ExecutionState.DONE
    done = await execution(hotel, memo_id, author)
    assert [(step.title, step.number) for step in done.steps] == [
        ("Бухгалтер расчётов", None),
        ("Касса", "77"),
    ]
    statuses = {row.proof_status for row in (await card(hotel, author, memo_id)).signatures}
    assert statuses == {ProofStatus.PASSWORD_ONLY}


async def _sees(hotel: Hotel, staff: StaffContext, memo_id: uuid.UUID) -> bool:
    """Одно и то же во «Всех» и на карточке."""
    with tenant_context(hotel.tenant_id):
        listed = await memos_api.list_memos(staff, memos_api.MemoBox.ALL)
    shown = memo_id in {row.id for row in listed}
    if not shown:
        assert await refusal(hotel, memos_api.get_memo(staff, memo_id)) == (NOT_FOUND, "")
    else:
        await card(hotel, staff, memo_id)
    return shown


async def test_only_people_of_the_route_see_it(hotel: Hotel) -> None:
    """Подписант — с прихода на его шаг, бухгалтерия — на своём шаге и после своей отметки.
    Посторонний, менеджер без роли в порядке, автор другого порядка и чужой отель — никогда."""
    await set_up(hotel)
    strangers = [
        (await staff_member(hotel.tenant_id, hotel.slug, role=role)).context
        for role in (StaffRole.STAFF, StaffRole.MANAGER)
    ]
    memo_id = await sent(hotel)
    for place, staff in enumerate(signers(hotel)):
        for later, other in enumerate(signers(hotel)):
            assert await _sees(hotel, other, memo_id) is (later <= place)
        for outside in (*strangers, hotel.signer_b, hotel.outsider):
            assert not await _sees(hotel, outside, memo_id)
        await act(hotel, staff, memo_id, SIGN)
    assert await _sees(hotel, hotel.signer_b, memo_id)
    assert not await _sees(hotel, hotel.outsider, memo_id)
    await mark(hotel, hotel.signer_b, memo_id, ACCRUED)
    await mark(hotel, hotel.outsider, memo_id, PAID)
    for staff in (hotel.author, *signers(hotel), hotel.signer_b, hotel.outsider):
        assert await _sees(hotel, staff, memo_id)
    for outside in strangers:
        assert not await _sees(hotel, outside, memo_id)
    foreign = await make_hotel("hotel-memos-other")
    assert await refusal(foreign, memos_api.get_memo(foreign.boss, memo_id)) == (NOT_FOUND, "")
    with tenant_context(foreign.tenant_id):
        assert await memos_api.list_memos(foreign.boss, memos_api.MemoBox.ALL) == []


async def test_title_comes_from_the_route(hotel: Hotel) -> None:
    """Что написал автор заголовком, в списках не появится; менеджер переименовал порядок, пока
    черновик лежал, — уходит нынешнее название."""
    await set_up(hotel)
    memo_id = await drafted(hotel)
    assert (await card(hotel, hotel.author, memo_id)).title == ROOMS_TITLE
    renamed = [route.model_copy(update={"title": "Доплаты"}) for route in routes(hotel)]
    await set_up(hotel, memo_routes=tuple(renamed))
    await act(hotel, hotel.author, memo_id, SEND, device=hotel.author_device)
    shown = await card(hotel, hotel.senior, memo_id)
    assert shown.title == "Доплаты" and shown.content_intact
    assert shown.signatures[0].proof_status is ProofStatus.VERIFIED


async def test_signed_content_names_the_route_not_a_method(hotel: Hotel) -> None:
    await set_up(hotel)
    memo_id = await sent(hotel)
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            memo = await session.get_one(Memo, memo_id)
            parts = content_parts(memo, route_of(await signature_rows(session, memo_id)))
    assert parts[1:3] == [ROOMS, ROOMS_TITLE]
    assert parts[-6:] == [
        "route:11:Отдел кадров",
        "route:12:Заместитель",
        "route:13:Генеральный менеджер",
        "route:14:Главный бухгалтер",
        "execute:1:accrual::Бухгалтер расчётов",
        "execute:2:till:cash_order:Касса",
    ]


async def test_draft_belongs_to_the_authors_of_the_route(hotel: Hotel) -> None:
    """Чужой порядок, снятый флаг, нет цепочки — неизвестный шаблон, как опечатка в ключе."""
    unknown = (VALIDATION_ERROR_CODE, "unknown_template")
    await set_up(hotel)
    for staff, key in ((hotel.author, FNB), (hotel.boss, ROOMS), (hotel.signer_b, ROOMS)):
        assert await refusal(hotel, memos_api.create_draft(staff, draft(key))) == unknown
    for switched in (
        {"memo_payout_routes_enabled": False},
        {"memo_execution_chains": ExecutionChains()},
    ):
        await set_up(hotel, **switched)
        assert await refusal(hotel, memos_api.create_draft(hotel.author, draft())) == unknown


@pytest.mark.parametrize(
    ("field", "reason"),
    [
        ("recipient_ids", "route_by_template"),
        ("ack_user_ids", "not_for_payout"),
        ("ack_service_keys", "not_for_payout"),
        ("monetary", "not_for_payout"),
        ("payment_method", "not_for_payout"),
        ("deposit", "not_for_payout"),
    ],
)
async def test_payout_has_no_choices_of_an_ordinary_memo(
    hotel: Hotel, field: str, reason: str
) -> None:
    """Получателей задаёт порядок; «На ознакомление» — отказ и при включённом у отеля флаге."""
    await set_up(hotel, memo_acknowledgements_enabled=True)
    values: dict[str, object] = {
        "recipient_ids": ids(hotel.boss),
        "ack_user_ids": ids(hotel.signer_b),
        "ack_service_keys": ("housekeeping",),
        "monetary": True,
        "payment_method": "cash",
        "deposit": {"event_date": "2027-01-10", "cancel_date": "2027-01-02", "prepayment": "1"},
    }
    call = memos_api.create_draft(hotel.author, draft(ROOMS, **{field: values[field]}))
    assert await refusal(hotel, call) == (VALIDATION_ERROR_CODE, reason)


async def test_required_stages_do_not_join_the_route(hotel: Hotel) -> None:
    """Обязательный этап подписи стоит в каждой обычной записке, а выплату видят только люди
    порядка: иначе её прочёл бы тот, кого в нём нет, — и у записки «на основе» тоже."""
    await set_up(hotel)
    await stage_of(hotel, hotel.signer_b, 5, required=True)
    memo_id = await sent(hotel)
    everyone = {hotel.author.user_id, *(staff.user_id for staff in signers(hotel))}
    assert {row.user_id for row in (await card(hotel, hotel.author, memo_id)).signatures} == (
        everyone
    )
    returned = memos_api.ReturnIntent(comment="Нет дат")
    await act(hotel, hotel.senior, memo_id, returned)
    with tenant_context(hotel.tenant_id):
        copy = await memos_api.create_based_on(hotel.author, memo_id)
    shown = await card(hotel, hotel.author, copy.id)
    assert (shown.payout, shown.title, shown.body) == (True, ROOMS_TITLE, BODY)
    assert shown.recipient_ids == []
    await act(hotel, hotel.author, copy.id, SEND)
    assert {row.user_id for row in (await card(hotel, hotel.author, copy.id)).signatures} == (
        everyone
    )


async def test_author_on_a_step_and_alone(hotel: Hotel) -> None:
    """Автор на первом, среднем и последнем шаге выпадает; кроме него никого — отказ."""
    author = hotel.author
    people = [("Первый", hotel.senior), ("Второй", hotel.boss), ("Третий", hotel.other_manager)]
    for place in range(3):
        steps = [*people]
        steps[place] = (steps[place][0], author)
        await set_up(hotel, memo_routes=(payout(ROOMS, ROOMS_TITLE, author, *steps),))
        shown = await card(hotel, author, await sent(hotel))
        assert list(shown.route_titles) == [n for n in (11, 12, 13) if n != 11 + place]
    alone = payout(ROOMS, ROOMS_TITLE, author, ("Один", author))
    await set_up(hotel, memo_routes=(alone,))
    memo_id = await drafted(hotel)
    refused = await refusal(hotel, memos_api.begin_action(author, memo_id, SEND))
    assert refused == (VALIDATION_ERROR_CODE, "author_only")


async def test_sending_needs_the_route_as_it_is_now(hotel: Hotel) -> None:
    """Порядок убрали, автора из него вывели, флаг сняли или подписант ушёл — черновик не уходит."""
    await set_up(hotel)
    memo_id = await drafted(hotel)
    [rooms, fnb] = routes(hotel)
    without_author = rooms.model_copy(update={"author_ids": ids(hotel.signer_b)})
    gone = (VALIDATION_ERROR_CODE, "route_not_configured")
    for fields in (
        {"memo_routes": (fnb,)},
        {"memo_routes": (without_author, fnb)},
        {"memo_payout_routes_enabled": False},
    ):
        await set_up(hotel, **fields)
        call = memos_api.begin_action(hotel.author, memo_id, SEND)
        assert await refusal(hotel, call) == gone
    await set_up(hotel)
    await deactivate_member(hotel.senior.user_id, hotel.tenant_id, actor_user_id=hotel.boss.user_id)
    call = memos_api.begin_action(hotel.author, memo_id, SEND)
    assert await refusal(hotel, call) == (VALIDATION_ERROR_CODE, "not_a_member")


async def test_card_numbers_are_masked(hotel: Hotel) -> None:
    """Выплату просят «на карту»: номер карты в базу не ложится (NG-3)."""
    await set_up(hotel)
    memo_id = await drafted(hotel, body="Сумма: 12 000 ₸ на карту 4111 1111 1111 1111")
    body = (await card(hotel, hotel.author, memo_id)).body
    assert "4111 1111" not in body and body.startswith("Сумма: 12 000 ₸ на карту")


async def test_payroll_is_taken_off_before_the_money(hotel: Hotel) -> None:
    """Начислено, но не выдано — снять ещё можно; номер спрашивают только у кассы."""
    await set_up(hotel)
    memo_id = await approved(hotel)
    numbered = memos_api.DoneIntent(step_key="accrual", number="5")
    call = memos_api.begin_execution(hotel.signer_b, memo_id, numbered)
    assert await refusal(hotel, call) == (VALIDATION_ERROR_CODE, "number_not_expected")
    await mark(hotel, hotel.signer_b, memo_id, ACCRUED)
    cancel = memos_api.CancelIntent(step_key="till", reason="Начислят со следующей зарплатой")
    outcome = await mark(hotel, hotel.outsider, memo_id, cancel)
    assert outcome.state is memos_api.ExecutionState.CANCELLED


async def test_removed_route_leaves_a_sent_memo_alone(hotel: Hotel) -> None:
    """Порядок убрали, пока записка на подписи: идёт дальше по снимку, исполнение — по цепочке."""
    await set_up(hotel)
    memo_id = await sent(hotel)
    await set_up(hotel, memo_routes=(), memo_payout_routes_enabled=False)
    for staff in signers(hotel):
        await act(hotel, staff, memo_id, SIGN)
    await mark(hotel, hotel.signer_b, memo_id, ACCRUED)
    shown = await card(hotel, hotel.author, memo_id)
    assert shown.content_intact and shown.payout and shown.title == ROOMS_TITLE


async def test_payment_memo_goes_beside_payouts(hotel: Hotel) -> None:
    """Обе функции вместе: денежная записка идёт своим порядком и своей цепочкой."""
    await payment.set_up(
        hotel,
        memo_payout_routes_enabled=True,
        memo_routes=(payment.route((payment.CHIEF, (hotel.boss,))), *routes(hotel)),
        memo_execution_chains=payment.chains(hotel).model_copy(update={"payroll": payroll(hotel)}),
    )
    memo_id = await payment.approved(hotel)
    steps = (await execution(hotel, memo_id)).steps
    assert [step.key for step in steps] == ["kassa", "report"]
    assert not (await card(hotel, hotel.author, memo_id)).payout


async def test_memo_sent_before_payouts_keeps_its_proofs(hotel: Hotel) -> None:
    """Форма, записанная до выплат, вида порядка не несёт: содержимое прежнее, подписи сходятся."""
    await payment.set_up(hotel)
    memo_id = await payment.approved(hotel)
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            memo = await session.get_one(Memo, memo_id)
            assert memo.form_ciphertext is not None
            stored = json.loads(open_memo(memo, "form_ciphertext", memo.form_ciphertext))
            assert stored.pop("kind") == "payment"
            memo.form_ciphertext = seal_memo(memo, "form_ciphertext", json.dumps(stored))
        async with session_scope() as session:
            form = memo_form(await session.get_one(Memo, memo_id))
    assert form is not None and form.kind is MemoRouteKind.PAYMENT
    shown = await card(hotel, hotel.author, memo_id)
    assert shown.content_intact and shown.execution is not None
    proofs = {row.proof_status for row in shown.signatures}
    assert proofs == {ProofStatus.VERIFIED, ProofStatus.PASSWORD_ONLY}


def test_method_belongs_to_the_payment_memo_only() -> None:
    for wrong in ({"kind": "payout", "method": "cash"}, {"kind": "payment"}, {}):
        with pytest.raises(ValidationError):
            MemoForm.model_validate(wrong)
    assert MemoForm(kind=MemoRouteKind.PAYOUT).parts() == []
