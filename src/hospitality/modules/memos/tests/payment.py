"""Денежная записка с порядком для тестов (spec 0117, #1883): настройка отеля, отправка, отметки.

Порядок: этапы spec 0077 (`signer_b` — этап 2), затем шаг «Главный бухгалтер» — `boss`, у которого
есть и этап 3. «Наличные»: касса (`outsider`, `senior`) с номером ордера, потом авансовый отчёт
(`senior`). «Счёт»: бухгалтер безналичных платежей (`other_manager`)."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable

import pytest

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.tests.conftest import (
    BODY,
    IP,
    TITLE,
    Hotel,
    act,
    configure,
)
from hospitality.modules.memos.tests.test_attachments import PDF
from hospitality.platform.memo_routes_config import (
    ExecutionChains,
    ExecutionDocument,
    ExecutionStep,
    MemoRoute,
    MemoRouteKind,
    MemoRouteStep,
    PaymentMethod,
)
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context
from tests.passkey_authenticator import SoftAuthenticator
from tests.test_staff_auth import PASSWORD

CASH = PaymentMethod.CASH
INVOICE = PaymentMethod.INVOICE
SIGN = memos_api.SignIntent()
SEND = memos_api.SendIntent()
CHIEF = "Главный бухгалтер"


def ids(*people: StaffContext) -> tuple[uuid.UUID, ...]:
    return tuple(staff.user_id for staff in people)


def chains(
    hotel: Hotel,
    *,
    cashiers: tuple[StaffContext, ...] | None = None,
    report: tuple[StaffContext, ...] | None = None,
) -> ExecutionChains:
    order, payment = ExecutionDocument.CASH_ORDER, ExecutionDocument.PAYMENT_ORDER
    return ExecutionChains(
        cash=(
            ExecutionStep(
                key="kassa",
                title="Касса",
                people_ids=ids(*(cashiers or (hotel.outsider, hotel.senior))),
                document=order,
            ),
            ExecutionStep(
                key="report", title="Авансовый отчёт", people_ids=ids(*(report or (hotel.senior,)))
            ),
        ),
        invoice=(
            ExecutionStep(
                key="bank",
                title="Безналичные платежи",
                people_ids=ids(hotel.other_manager),
                document=payment,
            ),
        ),
    )


def route(*steps: tuple[str, tuple[StaffContext, ...]]) -> MemoRoute:
    return MemoRoute(
        key="payment",
        kind=MemoRouteKind.PAYMENT,
        steps=tuple(MemoRouteStep(title=title, people_ids=ids(*who)) for title, who in steps),
    )


async def set_up(hotel: Hotel, **fields: object) -> None:
    """Флаги, порядок и цепочки; `fields` меняют отдельные поля конфига."""
    await configure(
        hotel.tenant_id,
        **{
            "memo_attachments_enabled": True,
            "memo_routes_enabled": True,
            "memo_routes": (route((CHIEF, (hotel.boss,))),),
            "memo_execution_chains": chains(hotel),
            **fields,
        },
    )


def money_draft(
    hotel: Hotel,
    method: PaymentMethod | None = CASH,
    *,
    signers: tuple[StaffContext, ...] | None = None,
    acks: tuple[StaffContext, ...] = (),
) -> memos_api.MemoDraftInput:
    return memos_api.MemoDraftInput(
        title=TITLE,
        body=BODY,
        recipient_ids=ids(*((hotel.signer_b,) if signers is None else signers)),
        ack_user_ids=ids(*acks),
        monetary=True,
        payment_method=method,
    )


async def drafted(
    hotel: Hotel, draft: memos_api.MemoDraftInput, author: StaffContext | None = None
) -> uuid.UUID:
    """Черновик с вложением-основанием."""
    author = author or hotel.author
    with tenant_context(hotel.tenant_id):
        memo_id = await memos_api.create_draft(author, draft)
        await memos_api.attach_file(author, memo_id, PDF, "счёт.pdf")
    return memo_id


async def sent(
    hotel: Hotel,
    method: PaymentMethod = CASH,
    *,
    signers: tuple[StaffContext, ...] | None = None,
    acks: tuple[StaffContext, ...] = (),
) -> uuid.UUID:
    memo_id = await drafted(hotel, money_draft(hotel, method, signers=signers, acks=acks))
    await act(hotel, hotel.author, memo_id, SEND, device=hotel.author_device)
    return memo_id


async def approved(
    hotel: Hotel, method: PaymentMethod = CASH, *, acks: tuple[StaffContext, ...] = ()
) -> uuid.UUID:
    """Подписана этапом 2 и главным бухгалтером — ждёт исполнения."""
    memo_id = await sent(hotel, method, acks=acks)
    await act(hotel, hotel.signer_b, memo_id, SIGN)
    assert await act(hotel, hotel.boss, memo_id, SIGN) is memos_api.MemoStatus.APPROVED
    return memo_id


async def mark(
    hotel: Hotel,
    staff: StaffContext,
    memo_id: uuid.UUID,
    intent: memos_api.ExecutionIntent,
    *,
    device: SoftAuthenticator | None = None,
) -> memos_api.ExecutionOutcome:
    """Окно подтверждения отметки целиком: ключом, если он дан, иначе паролем."""
    with tenant_context(hotel.tenant_id):
        request = await memos_api.begin_execution(staff, memo_id, intent)
        answer: memos_api.PasskeyAnswer | memos_api.PasswordAnswer
        if device is not None:
            answer = memos_api.PasskeyAnswer(
                challenge_id=request.challenge_id, credential_json=device.sign(request.options_json)
            )
        else:
            answer = memos_api.PasswordAnswer(
                challenge_id=request.challenge_id, password=PASSWORD, client_ip=IP
            )
        return await memos_api.complete_execution(staff, memo_id, intent, answer)


async def card(hotel: Hotel, staff: StaffContext, memo_id: uuid.UUID) -> memos_api.MemoCard:
    with tenant_context(hotel.tenant_id):
        return await memos_api.get_memo(staff, memo_id)


async def execution(
    hotel: Hotel, memo_id: uuid.UUID, staff: StaffContext | None = None
) -> memos_api.ExecutionRead:
    found = (await card(hotel, staff or hotel.author, memo_id)).execution
    assert found is not None
    return found


async def waiting_ids(hotel: Hotel, staff: StaffContext) -> set[uuid.UUID]:
    with tenant_context(hotel.tenant_id):
        rows = await memos_api.list_memos(staff, memos_api.MemoBox.WAITING)
    return {row.id for row in rows}


async def refusal(hotel: Hotel, call: Awaitable[object]) -> tuple[str, str]:
    """Код отказа и его причина; без причины — пусто."""
    with tenant_context(hotel.tenant_id), pytest.raises(AppError) as error:
        await call
    details = error.value.details or [{}]
    return error.value.code, str(details[0].get("reason", ""))
