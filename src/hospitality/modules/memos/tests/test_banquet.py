"""Банкет одним вводом (spec 0117 §6, §9, §11; #1897): три черновика, каждая записка идёт своим
порядком и своей цепочкой, отказ одной не останавливает две другие, посторонний не видит ничего."""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select, update

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.access import signature_rows
from hospitality.modules.memos.banquet_models import MemoBanquet, MemoBanquetMemo
from hospitality.modules.memos.codec import content_parts, memo_form, seal_form
from hospitality.modules.memos.execution_schemas import MemoForm
from hospitality.modules.memos.models import Memo
from hospitality.modules.memos.route import route_of
from hospitality.modules.memos.tests import banquet
from hospitality.modules.memos.tests.banquet import (
    DAY,
    EVENT,
    KEYS,
    KITCHEN,
    SERVICE,
    SUPPLY,
    TITLES,
    created,
    event,
    sent,
    set_up,
    sign,
    signers,
)
from hospitality.modules.memos.tests.conftest import IP, Hotel, act, make_hotel, stage_of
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
from hospitality.modules.memos.tests.payout import ACCRUED, PAID, payroll
from hospitality.platform.memo_routes_config import (
    ExecutionChains,
    MemoBanquetSettings,
    MemoRouteKind,
)
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_confirm import ProofStatus
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import VALIDATION_ERROR_CODE
from hospitality.shared.tenancy import tenant_context
from tests.passkey_authenticator import staff_member
from tests.test_staff_auth import PASSWORD

NOT_FOUND = (memos_api.ERR_MEMO_NOT_FOUND, "")
KINDS = (SERVICE, KITCHEN, SUPPLY)
RETURN = memos_api.ReturnIntent(comment="Нет меню")
REJECT = memos_api.RejectIntent(comment="Мероприятие отменили")


async def _banquet(hotel: Hotel, staff: StaffContext, memo_id: uuid.UUID) -> memos_api.BanquetRead:
    found = (await card(hotel, staff, memo_id)).banquet
    assert found is not None
    return found


async def test_one_input_makes_three_drafts(hotel: Hotel) -> None:
    """Введено один раз: у каждой записки свои поля и расчёт, стоимость — только у снабжения."""
    await set_up(hotel)
    memos = await created(hotel)
    shown = {kind: await card(hotel, hotel.author, memo_id) for kind, memo_id in memos.items()}
    for kind, memo in shown.items():
        assert memo.status is memos_api.MemoStatus.DRAFT and memo.route_kind is kind
        assert (memo.title, memo.body) == (f"{TITLES[kind]} · 14.02.2027", "Прошу согласовать.")
        found = memo.banquet
        assert found is not None and found.problem is None and found.standard == 1
        assert found.event == memos_api.BanquetEvent(
            title=EVENT, day=DAY, start="18:00", hall="Большой зал", guests=101
        )
        assert [(item.kind, item.memo_id) for item in found.memos] == list(memos.items())
    calcs = {kind: memo.banquet.calc for kind, memo in shown.items() if memo.banquet}
    service, kitchen, supply = (calcs[kind] for kind in KINDS)
    assert service is not None and kitchen is not None and supply is not None
    assert [(line.people, line.total) for line in service.staff] == [
        (11, Decimal(132000)),
        (3, Decimal("27001.50")),
    ]
    assert service.total == Decimal("159001.50")
    assert [line.people for line in kitchen.staff] == [3]
    assert supply.supply is not None and supply.total == Decimal("125000.01")
    assert shown[SERVICE].banquet.amount is None and shown[KITCHEN].banquet.amount is None  # type: ignore[union-attr]
    assert shown[SUPPLY].payment_method == "cash" and shown[SERVICE].payment_method is None


@pytest.mark.parametrize("method", ["cash", "invoice"])
async def test_every_memo_goes_its_own_way_to_done(hotel: Hotel, method: str) -> None:
    """Подписи — своего порядка по очереди; официантов и поваров исполняют выплатой, снабжение —
    по способу. Содержимое сходится, расчёт — тот, что подписан."""
    await set_up(hotel)
    memos = await sent(hotel, supply_method=method)
    for kind, memo_id in memos.items():
        for staff in signers(hotel, kind):
            assert memo_id in await waiting_ids(hotel, staff)
            await act(hotel, staff, memo_id, SIGN)
    for kind in (SERVICE, KITCHEN):
        assert memos[kind] in await waiting_ids(hotel, hotel.signer_b)
        await mark(hotel, hotel.signer_b, memos[kind], ACCRUED)
        await mark(hotel, hotel.outsider, memos[kind], PAID)
    if method == "cash":
        kassa = memos_api.DoneIntent(step_key="kassa", number="118")
        await mark(hotel, hotel.outsider, memos[SUPPLY], kassa)
        await mark(hotel, hotel.senior, memos[SUPPLY], memos_api.DoneIntent(step_key="report"))
    else:
        bank = memos_api.DoneIntent(step_key="bank", number="7")
        await mark(hotel, hotel.other_manager, memos[SUPPLY], bank)
    for memo_id in memos.values():
        done = await execution(hotel, memo_id)
        assert done.state is memos_api.ExecutionState.DONE
        shown = await card(hotel, hotel.author, memo_id)
        assert shown.content_intact and not shown.banquet_rejected
        proofs = {row.proof_status for row in shown.signatures}
        assert proofs <= {ProofStatus.VERIFIED, ProofStatus.PASSWORD_ONLY}


async def test_signed_content_names_event_standard_and_sums(hotel: Hotel) -> None:
    await set_up(hotel)
    memos = await sent(hotel)
    parts: dict[MemoRouteKind, list[str]] = {}
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            for kind, memo_id in memos.items():
                memo = await session.get_one(Memo, memo_id)
                rows = await signature_rows(session, memo_id)
                content = content_parts(memo, route_of(rows))
                assert content[1] == KEYS[kind]
                parts[kind] = [part for part in content if part.startswith("form:")]
    common = [
        f"form:event:{EVENT}",
        "form:date:2027-02-14",
        "form:time:18:00",
        "form:hall:Большой зал",
        "form:guests:101",
    ]
    assert parts[SERVICE] == [
        *common,
        "form:staff:waiters:10:11:12000.00:132000.00",
        "form:staff:dishwashers:50:3:9000.50:27001.50",
        "form:total:159001.50",
        "form:standard:1",
    ]
    assert parts[SUPPLY] == [
        "form:method:cash",
        *common,
        "form:amount:cost:1000000.10",
        "form:supply:12.50",
        "form:total:125000.01",
        "form:standard:1",
    ]


async def test_changed_numbers_do_not_match_the_signature(hotel: Hotel) -> None:
    """Расчёт или номер версии поправили в базе — содержимое и подпись ключом не сходятся."""
    await set_up(hotel)
    memo_id = (await sent(hotel))[SERVICE]
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            memo = await session.get_one(Memo, memo_id)
            form = memo_form(memo)
        assert form is not None and form.banquet is not None
        record = form.banquet
        for wrong in (
            record.model_copy(update={"standard": 2}),
            record.model_copy(
                update={"calc": record.calc.model_copy(update={"total": Decimal(1)})}
            ),
        ):
            async with session_scope() as session:
                memo = await session.get_one(Memo, memo_id)
                memo.form_ciphertext = seal_form(memo, form.model_copy(update={"banquet": wrong}))
            shown = await memos_api.get_memo(hotel.author, memo_id)
            assert not shown.content_intact
            assert shown.signatures[0].proof_status is ProofStatus.MISMATCH


async def test_new_standard_leaves_sent_memos_alone(hotel: Hotel) -> None:
    """Предложенная версия не действует; утверждённая считает черновики и новые отправки, а
    отправленная записка остаётся с числами и номером своей."""
    await set_up(hotel)
    first, second = await created(hotel), await created(hotel)
    await act(hotel, hotel.author, first[SERVICE], SEND)
    richer = banquet.SERVICE_RULES.model_copy(update={"waiters": banquet.norm(20, "15000")})
    pending = await banquet.standard(hotel, richer, approved=False)
    before = await _banquet(hotel, hotel.author, second[SERVICE])
    assert before.standard == 1 and before.calc is not None and before.calc.staff[0].people == 11

    with tenant_context(hotel.tenant_id):  # новую версию утвердили, пока автор подтверждал
        opened = await memos_api.begin_action(hotel.author, second[SERVICE], SEND)
    await banquet.approve(hotel, pending)
    late = memos_api.PasswordAnswer(
        challenge_id=opened.challenge_id, password=PASSWORD, client_ip=IP
    )
    call = memos_api.complete_action(hotel.author, second[SERVICE], SEND, late)
    assert await refusal(hotel, call) == ("ERR-AUTH-017", "expired")

    await act(hotel, hotel.author, second[SERVICE], SEND)
    old = await _banquet(hotel, hotel.author, first[SERVICE])
    new = await _banquet(hotel, hotel.author, second[SERVICE])
    assert old.calc == before.calc and old.standard == 1
    assert new.standard == 2 and new.calc is not None and new.calc.staff[0].people == 6
    assert (await card(hotel, hotel.author, first[SERVICE])).content_intact


async def test_no_standard_no_banquet(hotel: Hotel) -> None:
    """Пока версию не утвердили, мероприятие не завести: считать не по чему."""
    await banquet.configured(hotel)
    required = (VALIDATION_ERROR_CODE, "standard_required")
    for rules in banquet.RULES:
        await banquet.standard(hotel, rules, approved=False)
    assert await refusal(hotel, memos_api.create_banquet(hotel.author, event())) == required


async def test_share_of_another_amount_needs_a_new_event(hotel: Hotel) -> None:
    """Отель решил считать долю от себестоимости: введённая стоимость для этого не годится — ни в
    форме, открытой раньше, ни в уже заведённом черновике."""
    await set_up(hotel)
    memos = await created(hotel)
    prime = memos_api.SupplyRules(percent=Decimal(30), base=memos_api.SupplyBase.PRIME_COST)
    await banquet.standard(hotel, prime)
    changed = (VALIDATION_ERROR_CODE, "base_changed")
    assert await refusal(hotel, memos_api.create_banquet(hotel.author, event())) == changed
    call = memos_api.begin_action(hotel.author, memos[SUPPLY], SEND)
    assert await refusal(hotel, call) == changed
    shown = await _banquet(hotel, hotel.author, memos[SUPPLY])
    assert (shown.problem, shown.calc) == ("base_changed", None)
    await act(hotel, hotel.author, memos[SERVICE], SEND)  # остальным это не мешает
    again = await created(hotel, amount_base="prime_cost")
    calc = (await _banquet(hotel, hotel.author, again[SUPPLY])).calc
    assert calc is not None and calc.total == Decimal("300000.03")


async def test_author_changes_only_the_text(hotel: Hotel) -> None:
    """Обычной запиской банкетную не сделать: шаблон, заголовок и ознакомление из запроса не
    берутся, номер карты в тексте закрыт."""
    await set_up(hotel, memo_acknowledgements_enabled=True)
    memo_id = (await created(hotel))[SERVICE]
    text = "Просим шесть человек с 16:00. Карта 4111 1111 1111 1111"

    def draft(**changes: object) -> memos_api.MemoDraftInput:
        return memos_api.MemoDraftInput.model_validate(
            {"template_key": None, "title": "Тестову 90 000", "body": text, **changes}
        )

    with tenant_context(hotel.tenant_id):
        await memos_api.update_draft(hotel.author, memo_id, draft())
    shown = await card(hotel, hotel.author, memo_id)
    assert shown.title == f"{TITLES[SERVICE]} · 14.02.2027" and shown.route_kind is SERVICE
    assert shown.template_key == KEYS[SERVICE] and "4111 1111" not in shown.body
    for changes, reason in (
        ({"ack_user_ids": ids(hotel.outsider)}, "not_for_payout"),
        ({"monetary": True}, "not_for_payout"),
        ({"recipient_ids": ids(hotel.boss)}, "route_by_template"),
    ):
        call = memos_api.update_draft(hotel.author, memo_id, draft(**changes))
        assert await refusal(hotel, call) == (VALIDATION_ERROR_CODE, reason)
    # Общая форма банкетную записку не заводит: без мероприятия считать нечего.
    plain = memos_api.create_draft(hotel.author, draft(template_key=KEYS[SERVICE]))
    assert await refusal(hotel, plain) == (VALIDATION_ERROR_CODE, "unknown_template")


async def test_required_stages_do_not_join(hotel: Hotel) -> None:
    await set_up(hotel)
    await stage_of(hotel, hotel.outsider, 5, required=True)
    memo_id = (await sent(hotel))[KITCHEN]
    people = {row.user_id for row in (await card(hotel, hotel.author, memo_id)).signatures}
    assert people == {hotel.author.user_id, *(who.user_id for who in signers(hotel, KITCHEN))}


async def test_refused_memo_is_named_on_the_other_two(hotel: Hotel) -> None:
    """Отказ по снабжению: две другие идут дальше, а их подписанты, автор и исполнители видят
    «По банкету отказ» — на карточке и в списке."""
    await set_up(hotel)
    memos = await sent(hotel)
    other = await sent(hotel)
    await act(hotel, hotel.signer_b, memos[SUPPLY], REJECT)
    number = (await card(hotel, hotel.author, memos[SUPPLY])).number
    assert number is not None
    await sign(hotel, SERVICE, memos[SERVICE])
    for staff, kind in (
        (hotel.author, SERVICE),
        (hotel.senior, KITCHEN),
        (hotel.signer_b, SERVICE),  # бухгалтер расчётов
        (hotel.author, SUPPLY),
    ):
        assert (await card(hotel, staff, memos[kind])).banquet_rejected == [number]
    with tenant_context(hotel.tenant_id):
        waiting = await memos_api.list_memos(hotel.signer_b, memos_api.MemoBox.WAITING)
    assert [row.banquet_rejected for row in waiting if row.id == memos[SERVICE]] == [[number]]
    await mark(hotel, hotel.signer_b, memos[SERVICE], ACCRUED)
    # Соседние записки названы только автору; у другого мероприятия отказа нет.
    assert (await _banquet(hotel, hotel.signer_b, memos[SERVICE])).memos == []
    assert (await card(hotel, hotel.author, other[SERVICE])).banquet_rejected == []


async def test_one_live_memo_on_a_place(hotel: Hotel) -> None:
    """Возвращённую и отозванную заменяет новая на том же месте с тем же мероприятием; второе
    нажатие открывает её же, и платить дважды не по чему."""
    await set_up(hotel)
    memos = await sent(hotel)
    first = memos[KITCHEN]
    await act(hotel, hotel.senior, first, RETURN)
    with tenant_context(hotel.tenant_id):
        copy = await memos_api.create_based_on(hotel.author, first)
        assert copy.draft and await memos_api.create_based_on(hotel.author, first) == copy
    shown = await card(hotel, hotel.author, copy.id)
    assert shown.route_kind is KITCHEN and shown.based_on_id == first
    assert [item.memo_id for item in (await _banquet(hotel, hotel.author, copy.id)).memos] == [
        memos[SERVICE],
        copy.id,
        memos[SUPPLY],
    ]
    # Черновик замены выбросили, потом отозвали и отправленную: место снова свободно.
    with tenant_context(hotel.tenant_id):
        await memos_api.withdraw(hotel.author, copy.id)
        third = await memos_api.create_based_on(hotel.author, copy.id)
    # Та не отправлялась: «взамен» ведёт на отправленную, которую заменяла она.
    assert (await card(hotel, hotel.author, third.id)).based_on_id == first
    await act(hotel, hotel.author, third.id, SEND)
    with tenant_context(hotel.tenant_id):
        await memos_api.withdraw(hotel.author, third.id)
        fourth = await memos_api.create_based_on(hotel.author, third.id)
    await act(hotel, hotel.author, fourth.id, SEND)
    with tenant_context(hotel.tenant_id):
        for old in (first, copy.id, third.id):
            holder = await memos_api.create_based_on(hotel.author, old)
            assert (holder.id, holder.draft) == (fourth.id, False)
    await sign(hotel, KITCHEN, fourth.id)
    assert (await card(hotel, hotel.author, fourth.id)).content_intact


async def test_ordinary_withdrawn_memo_is_still_closed(hotel: Hotel) -> None:
    """Замена отозванной — только у банкета."""
    with tenant_context(hotel.tenant_id):
        draft = memos_api.MemoDraftInput(title="О шторах", body="Текст")
        memo_id = await memos_api.create_draft(hotel.author, draft)
        await memos_api.withdraw(hotel.author, memo_id)
    call = memos_api.create_based_on(hotel.author, memo_id)
    assert await refusal(hotel, call) == (memos_api.ERR_MEMO_WRONG_STATE, "")


async def test_strangers_see_neither_memos_nor_the_event(hotel: Hotel) -> None:
    """Посторонний, менеджер без роли в порядке, подписант соседней записки и чужой отель."""
    await set_up(hotel)
    memos = await sent(hotel)
    strangers = [
        (await staff_member(hotel.tenant_id, hotel.slug, role=role)).context
        for role in (StaffRole.STAFF, StaffRole.MANAGER)
    ]
    for staff in strangers:
        with tenant_context(hotel.tenant_id):
            assert await memos_api.list_memos(staff, memos_api.MemoBox.ALL) == []
        for memo_id in memos.values():
            assert await refusal(hotel, memos_api.get_memo(staff, memo_id)) == NOT_FOUND
        for tried in (
            memos_api.create_banquet(staff, event()),
            memos_api.form_standards(staff),
            memos_api.preview_banquet(staff, memos_api.BanquetSums(guests=10)),
        ):
            assert await refusal(hotel, tried) == NOT_FOUND
    # Администратор банкетов подписывает официантов, а поваров и стоимости не видит.
    for kind in (KITCHEN, SUPPLY):
        call = memos_api.get_memo(hotel.signer_a, memos[kind])
        assert await refusal(hotel, call) == NOT_FOUND
    foreign = await make_hotel("hotel-banquet-other")
    await set_up(foreign)
    for memo_id in memos.values():
        call = memos_api.get_memo(foreign.boss, memo_id)
        assert await refusal(foreign, call) == NOT_FOUND
    with tenant_context(foreign.tenant_id):
        async with session_scope() as session:
            for table in (MemoBanquet, MemoBanquetMemo):
                assert await session.scalar(select(func.count()).select_from(table)) == 0


async def test_banquets_need_every_route_and_chain(hotel: Hotel) -> None:
    """Снят флаг, нет одного порядка или одной цепочки, автора вывели — ни завести, ни отправить."""
    await set_up(hotel)
    memo_id = (await created(hotel))[SERVICE]
    chains = {"payroll": payroll(hotel)}
    for fields in (
        {"memo_payout_routes_enabled": False},
        {"memo_routes": banquet.routes(hotel)[:2]},
        {"memo_execution_chains": ExecutionChains(**chains)},
        {"memo_banquets": MemoBanquetSettings(standard_approver_id=hotel.boss.user_id)},
    ):
        await banquet.configured(hotel, **fields)
        assert await refusal(hotel, memos_api.create_banquet(hotel.author, event())) == NOT_FOUND
        call = memos_api.begin_action(hotel.author, memo_id, SEND)
        assert await refusal(hotel, call) == (VALIDATION_ERROR_CODE, "route_not_configured")


async def test_preview_counts_what_is_filled(hotel: Hotel) -> None:
    await set_up(hotel)
    with tenant_context(hotel.tenant_id):
        sums = memos_api.BanquetSums(guests=100)
        found = await memos_api.preview_banquet(hotel.author, sums)
        both = await memos_api.preview_banquet(
            hotel.author, sums.model_copy(update={"amount": Decimal(200)})
        )
    assert set(found) == {SERVICE, KITCHEN} and found[SERVICE].staff[0].people == 10
    assert both[SUPPLY].total == Decimal(25)


async def test_event_leaves_with_its_last_memo(hotel: Hotel) -> None:
    """Срок мероприятия — срок записок: пока жива хоть одна, живёт и оно (spec 0117 §7)."""
    await set_up(hotel)
    memos = await created(hotel)
    kept = await created(hotel)
    await act(hotel, hotel.author, memos[SERVICE], SEND)
    long_ago = utc_now() - timedelta(days=200)

    async def left() -> int | None:
        async with session_scope() as session:
            return await session.scalar(select(func.count()).select_from(MemoBanquet))

    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            old = select(MemoBanquetMemo.memo_id).where(MemoBanquetMemo.memo_id.in_(memos.values()))
            await session.execute(update(Memo).where(Memo.id.in_(old)).values(updated_at=long_ago))
        drafts_before = utc_now() - timedelta(days=90)
        assert await memos_api.delete_expired_memos(drafts_before=drafts_before) == 2
        assert await left() == 2
        async with session_scope() as session:
            years = utc_now() - timedelta(days=2000)
            await session.execute(
                update(Memo).where(Memo.id == memos[SERVICE]).values(sent_at=years)
            )
        assert await memos_api.delete_expired_memos(drafts_before=drafts_before) == 1
        assert await left() == 1
    assert (await _banquet(hotel, hotel.author, kept[SERVICE])).event.title == EVENT


def test_form_of_a_banquet_is_checked() -> None:
    """Способ — у снабжения, данные мероприятия — только у банкета; пустое и дробное не введёшь."""
    for wrong in (
        {"kind": "banquet_supply"},
        {"kind": "banquet_service", "method": "cash"},
        {"kind": "banquet"},
    ):
        with pytest.raises(ValidationError):
            MemoForm.model_validate(wrong)
    for changes in (
        {"title": "Юбилей\nтелефон"},
        {"title": " "},
        {"hall": "З" * 81},
        {"guests": 0},
        {"amount": Decimal("0.001")},
        {"amount": 0},
        {"supply_method": "card"},
    ):
        with pytest.raises(ValidationError):
            event(**changes)
