"""Команды и кнопки персонала в staff-чате (Task 0017, ADR-011, spec 0021 П-2/П-4).

Заглушка кабинета персонала (Phase 1) для walking skeleton: сотрудник двигает
заявку по жизненному циклу в чате `TELEGRAM_STAFF_CHAT_ID`. Все пути — кнопки,
команды, реплаи — зовут один и тот же `requests.change_request_status`: карта
переходов `STATUS_TRANSITIONS` не обходится (P-5, DoD #38).

    /start  <#N>          new → in_progress («взять в работу»)
    /done   <#N> [текст]   in_progress → done (+примечание «что не сделано»)
    /cancel <#N> <текст>   * → cancelled с причиной «Другое» (spec 0057 §2);
                           без текста — подсказка: причина обязательна

`/assign` упразднён вместе со статусом assigned (ADR-013): на эту команду бот
отвечает подсказкой «сразу /start» — переучивание, не молчание.

Ноль ручного ввода (issue #38 п.2–3):
- inline-кнопки под уведомлением о заявке (`keyboards.py`) — нажатие исполняет
  переход, бот отвечает тостом и перерисовывает карточку заявки — текст и кнопки
  под новый статус (`staff_card.py`, issue #92); строкой в группу — только итог
  закрытия;
- команда ответом (reply) на уведомление — заявка резолвится по
  `external_message_id` уведомления (обратный поиск по ключам `messages`),
  причём ТОЛЬКО среди сообщений своего чата: номера сообщений у чатов служб
  свои и постоянно совпадают (spec 0026, issue #206);
- «⚠️ Готово частично» — бот задаёт вопрос (ForceReply), ответ-реплай персонала
  становится примечанием `resolution_note` и закрывает заявку (spec 0021 П-4),
  а остаток уходит новой заявкой в очередь службы (spec 0079 §2.4);
- «❌ Отменить» — список причин под тем же сообщением, «Другое» — тот же вопрос
  с ForceReply (spec 0057 §2, `staff_cancel.py`);
- «↩️ Вернуть в работу» под выполненной — сутки после закрытия, «Готово» нажали
  не на той заявке (spec 0080 §3, `requests.reopen_request`);
- `#N` у нескольких незакрытых заявок (номер за сутки повторился) — ответ
  списком с кнопкой на каждого кандидата: тап исполняет ту же команду
  (spec 0021 П-2 п.5, #83, `staff_pick.py`).

Подтверждение гостю идёт НЕ отсюда, а подписчиком `request.status_changed`
(`notifications.py`, P-6). Граница службы — по чату (spec 0074 §4,
`staff_scope.py`): чат службы ведёт только заявки своих категорий, общий чат и
чат сводки — любые. Личности у команды нет — «кто сделал» пишется в логи
(`actor_external_id`).
"""

from __future__ import annotations

import uuid

from hospitality.channels.base import MessageKind, NormalizedMessage
from hospitality.channels.common.store import (
    load_request_id_for_staff_message,
    load_staff_prompt,
)
from hospitality.channels.telegram import (
    keyboards,
    staff_cancel,
    staff_card,
    staff_pick,
    staff_scope,
)
from hospitality.channels.telegram.client import TelegramSender
from hospitality.channels.telegram.outbound import ReplyDelivery, send_reply
from hospitality.modules.requests import api as requests_api
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.pii import mask_payment_card_numbers

logger = get_logger(module=__name__)

# Команда (verb без «/») → целевой статус перехода.
_STATUS_BY_VERB: dict[str, requests_api.RequestStatus] = {
    "start": requests_api.RequestStatus.IN_PROGRESS,
    "done": requests_api.RequestStatus.DONE,
    "cancel": requests_api.RequestStatus.CANCELLED,
}

# Команды, у которых хвост после номера — примечание закрытия (spec 0021 П-4).
_VERBS_WITH_NOTE = frozenset({"done", "cancel"})

_HELP = (
    "Команды службы: /start <#N> (взять в работу) · /done <#N> [что не сделано] · "
    "/cancel <#N> <причина> (или кнопка «❌ Отменить» — причины списком). "
    "Номер #N — из уведомления (принимается и полный id); "
    "команду можно отправить ответом на уведомление — тогда номер не нужен."
)

# Вопрос с ForceReply (вид ключа из `store.STAFF_PROMPT_KINDS`) → (переход, вопрос,
# тост ожидания): «что не сделано?» (spec 0021 П-4) и «почему отменяете?» (spec 0057 §2).
_PROMPTS: dict[str, tuple[requests_api.RequestStatus, str, str]] = {
    "note_prompt": (
        requests_api.RequestStatus.DONE,
        "Заявка {label}: что не сделано и почему? Ответьте на это сообщение — "
        "остаток уйдёт новой заявкой в очередь службы.",
        "Жду примечание к {label} ответом на вопрос.",
    ),
    "cancel_prompt": (
        requests_api.RequestStatus.CANCELLED,
        staff_cancel.CANCEL_QUESTION,
        staff_cancel.CANCEL_WAITING,
    ),
}

# Ответ на упразднённый /assign (ADR-013): персонал недели пользовался старой
# схемой — молчание выглядело бы поломкой, подсказка переучивает.
_ASSIGN_RETIRED = "Шаг /assign упразднён — сразу берите в работу: /start <#N>."

# Потолок дневного номера `#N`: номер живёт в пределах суток одного отеля, где
# заявок сотни (пилот — 310 номеров), поэтому пять цифр — запас на порядок. Он же
# щит: см. `_is_daily_number` (issue #203, NG-3).
_MAX_DAILY_NUMBER_DIGITS = 5

# Понятная персоналу расшифровка ожидаемых ошибок сервиса (R-8, каталог errors.md).
_ERROR_HINTS = {
    requests_api.ERR_REQUESTS_REQUEST_NOT_FOUND: "Заявка не найдена.",
    requests_api.ERR_REQUESTS_FOREIGN_SERVICE: staff_scope.FOREIGN_SERVICE_HINT,
    requests_api.ERR_REQUESTS_INVALID_STATUS_TRANSITION: (
        "Недопустимый переход — заявка уже в другом состоянии."
    ),
    requests_api.ERR_REQUESTS_REOPEN_NOT_ALLOWED: (
        "Эту заявку уже не вернуть в работу. Заведите новую."
    ),
    requests_api.ERR_REQUESTS_COMPLAINT_CARD: (
        "Это карточка жалобы — её ведут в кабинете, в разделе «Жалобы»."
    ),
}


async def handle_staff_message(
    conversation_id: uuid.UUID,
    normalized: NormalizedMessage,
    *,
    sender: TelegramSender,
    correlation_id: str,
) -> None:
    """Обработать входящее из staff-чата (внутри `tenant_context`).

    Бот реагирует ТОЛЬКО на команды («/…»), нажатия кнопок и ответы-реплаи на
    свой вопрос о примечании. Обычная переписка персонала (и не-текст) остаётся
    без ответа: иначе бот спамит живую группу, её мьютят, и вместе со спамом
    теряются уведомления о заявках (S-2, #38 п.4).
    """
    if normalized.kind is MessageKind.CALLBACK:
        await _handle_callback(
            conversation_id, normalized, sender=sender, correlation_id=correlation_id
        )
        return
    if normalized.kind is not MessageKind.TEXT or normalized.text is None:
        return
    # Команда разбирается из СЫРОГО текста (spec 0031 §2): маскирование карт
    # раз на ~500 калечит uuid заявки в `/done <id>`, и сотрудник получает
    # «Не разобрал» на верную команду (issue #172). Всё, что дальше хранится
    # или уходит гостю, по-прежнему берётся из маскированного `normalized.text`.
    # Фолбэк стоит ради типа (`raw_text: str | None`) и недостижим: `raw_text`
    # заполняет тот же валидатор, что маскирует `text`, — непустой `text` даёт
    # непустой `raw_text`. При `text=""` валидатор кладёт `raw_text=""` и правый
    # операнд `or` действительно выбирается, но обе ветки дают одну и ту же
    # пустую строку (строка выше отсеивает только `None`). Сработает по иной
    # причине — вернётся #172 («Не разобрал» на верную команду), но не утечка:
    # маскированный текст безопаснее сырого (ревью PR #202).
    command_text = normalized.raw_text or normalized.text
    if command_text.lstrip().startswith("/"):
        reply = await _run_command(conversation_id, command_text, normalized, sender=sender)
        if isinstance(reply, staff_pick.PickReply):
            await send_reply(
                conversation_id,
                normalized.chat_id,
                reply.text,
                sender=sender,
                correlation_id=correlation_id,
                idempotency_key=reply.idempotency_key,
                reply_markup=reply.reply_markup,
            )
            return
        await send_reply(
            conversation_id, normalized.chat_id, reply, sender=sender, correlation_id=correlation_id
        )
        return
    # Обычный текст: единственный смысл — ответ-реплай на наш вопрос «что не
    # сделано?» или «почему отменяете?» (ForceReply, spec 0021 П-4, spec 0057 §2).
    # Всё остальное — молчание (S-2).
    prompt = await _prompt_target(conversation_id, normalized)
    if prompt is None:
        return
    request_id, target = prompt
    cancelled = target is requests_api.RequestStatus.CANCELLED
    _, reply = await _apply_transition(
        request_id,
        target,
        resolution_note=normalized.text,
        cancel_reason=requests_api.CancelReason.OTHER if cancelled else None,
        normalized=normalized,
        sender=sender,
        allowed=await staff_scope.chat_category_ids(normalized.chat_id),
    )
    await send_reply(
        conversation_id, normalized.chat_id, reply, sender=sender, correlation_id=correlation_id
    )


async def _handle_callback(
    conversation_id: uuid.UUID,
    normalized: NormalizedMessage,
    *,
    sender: TelegramSender,
    correlation_id: str,
) -> None:
    """Нажатие inline-кнопки: переход или вопрос о примечании (spec 0021 П-2/П-4).

    Ошибки отвечаются ТОСТОМ (answerCallbackQuery), а не сообщением в группу:
    устаревшая кнопка не должна спамить чат. Успешный переход — тост и
    перерисованная карточка заявки (`staff_card`, issue #92); строка-итог в чат —
    только у закрытия, «взять в работу» проходит тихо.
    """
    parsed = keyboards.parse_callback_data(normalized.text or "")
    if parsed is None:
        await _toast(
            sender, normalized, "Кнопка устарела — используйте команды: /start /done /cancel."
        )
        return
    request_id, action, reason = parsed.request_id, parsed.action, parsed.reason
    allowed = await staff_scope.chat_category_ids(normalized.chat_id)
    logger.info(
        "staff_callback_received",
        action=action.value,
        request_id=str(request_id),
        actor=normalized.actor_external_id,
        cancel_reason=reason.value if reason is not None else None,
    )

    if action is keyboards.CallbackAction.PICK:
        await _handle_pick(
            conversation_id,
            normalized,
            request_id,
            allowed,
            sender=sender,
            correlation_id=correlation_id,
        )
        return
    if action is keyboards.CallbackAction.DONE_NOTE or reason is requests_api.CancelReason.OTHER:
        kind = "note_prompt" if action is keyboards.CallbackAction.DONE_NOTE else "cancel_prompt"
        await _ask_note(
            conversation_id,
            request_id,
            normalized,
            kind=kind,
            allowed=allowed,
            sender=sender,
            correlation_id=correlation_id,
        )
        return
    if action in (keyboards.CallbackAction.CANCEL, keyboards.CallbackAction.BACK):
        await _swap_keyboard(
            request_id,
            normalized,
            allowed,
            sender=sender,
            reasons=action is keyboards.CallbackAction.CANCEL,
        )
        return

    reopen = action is keyboards.CallbackAction.REOPEN
    applied, reply = await _apply_transition(
        request_id,
        requests_api.RequestStatus.IN_PROGRESS if reopen else keyboards.STATUS_BY_ACTION[action],
        resolution_note=None,
        cancel_reason=reason,
        normalized=normalized,
        sender=sender,
        allowed=allowed,
        toast=True,
        reopen=reopen,
    )
    if not applied:
        return  # ошибка уже отвечена тостом — не спамим группу (S-2)
    if not reopen and keyboards.STATUS_BY_ACTION[action] is requests_api.RequestStatus.IN_PROGRESS:
        # «Взять в работу» — тихо (issue #92): тост нажавшему и перерисованная
        # карточка; строкой в группу уходит итог закрытия — и возврат в работу:
        # закрытие группа видела строкой, иначе оно осталось бы последним словом.
        return
    await send_reply(
        conversation_id, normalized.chat_id, reply, sender=sender, correlation_id=correlation_id
    )


async def _handle_pick(
    conversation_id: uuid.UUID,
    normalized: NormalizedMessage,
    request_id: uuid.UUID,
    allowed: frozenset[uuid.UUID] | None,
    *,
    sender: TelegramSender,
    correlation_id: str,
) -> None:
    """Кнопка кандидата неоднозначного `#N` (spec 0021 П-2 п.5, #83).

    Исполняет команду ответа, под которым нажата, — с её примечанием — над
    выбранной заявкой, тем же путём, что команда с однозначным номером.
    `/cancel #N` без причины открывает список причин под этим же ответом.
    """
    pick = await staff_pick.load(conversation_id, normalized)
    if pick is None:
        await _toast(sender, normalized, staff_pick.PICK_STALE)
        return
    target = _STATUS_BY_VERB[pick.verb]
    cancelled = target is requests_api.RequestStatus.CANCELLED
    if cancelled and pick.note is None:
        await _swap_keyboard(request_id, normalized, allowed, sender=sender, reasons=True)
        return
    applied, reply = await _apply_transition(
        request_id,
        target,
        resolution_note=pick.note,
        cancel_reason=requests_api.CancelReason.OTHER if cancelled else None,
        normalized=normalized,
        sender=sender,
        allowed=allowed,
        toast=True,
        pressed_under_notification=False,
    )
    if not applied:
        return  # ошибка отвечена тостом, кнопки остались — можно выбрать другую
    await staff_pick.clear_buttons(normalized, sender)
    await send_reply(
        conversation_id, normalized.chat_id, reply, sender=sender, correlation_id=correlation_id
    )


async def _swap_keyboard(
    request_id: uuid.UUID,
    normalized: NormalizedMessage,
    allowed: frozenset[uuid.UUID] | None,
    *,
    sender: TelegramSender,
    reasons: bool,
) -> None:
    """Список причин отмены или снова кнопки статуса под нажатым сообщением (spec 0057 §2)."""
    try:
        request = await requests_api.get_request(request_id)
    except AppError as error:
        await _toast(sender, normalized, _ERROR_HINTS.get(error.code, error.message))
        return
    if staff_scope.is_foreign(request, allowed):
        await _toast(sender, normalized, staff_scope.FOREIGN_SERVICE_HINT)
        return
    toast = await staff_cancel.swap_keyboard(
        request, _label(request), normalized, sender, reasons=reasons
    )
    await _toast(sender, normalized, toast)


async def _ask_note(
    conversation_id: uuid.UUID,
    request_id: uuid.UUID,
    normalized: NormalizedMessage,
    *,
    kind: str,
    allowed: frozenset[uuid.UUID] | None,
    sender: TelegramSender,
    correlation_id: str,
) -> None:
    """Вопрос персоналу с ForceReply: «Готово частично» (spec 0021 П-4) или
    «Другое» в списке причин отмены (spec 0057 §2) — `kind` из `_PROMPTS`.

    Ответ-реплай на этот вопрос закрывает заявку с примечанием (`_prompt_target`
    находит её и переход по ключу `staff:<kind>:<id>:…`). Ожидание нигде не
    персистится: не ответили — заявка осталась открытой, кнопка задаёт вопрос снова.

    Вопрос уходит каноном `send_reply` (#296): при сбое Bot API он встаёт в дожим
    вместе с ForceReply и тем же ключом, а `external_message_id` — опора обратного
    поиска — запишется в момент дожима; раньше ответить на вопрос и нельзя.
    """
    try:
        request = await requests_api.get_request(request_id)
    except AppError as error:
        await _toast(sender, normalized, _ERROR_HINTS.get(error.code, error.message))
        return
    if staff_scope.is_foreign(request, allowed):
        await _toast(sender, normalized, staff_scope.FOREIGN_SERVICE_HINT)
        return
    label = _label(request)
    _, question, waiting = _PROMPTS[kind]
    # Ключ несёт id заявки — по нему ответ-реплай найдёт её (обратный поиск).
    # Суффикс callback_id делает ключ уникальным на каждое нажатие кнопки.
    outcome = await send_reply(
        conversation_id,
        normalized.chat_id,
        question.format(label=label),
        sender=sender,
        correlation_id=correlation_id,
        idempotency_key=f"staff:{kind}:{request_id}:{normalized.callback_id}",
        reply_markup={"force_reply": True},
    )
    if outcome.delivery is ReplyDelivery.LOST or (
        outcome.delivery is ReplyDelivery.SENT and outcome.external_message_id is None
    ):
        # Вопроса не будет (ERR-TELEGRAM-006 уже в логе) или ответ-реплай на него
        # не с чем связать: обратный поиск идёт по external_message_id. Просим
        # повторить, иначе ответ персонала потерялся бы молча.
        logger.warning(
            "staff_note_prompt_unlinkable", request_id=str(request_id), delivery=outcome.delivery
        )
        await _toast(sender, normalized, "Не смог задать вопрос — повторите нажатие.")
        return
    await _toast(sender, normalized, waiting.format(label=label))


async def _run_command(
    conversation_id: uuid.UUID,
    text: str,
    normalized: NormalizedMessage,
    *,
    sender: TelegramSender,
) -> str | staff_pick.PickReply:
    """Разобрать и исполнить команду; вернуть текст ответа персоналу.

    `text` — сырой текст сообщения (`raw_text`), а не `normalized.text`: см.
    развилку в `handle_staff_message`. Из него берётся только адрес заявки —
    примечание закрытия проходит канон маскирования в `_join_note`.
    `conversation_id` нужен команде-реплаю: заявку ищут в чате самой команды
    (issue #206).
    """
    parts = text.strip().split()
    if not parts:
        return _HELP
    # В группах Telegram дописывает @botusername к команде — отбрасываем.
    verb = parts[0].split("@", 1)[0].lstrip("/").lower()
    if verb == "assign":
        return _ASSIGN_RETIRED
    target = _STATUS_BY_VERB.get(verb)
    if target is None:
        return _HELP

    allowed = await staff_scope.chat_category_ids(normalized.chat_id)
    resolved = await _resolve_target(conversation_id, parts, normalized, verb, allowed)
    if not isinstance(resolved, tuple):
        return resolved  # готовый ответ персоналу: не найдено / кандидаты / кривой ввод
    request_id, note = resolved
    if verb not in _VERBS_WITH_NOTE:
        note = None  # /start примечания не несёт
    cancel_reason = None
    if target is requests_api.RequestStatus.CANCELLED:
        # Причина обязательна (spec 0057 §2): текст команды — причина «Другое»,
        # без текста — подсказка вместо отмены.
        if note is None:
            return await _cancel_hint(request_id, allowed)
        cancel_reason = requests_api.CancelReason.OTHER
    _, reply = await _apply_transition(
        request_id,
        target,
        resolution_note=note,
        cancel_reason=cancel_reason,
        normalized=normalized,
        sender=sender,
        allowed=allowed,
    )
    return reply


async def _cancel_hint(request_id: uuid.UUID, allowed: frozenset[uuid.UUID] | None) -> str:
    try:
        request = await requests_api.get_request(request_id)
    except AppError as error:
        return f"Не получилось ({error.code}): {_ERROR_HINTS.get(error.code, error.message)}"
    if staff_scope.is_foreign(request, allowed):
        return staff_scope.FOREIGN_SERVICE_HINT
    return staff_cancel.reason_hint(request, _label(request))


async def _resolve_target(
    conversation_id: uuid.UUID,
    parts: list[str],
    normalized: NormalizedMessage,
    verb: str,
    allowed: frozenset[uuid.UUID] | None,
) -> tuple[uuid.UUID, str | None] | str | staff_pick.PickReply:
    """Найти заявку команды: явный аргумент (#N/UUID) или реплай на уведомление.

    Возвращает (id, примечание-хвост) либо готовый ответ персоналу: текст или
    кандидатов неоднозначного `#N` с кнопками (#83).
    Приоритет у явного аргумента; при команде-реплае весь хвост после глагола —
    примечание (`/done кофе не принесли` ответом на уведомление, #38 п.3).
    """
    explicit = parts[1] if len(parts) > 1 else None
    if explicit is not None and (_is_daily_number(explicit) or _is_uuid(explicit)):
        note = _join_note(parts[2:])
        resolved = await _resolve_request(explicit, verb, allowed, note)
        if not isinstance(resolved, uuid.UUID):
            return resolved
        return resolved, note

    replied = await _replied_request_id(conversation_id, normalized)
    if replied is not None:
        return replied, _join_note(parts[1:])

    if explicit is None:
        return (
            f"Укажите номер заявки: /{verb} <#N> — "
            "или отправьте команду ответом на уведомление о заявке."
        )
    # Цитата уходит в группу И пишется строкой в `messages` на 90 дней, поэтому
    # цитируется только то, что дословно пережило канон в `normalized.text`:
    # разбор рвёт строку по пробелу раньше канона, и `/done 4111-1111-1111 1111`
    # даёт токен из 12 цифр — канону он не кандидат (нужно 13+), хотя весь ряд
    # тот уже схлопнул. Второго маскирования правило не вводит (P-12) — опирается
    # на уже случившееся. Канон на самой цитате — запас: токен может найтись в
    # тексте подстрокой вне закрытого куска, а до #239 общий текст проносил и
    # `/done 4111111111111111 1` (ревью PR #202, NG-3, spec 0031 §2).
    if explicit not in (normalized.text or ""):
        return (
            "Не разобрал команду — укажите номер #N из уведомления "
            "или отправьте команду ответом на само уведомление."
        )
    return (
        f"Не разобрал «{mask_payment_card_numbers(explicit)}» — укажите номер #N из уведомления "
        "или отправьте команду ответом на само уведомление."
    )


async def _apply_transition(
    request_id: uuid.UUID,
    target: requests_api.RequestStatus,
    *,
    resolution_note: str | None,
    normalized: NormalizedMessage,
    sender: TelegramSender,
    allowed: frozenset[uuid.UUID] | None,
    cancel_reason: requests_api.CancelReason | None = None,
    toast: bool = False,
    reopen: bool = False,
    pressed_under_notification: bool = True,
) -> tuple[bool, str]:
    """Единая точка перехода для команд, кнопок и примечаний-реплаев (P-5).

    Возвращает (применён ли переход, текст-итог). Успех: перерисовать карточку
    заявки под новый статус (`staff_card`, best-effort) + строка-итог. Ошибка:
    понятный текст; при нажатой кнопке — ещё и тост (в группу его не шлют —
    устаревшая кнопка не должна спамить чат, S-2). `allowed` — службы чата
    (`staff_scope`): заявку чужой службы домен отвергает ERR-REQUESTS-007.
    `pressed_under_notification=False` — кнопка нажата не под уведомлением
    (кандидат `#N`, #83): нажатое сообщение не трогается (его кнопки гасит
    `staff_pick`), карточка ищется по заявке, как у команды.
    """
    try:
        updated, remainder = await _transition(
            request_id,
            target,
            resolution_note=resolution_note,
            cancel_reason=cancel_reason,
            allowed=allowed,
            reopen=reopen,
        )
    except AppError as error:
        logger.info("staff_command_rejected", target=target.value, error_code=error.code)
        hint = _ERROR_HINTS.get(error.code, error.message)
        if toast:
            await _toast(sender, normalized, hint)
        return False, f"Не получилось ({error.code}): {hint}"

    logger.info(
        "staff_command_applied",
        target=target.value,
        request_id=str(request_id),
        actor=normalized.actor_external_id,
        with_note=resolution_note is not None,
        cancel_reason=cancel_reason.value if cancel_reason is not None else None,
    )
    status = staff_card.status_text(updated)
    if toast:
        await _toast(sender, normalized, f"Заявка {_label(updated)} — {status}.")
    pressed = (
        (normalized.chat_id, normalized.reply_to.external_message_id)
        if pressed_under_notification
        and normalized.kind is MessageKind.CALLBACK
        and normalized.reply_to is not None
        else None
    )
    await staff_card.refresh(updated, sender, pressed=pressed)
    result = f"Заявка {_label(updated)} «{updated.summary}» — {status}."
    reason_line = staff_cancel.reason_line(updated)
    if reason_line is not None:
        result += f"\n{reason_line}"
    if updated.resolution_note:
        result += f"\nПримечание: {updated.resolution_note}"
    if remainder is not None:
        result += f"\nОстаток — заявка {_label(remainder)}"
    return True, result


async def _transition(
    request_id: uuid.UUID,
    target: requests_api.RequestStatus,
    *,
    resolution_note: str | None,
    cancel_reason: requests_api.CancelReason | None,
    allowed: frozenset[uuid.UUID] | None,
    reopen: bool = False,
) -> tuple[requests_api.ServiceRequestRead, requests_api.ServiceRequestRead | None]:
    """Переход и остаток, если он заведён; `reopen` — «↩️ Вернуть в работу» (spec 0080).

    «Готово» с примечанием здесь — «⚠️ Готово частично» или `/done <#N> <текст>`,
    то есть «сделано не всё»: остаток уходит новой заявкой в очередь службы
    всегда (spec 0079 §2.4). Галочки, как в кабинете, у чата нет; ненужный
    остаток отменяют обычной отменой.
    """
    if reopen:
        return await requests_api.reopen_request(request_id, allowed_category_ids=allowed), None
    if target is requests_api.RequestStatus.DONE and resolution_note and resolution_note.strip():
        outcome = await requests_api.complete_with_remainder(
            request_id, resolution_note=resolution_note, allowed_category_ids=allowed
        )
        return outcome.closed, outcome.remainder
    updated = await requests_api.change_request_status(
        request_id,
        target,
        resolution_note=resolution_note,
        cancel_reason=cancel_reason,
        allowed_category_ids=allowed,
    )
    return updated, None


async def _prompt_target(
    conversation_id: uuid.UUID, normalized: NormalizedMessage
) -> tuple[uuid.UUID, requests_api.RequestStatus] | None:
    """Заявка и переход для ответа-реплая на вопрос бота (`_PROMPTS`).

    Переход берётся из ключа вопроса, не из его текста: оба вопроса кончаются
    «Ответьте на это сообщение», и ответ на «почему отменяете?» не должен
    закрыть заявку как «выполнено». None — сообщение не ответ на наш вопрос
    (обычная переписка группы, бот молчит). Реплай на само уведомление без
    команды — тоже молчание: намерение неочевидно, есть кнопки и команды.
    """
    if normalized.reply_to is None:
        return None
    replied_text = normalized.reply_to.text or ""
    if "Ответьте на это сообщение" not in replied_text:
        return None
    found = await load_staff_prompt(conversation_id, normalized.reply_to.external_message_id)
    if found is None:
        return None
    kind, request_id = found
    return request_id, _PROMPTS[kind][0]


async def _replied_request_id(
    conversation_id: uuid.UUID, normalized: NormalizedMessage
) -> uuid.UUID | None:
    """Заявка из reply-контекста команды (#38 п.3): уведомление или вопрос бота.

    `conversation_id` — диалог самого реплая (чат, откуда пришла команда):
    искать по одному `external_message_id` нельзя, счётчики сообщений чатов
    служб совпадают (spec 0026, issue #206).
    """
    if normalized.reply_to is None:
        return None
    return await load_request_id_for_staff_message(
        conversation_id, normalized.reply_to.external_message_id
    )


async def _resolve_request(
    raw: str, verb: str, allowed: frozenset[uuid.UUID] | None, note: str | None
) -> uuid.UUID | str | staff_pick.PickReply:
    """Разобрать явный аргумент команды — дневной номер `#N` или UUID.

    Возвращает `uuid.UUID` (заявка найдена однозначно) либо готовый ответ
    персоналу: «не найдена» или кандидатов неоднозначного номера с кнопками
    (`note` уходит в их ответ). Ведущий `#` допускается (`/done #12`).

    Признак «это номер» — тот же `_is_daily_number`, что и у вызывающей стороны:
    второй экземпляр предиката (здесь стоял свой `isdigit()`) разошёлся бы с
    щитом молча, а ровно этим и жила находка ревью PR #202.
    """
    if _is_daily_number(raw):
        return await _resolve_by_daily_number(int(raw.lstrip("#")), verb, allowed, note)
    return uuid.UUID(raw)  # вызывающая сторона уже проверила _is_uuid


async def _resolve_by_daily_number(
    number: int, verb: str, allowed: frozenset[uuid.UUID] | None, note: str | None
) -> uuid.UUID | str | staff_pick.PickReply:
    """Найти незакрытую заявку служб чата по дневному номеру `#N`.

    Одна — её id; ни одной — сообщение; несколько (номер за сутки повторился) —
    список кандидатов с кнопками (issue #38: номер — метка, не ключ, поэтому
    неоднозначность разрешает человек; #83 — тапом, а не набором полного id).
    Заявки чужих служб чат службы не видит (spec 0074 §4): `/done 1` из чата
    уборки находит #1 уборки.
    """
    matches = [
        match
        for match in await requests_api.find_open_requests_by_daily_number(number)
        if not staff_scope.is_foreign(match, allowed)
    ]
    if not matches:
        return f"Заявка #{number} среди незакрытых не найдена."
    if len(matches) > 1:
        logger.info("staff_pick_offered", verb=verb, candidates=len(matches))
        return staff_pick.build(number, verb, matches, note)
    return matches[0].id


async def _toast(sender: TelegramSender, normalized: NormalizedMessage, text: str) -> None:
    """Ответ нажавшему кнопку (best-effort): без него Telegram крутит «часики»."""
    if normalized.callback_id is None:
        return
    try:
        await sender.answer_callback_query(normalized.callback_id, text)
    except Exception as error:  # best-effort: тост — удобство, не инвариант
        logger.info("staff_toast_failed", error=str(error))


def _label(request: requests_api.ServiceRequestRead) -> str:
    """Короткое имя заявки для ответов персоналу: #N, фолбэк — префикс id."""
    if request.daily_number is not None:
        return f"#{request.daily_number}"
    return str(request.id)[:8]


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def _is_daily_number(value: str) -> bool:
    """Аргумент похож на дневной номер `#N`: десятичные цифры не длиннее потолка.

    Щит стоит на потолке, а не на перечислении того, на что аргумент похожим
    быть не должен. Разбор идёт из сырого текста (#172), и в `int()` отсюда
    уходило всё, набранное цифрами: слитный PAN, его кусок (`/done 41111111
    11111111` — карта с пробелом не по границе четвёрок), телефон. Дальше это
    `WHERE daily_number = $1` по колонке `Integer()`: 7–9 цифр возвращаются
    персоналу ответом «Заявка #… не найдена» и ложатся строкой в `messages` на
    90 дней, а 10+ драйвер отбивает исключением, чей ТЕКСТ несёт набранные
    цифры целиком, — оттуда они идут в JSON-лог `unhandled_error` и в Sentry
    (`stack_frame_variables=False` в `shared/sentry.py` снимает локалы
    фреймов, но не текст исключения), вебхук отдаёт 500, а повтор от Telegram
    глушит дедупликация — команда исчезает молча. Перечисление форм карты этот
    класс не закрывает: три прохода ревью PR #202 нашли по форме каждый.
    Потолок закрывает целиком — у дневного номера он есть по природе (сутки
    одного отеля), и токен длиннее номером заявки не считается никогда: ни кусок
    карты, ни телефон (issue #203, NG-3).

    `isdecimal()`, а не `isdigit()`: последний истинен и для надстрочных («²»),
    на которых падает уже сам `int()` — второй вход в тот же отказ (#203).

    Проверка канона оставлена запасом: при нынешнем потолке ряд из пяти цифр
    кандидатом в PAN (13–19 цифр) не бывает, но если потолок поднимут, слитный
    PAN останется отвергнутым.

    UUID эта проверка не касается: ~0,2 % из них Луна-валидны, и отказ по ней
    вернул бы регрессию #172.
    """
    digits = value.lstrip("#")
    return (
        digits.isdecimal()
        and len(digits) <= _MAX_DAILY_NUMBER_DIGITS
        and mask_payment_card_numbers(digits) == digits
    )


def _join_note(tail: list[str]) -> str | None:
    """Хвост команды после номера — примечание закрытия; пустой — None.

    Команда разобрана из сырого текста (#172), а примечание уходит в
    `service_requests.resolution_note` — в БД и гостю. Поэтому здесь стоит тот
    же канон маскирования, что и на контракте канала: сырым из команды берётся
    только адрес заявки, хранимый текст маскируется (spec 0031 §2, NG-3).
    """
    joined = " ".join(tail).strip()
    return mask_payment_card_numbers(joined) if joined else None
