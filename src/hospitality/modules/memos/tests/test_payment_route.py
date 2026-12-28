"""Порядок денежной записки (spec 0117 §4, §11; #1883): этапы, затем шаги порядка; автор и ушедший
на шаге; подписываемое содержимое — и прежние записки, у которых новых частей нет."""

from __future__ import annotations

import uuid

import pytest

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.access import signature_rows
from hospitality.modules.memos.codec import content_parts, memo_form, seal_form, stored_content_hash
from hospitality.modules.memos.execution_schemas import MemoForm
from hospitality.modules.memos.models import Memo
from hospitality.modules.memos.route import route_of
from hospitality.modules.memos.tests.conftest import Hotel, act, approved_memo, draft, stage_of
from hospitality.modules.memos.tests.payment import (
    CASH,
    CHIEF,
    INVOICE,
    SEND,
    SIGN,
    approved,
    card,
    chains,
    drafted,
    money_draft,
    refusal,
    route,
    sent,
    set_up,
)
from hospitality.platform.staff_confirm import ProofStatus, content_sha256
from hospitality.platform.staff_team import deactivate_member
from hospitality.shared.db import session_scope
from hospitality.shared.errors import VALIDATION_ERROR_CODE
from hospitality.shared.tenancy import tenant_context

Status = memos_api.MemoStatus


async def _stages(hotel: Hotel, memo_id: uuid.UUID) -> list[tuple[int | None, uuid.UUID]]:
    shown = await card(hotel, hotel.author, memo_id)
    return [
        (row.stage, row.user_id)
        for row in shown.signatures
        if row.role is memos_api.SignatureRole.SIGNER
    ]


async def test_chief_accountant_signs_last_and_once(hotel: Hotel) -> None:
    """Главный бухгалтер выбран получателем со своим этапом 3 и обязателен — в листе он один раз,
    последним; дальше обычный ход, после его подписи — «Согласовано» и открыт первый шаг."""
    await set_up(hotel)
    await stage_of(hotel, hotel.boss, 3, required=True)
    memo_id = await sent(hotel, signers=(hotel.signer_b, hotel.boss))
    assert await _stages(hotel, memo_id) == [
        (2, hotel.signer_b.user_id),
        (11, hotel.boss.user_id),
    ]
    assert await act(hotel, hotel.signer_b, memo_id, SIGN) is Status.SIGNING
    shown = await card(hotel, hotel.boss, memo_id)
    assert shown.route_titles == {11: CHIEF} and shown.payment_method is CASH
    assert shown.execution is None
    assert await act(hotel, hotel.boss, memo_id, SIGN) is Status.APPROVED
    shown = await card(hotel, hotel.author, memo_id)
    assert shown.execution is not None and shown.execution.step_title == "Касса"
    # «Кому» — руководитель последнего этапа, а не главный бухгалтер.
    assert shown.content_intact and shown.final_recipient_ids == [hotel.signer_b.user_id]


async def test_without_stages_the_memo_is_addressed_to_the_route(hotel: Hotel) -> None:
    """Все этапы выпали на шаг порядка: адресат — кто остался, строки «Кому» без имени не бывает."""
    await set_up(hotel)
    memo_id = await sent(hotel, signers=(hotel.boss,))
    shown = await card(hotel, hotel.author, memo_id)
    assert shown.final_recipient_ids == [hotel.boss.user_id]


async def test_signed_content_carries_the_route_and_the_method(hotel: Hotel) -> None:
    await set_up(hotel)
    memo_id = await sent(hotel)
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            memo = await session.get_one(Memo, memo_id)
            parts = content_parts(memo, route_of(await signature_rows(session, memo_id)))
    assert parts[-4:] == [
        "route:11:Главный бухгалтер",
        "form:method:cash",
        "execute:1:kassa:cash_order:Касса",
        "execute:2:report::Авансовый отчёт",
    ]


@pytest.mark.parametrize("field", ["method", "title", "chain"])
async def test_substituted_form_breaks_every_signature(hotel: Hotel, field: str) -> None:
    """Способ, название шага подписи или исполнения подменены в базе — «не сходится» и ключ, и
    пароль, а карточка говорит, что содержимое не то."""
    await set_up(hotel)
    memo_id = await approved(hotel)
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            memo = await session.get_one(Memo, memo_id)
            form = memo_form(memo)
            assert form is not None
            changes: dict[str, dict[str, object]] = {
                "method": {"method": INVOICE},
                "title": {"steps": (form.steps[0].model_copy(update={"title": "Директор"}),)},
                "chain": {"chain": form.chain[:1]},
            }
            memo.form_ciphertext = seal_form(memo, form.model_copy(update=changes[field]))
    shown = await card(hotel, hotel.author, memo_id)
    assert shown.content_intact is False
    assert {row.proof_status for row in shown.signatures} == {ProofStatus.MISMATCH}


async def test_ordinary_memo_keeps_its_content(hotel: Hotel) -> None:
    """Записка без отметки «Денежная записка» и записка, отправленная до порядков, новых частей не
    несут: содержимое — прежние части, исполнения нет и после включения порядков."""
    before = await approved_memo(hotel)
    await set_up(hotel)
    with tenant_context(hotel.tenant_id):
        plain_draft = draft(hotel).model_copy(update={"template_key": None})
        plain = await memos_api.create_draft(hotel.author, plain_draft)
    await act(hotel, hotel.author, plain, SEND, device=hotel.author_device)
    for memo_id in (before, plain):
        with tenant_context(hotel.tenant_id):
            async with session_scope() as session:
                memo = await session.get_one(Memo, memo_id)
                stops = route_of(await signature_rows(session, memo_id))
                expected = [
                    *("memo", memo.template_key or ""),
                    *("Закупка полотенец", content_parts(memo, stops)[3], "", ""),
                    *(f"{stop.stage}:{stop.user_id}" for stop in stops),
                ]
                assert content_parts(memo, stops) == expected
                assert stored_content_hash(memo) == content_sha256(*expected)
        shown = await card(hotel, hotel.author, memo_id)
        assert shown.execution is None and shown.payment_method is None and shown.content_intact


async def test_method_is_required_to_send_not_to_save(hotel: Hotel) -> None:
    await set_up(hotel)
    memo_id = await drafted(hotel, money_draft(hotel, None))
    begin = memos_api.begin_action(hotel.author, memo_id, SEND)
    assert await refusal(hotel, begin) == (VALIDATION_ERROR_CODE, "method_required")
    with tenant_context(hotel.tenant_id):
        await memos_api.update_draft(hotel.author, memo_id, money_draft(hotel, INVOICE))
    assert (await card(hotel, hotel.author, memo_id)).payment_method is INVOICE
    assert await act(hotel, hotel.author, memo_id, SEND) is Status.SIGNING


async def test_method_only_for_monetary_memo_with_a_route(hotel: Hotel) -> None:
    await set_up(hotel)
    plain = money_draft(hotel).model_copy(update={"monetary": False})
    create = memos_api.create_draft(hotel.author, plain)
    assert await refusal(hotel, create) == (VALIDATION_ERROR_CODE, "not_monetary")
    for off in (
        {"memo_routes_enabled": False},
        {"memo_attachments_enabled": False},
        {"memo_routes": ()},
        {"memo_execution_chains": chains(hotel).model_copy(update={"invoice": ()})},
    ):
        await set_up(hotel, **off)
        create = memos_api.create_draft(hotel.author, money_draft(hotel))
        refused = (VALIDATION_ERROR_CODE, "route_not_configured")
        assert await refusal(hotel, create) == refused, off


async def test_route_switched_off_sends_the_draft_the_old_way(hotel: Hotel) -> None:
    """Способ выбран, а порядок у отеля сняли: записка уходит по этапам, как раньше, без способа."""
    await set_up(hotel)
    memo_id = await drafted(hotel, money_draft(hotel))
    await set_up(hotel, memo_routes_enabled=False)
    await act(hotel, hotel.author, memo_id, SEND, device=hotel.author_device)
    assert await act(hotel, hotel.signer_b, memo_id, SIGN) is Status.APPROVED
    shown = await card(hotel, hotel.author, memo_id)
    assert shown.payment_method is None and shown.execution is None and shown.content_intact


async def test_author_drops_out_of_any_step(hotel: Hotel) -> None:
    """Автор на первом, среднем и последнем шаге: его отправка — уже подпись, пустой шаг
    пропущен, номера остальных прежние."""
    for place in range(3):
        steps = [
            ("Первый", (hotel.signer_a,)),
            ("Второй", (hotel.boss,)),
            ("Третий", (hotel.senior,)),
        ]
        steps[place] = (steps[place][0], (hotel.author,))
        await set_up(hotel, memo_routes=(route(*steps),))
        memo_id = await sent(hotel, signers=())
        shown = await card(hotel, hotel.author, memo_id)
        expected = [number for number in (11, 12, 13) if number != 11 + place]
        assert [row.stage for row in shown.signatures if row.stage is not None] == expected
        assert list(shown.route_titles) == expected and shown.current_stage == expected[0]


async def test_nobody_else_to_sign_is_refused(hotel: Hotel) -> None:
    await set_up(hotel, memo_routes=(route((CHIEF, (hotel.author,))),))
    memo_id = await drafted(hotel, money_draft(hotel, signers=()))
    begin = memos_api.begin_action(hotel.author, memo_id, SEND)
    assert await refusal(hotel, begin) == (VALIDATION_ERROR_CODE, "author_only")
    # Выбранный этап — уже чужая подпись: главный бухгалтер пишет сам, подписывает этап 2.
    other = await sent(hotel)
    assert await _stages(hotel, other) == [(2, hotel.signer_b.user_id)]


async def test_departed_signer_stops_sending(hotel: Hotel) -> None:
    await set_up(hotel, memo_routes=(route((CHIEF, (hotel.senior,))),))
    memo_id = await drafted(hotel, money_draft(hotel))
    await deactivate_member(hotel.senior.user_id, hotel.tenant_id, actor_user_id=hotel.boss.user_id)
    begin = memos_api.begin_action(hotel.author, memo_id, SEND)
    assert await refusal(hotel, begin) == (VALIDATION_ERROR_CODE, "not_a_member")


async def test_changed_settings_leave_a_sent_memo_alone(hotel: Hotel) -> None:
    """Названия и шаги — снимок отправки: правка настройки записку не меняет и подписи не рвёт."""
    await set_up(hotel)
    memo_id = await approved(hotel)
    renamed = chains(hotel)
    kassa = renamed.cash[0].model_copy(update={"title": "Касса № 2"})
    await set_up(
        hotel,
        memo_routes=(route(("Финансовый директор", (hotel.senior,))),),
        memo_execution_chains=renamed.model_copy(update={"cash": (kassa, renamed.cash[1])}),
    )
    shown = await card(hotel, hotel.author, memo_id)
    assert shown.content_intact and shown.route_titles == {11: CHIEF}
    assert shown.execution is not None
    assert [step.title for step in shown.execution.steps] == ["Касса", "Авансовый отчёт"]


async def test_based_on_carries_the_method_not_the_steps(hotel: Hotel) -> None:
    """«На переделку» с шага порядка → «на основе этой»: способ и получатели этапов перенесены,
    главный бухгалтер снова берётся из порядка, а не из прежнего листа."""
    await set_up(hotel)
    memo_id = await sent(hotel)
    await act(hotel, hotel.signer_b, memo_id, SIGN)
    returned = memos_api.ReturnIntent(comment="Приложите договор.")
    assert await act(hotel, hotel.boss, memo_id, returned) is Status.RETURNED
    with tenant_context(hotel.tenant_id):
        copy_id = (await memos_api.create_based_on(hotel.author, memo_id)).id
        async with session_scope() as session:
            assert memo_form(await session.get_one(Memo, copy_id)) == MemoForm(method=CASH)
    copy = await card(hotel, hotel.author, copy_id)
    assert copy.recipient_ids == [hotel.signer_b.user_id] and copy.monetary
    assert await act(hotel, hotel.author, copy_id, SEND) is Status.SIGNING
    assert (await _stages(hotel, copy_id))[-1] == (11, hotel.boss.user_id)


async def test_budget_purchase_goes_without_execution(hotel: Hotel) -> None:
    """«О закупке» у отеля с бюджетами завершает раздел «Бюджеты» (PR 5): порядок её не трогает."""
    await set_up(hotel, budgets_enabled=True)
    purchase = money_draft(hotel, None).model_copy(update={"template_key": "purchase"})
    memo_id = await drafted(hotel, purchase)
    assert await act(hotel, hotel.author, memo_id, SEND) is Status.SIGNING
    assert await act(hotel, hotel.signer_b, memo_id, SIGN) is Status.APPROVED
    assert (await card(hotel, hotel.author, memo_id)).execution is None
