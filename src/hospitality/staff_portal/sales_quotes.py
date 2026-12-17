"""Коммерческое предложение в карточке запроса «Продаж» (spec 0106 §4–§5, #1642).

Версии — последняя первой: статус, итог, срок, строки, кто вёл её по статусам и «Что
изменилось против версии {v}». У последней — кнопки по её статусу: черновик правится
(строки номеров и сметы, срок, условия), «На утверждение», «Отправить клиенту»;
на утверждении — «Утвердить» · «Вернуть на доработку» у того, кто утверждает цену;
отправленная — «Клиент согласился» · «Клиент отказался»; любая вне черновика — «Изменить»,
истёкшая — «Продлить». «Скачать PDF» — тем, кто ведёт отдел, когда бланк отеля настроен.
Здесь же «Проверено в PMS» (spec 0098 §5): группу без отметки не отправить (009).

Кнопка показывается, когда модуль даст действие; последнее слово — у модуля (030–034, 006,
009). Надписи — запись founder-review аудита продаж 17.12 и запись PR этой задачи.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from typing import Any, Final

from hospitality.modules.sales import api as sales_api
from hospitality.platform.config import TenantConfig
from hospitality.staff_portal.sales_views import day, moment, money, stay

Status = sales_api.QuoteStatus
LineKind = sales_api.QuoteLineKind

NO_QUOTE: Final = "Предложения пока нет."
EDIT_DRAFT_HINT: Final = (
    "Цены — за ночь номера или за единицу строки сметы; скидка — суммой. Сохраните черновик: "
    "кнопки «На утверждение» и «Отправить клиенту» появятся, когда у всех строк будет цена."
)
WAITS_APPROVAL: Final = "Ждёт утверждения сотрудником с правом утверждать цену."
OWN_APPROVAL: Final = (
    "Эту версию составляли вы. Утвердить своё можно, только если в отделе нет второго "
    "утверждающего, — с комментарием."
)
REVISE_SENT: Final = "Будет создана версия {v}. Версию {prev} клиент уже получил — она сохранится."
REVISE_UNSENT: Final = "Будет создана версия {v}. Версия {prev} будет заменена."
NO_LETTERHEAD: Final = (
    "Бланк отеля для предложений не настроен — PDF и отправка недоступны. Обратитесь "
    "к руководителю отдела."
)
VAT: Final = {True: "Цены указаны с НДС", False: "Цены указаны без НДС"}
EVENT_KINDS: Final = {
    sales_api.EventLineKind.RENT: "Аренда",
    sales_api.EventLineKind.PER_GUEST: "На гостя",
    sales_api.EventLineKind.ITEM: "Позиция",
    sales_api.EventLineKind.SERVICE_CHARGE: "Сервисный сбор, % от суммы строк",
}
CHANGE_FIELDS: Final = {
    "valid_until": "Срок действия",
    "payment_terms": "Условия оплаты",
    "cancellation_terms": "Условия отмены",
    "total": "Итог",
}
AVAILABILITY_OK: Final = "Наличие проверено в PMS: {who}, {when}"
AVAILABILITY_STALE: Final = "Даты или номера изменились — проверьте наличие в PMS снова."
AVAILABILITY_NONE: Final = "Наличие в PMS ещё не проверено."
AVAILABILITY_GROUP: Final = "Группе предложение уходит только после отметки «Проверено в PMS»."
AVAILABILITY_CONFIRM: Final = (
    "Отметить, что наличие на эти даты и номера проверено в Opera? Если даты или номера "
    "изменятся, отметка снимется сама."
)
_FINAL_INQUIRY: Final = frozenset(
    {
        sales_api.InquiryStatus.CLOSED,
        sales_api.InquiryStatus.LOST,
        sales_api.InquiryStatus.TRANSFERRED,
    }
)


def _who(user_id: uuid.UUID | None, names: dict[uuid.UUID, str]) -> str:
    return names.get(user_id, "сотрудник") if user_id is not None else "сотрудник"


def _plain(value: Decimal) -> str:
    """Число без разделителей и лишних нулей: «2», «2.5», «25000»."""
    return f"{value.normalize():f}"


def _amount(value: Decimal | None) -> str:
    """Сумма для поля ввода; пусто — не названа."""
    return "" if value is None else _plain(value)


def _line_text(line: sales_api.QuoteLineRead) -> dict[str, str]:
    discount = f", скидка {money(line.discount)}" if line.discount else ""
    if line.kind is LineKind.ROOM:
        comp = f" (+{line.comp_rooms} бесплатно)" if line.comp_rooms else ""
        price = f"{money(line.price)} за ночь" if line.price is not None else "цена не названа"
        return {
            "what": f"{line.room_type}: {line.rooms} ном.{comp}",
            "detail": f"{stay(line.check_in, line.check_out)} · {price}{discount}",
            "amount": money(line.amount) if line.amount is not None else "—",
        }
    assert line.event_kind is not None
    if line.price is None:
        price = "цена не названа"
    elif line.event_kind is sales_api.EventLineKind.SERVICE_CHARGE:
        price = f"{_plain(line.price)} %"
    else:
        price = money(line.price)
    quantity = _plain(line.quantity) if line.quantity is not None else "1"
    return {
        "what": line.title or "",
        "detail": f"{quantity} × {price}{discount}",
        "amount": money(line.amount) if line.amount is not None else "—",
    }


def _history(
    quote: sales_api.QuoteRead, names: dict[uuid.UUID, str], config: TenantConfig
) -> list[str]:
    lines = [
        f"Создал(а) {_who(quote.created_by_user_id, names)}, {moment(quote.created_at, config)}"
    ]
    if quote.submitted_at is not None:
        lines.append(f"На утверждение — {moment(quote.submitted_at, config)}")
    if quote.returned_at is not None:
        lines.append(
            f"Вернул(а) на доработку {_who(quote.returned_by_user_id, names)}, "
            f"{moment(quote.returned_at, config)}: {quote.return_comment or ''}"
        )
    if quote.approved_at is not None:
        mark = " · утверждено автором" if quote.approved_by_author else ""
        comment = f": {quote.approval_comment}" if quote.approval_comment else ""
        lines.append(
            f"Утвердил(а) {_who(quote.approved_by_user_id, names)}, "
            f"{moment(quote.approved_at, config)}{mark}{comment}"
        )
    elif quote.needs_approval is False:
        lines.append("Утверждения не требует")
    if quote.sent_at is not None:
        lines.append(
            f"Отправлено: {_who(quote.sent_by_user_id, names)}, {moment(quote.sent_at, config)}"
        )
    if quote.answered_at is not None:
        answer = "отказался" if quote.status is Status.DECLINED else "согласился"
        lines.append(
            f"Клиент {answer} — отметил(а) {_who(quote.answered_by_user_id, names)}, "
            f"{moment(quote.answered_at, config)}: {quote.answer_basis or ''}"
        )
    return lines


def _changes(quote: sales_api.QuoteRead) -> list[dict[str, str]]:
    rows = []
    for change in quote.changes:
        field = change.field
        label = (
            f"Строка {field.removeprefix('line:')}"
            if field.startswith("line:")
            else CHANGE_FIELDS.get(field, field)
        )
        rows.append(
            {"what": label, "before": change.before or "не было", "after": change.after or "убрано"}
        )
    return rows


def _version(
    quote: sales_api.QuoteRead,
    names: dict[uuid.UUID, str],
    config: TenantConfig,
    *,
    pdf_base: str | None,
) -> dict[str, Any]:
    return {
        "id": str(quote.id),
        "label": quote.label,
        "status": quote.status_label,
        "total": money(quote.total),
        "valid_until": day(quote.valid_until),
        "vat": VAT[quote.prices_include_vat],
        "lines": [_line_text(line) for line in quote.lines],
        "payment_terms": quote.payment_terms or "",
        "cancellation_terms": quote.cancellation_terms or "",
        "history": _history(quote, names, config),
        "changes": _changes(quote),
        "previous": quote.version - 1,
        "pdf": f"{pdf_base}/{quote.id}.pdf" if pdf_base else None,
    }


def _room_input(
    line: sales_api.QuoteLineRead | None, read: sales_api.InquiryRead
) -> dict[str, Any]:
    if line is None:
        return {
            "kind": "room",
            "room_type": "",
            "rooms": read.rooms_count or "",
            "comp_rooms": "",
            "check_in": read.check_in.isoformat() if read.check_in else "",
            "check_out": read.check_out.isoformat() if read.check_out else "",
            "price": "",
            "discount": "",
            "included": "",
        }
    assert line.check_in is not None and line.check_out is not None
    return {
        "kind": "room",
        "room_type": line.room_type or "",
        "rooms": line.rooms or "",
        "comp_rooms": line.comp_rooms or "",
        "check_in": line.check_in.isoformat(),
        "check_out": line.check_out.isoformat(),
        "price": _amount(line.price),
        "discount": _amount(line.discount) if line.discount else "",
        "included": line.included or "",
    }


def _event_input(line: sales_api.QuoteLineRead) -> dict[str, Any]:
    assert line.event_kind is not None
    return {
        "kind": "event",
        "event_kind": line.event_kind.value,
        "title": line.title or "",
        "quantity": _plain(line.quantity) if line.quantity is not None else "1",
        "price": _amount(line.price),
        "discount": _amount(line.discount) if line.discount else "",
    }


def _editor(
    quote: sales_api.QuoteRead | None, read: sales_api.InquiryRead, config: TenantConfig
) -> dict[str, Any]:
    """Форма черновика: строки как есть; первой версии — строка номеров из шапки запроса
    и условия из шаблона отеля (`quote_terms`), срок — подсказка модуля."""
    if quote is None:
        events = read.department is sales_api.SalesDepartment.EVENTS
        terms = config.sales.quote_terms
        return {
            "lines": [] if events else [_room_input(None, read)],
            "valid_until": "",
            "payment_terms": terms.payment or "",
            "cancellation_terms": terms.cancellation or "",
        }
    return {
        "lines": [
            _room_input(line, read) if line.kind is LineKind.ROOM else _event_input(line)
            for line in quote.lines
        ],
        "valid_until": quote.valid_until.isoformat(),
        "payment_terms": quote.payment_terms or "",
        "cancellation_terms": quote.cancellation_terms or "",
    }


def _availability(
    read: sales_api.InquiryRead, names: dict[uuid.UUID, str], config: TenantConfig, can_work: bool
) -> dict[str, Any] | None:
    if read.department is not sales_api.SalesDepartment.ROOMS:
        return None
    check = read.availability_check
    if check is not None and not read.availability_stale:
        text = AVAILABILITY_OK.format(
            who=_who(check.checked_by_user_id, names), when=moment(check.checked_at, config)
        )
        return {"text": text, "button": False, "group": None}
    has_rooms = read.check_in is not None and bool(read.rooms_count)
    return {
        "text": AVAILABILITY_STALE if read.availability_stale else AVAILABILITY_NONE,
        "button": can_work,
        "confirm": AVAILABILITY_CONFIRM,
        "group": AVAILABILITY_GROUP if read.kind is sales_api.InquiryKind.GROUP else None,
        "has_rooms": has_rooms,
    }


def _actions(
    latest: sales_api.QuoteRead,
    actor: sales_api.SalesActor,
    read: sales_api.InquiryRead,
    *,
    can_work: bool,
    today: date,
    letterhead: bool,
) -> dict[str, Any]:
    status = latest.status
    approver = actor.can(sales_api.SalesPermission.APPROVE_PRICE, read.department)
    expired = status is Status.EXPIRED or (status is Status.SENT and latest.valid_until < today)
    revise_text = REVISE_SENT if latest.sent_at is not None else REVISE_UNSENT
    return {
        "submit": can_work and status is Status.DRAFT and latest.complete,
        "send": can_work
        and letterhead
        and latest.complete
        and status in {Status.DRAFT, Status.APPROVED},
        "approve": approver and status is Status.PENDING,
        "own": actor.user_id in {latest.created_by_user_id, latest.edited_by_user_id},
        "waits": status is Status.PENDING and not approver,
        "answer": can_work and status is Status.SENT,
        "accept": can_work and status is Status.SENT and not expired,
        "revise": can_work and status is not Status.DRAFT,
        "revise_label": "Продлить" if expired else "Изменить",
        "revise_confirm": revise_text.format(v=latest.version + 1, prev=latest.version),
    }


def quote_context(
    read: sales_api.InquiryRead,
    quotes: list[sales_api.QuoteRead],
    actor: sales_api.SalesActor,
    config: TenantConfig,
    names: dict[uuid.UUID, str],
    *,
    base: str,
    today: date,
) -> dict[str, Any]:
    """Раздел «Коммерческое предложение» карточки; `quotes` — последняя версия первой."""
    can_work = read.editable and read.status not in _FINAL_INQUIRY
    letterhead = config.sales.letterhead is not None
    pdf_base = f"{base}/quotes" if can_work and letterhead else None
    latest = quotes[0] if quotes else None
    editing = can_work and (latest is None or latest.status is Status.DRAFT)
    return {
        "quote_versions": [_version(q, names, config, pdf_base=pdf_base) for q in quotes],
        "quote_latest": str(latest.id) if latest else None,
        "quote_actions": _actions(
            latest, actor, read, can_work=can_work, today=today, letterhead=letterhead
        )
        if latest is not None
        else None,
        "quote_editor": _editor(latest, read, config) if editing else None,
        "quote_event_kinds": [{"value": k.value, "label": v} for k, v in EVENT_KINDS.items()],
        "quote_texts": {
            "none": NO_QUOTE,
            "edit_hint": EDIT_DRAFT_HINT,
            "waits": WAITS_APPROVAL,
            "own": OWN_APPROVAL,
            "no_letterhead": None if letterhead else NO_LETTERHEAD,
        },
        "availability": _availability(read, names, config, can_work),
    }
