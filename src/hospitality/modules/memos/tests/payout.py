"""Записки о выплатах для тестов (spec 0117 §3–§5, #1894): два порядка и общая цепочка исполнения.

«Гостиница» — подаёт `author`: отдел кадров (`senior`) → заместитель (`signer_a`) → генеральный
менеджер (`boss`) → главный бухгалтер (`other_manager`). «Рестораны» — подаёт `signer_b`, шагов
пять: после заместителя ещё операционный директор (`outsider`). Исполнение одно на оба: начислил
`signer_b`, выдал и вписал ордер `outsider`. Люди выдуманы."""

from __future__ import annotations

import uuid

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.tests.conftest import STROKES, Hotel, act, configure
from hospitality.modules.memos.tests.payment import SEND, SIGN, ids
from hospitality.platform.memo_routes_config import (
    ExecutionChains,
    ExecutionDocument,
    ExecutionStep,
    MemoRoute,
    MemoRouteKind,
    MemoRouteStep,
)
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.tenancy import tenant_context

ROOMS, FNB = "payout_rooms", "payout_fnb"
ROOMS_TITLE = "Экстра-выходы, бонусы, доплаты — гостиница"
FNB_TITLE = "Экстра-выходы, бонусы, доплаты — рестораны"
BLANK = "Что: …\nКому: …\nСумма: …"
BODY = "Что: экстра-выход.\nКому: Тестов Тест.\nСумма: 12 000 ₸"
ACCRUED = memos_api.DoneIntent(step_key="accrual")
PAID = memos_api.DoneIntent(step_key="till", number="77")


def payout(
    key: str, title: str, author: StaffContext, *steps: tuple[str, StaffContext]
) -> MemoRoute:
    return MemoRoute(
        key=key,
        kind=MemoRouteKind.PAYOUT,
        title=title,
        body=BLANK,
        author_ids=ids(author),
        steps=tuple(MemoRouteStep(title=name, people_ids=ids(who)) for name, who in steps),
    )


def routes(hotel: Hotel) -> tuple[MemoRoute, ...]:
    head = (("Отдел кадров", hotel.senior), ("Заместитель", hotel.signer_a))
    tail = (("Генеральный менеджер", hotel.boss), ("Главный бухгалтер", hotel.other_manager))
    director = ("Операционный директор", hotel.outsider)
    return (
        payout(ROOMS, ROOMS_TITLE, hotel.author, *head, *tail),
        payout(FNB, FNB_TITLE, hotel.signer_b, *head, director, *tail),
    )


def signers(hotel: Hotel, key: str = ROOMS) -> list[StaffContext]:
    """Кто подписывает, по очереди."""
    director = [hotel.outsider] if key == FNB else []
    return [hotel.senior, hotel.signer_a, *director, hotel.boss, hotel.other_manager]


def payroll(hotel: Hotel) -> tuple[ExecutionStep, ...]:
    return (
        ExecutionStep(key="accrual", title="Бухгалтер расчётов", people_ids=ids(hotel.signer_b)),
        ExecutionStep(
            key="till",
            title="Касса",
            people_ids=ids(hotel.outsider),
            document=ExecutionDocument.CASH_ORDER,
        ),
    )


async def set_up(hotel: Hotel, **fields: object) -> None:
    """Флаг, порядки и цепочка; `fields` меняют отдельные поля конфига. Образцы — у всех."""
    await configure(
        hotel.tenant_id,
        **{
            "memo_payout_routes_enabled": True,
            "memo_routes": routes(hotel),
            "memo_execution_chains": ExecutionChains(payroll=payroll(hotel)),
            **fields,
        },
    )
    with tenant_context(hotel.tenant_id):
        for staff in (hotel.senior, hotel.other_manager, hotel.outsider):
            if await memos_api.current_signature_sample(staff) is None:
                await memos_api.set_signature_sample(staff, STROKES)


def draft(key: str | None = ROOMS, **changes: object) -> memos_api.MemoDraftInput:
    return memos_api.MemoDraftInput.model_validate(
        {"template_key": key, "title": "Тестову 12 000", "body": BODY, **changes}
    )


async def drafted(
    hotel: Hotel, key: str = ROOMS, author: StaffContext | None = None, **changes: object
) -> uuid.UUID:
    with tenant_context(hotel.tenant_id):
        return await memos_api.create_draft(author or hotel.author, draft(key, **changes))


async def sent(hotel: Hotel, key: str = ROOMS, author: StaffContext | None = None) -> uuid.UUID:
    author = author or hotel.author
    memo_id = await drafted(hotel, key, author)
    assert await act(hotel, author, memo_id, SEND) is memos_api.MemoStatus.SIGNING
    return memo_id


async def approved(hotel: Hotel, key: str = ROOMS, author: StaffContext | None = None) -> uuid.UUID:
    memo_id = await sent(hotel, key, author)
    for staff in signers(hotel, key):
        status = await act(hotel, staff, memo_id, SIGN)
    assert status is memos_api.MemoStatus.APPROVED
    return memo_id
