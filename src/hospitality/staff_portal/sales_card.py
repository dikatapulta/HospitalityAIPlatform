"""Карточки «Продаж»: запрос и клиент (spec 0098 §3–§5, §7; #1513).

Карточка запроса: шапка «П-{n} · {канал} · {вид} · пришёл {когда}», роли сделки, расчёт —
строки текущей версии коммерческого предложения (spec 0106, только чтение), шаги с одной кнопкой
следующего, подсказка порога группы и состояние заявки, переданной в бронирование, менеджер
и журнал передач. Три шага ставит переход версии предложения (`QUOTE_STEPS`) — у них кнопки
нет. Карточка клиента: условия, контакты, «Что помнить», история запросов по всем ролям.

Что можно нажать, решают полномочия: кнопка показывается, когда модуль даст действие
(`InquiryRead.editable`), а последнее слово — у модуля (403/409 на устаревшей странице).
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from fastapi import HTTPException

from hospitality.modules.requests import api as requests_api
from hospitality.modules.sales import api as sales_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_team import list_tenant_members
from hospitality.shared.db import utc_now
from hospitality.shared.errors import AppError
from hospitality.staff_portal import sales
from hospitality.staff_portal.sales_views import (
    NO_MANAGER,
    base_path,
    client_kinds,
    day,
    inquiry_row,
    member_names,
    moment,
    money,
    stay,
    waited,
)

Key = sales_api.MilestoneKey
Status = sales_api.InquiryStatus

SAME_AS_CLIENT: Final = "тот же, что заказчик"
NO_CLIENT: Final = "не выбран"
NO_CALCULATION: Final = "Расчёта пока нет."
BY_QUOTE: Final = (
    "Этот шаг отметится сам по коммерческому предложению: когда версия утверждена, "
    "отправлена клиенту или принята им."
)
TRANSFER_HINT: Final = "Брони до {n} номеров ведёт отдел бронирования. Передать запрос туда?"
TRANSFER_STATE: Final = {
    requests_api.RequestStatus.NEW: "Заявка в бронировании не взята {time}",
    requests_api.RequestStatus.IN_PROGRESS: "Заявка в бронировании взята: {who}",
    requests_api.RequestStatus.DONE: "Заявка в бронировании: сделано",
}
TRANSFER_CANCELLED: Final = "Заявка в бронировании отменена"
NO_CONTACTS: Final = "Контактов пока нет. Добавьте после первого разговора."

# Кнопка следующего шага — надписи founder-review PR #1501 («Карточка запроса»).
STEP_BUTTONS: Final[dict[sales_api.MilestoneKey, str]] = {
    Key.OPERA_BLOCK: "Вписать код блока Opera",
    Key.OPERA_BOOKING: "Вписать номер брони Opera",
    Key.CONTRACT_SIGNED: "Договор подписан",
    Key.INVOICE_ISSUED: "Вписать номер счёта",
    Key.PREPAYMENT_RECEIVED: "Отметить предоплату",
    Key.PAYMENT_RECEIVED: "Отметить оплату",
    Key.ROOMING_FINAL: "Список гостей окончательный",
    Key.SERVICES_NOTIFIED: "Передано службам",
    Key.ARRIVED: "Группа заехала",
    Key.SETTLED: "Закрыть расчёт",
    Key.HALL_VIEWING: "Показ зала прошёл",
    Key.HALL_HELD: "Зал придержан",
    Key.HALL_CONFIRMED: "Зал подтверждён",
    Key.MENU_AGREED: "Меню согласовано",
    Key.EVENT_HELD: "Мероприятие прошло",
}
VALUE_LABELS: Final = {
    Key.OPERA_BLOCK: "Код блока Opera",
    Key.OPERA_BOOKING: "Номер брони в Opera",
    Key.INVOICE_ISSUED: "Номер счёта",
}
STEP_CONFIRMS: Final = {
    Key.PREPAYMENT_RECEIVED: (
        "Отметить предоплату? Отметку об оплате ставит человек. Программа сама деньги "
        "не подтверждает."
    ),
    Key.PAYMENT_RECEIVED: (
        "Отметить оплату? Отметку об оплате ставит человек. Программа сама деньги не подтверждает."
    ),
    Key.SETTLED: "Закрыть расчёт? После закрытия суммы не правятся.",
}
STATUS_BUTTONS: Final = {
    Status.IN_WORK: "В работу",
    Status.WAITING_CLIENT: "Ждём клиента",
    Status.CONFIRMED: "Подтверждён",
    Status.CLOSED: "Закрыть запрос",
}


async def _or_404[T](call: Any) -> T:
    """Нет, чужое или не видно по отметке (ERR-SALES-001) — страница 404, а не JSON."""
    try:
        result: T = await call
    except AppError as error:
        if error.status_code == 404:
            raise HTTPException(status_code=404) from None
        raise
    return result


def _current_quote(quotes: list[sales_api.QuoteRead]) -> sales_api.QuoteRead | None:
    """Принятая версия, иначе последняя не заменённая: по ней — расчёт карточки."""
    accepted = [q for q in quotes if q.status is sales_api.QuoteStatus.ACCEPTED]
    if accepted:
        return accepted[-1]
    live = [q for q in quotes if q.status is not sales_api.QuoteStatus.REPLACED]
    return max(live, key=lambda q: q.version) if live else None


def _calculation(quote: sales_api.QuoteRead | None) -> dict[str, Any] | None:
    if quote is None:
        return None
    label = sales_api.QUOTE_STATUS_LABELS[quote.status]
    rooms = [line for line in quote.lines if line.kind is sales_api.QuoteLineKind.ROOM]
    return {
        "title": f"КП П-{quote.inquiry_number}/{quote.version} · {label}",
        "lines": [
            {
                "room_type": line.room_type or "",
                "rooms": line.rooms,
                "comp": line.comp_rooms or 0,
                "stay": stay(line.check_in, line.check_out),
                "price": money(line.price) if line.price is not None else "не назван",
                "amount": money(line.amount),
            }
            for line in rooms
        ],
        "other_lines": len(quote.lines) - len(rooms),
        "total": money(quote.total),
    }


def _steps(read: sales_api.InquiryRead, names: dict[uuid.UUID, str], config: TenantConfig) -> Any:
    marks = {mark.key: mark for mark in read.milestones}
    rows = []
    for key in sales_api.STEPS_BY_KIND[read.kind]:
        mark = marks.get(key)
        rows.append(
            {
                "key": key.value,
                "label": sales_api.MILESTONE_LABELS[key],
                "done": mark is not None,
                "value": mark.value if mark is not None else None,
                "when": moment(mark.marked_at, config) if mark is not None else "",
                "by": names.get(mark.marked_by_user_id, "")
                if mark is not None and mark.marked_by_user_id is not None
                else "",
                "can_unmark": mark is not None
                and read.editable
                and key not in sales_api.QUOTE_STEPS,
                "current": key is read.next_step,
            }
        )
    step = read.next_step
    nxt = None
    if step is not None:
        nxt = {
            "key": step.value,
            "label": sales_api.MILESTONE_LABELS[step],
            "by_quote": step in sales_api.QUOTE_STEPS,
            "button": STEP_BUTTONS.get(step, sales_api.MILESTONE_LABELS[step]),
            "value_label": VALUE_LABELS.get(step),
            "confirm": STEP_CONFIRMS.get(step, ""),
        }
    return rows, nxt


async def _transfer_state(read: sales_api.InquiryRead) -> dict[str, str] | None:
    """Переданный запрос не пропадает: что с заявкой в бронировании и итог одной строкой (§4)."""
    if read.booking_request_id is None:
        return None
    try:
        request = await requests_api.get_request(read.booking_request_id)
    except AppError:
        return None
    seconds = int((utc_now() - request.created_at).total_seconds())
    template = TRANSFER_STATE.get(request.status, TRANSFER_CANCELLED)
    state = template.format(time=waited(seconds), who=request.claimed_by_display_name or "")
    return {"state": state, "note": request.resolution_note or ""}


async def inquiry_context(
    staff: StaffContext,
    actor: sales_api.SalesActor,
    config: TenantConfig,
    inquiry_id: uuid.UUID,
) -> dict[str, Any]:
    read: sales_api.InquiryRead = await _or_404(sales_api.get_inquiry(actor, inquiry_id))
    quotes = await sales_api.list_quotes(actor, inquiry_id)
    handovers = await sales_api.list_handovers(actor, inquiry_id)
    clients = await sales_api.list_clients(actor)
    members = await list_tenant_members(staff.tenant_id)
    names = {m.user_id: m.display_name for m in members}
    client_map = {c.id: c.name for c in clients}
    contacts = (
        await sales_api.list_contacts(actor, read.client_id) if read.client_id is not None else []
    )
    contact = next((c for c in contacts if c.id == read.contact_id), None)
    steps, nxt = _steps(read, names, config)
    base = base_path(staff)
    head = (
        f"{read.label} · {sales.SOURCE_LABELS[read.source]} · {sales.KIND_LABELS[read.kind]} · "
        f"пришёл {moment(read.received_at, config)}"
    )
    open_ = read.status not in {Status.CLOSED, Status.LOST, Status.TRANSFERRED}
    can_take = open_ and read.manager_user_id is None and actor.can_edit(read.department)
    can_pass = open_ and _may_reassign(actor, read)
    department_members = [
        {"value": str(m.user_id), "label": m.display_name}
        for m in members
        if m.sales_access.can_edit(read.department)
    ]
    reasons = [
        {"value": item.key, "label": item.label}
        for item in config.sales.lost_reasons
        if item.key != "same_group" or read.same_group_id is not None
    ]
    return {
        "inquiry": {
            "id": str(read.id),
            "label": read.label,
            "head": head,
            "summary": read.summary,
            "status": sales.STATUS_LABELS[read.status],
            "badge": sales.STATUS_BADGES[read.status],
            "department": sales.DEPARTMENT_LABELS[read.department],
            "stay": stay(read.check_in, read.check_out),
            "rooms": read.rooms_count,
            "guests": read.guests_count,
            "manager": names.get(read.manager_user_id, NO_MANAGER)
            if read.manager_user_id
            else NO_MANAGER,
            "lost_reason": config.sales.lost_reason_label(read.lost_reason)
            if read.lost_reason
            else None,
            "editable": read.editable and open_,
            "client_href": f"{base}/clients/{read.client_id}" if read.client_id else None,
            "roles": [
                (
                    "Заказчик",
                    client_map.get(read.client_id, NO_CLIENT) if read.client_id else NO_CLIENT,
                ),
                ("Плательщик", _role(read.payer_client_id, client_map)),
                ("Получатель услуг", _role(read.recipient_client_id, client_map)),
                ("Контактное лицо", contact.full_name if contact else NO_CLIENT),
            ],
        },
        "form": {
            "summary": read.summary,
            "source": read.source.value,
            "check_in": read.check_in.isoformat() if read.check_in else "",
            "check_out": read.check_out.isoformat() if read.check_out else "",
            "rooms": read.rooms_count or "",
            "guests": read.guests_count or "",
            "client": str(read.client_id) if read.client_id else "",
            "payer": str(read.payer_client_id) if read.payer_client_id else "",
            "recipient": str(read.recipient_client_id) if read.recipient_client_id else "",
            "contact": str(read.contact_id) if read.contact_id else "",
        },
        "sources": [{"value": s.value, "label": label} for s, label in sales.SOURCE_LABELS.items()],
        "client_options": [{"value": str(c.id), "label": c.name} for c in clients],
        "contact_options": [{"value": str(c.id), "label": c.full_name} for c in contacts],
        "calculation": _calculation(_current_quote(quotes)),
        "no_calculation": NO_CALCULATION,
        "steps": steps,
        "next_step": nxt,
        "by_quote": BY_QUOTE,
        "status_actions": [
            {"value": s.value, "label": STATUS_BUTTONS[s]}
            for s in Status
            if s in sales_api.STATUS_TRANSITIONS[read.status] and s in STATUS_BUTTONS
        ],
        "can_lose": Status.LOST in sales_api.STATUS_TRANSITIONS[read.status],
        "lost_reasons": reasons,
        "transfer_hint": TRANSFER_HINT.format(n=config.sales.group_min_rooms - 1)
        if read.transfer_suggested and read.editable
        else None,
        "transfer": await _transfer_state(read),
        "can_take": can_take,
        "can_pass": can_pass,
        "can_unassign": can_pass and read.manager_user_id is not None,
        "members": department_members,
        "handovers": [
            {
                "line": f"Передан: {_who(h.from_user_id, names)} → {_who(h.to_user_id, names)}",
                "when": moment(h.created_at, config),
                "behalf": names.get(h.on_behalf_of_user_id, "") if h.on_behalf_of_user_id else "",
                "note": h.note or "",
            }
            for h in handovers
        ],
    }


def _may_reassign(actor: sales_api.SalesActor, read: sales_api.InquiryRead) -> bool:
    """Кнопки «Передать другому» и «В „Без ответственного“» — по правилу модуля
    (`assignment._may_assign`): руководитель — любой запрос, менеджер — свой, заместитель —
    запрос отсутствующего."""
    if actor.can(sales_api.SalesPermission.ASSIGN, read.department):
        return True
    if read.manager_user_id is None or not actor.can_edit(read.department):
        return False
    absent = {
        grant.absent_user_id
        for grant in actor.deputy_for
        if grant.department is read.department
        and sales_api.SalesPermission.WORK in grant.permissions
    }
    return read.manager_user_id == actor.user_id or read.manager_user_id in absent


def _role(client_id: uuid.UUID | None, clients: dict[uuid.UUID, str]) -> str:
    return SAME_AS_CLIENT if client_id is None else clients.get(client_id, NO_CLIENT)


def _who(user_id: uuid.UUID | None, names: dict[uuid.UUID, str]) -> str:
    return "без ответственного" if user_id is None else names.get(user_id, "сотрудник")


async def client_context(
    staff: StaffContext,
    actor: sales_api.SalesActor,
    config: TenantConfig,
    client_id: uuid.UUID,
) -> dict[str, Any]:
    client: sales_api.ClientRead = await _or_404(sales_api.get_client(actor, client_id))
    contacts = await sales_api.list_contacts(actor, client_id)
    agreements = await sales_api.list_agreements(actor, client_id)
    reads = await sales_api.list_inquiries(actor)
    clients = {c.id: c.name for c in await sales_api.list_clients(actor)}
    names = await member_names(staff)
    base = base_path(staff)
    now = utc_now()
    history = [
        {
            **inquiry_row(r, base=base, config=config, clients=clients, names=names, now=now),
            "role": _history_role(r, client_id),
        }
        for r in reads
        if client_id in {r.client_id, r.payer_client_id, r.recipient_client_id}
    ]
    segment = {i.key: i.label for i in config.sales.client_segments}
    source = {i.key: i.label for i in config.sales.client_sources}
    return {
        "client": {
            "id": str(client.id),
            "name": client.name,
            "kind": sales.CLIENT_KIND_LABELS[client.kind],
            "kind_value": client.kind.value,
            "bin_iin": client.bin_iin or "",
            "segment": segment.get(client.segment_key or "", ""),
            "segment_value": client.segment_key or "",
            "source": source.get(client.source_key or "", ""),
            "source_value": client.source_key or "",
            "manager": names.get(client.manager_user_id, "") if client.manager_user_id else "",
            "remember": client.remember or "",
        },
        "contacts": [
            {
                "name": c.full_name,
                "position": c.position or "",
                "phone": c.phone or "",
                "email": c.email or "",
            }
            for c in contacts
        ],
        "no_contacts": NO_CONTACTS,
        "agreements": [
            {
                "title": f"Договор {a.number} до {day(a.valid_to)}",
                "since": day(a.valid_from),
                "rates": [f"{r.room_type} — {money(r.rate)} за ночь" for r in a.rates],
                "included": a.included or "",
                "payment": a.payment_terms or "",
                "cancellation": a.cancellation_terms or "",
                "commission": f"{a.commission_percent} %" if a.commission_percent else "",
            }
            for a in agreements
        ],
        "history": history,
        "client_kinds": client_kinds(),
        "segments": [{"value": i.key, "label": i.label} for i in config.sales.client_segments],
        "client_sources": [{"value": i.key, "label": i.label} for i in config.sales.client_sources],
        "can_edit": actor.works_anywhere,
        "new_inquiry_href": f"{base}?client={client.id}",
    }


def _history_role(read: sales_api.InquiryRead, client_id: uuid.UUID) -> str:
    if read.client_id == client_id:
        return "заказчик"
    if read.payer_client_id == client_id:
        return "плательщик"
    return "получатель услуг"
