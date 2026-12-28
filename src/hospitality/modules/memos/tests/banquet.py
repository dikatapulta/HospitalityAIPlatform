"""Банкет для тестов (spec 0117 §6, #1897): три порядка, цепочки, стандарты и мероприятие.

Ведёт банкеты `author`, стандарт утверждает `boss`. Официанты и посудомойщицы: `signer_a` → `boss`
→ `other_manager`; повара: `senior` → `boss` → `other_manager`; снабжение: `signer_b` → `boss` →
`other_manager`. Официантам и поварам платят выплатой (`signer_b` начислил, `outsider` выдал),
снабжению — наличными (`outsider`, затем отчёт `senior`) или по счёту (`other_manager`).
Люди, нормы, ставки и доли выдуманы."""

from __future__ import annotations

import uuid
from datetime import date, time
from decimal import Decimal

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.tests import payment
from hospitality.modules.memos.tests.conftest import IP, STROKES, Hotel, act, configure
from hospitality.modules.memos.tests.payment import SEND, SIGN, ids
from hospitality.modules.memos.tests.payout import payroll
from hospitality.platform.config import TenantConfig, load_tenant_config
from hospitality.platform.memo_routes_config import (
    MemoBanquetSettings,
    MemoRoute,
    MemoRouteKind,
    MemoRouteStep,
    PaymentMethod,
)
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import platform_session_scope
from hospitality.shared.tenancy import tenant_context
from tests.passkey_authenticator import SoftAuthenticator
from tests.test_staff_auth import PASSWORD

SERVICE = MemoRouteKind.BANQUET_SERVICE
KITCHEN = MemoRouteKind.BANQUET_KITCHEN
SUPPLY = MemoRouteKind.BANQUET_SUPPLY
EVENT = "Юбилей компании"
DAY = date(2027, 2, 14)
KEYS = {SERVICE: "banquet_people", KITCHEN: "banquet_cooks", SUPPLY: "banquet_goods"}
TITLES = {
    SERVICE: "Банкет: официанты и посудомойщицы",
    KITCHEN: "Банкет: повара",
    SUPPLY: "Банкет: снабжение",
}


def norm(guests: int, rate: str) -> memos_api.StaffNorm:
    return memos_api.StaffNorm(guests_per_person=guests, rate=Decimal(rate))


SERVICE_RULES = memos_api.ServiceRules(waiters=norm(10, "12000"), dishwashers=norm(50, "9000.50"))
KITCHEN_RULES = memos_api.KitchenRules(cooks=norm(40, "20000"))
SUPPLY_RULES = memos_api.SupplyRules(percent=Decimal("12.5"))
RULES: tuple[memos_api.BanquetRules, ...] = (SERVICE_RULES, KITCHEN_RULES, SUPPLY_RULES)


def first_signer(hotel: Hotel, kind: MemoRouteKind) -> StaffContext:
    return {SERVICE: hotel.signer_a, KITCHEN: hotel.senior, SUPPLY: hotel.signer_b}[kind]


def signers(hotel: Hotel, kind: MemoRouteKind) -> list[StaffContext]:
    return [first_signer(hotel, kind), hotel.boss, hotel.other_manager]


def route(hotel: Hotel, kind: MemoRouteKind, **changes: object) -> MemoRoute:
    names = ("Администратор", "Генеральный менеджер", "Главный бухгалтер")
    steps = tuple(
        MemoRouteStep(title=name, people_ids=ids(who))
        for name, who in zip(names, signers(hotel, kind), strict=True)
    )
    return MemoRoute.model_validate(
        {
            "key": KEYS[kind],
            "kind": kind,
            "title": TITLES[kind],
            "body": "Прошу согласовать.",
            "steps": steps,
            **changes,
        }
    )


def routes(hotel: Hotel) -> tuple[MemoRoute, ...]:
    return tuple(route(hotel, kind) for kind in (SERVICE, KITCHEN, SUPPLY))


async def configured(hotel: Hotel, **fields: object) -> None:
    """Флаг, порядки, цепочки и кто ведёт банкеты — без стандартов."""
    await configure(
        hotel.tenant_id,
        **{
            "memo_payout_routes_enabled": True,
            "memo_routes": routes(hotel),
            "memo_execution_chains": payment.chains(hotel, cashiers=(hotel.outsider,)).model_copy(
                update={"payroll": payroll(hotel)}
            ),
            "memo_banquets": MemoBanquetSettings(
                author_ids=ids(hotel.author), standard_approver_id=hotel.boss.user_id
            ),
            **fields,
        },
    )


async def set_up(hotel: Hotel, **fields: object) -> None:
    """Всё, чтобы завести банкет: настройка, утверждённые стандарты и образцы подписей."""
    await configured(hotel, **fields)
    with tenant_context(hotel.tenant_id):
        for staff in (hotel.senior, hotel.other_manager):
            await memos_api.set_signature_sample(staff, STROKES)
    for rules in RULES:
        await standard(hotel, rules)


async def config_of(hotel: Hotel) -> TenantConfig:
    async with platform_session_scope() as session:
        return await load_tenant_config(session, hotel.tenant_id)


async def approve(hotel: Hotel, standard_id: uuid.UUID, staff: StaffContext | None = None) -> None:
    staff = staff or hotel.boss
    with tenant_context(hotel.tenant_id):
        request = await memos_api.begin_standard_approval(staff, standard_id)
        answer = memos_api.PasswordAnswer(
            challenge_id=request.challenge_id, password=PASSWORD, client_ip=IP
        )
        await memos_api.complete_standard_approval(staff, standard_id, answer)


async def standard(
    hotel: Hotel, rules: memos_api.BanquetRules, *, approved: bool = True
) -> uuid.UUID:
    with tenant_context(hotel.tenant_id):
        standard_id = await memos_api.propose_standard(hotel.author, rules)
    if approved:
        await approve(hotel, standard_id)
    return standard_id


def event(**changes: object) -> memos_api.BanquetInput:
    return memos_api.BanquetInput.model_validate(
        {
            "title": EVENT,
            "day": DAY,
            "start": time(18, 0),
            "hall": "Большой зал",
            "guests": 101,
            "amount": Decimal("1000000.10"),
            "amount_base": "cost",
            "supply_method": PaymentMethod.CASH,
            **changes,
        }
    )


async def created(hotel: Hotel, **changes: object) -> dict[MemoRouteKind, uuid.UUID]:
    """Три черновика мероприятия по видам."""
    with tenant_context(hotel.tenant_id):
        found = await memos_api.create_banquet(hotel.author, event(**changes))
    return dict(zip((SERVICE, KITCHEN, SUPPLY), found, strict=True))


async def sent(hotel: Hotel, **changes: object) -> dict[MemoRouteKind, uuid.UUID]:
    """Все три отправлены: первая — ключом устройства, остальные — паролем."""
    memos = await created(hotel, **changes)
    for kind, memo_id in memos.items():
        device = hotel.author_device if kind is SERVICE else None
        await act(hotel, hotel.author, memo_id, SEND, device=device)
    return memos


async def sign(hotel: Hotel, kind: MemoRouteKind, memo_id: uuid.UUID) -> None:
    for staff in signers(hotel, kind):
        await act(hotel, staff, memo_id, SIGN)


async def approved(hotel: Hotel, **changes: object) -> dict[MemoRouteKind, uuid.UUID]:
    """Все три подписаны — ждут исполнения."""
    memos = await sent(hotel, **changes)
    for kind, memo_id in memos.items():
        await sign(hotel, kind, memo_id)
    return memos


def change(**changes: object) -> memos_api.ChangeBanquetIntent:
    """Те же данные, что в `event`, с правкой; по умолчанию пришло на 49 гостей больше."""
    return memos_api.ChangeBanquetIntent(event=event(**{"guests": 150, **changes}))


CANCEL = memos_api.CancelBanquetIntent(reason="Заказчик передумал")


async def begun(
    hotel: Hotel, memo_id: uuid.UUID, intent: memos_api.BanquetIntent
) -> memos_api.PasswordAnswer:
    """Окно подтверждения открыто, пароль введён — осталось отправить."""
    with tenant_context(hotel.tenant_id):
        request = await memos_api.begin_banquet_change(hotel.author, memo_id, intent)
    return memos_api.PasswordAnswer(
        challenge_id=request.challenge_id, password=PASSWORD, client_ip=IP
    )


async def close(
    hotel: Hotel,
    memo_id: uuid.UUID,
    intent: memos_api.BanquetIntent,
    *,
    device: SoftAuthenticator | None = None,
) -> memos_api.BanquetOutcome:
    """«Изменить» или «Отменить мероприятие» целиком: ключом, если он дан, иначе паролем."""
    answer: memos_api.PasskeyAnswer | memos_api.PasswordAnswer
    if device is None:
        answer = await begun(hotel, memo_id, intent)
    with tenant_context(hotel.tenant_id):
        if device is not None:
            request = await memos_api.begin_banquet_change(hotel.author, memo_id, intent)
            answer = memos_api.PasskeyAnswer(
                challenge_id=request.challenge_id, credential_json=device.sign(request.options_json)
            )
        return await memos_api.complete_banquet_change(hotel.author, memo_id, intent, answer)
