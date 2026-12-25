"""Деньги «Продаж» в кабинете (spec 0107 §4–§5, #1642): строка денег и вехи в карточке
запроса, поступления с распределениями и вкладка «Деньги» отдела.

Четыре факта — четыре строки экрана: веха («Оплачено {x} из {y}»), поступление («Получена
информация об оплате»), распределение («П-{n} · Предоплата — {сумма}», «ждёт подтверждения»)
и подтверждение — кнопка «Подтвердить оплату {сумма}» открывает окно подтверждения
действия под именем (`memo_confirm.js`, как закрытие месяца табеля). Подсказка программы —
одна строка с кнопкой, а не действие. Вкладка: «Новые поступления» · «Без запроса» · «Ждут
подтверждения» · «Задолженность». Кнопки — когда модуль даст действие, последнее слово —
у модуля (006, 040–045). Надписи — запись founder-review аудита продаж 17.12.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any, Final

from fastapi import HTTPException

from hospitality.modules.sales import api as sales_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal import sales
from hospitality.staff_portal.sales_payment_links import milestone_links, refund_views, training
from hospitality.staff_portal.sales_views import (
    base_path,
    client_names,
    day,
    hotel_today,
    member_names,
    moment,
    money,
)

Permission = sales_api.SalesPermission
Kind = sales_api.PaymentKind
Queue = sales_api.MoneyQueue

SHOW_DEBTS: Final = "debts"
QUEUES: Final = (
    (Queue.NEW.value, "Новые поступления"),
    (Queue.NO_INQUIRY.value, "Без запроса"),
    (Queue.AWAITING_CONFIRMATION.value, "Ждут подтверждения"),
    (SHOW_DEBTS, "Задолженность"),
)
EMPTY: Final = {
    Queue.NEW.value: "Новых поступлений нет.",
    Queue.NO_INQUIRY.value: "Поступлений без запроса нет.",
    Queue.AWAITING_CONFIRMATION.value: "Подтверждения ничего не ждёт.",
    SHOW_DEBTS: "Просроченных долгов нет.",
}
NO_INQUIRY_HINT: Final = (
    "Чтобы отнести такие деньги к вехе, откройте запрос: поступление будет в списке "
    "«Отнести к вехе…»."
)
KIND_LABELS: Final = {
    Kind.PREPAYMENT: "Предоплата",
    Kind.BALANCE: "Остаток",
    Kind.REFUND: "Возврат",
}
SOURCE_LABELS: Final = {
    sales_api.ReceiptSource.MANUAL: "внесено рукой",
    sales_api.ReceiptSource.ACCOUNTING: "из 1С",
    sales_api.ReceiptSource.PROVIDER: "от платёжного провайдера",
}
HINT_REASONS: Final = {
    sales_api.HintReason.PAYMENT_LINK: "клиент заплатил по ссылке этой вехи",
    sales_api.HintReason.INVOICE_NUMBER: "номер счёта есть в назначении платежа",
    sales_api.HintReason.PAYER_AND_AMOUNT: "плательщик и сумма совпадают",
}
MONEY_LINE: Final = (
    "Должен {due} · Получено {received} · Отнесено {allocated} · Подтверждено {confirmed} · "
    "Долг {debt} · Переплата {over}"
)
PLAN_LINE: Final = "По предложению — {quote}, по вехам — {due}, разница {diff}"
REFUND_LINE: Final = "К возврату {due} · возвращено {done}"
PAID_OF: Final = "Оплачено {x} из {y}"
CONFIRM_BUTTON: Final = "Подтвердить оплату {sum}"
CONFIRM_TEXT: Final = (
    "Подтвердить оплату {sum}? Подтверждает человек. Программа сама деньги не подтверждает."
)
DUPLICATE: Final = "Похоже на уже учтённое поступление от {date}."
NO_PAYMENTS: Final = (
    "Вех оплаты пока нет. Добавьте предоплату или остаток по принятому предложению."
)
NO_RECEIPTS: Final = "Поступлений по запросу пока нет."
NO_PAYER: Final = "Плательщик не назван"


def _confirmer(actor: sales_api.SalesActor) -> bool:
    return any(actor.can(Permission.CONFIRM_PAYMENT, d) for d in sales_api.SalesDepartment)


def _who(user_id: uuid.UUID | None, names: dict[uuid.UUID, str]) -> str:
    return names.get(user_id, "сотрудник") if user_id is not None else "сотрудник"


def _allocation(
    item: sales_api.AllocationRead,
    names: dict[uuid.UUID, str],
    config: TenantConfig,
    *,
    can_work: bool,
) -> dict[str, Any]:
    target = f"П-{item.inquiry_number}" if item.inquiry_number is not None else "Веха"
    if item.payment_kind is not None:
        target += f" · {KIND_LABELS[item.payment_kind]}"
    confirmed = None
    if item.confirmed_at is not None:
        confirmed = (
            f"подтвердил(а) {_who(item.confirmed_by_user_id, names)}, "
            f"{moment(item.confirmed_at, config)}"
        )
    return {
        "id": str(item.id),
        "line": f"{target} — {money(item.amount)}",
        "by": f"отнёс(ла) {_who(item.allocated_by_user_id, names)}, "
        f"{moment(item.allocated_at, config)}",
        "confirmed": confirmed,
        "remove": can_work and item.confirmed_at is None,
    }


def receipt_view(
    receipt: sales_api.ReceiptRead,
    actor: sales_api.SalesActor,
    config: TenantConfig,
    names: dict[uuid.UUID, str],
    numbers: dict[uuid.UUID, int],
    *,
    base: str,
    refund: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Поступление одной карточкой — в запросе и во вкладке «Деньги»; `refund` — «Вернуть
    клиенту» у оплаты по ссылке (`sales_payment_links.refund_views`)."""
    can_work = actor.works_anywhere
    hands = can_work or _confirmer(actor)
    received = receipt.state is sales_api.ReceiptState.RECEIVED
    waiting = [a for a in receipt.allocations if a.confirmed_at is None]
    payer = ", ".join(
        part
        for part in (
            receipt.payer_name,
            f"БИН/ИИН {receipt.payer_bin_iin}" if receipt.payer_bin_iin else None,
        )
        if part
    )
    number = numbers.get(receipt.inquiry_id) if receipt.inquiry_id else None
    hint = None
    if receipt.hint is not None and can_work and received and receipt.unallocated > 0:
        amount = min(receipt.hint.amount, receipt.unallocated)
        hint = {
            "text": f"Подсказка: отнести {money(amount)} к вехе П-{receipt.hint.inquiry_number} — "
            f"{HINT_REASONS[receipt.hint.reason]}.",
            "payload": {
                "receipt_id": str(receipt.id),
                "payment_id": str(receipt.hint.payment_id),
                "amount": str(amount),
            },
        }
    total = sum((a.amount for a in waiting), Decimal(0))
    confirm = None
    if waiting and received and _confirmer(actor) and not receipt.possible_duplicates:
        confirm = {
            "ids": [str(a.id) for a in waiting],
            "label": CONFIRM_BUTTON.format(sum=money(total)),
            "text": CONFIRM_TEXT.format(sum=money(total)),
        }
    return {
        "id": str(receipt.id),
        "title": f"{day(receipt.received_on)} · {money(receipt.amount)}",
        "outgoing": receipt.direction is sales_api.ReceiptDirection.OUT,
        "source": SOURCE_LABELS[receipt.source],
        "payer": payer,
        "purpose": receipt.purpose or "",
        "state": receipt.state_label,
        "foreign_reason": receipt.foreign_reason or "",
        "closed_inquiry": sales_api.CLOSED_INQUIRY_LABEL if receipt.closed_inquiry else None,
        "inquiry": {"label": f"П-{number}", "href": f"{base}/inquiries/{receipt.inquiry_id}"}
        if number is not None
        else None,
        "unallocated": money(receipt.unallocated)
        if received and receipt.unallocated > 0 and receipt.allocations
        else None,
        "allocations": [
            _allocation(a, names, config, can_work=can_work) for a in receipt.allocations
        ],
        "hint": hint,
        "duplicates": [
            {"text": DUPLICATE.format(date=day(d.received_on)), "other": str(d.receipt_id)}
            for d in receipt.possible_duplicates
        ]
        if hands and received
        else [],
        "confirm": confirm,
        "refund": refund,
        "foreign": hands and received and receipt.inquiry_id is None and not receipt.allocations,
    }


def _payment(
    item: sales_api.PaymentRead,
    today_overdue: bool,
    links: dict[str, Any],
    *,
    can_work: bool,
    can_waive: bool,
) -> dict[str, Any]:
    waived = f"Продолжить без полной оплаты: {item.waive_reason}" if item.waived_at else None
    refund = item.kind is Kind.REFUND
    return {
        "id": str(item.id),
        "title": KIND_LABELS[item.kind],
        "paid": PAID_OF.format(x=money(item.confirmed), y=money(item.amount)),
        "due": f"срок {day(item.due_date)}",
        "overdue": today_overdue and not item.closed,
        "invoice": f"счёт № {item.invoice_number}" if item.invoice_number else "",
        "memo": f"записка № {item.memo_number}" if item.memo_number else "",
        "waived": waived,
        "closed": item.closed,
        "links": links,
        "edit": can_work and not refund,
        "waive": can_waive and not refund and not item.closed,
        "form": {
            "amount": f"{item.amount.normalize():f}",
            "due_date": item.due_date.isoformat(),
            "invoice_number": item.invoice_number or "",
        },
    }


async def card_money(
    read: sales_api.InquiryRead,
    actor: sales_api.SalesActor,
    config: TenantConfig,
    names: dict[uuid.UUID, str],
    *,
    base: str,
    open_: bool,
) -> dict[str, Any] | None:
    """Раздел «Деньги» карточки; не видит денег отдела (`work`, `finance`) — раздела нет."""
    if not sales.sees_money(actor, read.department):
        return None
    data = await sales_api.inquiry_money(actor, read.id)
    can_work = read.editable and open_
    today = hotel_today(config)
    numbers = {read.id: read.number}
    others: list[sales_api.ReceiptRead] = []
    if can_work:
        others = await sales_api.list_receipts(actor, read.department, Queue.NO_INQUIRY)
    links = await sales_api.inquiry_payment_links(actor, read.id)
    refunds = await refund_views(actor, data.receipts)
    receipts = [
        receipt_view(r, actor, config, names, numbers, base=base, refund=refunds.get(r.id))
        for r in data.receipts
    ]
    plan = None
    if data.plan_difference:
        plan = PLAN_LINE.format(
            quote=money(data.accepted_total), due=money(data.due), diff=money(data.plan_difference)
        )
    free = {
        r.id: r
        for r in [*data.receipts, *others]
        if r.state is sales_api.ReceiptState.RECEIVED and r.unallocated > 0
    }.values()
    open_payments = [p for p in data.payments if p.amount > p.allocated]
    return {
        "line": MONEY_LINE.format(
            due=money(data.due),
            received=money(data.received),
            allocated=money(data.allocated),
            confirmed=money(data.confirmed),
            debt=money(data.debt),
            over=money(data.overpayment),
        ),
        "plan": plan,
        "training": training(),
        "refunds": REFUND_LINE.format(due=money(data.refund_due), done=money(data.refunded))
        if data.refund_due
        else None,
        "payments": [
            _payment(
                p,
                p.due_date < today,
                milestone_links(links.get(p.id), config, can_revoke=read.editable),
                can_work=can_work,
                can_waive=open_ and actor.can(Permission.APPROVE_PRICE, read.department),
            )
            for p in data.payments
        ],
        "receipts": receipts,
        "can_work": can_work,
        "kinds": [
            {"value": k.value, "label": KIND_LABELS[k]} for k in (Kind.PREPAYMENT, Kind.BALANCE)
        ],
        "allocate": {
            "receipts": [
                {
                    "value": str(r.id),
                    "label": f"{day(r.received_on)} · {r.payer_name or 'плательщик не назван'} · "
                    f"свободно {money(r.unallocated)}",
                }
                for r in free
            ],
            "payments": [
                {
                    "value": str(p.id),
                    "label": f"{KIND_LABELS[p.kind]} · {day(p.due_date)} · "
                    f"не отнесено {money(p.amount - p.allocated)}",
                }
                for p in open_payments
            ],
        }
        if can_work and free and open_payments
        else None,
        "texts": {"no_payments": NO_PAYMENTS, "no_receipts": NO_RECEIPTS},
    }


async def tab_context(
    staff: StaffContext,
    actor: sales_api.SalesActor,
    config: TenantConfig,
    *,
    department: str | None,
    show: str | None,
) -> dict[str, Any]:
    """Вкладка «Деньги» отдела (§5); не видит денег ни одного отдела — 404."""
    departments = sales.money_departments(actor)
    if not departments:
        raise HTTPException(status_code=404)
    current = next((d for d in departments if d.value == department), departments[0])
    queues = [
        (key, title)
        for key, title in QUEUES
        if key != SHOW_DEBTS or sales.sees_money(actor, current)
    ]
    if show not in {key for key, _ in queues}:
        show = queues[0][0]
    base = base_path(staff)
    names = await member_names(staff)
    numbers = {r.id: r.number for r in await sales_api.list_inquiries(actor)}
    receipts: list[dict[str, Any]] = []
    debts: list[dict[str, Any]] = []
    if show == SHOW_DEBTS:
        payers = client_names(await sales_api.list_clients(actor))
        debts = [
            {
                "payer": payers.get(d.payer_client_id, NO_PAYER) if d.payer_client_id else NO_PAYER,
                "inquiry": f"П-{d.inquiry_number}",
                "href": f"{base}/inquiries/{d.inquiry_id}",
                "kind": KIND_LABELS[d.kind],
                "due": day(d.due_date),
                "overdue": f"{d.days_overdue} дн.",
                "outstanding": money(d.outstanding),
                "paid": PAID_OF.format(x=money(d.confirmed), y=money(d.amount)),
            }
            for d in await sales_api.list_debts(actor, current)
        ]
    else:
        found = await sales_api.list_receipts(actor, current, Queue(show))
        refunds = await refund_views(actor, found)
        receipts = [
            receipt_view(r, actor, config, names, numbers, base=base, refund=refunds.get(r.id))
            for r in found
        ]
    queue_href = f"{base}/money?dept={current.value}&show="
    return {
        "money_tab": {
            "departments": [
                {
                    "label": sales.DEPARTMENT_LABELS[d],
                    "href": f"{base}/money?dept={d.value}",
                    "current": d is current,
                }
                for d in departments
            ]
            if len(departments) > 1
            else [],
            "queues": [
                {"label": title, "href": queue_href + key, "current": key == show}
                for key, title in queues
            ],
            "debts_shown": show == SHOW_DEBTS,
            "receipts": receipts,
            "training": training(),
            "debts": debts,
            "empty": EMPTY[show],
            "hint": NO_INQUIRY_HINT if show == Queue.NO_INQUIRY.value else None,
            "add_receipt": actor.works_anywhere or _confirmer(actor),
        },
    }
