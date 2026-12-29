"""«История» карточки запроса (spec 0098 §7, Н-4, #1602): лента всех частей раздела, «Записать»
звонок, встречу или показ, «Объединить с…» и подсказка дубля.

Данные — `modules/sales/api.py` (`inquiry_timeline`, `inquiry_duplicates`); здесь только
надписи строк — списками статусов, источников и шагов кабинета (`sales.py`). Ленту видит тот,
кто ведёт отдел запроса: у «смотрит» и бухгалтера раздела нет — как у «Переписки».
Тексты — запись founder-review PR этой задачи.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any, Final

from hospitality.modules.sales import api as sales_api
from hospitality.platform.config import TenantConfig
from hospitality.staff_portal import sales
from hospitality.staff_portal.sales_views import NO_MANAGER, hotel_today, moment, money, stay

Kind = sales_api.TimelineKind
QuoteEvent = sales_api.QuoteEvent

EMPTY: Final = "Пока здесь только сам запрос."
PROGRAM: Final = "программа"
# Оплату по ссылке записал не сотрудник: в истории автор — провайдер (spec 0100 §6).
PROVIDER: Final = "платёжный провайдер"
BEHALF: Final = "{name} за {behalf}"
NOTE_KINDS: Final = {
    sales_api.NoteKind.CALL: "Звонок",
    sales_api.NoteKind.MEETING: "Встреча",
    sales_api.NoteKind.SHOWING: "Показ",
}
NOTE_HINT: Final = "Обещание со сроком станет задачей в «Моих делах»."
NOTE_SCRUBBED: Final = "Текст обезличен по сроку хранения"
MERGE_HINT: Final = (
    "Перенести в этот запрос всё из другого запроса той же продажи: письма, записи, задачи, "
    "предложение, деньги и группу. Тот запрос закроется отказом «Дубль»; отменить нельзя."
)
MERGE_CONFIRM: Final = (
    "Перенести в {kept} всё из {merged}? {merged} закроется отказом «Дубль», отменить нельзя."
)
MERGE_BY_NUMBER_CONFIRM: Final = (
    "Перенести в {kept} всё из запроса с этим номером? Тот запрос закроется отказом «Дубль», "
    "отменить нельзя."
)
DUPLICATE_HINT: Final = "Похоже на дубль: тот же клиент, заезд ±1 день."
CLIENT_DUPLICATE_HINT: Final = "Похоже на ту же компанию:"
CLIENT_MERGE_HINT: Final = (
    "Перенести в эту карточку всё из другой карточки того же клиента: контакты, договоры, "
    "реквизиты, задачи и запросы. Та карточка исчезнет; отменить нельзя. Клиентов с разными "
    "БИН/ИИН объединяет руководитель отдела."
)
CLIENT_MERGE_CONFIRM: Final = (
    "Перенести в «{kept}» всё из «{merged}»? Карточка «{merged}» исчезнет, отменить нельзя."
)
CLIENT_MERGE_SELECT_CONFIRM: Final = (
    "Перенести в «{kept}» всё из выбранной карточки? Она исчезнет, отменить нельзя."
)
_REASONS: Final = {
    sales_api.DuplicateReason.SAME_BIN: "тот же БИН/ИИН",
    sales_api.DuplicateReason.SAME_EMAIL: "та же почта контакта",
    sales_api.DuplicateReason.SAME_PHONE: "тот же телефон контакта",
    sales_api.DuplicateReason.SAME_CLIENT_DATES: "тот же клиент и даты",
}
_QUOTE_EVENTS: Final = {
    QuoteEvent.CREATED: "создана",
    QuoteEvent.SUBMITTED: "на утверждении",
    QuoteEvent.APPROVED: "утверждена",
    QuoteEvent.RETURNED: "возвращена на доработку",
    QuoteEvent.SENT: "отправлена клиенту",
    QuoteEvent.ANSWERED: "ответ клиента записан",
}
_ANSWERS: Final = {
    sales_api.QuoteStatus.ACCEPTED: "клиент принял",
    sales_api.QuoteStatus.DECLINED: "клиент отказался",
}
_DELIVERY: Final = {
    sales_api.DeliveryState.QUEUED: "отправляется",
    sales_api.DeliveryState.FAILED: "не ушло",
    sales_api.DeliveryState.UNKNOWN: "проверьте «Отправленные»",
}
_MOVED: Final = {
    "sales_messages": "писем",
    "sales_notes": "записей",
    "sales_tasks": "задач",
    "sales_receipts": "поступлений",
    "sales_milestones": "отметок шагов",
    "sales_quotes": "версий предложения",
    "sales_payments": "вех оплаты",
    "sales_groups": "сроков группы",
    "sales_rooming_versions": "версий списка гостей",
    "sales_sheets": "листов для служб",
    "sales_availability_checks": "отметок «Проверено в PMS»",
    "sales_inquiries": "связанных запросов",
}
INBOX: Final = "«Входящие без запроса»"

type Row = dict[str, str]
type Render = Callable[[sales_api.TimelineEntry, "_Ctx"], tuple[str, str]]


class _Ctx:
    def __init__(
        self,
        read: sales_api.InquiryRead,
        config: TenantConfig,
        names: dict[uuid.UUID, str],
        contacts: dict[uuid.UUID, str],
    ) -> None:
        self.read, self.config, self.names, self.contacts = read, config, names, contacts

    def who(self, user_id: uuid.UUID | None) -> str:
        return self.names.get(user_id, "сотрудник") if user_id else "не назначен"


def _received(entry: sales_api.TimelineEntry, ctx: _Ctx) -> tuple[str, str]:
    source = sales.SOURCE_LABELS[entry.source] if entry.source else ""
    return f"Запрос получен · {source}", ""


def _status(entry: sales_api.TimelineEntry, ctx: _Ctx) -> tuple[str, str]:
    assert entry.from_status is not None and entry.to_status is not None
    title = (
        f"Статус: {sales.STATUS_LABELS[entry.from_status]} → {sales.STATUS_LABELS[entry.to_status]}"
    )
    if entry.lost_reason:
        title += f" · {ctx.config.sales.lost_reason_label(entry.lost_reason) or entry.lost_reason}"
    return title, ""


def _handover(entry: sales_api.TimelineEntry, ctx: _Ctx) -> tuple[str, str]:
    return f"Передан: {ctx.who(entry.from_user_id)} → {ctx.who(entry.to_user_id)}", entry.text or ""


def _milestone(entry: sales_api.TimelineEntry, ctx: _Ctx) -> tuple[str, str]:
    key = entry.milestone_key or ""
    label = next((v for k, v in sales_api.MILESTONE_LABELS.items() if k.value == key), key)
    value = f" — {entry.milestone_value}" if entry.milestone_value else ""
    return f"Отмечено: {label}{value}", ""


def _letter(entry: sales_api.TimelineEntry, ctx: _Ctx) -> tuple[str, str]:
    incoming = entry.direction is sales_api.MessageDirection.IN
    title = "Письмо от клиента" if incoming else "Письмо клиенту"
    if entry.delivery in _DELIVERY:
        title += f" · {_DELIVERY[entry.delivery]}"
    return title, f"«{entry.text}»" if entry.text else ""


def _move(entry: sales_api.TimelineEntry, ctx: _Ctx) -> tuple[str, str]:
    other = f"П-{entry.other_inquiry_number}" if entry.other_inquiry_number else INBOX
    return (f"Письмо перенесено в {other}" if entry.away else f"Письмо перенесено из {other}"), ""


def _note(entry: sales_api.TimelineEntry, ctx: _Ctx) -> tuple[str, str]:
    note = entry.note
    assert note is not None
    title = NOTE_KINDS[note.kind]
    person = ctx.contacts.get(note.contact_id) if note.contact_id else note.with_whom
    if person:
        title += f" · {person}"
    if note.anonymized:
        return title, NOTE_SCRUBBED
    detail = note.about or ""
    if note.promise:
        detail += f"\nОбещали: {note.promise}"
    return title, detail


def _task(entry: sales_api.TimelineEntry, ctx: _Ctx) -> tuple[str, str]:
    due = moment(entry.due_at, ctx.config) if entry.due_at else ""
    return f"Задача: {entry.text}", f"Срок: {due}" if due else ""


def _task_done(entry: sales_api.TimelineEntry, ctx: _Ctx) -> tuple[str, str]:
    if entry.user_id is None:
        return f"Задача закрылась сама: {entry.text}", ""
    return f"Сделано: {entry.text}", ""


def _quote(entry: sales_api.TimelineEntry, ctx: _Ctx) -> tuple[str, str]:
    assert entry.quote_event is not None
    what = _QUOTE_EVENTS[entry.quote_event]
    if entry.quote_status in _ANSWERS:
        what = _ANSWERS[entry.quote_status]
    return f"КП {ctx.read.label}/{entry.version}: {what}", ""


def _rooming(entry: sales_api.TimelineEntry, ctx: _Ctx) -> tuple[str, str]:
    return f"Список гостей, версия {entry.version}: строк {entry.rows_count}", ""


def _sheet(entry: sales_api.TimelineEntry, ctx: _Ctx) -> tuple[str, str]:
    return f"Лист для служб, версия {entry.version}, отправлен службам", ""


def _receipt(entry: sales_api.TimelineEntry, ctx: _Ctx) -> tuple[str, str]:
    outgoing = entry.receipt_direction is sales_api.ReceiptDirection.OUT
    return f"{'Возврат' if outgoing else 'Поступление'}: {money(entry.amount)}", ""


def _confirmed(entry: sales_api.TimelineEntry, ctx: _Ctx) -> tuple[str, str]:
    return f"Оплата подтверждена: {money(entry.amount)}", ""


def _merge(entry: sales_api.TimelineEntry, ctx: _Ctx) -> tuple[str, str]:
    other = f"П-{entry.other_inquiry_number}"
    if entry.away:
        return f"Объединён с {other}: всё перенесено туда, запрос закрыт как дубль", ""
    moved = ", ".join(
        f"{_MOVED.get(table, table)}: {count}" for table, count in sorted(entry.moved.items())
    )
    return f"Объединён с {other}", f"Перенесено — {moved}" if moved else ""


_RENDER: Final[dict[sales_api.TimelineKind, Render]] = {
    Kind.RECEIVED: _received,
    Kind.STATUS: _status,
    Kind.HANDOVER: _handover,
    Kind.MILESTONE: _milestone,
    Kind.LETTER: _letter,
    Kind.MOVE: _move,
    Kind.NOTE: _note,
    Kind.TASK: _task,
    Kind.TASK_DONE: _task_done,
    Kind.QUOTE: _quote,
    Kind.ROOMING: _rooming,
    Kind.SHEET: _sheet,
    Kind.RECEIPT: _receipt,
    Kind.PAYMENT_CONFIRMED: _confirmed,
    Kind.MERGE: _merge,
}


def timeline_rows(
    timeline: sales_api.Timeline,
    read: sales_api.InquiryRead,
    config: TenantConfig,
    names: dict[uuid.UUID, str],
    contacts: dict[uuid.UUID, str],
    base: str,
) -> list[Row]:
    ctx = _Ctx(read, config, names, contacts)
    rows = []
    for entry in timeline.entries:
        title, detail = _RENDER[entry.kind](entry, ctx)
        from_provider = entry.receipt_source is sales_api.ReceiptSource.PROVIDER
        nobody = PROVIDER if from_provider else PROGRAM
        who = names.get(entry.user_id, "сотрудник") if entry.user_id else nobody
        if entry.on_behalf_of_user_id:
            who = BEHALF.format(name=who, behalf=names.get(entry.on_behalf_of_user_id, ""))
        link = entry.other_inquiry_id if entry.kind in (Kind.MERGE, Kind.MOVE) else None
        rows.append(
            {
                "when": moment(entry.at, config),
                "kind": entry.kind.value,
                "title": title,
                "detail": detail,
                "who": who,
                "href": f"{base}/inquiries/{link}" if link else "",
            }
        )
    return rows


async def timeline_context(
    actor: sales_api.SalesActor,
    config: TenantConfig,
    read: sales_api.InquiryRead,
    names: dict[uuid.UUID, str],
    contacts: list[sales_api.ContactRead],
    base: str,
) -> dict[str, Any]:
    """Раздел «История» (`timeline`): None — у сотрудника нет `work` в отделе запроса."""
    if not actor.can_edit(read.department):
        return {"timeline": None}
    timeline = await sales_api.inquiry_timeline(actor, read.id)
    open_ = read.status not in {
        sales_api.InquiryStatus.CLOSED,
        sales_api.InquiryStatus.LOST,
        sales_api.InquiryStatus.TRANSFERRED,
    }
    duplicates = await sales_api.inquiry_duplicates(actor, read.id) if open_ else []
    contact_names = {c.id: c.full_name for c in contacts}
    return {
        "timeline": {
            "rows": timeline_rows(timeline, read, config, names, contact_names, base),
            "empty": EMPTY,
            "can_note": read.anonymized_at is None,
            "note_kinds": [{"value": k.value, "label": label} for k, label in NOTE_KINDS.items()],
            "note_hint": NOTE_HINT,
            "today": hotel_today(config).isoformat(),
            "contacts": [{"value": str(c.id), "label": c.full_name} for c in contacts],
            "can_merge": open_ and read.anonymized_at is None,
            "merge_hint": MERGE_HINT,
            "merge_confirm": MERGE_BY_NUMBER_CONFIRM.format(kept=read.label),
            "duplicate_hint": DUPLICATE_HINT,
            "duplicates": [
                {
                    "label": d.label,
                    "href": f"{base}/inquiries/{d.id}",
                    "line": f"{d.label} · {sales.STATUS_LABELS[d.status]} · "
                    f"{stay(d.check_in, d.check_out)} · {_manager(d.manager_user_id, names)}",
                    "payload": {"number": d.number},
                    "confirm": MERGE_CONFIRM.format(kept=read.label, merged=d.label),
                }
                for d in duplicates
            ],
        }
    }


def _manager(user_id: uuid.UUID | None, names: dict[uuid.UUID, str]) -> str:
    return names.get(user_id, NO_MANAGER) if user_id else NO_MANAGER


async def client_merge_context(
    actor: sales_api.SalesActor,
    client: sales_api.ClientRead,
    clients: list[sales_api.ClientRead],
    base: str,
) -> dict[str, Any]:
    """Карточка клиента: подсказка дубля и «Объединить клиентов» — тому, кто ведёт отдел."""
    if not actor.works_anywhere:
        return {"client_merge": None}
    twins = await sales_api.client_duplicates(actor, client.id)
    return {
        "client_merge": {
            "hint": CLIENT_MERGE_HINT,
            "duplicate_hint": CLIENT_DUPLICATE_HINT,
            "confirm": CLIENT_MERGE_SELECT_CONFIRM.format(kept=client.name),
            "options": [
                {"value": str(c.id), "label": c.name} for c in clients if c.id != client.id
            ],
            "twins": [
                {
                    "line": f"«{t.name}» — {', '.join(_REASONS[r] for r in t.reasons)}",
                    "href": f"{base}/clients/{t.id}",
                    "payload": {"client_id": str(t.id)},
                    "confirm": CLIENT_MERGE_CONFIRM.format(kept=client.name, merged=t.name),
                }
                for t in twins
            ],
        }
    }
