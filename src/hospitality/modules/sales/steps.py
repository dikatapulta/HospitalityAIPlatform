"""Статусы и шаги запроса (spec 0098 §4, spec 0099 §4) — правила в коде (NG-8), без базы.

Статус: `new` → `in_work` ⇄ `waiting_client` → `confirmed` → `closed`; из открытого — `lost`
(с причиной) или `transferred` (только «Передать в отдел бронирования», `grouping.py`).
Шаги — отметки, а не одна линейка: набор и порядок задаёт вид запроса; «следующий шаг» —
первая неотмеченная обязательная отметка. Ставит отметку человек (P-9); три отметки ставит и
снимает только переход версии коммерческого предложения (`QUOTE_STEPS`, spec 0106 §4), две —
подтверждённые человеком деньги (`MONEY_STEPS`, spec 0107 §4).
"""

from __future__ import annotations

import enum
from collections.abc import Collection
from typing import Final

from hospitality.modules.sales.models import InquiryKind, InquiryStatus
from hospitality.platform.sales_access import SalesDepartment


class MilestoneKey(enum.StrEnum):
    """Ключ отметки; одна отметка («договор», «расчёт закрыт») бывает у разных видов."""

    PRICE_APPROVED = "price_approved"
    OFFER_SENT = "offer_sent"
    OPERA_BLOCK = "opera_block"
    OFFER_ACCEPTED = "offer_accepted"
    CONTRACT_SIGNED = "contract_signed"
    INVOICE_ISSUED = "invoice_issued"
    PREPAYMENT_RECEIVED = "prepayment_received"
    ROOMING_FINAL = "rooming_final"
    SERVICES_NOTIFIED = "services_notified"
    ARRIVED = "arrived"
    SETTLED = "settled"
    OPERA_BOOKING = "opera_booking"
    PAYMENT_RECEIVED = "payment_received"
    HALL_VIEWING = "hall_viewing"
    HALL_HELD = "hall_held"
    HALL_CONFIRMED = "hall_confirmed"
    MENU_AGREED = "menu_agreed"
    EVENT_HELD = "event_held"


MILESTONE_LABELS: Final[dict[MilestoneKey, str]] = {
    MilestoneKey.PRICE_APPROVED: "Цена утверждена",
    MilestoneKey.OFFER_SENT: "Предложение отправлено",
    MilestoneKey.OPERA_BLOCK: "Придержка в Opera",
    MilestoneKey.OFFER_ACCEPTED: "Клиент принял предложение",
    MilestoneKey.CONTRACT_SIGNED: "Договор подписан",
    MilestoneKey.INVOICE_ISSUED: "Счёт выставлен",
    MilestoneKey.PREPAYMENT_RECEIVED: "Предоплата получена",
    MilestoneKey.ROOMING_FINAL: "Список гостей окончательный",
    MilestoneKey.SERVICES_NOTIFIED: "Передано службам",
    MilestoneKey.ARRIVED: "Заезд",
    MilestoneKey.SETTLED: "Расчёт закрыт",
    MilestoneKey.OPERA_BOOKING: "Бронь в Opera",
    MilestoneKey.PAYMENT_RECEIVED: "Оплата получена",
    MilestoneKey.HALL_VIEWING: "Показ зала",
    MilestoneKey.HALL_HELD: "Зал придержан",
    MilestoneKey.HALL_CONFIRMED: "Зал подтверждён",
    MilestoneKey.MENU_AGREED: "Меню согласовано",
    MilestoneKey.EVENT_HELD: "Мероприятие прошло",
}

STEPS_BY_KIND: Final[dict[InquiryKind, tuple[MilestoneKey, ...]]] = {
    InquiryKind.GROUP: (
        MilestoneKey.PRICE_APPROVED,
        MilestoneKey.OFFER_SENT,
        MilestoneKey.OPERA_BLOCK,
        MilestoneKey.OFFER_ACCEPTED,
        MilestoneKey.CONTRACT_SIGNED,
        MilestoneKey.INVOICE_ISSUED,
        MilestoneKey.PREPAYMENT_RECEIVED,
        MilestoneKey.ROOMING_FINAL,
        MilestoneKey.SERVICES_NOTIFIED,
        MilestoneKey.ARRIVED,
        MilestoneKey.SETTLED,
    ),
    InquiryKind.BOOKING: (
        MilestoneKey.OFFER_SENT,
        MilestoneKey.OFFER_ACCEPTED,
        MilestoneKey.OPERA_BOOKING,
        MilestoneKey.INVOICE_ISSUED,
        MilestoneKey.PAYMENT_RECEIVED,
        MilestoneKey.SETTLED,
    ),
    InquiryKind.AGREEMENT: (MilestoneKey.OFFER_SENT, MilestoneKey.CONTRACT_SIGNED),
    InquiryKind.EVENT: (
        MilestoneKey.HALL_VIEWING,
        MilestoneKey.OFFER_SENT,
        MilestoneKey.HALL_HELD,
        MilestoneKey.OFFER_ACCEPTED,
        MilestoneKey.CONTRACT_SIGNED,
        MilestoneKey.PREPAYMENT_RECEIVED,
        MilestoneKey.HALL_CONFIRMED,
        MilestoneKey.MENU_AGREED,
        MilestoneKey.SERVICES_NOTIFIED,
        MilestoneKey.EVENT_HELD,
        MilestoneKey.SETTLED,
    ),
}

# Необязательная отметка «следующим шагом» не становится (показ зала — spec 0099 §4).
OPTIONAL_STEPS: Final = frozenset({MilestoneKey.HALL_VIEWING})
# Отметки со значением: код блока, номер брони, номер счёта — ссылка на Opera и 1С (§2 п.3).
VALUE_REQUIRED: Final = frozenset(
    {MilestoneKey.OPERA_BLOCK, MilestoneKey.OPERA_BOOKING, MilestoneKey.INVOICE_ISSUED}
)
# Ставит и снимает переход версии предложения (spec 0106 §4) — рукой нельзя (002).
QUOTE_STEPS: Final = frozenset(
    {MilestoneKey.PRICE_APPROVED, MilestoneKey.OFFER_SENT, MilestoneKey.OFFER_ACCEPTED}
)

# Ставит программа, когда подтверждённые деньги закрывают вехи (spec 0107 §4, spec 0098 §4):
# «Предоплата получена» — все вехи предоплаты, «Оплата получена» — все вехи к получению.
# Рукой нельзя (002). «Зал подтверждён» ставит человек, но только при закрытой предоплате.
MONEY_STEPS: Final = frozenset({MilestoneKey.PREPAYMENT_RECEIVED, MilestoneKey.PAYMENT_RECEIVED})
NEEDS_PREPAYMENT: Final = frozenset({MilestoneKey.HALL_CONFIRMED})

# Какие виды ведёт отдел: номера — группы, брони, условия; залы — мероприятия и условия.
KINDS_BY_DEPARTMENT: Final[dict[SalesDepartment, frozenset[InquiryKind]]] = {
    SalesDepartment.ROOMS: frozenset(
        {InquiryKind.GROUP, InquiryKind.BOOKING, InquiryKind.AGREEMENT}
    ),
    SalesDepartment.EVENTS: frozenset({InquiryKind.EVENT, InquiryKind.AGREEMENT}),
}

STATUS_TRANSITIONS: Final[dict[InquiryStatus, frozenset[InquiryStatus]]] = {
    InquiryStatus.NEW: frozenset({InquiryStatus.IN_WORK, InquiryStatus.LOST}),
    InquiryStatus.IN_WORK: frozenset(
        {InquiryStatus.WAITING_CLIENT, InquiryStatus.CONFIRMED, InquiryStatus.LOST}
    ),
    InquiryStatus.WAITING_CLIENT: frozenset(
        {InquiryStatus.IN_WORK, InquiryStatus.CONFIRMED, InquiryStatus.LOST}
    ),
    InquiryStatus.CONFIRMED: frozenset({InquiryStatus.CLOSED, InquiryStatus.LOST}),
    InquiryStatus.CLOSED: frozenset(),
    InquiryStatus.LOST: frozenset(),
    InquiryStatus.TRANSFERRED: frozenset(),
}

FINAL_STATUSES: Final = frozenset(
    {InquiryStatus.CLOSED, InquiryStatus.LOST, InquiryStatus.TRANSFERRED}
)
# Передать в бронирование можно, пока о запросе не договорились (§4).
TRANSFERABLE_STATUSES: Final = frozenset(
    {InquiryStatus.NEW, InquiryStatus.IN_WORK, InquiryStatus.WAITING_CLIENT}
)


def is_open(status: InquiryStatus) -> bool:
    return status not in FINAL_STATUSES


def can_transition(current: InquiryStatus, wanted: InquiryStatus) -> bool:
    return wanted in STATUS_TRANSITIONS[current]


def next_step(kind: InquiryKind, marked: Collection[str]) -> MilestoneKey | None:
    """Первая неотмеченная обязательная отметка вида; все отмечены — None."""
    return next(
        (key for key in STEPS_BY_KIND[kind] if key not in marked and key not in OPTIONAL_STEPS),
        None,
    )
