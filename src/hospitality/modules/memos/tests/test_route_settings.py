"""Настройка порядка денежной записки (spec 0117 §3, §11; #1883): схема, «себя поставить нельзя»,
шаг, которого ждут записки, и гонка с отправкой."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.tests.conftest import Hotel, act
from hospitality.modules.memos.tests.payment import (
    CHIEF,
    INVOICE,
    SEND,
    approved,
    chains,
    drafted,
    execution,
    ids,
    mark,
    money_draft,
    refusal,
    route,
    sent,
    set_up,
)
from hospitality.platform.config import TenantConfig, hold_tenant_config, load_tenant_config
from hospitality.platform.memo_routes_config import (
    MAX_ROUTE_PEOPLE,
    ExecutionChains,
    ExecutionDocument,
    MemoRoute,
    MemoRouteKind,
    MemoRouteStep,
)
from hospitality.platform.models import StaffAction, StaffActionLog
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_team import deactivate_member
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.tenancy import tenant_context

ORDER, PAYMENT = ExecutionDocument.CASH_ORDER, ExecutionDocument.PAYMENT_ORDER


async def _config(hotel: Hotel) -> TenantConfig:
    async with platform_session_scope() as session:
        return await load_tenant_config(session, hotel.tenant_id)


def _settings(
    hotel: Hotel,
    *,
    chief: tuple[StaffContext, ...] | None = None,
    cashiers: tuple[StaffContext, ...] | None = None,
    keys: bool = True,
    report: bool = True,
) -> memos_api.PaymentRouteInput:
    """Карточка менеджера; `keys` — шаги исполнения прежние, `report` — есть ли авансовый отчёт."""
    current = chains(hotel, cashiers=cashiers)
    steps = [
        memos_api.ExecutionStepInput(
            key=step.key if keys else None,
            title=step.title,
            people_ids=step.people_ids,
            document=step.document,
        )
        for step in current.steps()
    ]
    return memos_api.PaymentRouteInput(
        steps=(MemoRouteStep(title=CHIEF, people_ids=ids(*(chief or (hotel.boss,)))),),
        cash=tuple(steps[: 2 if report else 1]),
        invoice=tuple(steps[2:]),
    )


async def _save(
    hotel: Hotel, staff: StaffContext, settings: memos_api.PaymentRouteInput
) -> ExecutionChains:
    with tenant_context(hotel.tenant_id):
        return await memos_api.save_payment_route(staff, settings)


def test_schema_refuses_what_the_code_does_not_know(hotel_free_ids: list[uuid.UUID]) -> None:
    """Человек на двух шагах подписи, людей больше предела, документ не у одного шага, повтор ключа,
    два порядка денежной записки, ключ шаблона — не сохранить; условия «если сумма» — тоже."""
    one, *many = hotel_free_ids

    def steps(*people: list[uuid.UUID]) -> dict[str, Any]:
        rows = [{"title": f"Шаг {n}", "people_ids": who} for n, who in enumerate(people)]
        return {"key": "payment", "kind": "payment", "steps": rows}

    def step(key: str, document: str | None = None, **extra: object) -> dict[str, Any]:
        return {"key": key, "title": "Касса", "people_ids": [one], "document": document, **extra}

    full = [many[at : at + 5] for at in range(0, MAX_ROUTE_PEOPLE, 5)]
    assert MemoRoute.model_validate(steps(*full)).kind is MemoRouteKind.PAYMENT
    for bad in (steps([one], [one]), steps(*full, [one]), steps([]), steps()):
        with pytest.raises(ValidationError):
            MemoRoute.model_validate(bad)
    for cash in (
        [step("a")],
        [step("a", "cash_order"), step("b", "cash_order")],
        [step("a", "cash_order"), step("a")],
        [step("a", "cheque")],
        [step("a", "cash_order", when="amount > 100000")],
    ):
        with pytest.raises(ValidationError):
            ExecutionChains.model_validate({"cash": cash})
    with pytest.raises(ValidationError):  # один ключ в двух цепочках
        ExecutionChains.model_validate(
            {"cash": [step("a", "cash_order")], "invoice": [step("a", "payment_order")]}
        )
    base: dict[str, Any] = {
        "profile": {"city": "Almaty", "country_code": "KZ"},
        "timezone": "Asia/Almaty",
        "default_language": "ru",
    }
    good = steps([one])
    assert TenantConfig.model_validate({**base, "memo_routes": [good]}).memo_routes
    for routes in ([good, {**good, "key": "other"}], [{**good, "key": "malfunction"}]):
        with pytest.raises(ValidationError):
            TenantConfig.model_validate({**base, "memo_routes": routes})


@pytest.fixture
def hotel_free_ids() -> list[uuid.UUID]:
    return [uuid.uuid4() for _ in range(MAX_ROUTE_PEOPLE + 1)]


async def test_manager_saves_the_route_and_keeps_the_keys(hotel: Hotel) -> None:
    """Первое сохранение выдаёт ключи, повторное их бережёт; строка журнала — на каждое."""
    await set_up(hotel, memo_routes=(), memo_execution_chains=ExecutionChains())
    await _save(
        hotel,
        hotel.other_manager,
        _settings(hotel, cashiers=(hotel.senior,), keys=False).model_copy(
            update={
                "invoice": (
                    memos_api.ExecutionStepInput(
                        title="Банк", people_ids=ids(hotel.senior), document=PAYMENT
                    ),
                )
            }
        ),
    )
    first = await _config(hotel)
    [saved] = first.memo_routes
    assert (saved.kind, saved.steps[0].title) == (MemoRouteKind.PAYMENT, CHIEF)
    kassa, report = first.memo_execution_chains.cash
    again = memos_api.PaymentRouteInput(
        steps=saved.steps,
        cash=(
            memos_api.ExecutionStepInput(
                key=kassa.key, title="Касса № 2", people_ids=ids(hotel.outsider), document=ORDER
            ),
            memos_api.ExecutionStepInput(title="Отчёт", people_ids=report.people_ids),
        ),
        invoice=tuple(
            memos_api.ExecutionStepInput(**step.model_dump())
            for step in first.memo_execution_chains.invoice
        ),
    )
    returned = await _save(hotel, hotel.boss, again)
    second = await _config(hotel)
    assert returned == second.memo_execution_chains  # ключи новых шагов узнаёт и экран
    assert second.memo_routes[0].key == saved.key
    assert second.memo_execution_chains.cash[0].key == kassa.key
    assert second.memo_execution_chains.cash[1].key not in (kassa.key, report.key)
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            actions = list(await session.scalars(select(StaffActionLog.action)))
    assert actions.count(StaffAction.MEMO_ROUTES_SAVED) == 2


async def test_manager_does_not_add_himself(hotel: Hotel) -> None:
    """Ни на подпись, ни в исполнители; поставленный другим правит остальное и себя не теряет."""
    await set_up(hotel, memo_execution_chains=chains(hotel, cashiers=(hotel.senior,)))
    me = hotel.other_manager  # уже стоит на «Безналичных платежах»
    refused = (VALIDATION_ERROR_CODE, "not_self")
    for own in (
        _settings(hotel, chief=(hotel.boss, me), cashiers=(hotel.senior,)),
        _settings(hotel, cashiers=(hotel.senior, me)),
    ):
        assert await refusal(hotel, memos_api.save_payment_route(me, own)) == refused
    await _save(hotel, me, _settings(hotel, cashiers=(hotel.outsider,)))
    assert (await _config(hotel)).memo_execution_chains.cash[0].people_ids == ids(hotel.outsider)
    await _save(hotel, hotel.boss, _settings(hotel, cashiers=(me,)))


async def test_manager_does_not_change_the_meaning_of_his_step(hotel: Hotel) -> None:
    """Шаг, где его поставил другой: документ и способ оплаты на нём меняет и коллег снимает тоже
    другой менеджер; название, новый коллега и соседние шаги — его правки."""
    me = hotel.other_manager
    await set_up(
        hotel, memo_execution_chains=chains(hotel, cashiers=(hotel.outsider,), report=(me,))
    )
    settings = _settings(hotel, cashiers=(hotel.outsider,))
    kassa, report = settings.cash
    report = report.model_copy(update={"people_ids": ids(me)})

    def with_steps(
        cash: tuple[memos_api.ExecutionStepInput, ...],
        invoice: tuple[memos_api.ExecutionStepInput, ...] = settings.invoice,
    ) -> memos_api.PaymentRouteInput:
        return settings.model_copy(update={"cash": cash, "invoice": invoice})

    for own in (
        with_steps(
            (
                kassa.model_copy(update={"document": None}),
                report.model_copy(update={"document": ORDER}),
            )
        ),
        with_steps((kassa,), (*settings.invoice, report)),
    ):
        refused = await refusal(hotel, memos_api.save_payment_route(me, own))
        assert refused == (VALIDATION_ERROR_CODE, "own_step")
    renamed = report.model_copy(update={"title": "Отчёт", "people_ids": ids(me, hotel.senior)})
    saved = await _save(hotel, me, with_steps((kassa, renamed)))
    assert saved.cash[1].people_ids == ids(me, hotel.senior)
    # Коллегу со своего шага не снять, пока тот работает; ушёл из отеля — снимется.
    alone = with_steps((kassa, renamed.model_copy(update={"people_ids": ids(me)})))
    refused = await refusal(hotel, memos_api.save_payment_route(me, alone))
    assert refused == (VALIDATION_ERROR_CODE, "own_step")
    await deactivate_member(hotel.senior.user_id, hotel.tenant_id, actor_user_id=hotel.boss.user_id)
    assert (await _save(hotel, me, alone)).cash[1].people_ids == ids(me)
    # Другому менеджеру — можно.
    await _save(hotel, hotel.boss, with_steps((kassa,), (*settings.invoice, report)))


async def test_only_active_people_stand_on_steps(hotel: Hotel) -> None:
    await set_up(hotel)
    await deactivate_member(hotel.senior.user_id, hotel.tenant_id, actor_user_id=hotel.boss.user_id)
    save = memos_api.save_payment_route(hotel.other_manager, _settings(hotel))
    assert await refusal(hotel, save) == (VALIDATION_ERROR_CODE, "not_a_member")


async def test_step_somebody_still_needs_is_not_removed(hotel: Hotel) -> None:
    """Авансовый отчёт ещё впереди и у записки на подписи, и у стоящей на кассе: удалить нельзя,
    названо, сколько их; шаг отмечен у всех — можно."""
    await set_up(hotel)
    signing, waiting = await sent(hotel), await approved(hotel)
    without = _settings(hotel, report=False)
    with tenant_context(hotel.tenant_id), pytest.raises(AppError) as error:
        await memos_api.save_payment_route(hotel.boss, without)
    assert error.value.details == [{"field": "report", "reason": "step_in_use", "count": 2}]
    assert len((await _config(hotel)).memo_execution_chains.cash) == 2
    with tenant_context(hotel.tenant_id):
        await memos_api.withdraw(hotel.author, signing)
    paid = memos_api.DoneIntent(step_key="kassa", number="1")
    await mark(hotel, hotel.outsider, waiting, paid)
    assert await refusal(hotel, memos_api.save_payment_route(hotel.boss, without)) == (
        VALIDATION_ERROR_CODE,
        "step_in_use",
    )
    await mark(hotel, hotel.senior, waiting, memos_api.DoneIntent(step_key="report"))
    await _save(hotel, hotel.boss, without)
    # Исполненная записка от настройки больше не зависит.
    assert (await execution(hotel, waiting)).state is memos_api.ExecutionState.DONE


async def test_memo_is_not_sent_into_a_removed_step(hotel: Hotel) -> None:
    """Шаг удалили, пока автор подтверждал отправку: снимок с исчезнувшим шагом не записывается."""
    await set_up(hotel)
    memo_id = await drafted(hotel, money_draft(hotel))
    with tenant_context(hotel.tenant_id):
        request = await memos_api.begin_action(hotel.author, memo_id, SEND)
    await _save(hotel, hotel.boss, _settings(hotel, report=False))
    answer = memos_api.PasskeyAnswer(
        challenge_id=request.challenge_id,
        credential_json=hotel.author_device.sign(request.options_json),
    )
    done = memos_api.complete_action(hotel.author, memo_id, SEND, answer)
    code, _ = await refusal(hotel, done)
    assert code in (memos_api.ERR_MEMO_WRONG_STATE, "ERR-AUTH-017")
    assert await act(hotel, hotel.author, memo_id, SEND) is memos_api.MemoStatus.SIGNING


async def test_sending_by_stale_settings_is_refused(
    hotel: Hotel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Настройку поправил другой процесс, а кэш этого ещё прежний: снимок с удалённым шагом не
    записывается — ERR-MEMO-002, черновик цел."""
    await set_up(hotel)
    memo_id = await drafted(hotel, money_draft(hotel))
    stale = await _config(hotel)
    await _save(hotel, hotel.boss, _settings(hotel, report=False))

    async def cached(_tenant_id: uuid.UUID) -> TenantConfig:
        return stale

    with monkeypatch.context() as patch:
        patch.setattr("hospitality.modules.memos.signing.hotel_config", cached)
        with pytest.raises(AppError) as error:
            await act(hotel, hotel.author, memo_id, SEND)
    assert error.value.code == memos_api.ERR_MEMO_WRONG_STATE
    with tenant_context(hotel.tenant_id):
        kept = await memos_api.get_memo(hotel.author, memo_id)
    assert kept.status is memos_api.MemoStatus.DRAFT and kept.number is None


async def test_saving_waits_for_the_sending_memo(hotel: Hotel) -> None:
    """Пока отправка держит настройку, менеджер шаг не удалит: дождётся её и увидит записку."""
    await set_up(hotel)
    without = _settings(hotel, report=False)
    async with platform_session_scope() as session:
        await hold_tenant_config(session, hotel.tenant_id)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(_save(hotel, hotel.boss, without), timeout=0.5)
    await _save(hotel, hotel.boss, without)


async def test_saving_and_sending_at_once_never_strand_a_memo(hotel: Hotel) -> None:
    """Удаление шага и отправка разом: либо записка ушла и шаг остался, либо шаг удалён, а в снимке
    записки его нет."""
    await set_up(hotel)
    drafts = [await drafted(hotel, money_draft(hotel, INVOICE)) for _ in range(1)]
    drafts += [await drafted(hotel, money_draft(hotel)) for _ in range(3)]
    results = await asyncio.gather(
        *(act(hotel, hotel.author, memo_id, SEND) for memo_id in drafts),
        _save(hotel, hotel.boss, _settings(hotel, report=False)),
        return_exceptions=True,
    )
    errors = [result for result in results if isinstance(result, BaseException)]
    assert all(isinstance(error, AppError) for error in errors), errors
    known = {step.key for step in (await _config(hotel)).memo_execution_chains.steps()}
    with tenant_context(hotel.tenant_id):
        for memo_id in drafts:
            card = await memos_api.get_memo(hotel.author, memo_id)
            if card.status is memos_api.MemoStatus.SIGNING:
                await act(hotel, hotel.signer_b, memo_id, memos_api.SignIntent())
                await act(hotel, hotel.boss, memo_id, memos_api.SignIntent())
                steps = (await execution(hotel, memo_id)).steps
                assert {step.key for step in steps} <= known


def test_route_helper_is_a_valid_route(hotel_free_ids: list[uuid.UUID]) -> None:
    """Порядок без шагов подписи схема не пропускает — «последний шаг» есть всегда."""
    with pytest.raises(ValidationError):
        route()
