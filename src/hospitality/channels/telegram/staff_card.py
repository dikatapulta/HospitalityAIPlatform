"""Карточка заявки в чате службы: одна заявка — одно сообщение (issue #92, spec 0021 П-2).

Уведомление о новой заявке и есть карточка. При смене статуса бот перерисовывает
её — текст и кнопки одним `editMessageText`, — а не пишет новую строку в группу:
правка не будит чат пушем, поэтому «в работе» проходит тихо. Отдельным сообщением
в группу уходит только итог закрытия и возврат выполненной в работу (`staff.py`,
spec 0080 §3) и отмена гостем (`notifications.py`).

Формат карточки живёт здесь целиком и в обе стороны: `render` собирает текст из
тела (категория, комната, суть — их собирает `notifications.py`, суть переводится
моделью один раз) и статуса заявки, `body_of` достаёт тело из текста, с которым
уведомление ушло. Перевод при смене статуса заново не зовётся: тело берётся из
исходящего `Message` уведомления.

Переход не из чата (кабинет, гость, API) карточку перерисовывает подписчик
`request.status_changed` (`register`): иначе закрытая в кабинете заявка висела бы в
группе «в работе» с живыми кнопками. Переход из чата перерисован уже в `staff.py` —
повтор подписчиком лишь ещё раз ставит тот же вид (Bot API ответит «не изменилось»).
"""

from __future__ import annotations

from hospitality.channels.common.store import (
    StaffNotification,
    load_staff_notification_target,
    load_staff_reminder_targets,
)
from hospitality.channels.telegram import keyboards, staff_cancel
from hospitality.channels.telegram.client import TelegramSender
from hospitality.modules.requests import api as requests_api
from hospitality.shared.events import subscribe
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

_URGENT_MARK = "🚨 СРОЧНО · "

# Статус словами — в шапке карточки и в ответе персоналу на переход (`staff.py`,
# issue #235): сырое `done` в чате службы читать некому.
_STATUS_WORDS: dict[requests_api.RequestStatus, str] = {
    requests_api.RequestStatus.NEW: "новая",
    requests_api.RequestStatus.IN_PROGRESS: "в работе",
    requests_api.RequestStatus.DONE: "выполнена",
    requests_api.RequestStatus.CANCELLED: "отменена",
}
# `done` с примечанием персонала — «выполнено частично» (spec 0021 П-4).
_PARTIAL_WORD = "выполнена частично"
_MARKS: dict[requests_api.RequestStatus, str] = {
    requests_api.RequestStatus.IN_PROGRESS: "🏃",
    requests_api.RequestStatus.DONE: "✅",
    requests_api.RequestStatus.CANCELLED: "❌",
}
_PARTIAL_MARK = "⚠️"


def status_text(request: requests_api.ServiceRequestRead) -> str:
    """Статус заявки словами: «в работе», «выполнена», «выполнена частично», «отменена»."""
    if _is_partial(request):
        return _PARTIAL_WORD
    return _STATUS_WORDS[request.status]


def render(body: str, request: requests_api.ServiceRequestRead) -> str:
    """Текст карточки: заголовок со статусом, тело, затем ход или итог.

    Для статуса `new` — ровно прежнее уведомление о новой заявке. Открытая заявка
    заканчивается строкой «Ход:» с командами под её статус, закрытая — причиной
    и примечанием персонала, если они есть.
    """
    if request.status in (requests_api.RequestStatus.NEW, requests_api.RequestStatus.IN_PROGRESS):
        return f"{_header(request)}\n{body}\n\n{_action_line(request)}"
    outcome = [line for line in (staff_cancel.reason_line(request), _note_line(request)) if line]
    text = f"{_header(request)}\n{body}"
    return f"{text}\n\n" + "\n".join(outcome) if outcome else text


def body_of(sent_text: str) -> str | None:
    """Тело из текста уведомления, как оно ушло (`render` при статусе `new`).

    Первая строка — заголовок, последний абзац — «Ход:». Тело между ними; суть
    гостя может нести пустые строки, поэтому абзац ищется с конца. None — текст
    не похож на карточку: тогда меняются только кнопки, как до #92.
    """
    _, has_header, rest = sent_text.partition("\n")
    body, has_action, _ = rest.rpartition("\n\n")
    if not has_header or not has_action or not body:
        return None
    return body


async def refresh(
    request: requests_api.ServiceRequestRead,
    sender: TelegramSender,
    *,
    pressed: tuple[str, str] | None = None,
) -> None:
    """Перерисовать карточку и кнопки напоминаний под текущий статус заявки (best-effort).

    Кнопки стоят не только под карточкой, но и под напоминаниями о невзятой и
    зависшей заявке (spec 0028): у напоминаний меняются только кнопки — все разом,
    откуда бы ни пришёл переход (issue #235), иначе одна клавиатура всегда
    протухшая. `pressed` — (чат, сообщение) нажатой кнопки: её клавиатура
    перерисовывается, даже если сообщения нет среди известных. Сбой Bot API
    перехода не отменяет: устаревшие кнопки гасит карта переходов.
    """
    markup = keyboards.keyboard_for_status(
        request.id, request.status, reopenable=await requests_api.reopen_allowed(request)
    )
    card = await load_staff_notification_target(request.id)
    done: set[tuple[str, str]] = set()
    if card is not None:
        await _edit_card(card, request, markup, sender)
        done.add((card.chat_id, card.message_id))
    others = await load_staff_reminder_targets(request.id)
    if pressed is not None:
        others.append(pressed)
    for chat_id, message_id in others:
        if (chat_id, message_id) not in done:
            await _edit_keyboard(chat_id, message_id, markup, sender)
            done.add((chat_id, message_id))


def register(*, sender: TelegramSender) -> None:
    """Подписать перерисовку карточки на `request.status_changed` — зовёт `worker.py`."""

    async def on_request_status_changed(event: requests_api.RequestStatusChanged) -> None:
        await refresh_on_status_changed(event, sender=sender)

    subscribe(requests_api.RequestStatusChanged, on_request_status_changed)


async def refresh_on_status_changed(
    event: requests_api.RequestStatusChanged, *, sender: TelegramSender
) -> None:
    """Карточка и кнопки — под текущий статус заявки (а не под статус события): повтор
    доставки и опоздавшее событие рисуют то же, что есть сейчас (P-8). Best-effort, как
    `refresh`: сбой не роняет событие, иначе ретрай задержал бы соседних подписчиков."""
    try:
        if await load_staff_notification_target(event.request_id) is None and not (
            await load_staff_reminder_targets(event.request_id)
        ):
            return  # заявка в чат службы не уходила — перерисовывать нечего
        await refresh(await requests_api.get_request(event.request_id), sender)
    except Exception:
        logger.warning("staff_card_refresh_failed", request_id=str(event.request_id), exc_info=True)


async def _edit_card(
    card: StaffNotification,
    request: requests_api.ServiceRequestRead,
    markup: dict[str, object] | None,
    sender: TelegramSender,
) -> None:
    body = body_of(card.text) if card.text else None
    if body is None:
        await _edit_keyboard(card.chat_id, card.message_id, markup, sender)
        return
    try:
        await sender.edit_message_text(card.chat_id, card.message_id, render(body, request), markup)
    except Exception as error:  # best-effort: карточка — удобство, не инвариант
        # Текст не принят (длина, «не изменилось») — кнопки всё равно под статус.
        logger.info("staff_card_refresh_failed", error=str(error))
        await _edit_keyboard(card.chat_id, card.message_id, markup, sender)
        return
    logger.info("staff_card_refreshed", request_id=str(request.id), status=request.status.value)


async def _edit_keyboard(
    chat_id: str, message_id: str, markup: dict[str, object] | None, sender: TelegramSender
) -> None:
    try:
        await sender.edit_message_reply_markup(chat_id, message_id, markup)
    except Exception as error:  # best-effort: кнопки — удобство, не инвариант
        logger.info("staff_keyboard_refresh_failed", error=str(error))


def _header(request: requests_api.ServiceRequestRead) -> str:
    """Шапка: «🔔 Новая заявка #N» у новой, иначе «<значок> Заявка #N — <статус>»."""
    label = f" #{request.daily_number}" if request.daily_number is not None else " от гостя"
    if request.status is requests_api.RequestStatus.NEW:
        header = f"🔔 Новая заявка{label}"
    else:
        mark = _PARTIAL_MARK if _is_partial(request) else _MARKS[request.status]
        header = f"{mark} Заявка{label} — {status_text(request)}"
    is_open = request.status in (
        requests_api.RequestStatus.NEW,
        requests_api.RequestStatus.IN_PROGRESS,
    )
    # Срочность (spec 0034 §5) кричит, пока заявка открыта; у закрытой — шум.
    return (_URGENT_MARK if request.is_urgent and is_open else "") + header


def _is_partial(request: requests_api.ServiceRequestRead) -> bool:
    return request.status is requests_api.RequestStatus.DONE and bool(request.resolution_note)


def _action_line(request: requests_api.ServiceRequestRead) -> str:
    """Команды под статус: номер `#N` — аргумент; у заявки без номера — её id."""
    new = request.status is requests_api.RequestStatus.NEW
    number = request.daily_number
    if number is None:
        verbs = "/start · /done · /cancel" if new else "/done · /cancel"
        return f"id: {request.id}\nХод: {verbs} + этот id."
    if new:
        return f"Ход: /start {number} (взять в работу) · /done {number} · /cancel {number}"
    return f"Ход: /done {number} · /cancel {number}"


def _note_line(request: requests_api.ServiceRequestRead) -> str | None:
    return f"Примечание: {request.resolution_note}" if request.resolution_note else None
