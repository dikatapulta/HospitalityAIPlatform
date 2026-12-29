"""Подписчики-уведомления Telegram (Task 0017, P-6, ADR-011).

Уведомления — подписчики доменных событий, а не вызовы из `modules/requests`
(P-6). Их регистрирует composition root воркера (`hospitality/worker.py`), как
`include_router` в `app.py`; сам модуль requests о них не знает. Оба выполняются в
`tenant_context` события (его ставит доставщик outbox) и шлют через `TelegramSender`.

- `notify_staff_on_request_created` — на `request.created`: уведомить staff-чат о
  новой заявке (+ подсказать команды закрытия).
- `notify_guest_on_request_closed` — на `request.status_changed` (терминальные
  `done`/`cancelled`): сообщить гостю итог в его чат (адрес — по `request_origins`,
  ADR-011). Доставка канал-осознанная (spec 0027 §2, `guest_delivery.py`): диалог
  telegram — push через sender; web — только запись исходящего `Message` (гость
  заберёт poll'ом); WhatsApp — свой push (spec 0102 §4.2), не ушло — «⚠️» службе.
  Идемпотентность и ключи общие. Текст отмены —
  по причине (spec 0057: у дубля сообщения нет). НА ЯЗЫКЕ ГОСТЯ:
  канонический русский текст → один вызов перевода с единственным целевым
  языком (`ai.translation.translate_for_guest`, урок #71);
  язык — с заявки (`guest_language`), фолбэк — `default_language` тенанта
  (issue #66), деградация перевода — канонический текст (spec 0021 П-1).
  Частичное выполнение (`done` + примечание персонала) — исключение: текст
  собирает модель сразу на языке гостя (`ai.closing_message`, spec 0030),
  деградация — шаблон «выполнена частично» + «От персонала: …».
- `notify_staff_on_conversation_escalated` — на `conversation.escalated`
  (spec 0022, issue #36): staff-чат узнаёт, что гостю пообещали человека
  (`NEEDS_HUMAN` / деградация §7.8 / ЧП-перехват spec 0034). БЕЗ LLM намеренно: в случае
  `llm_unavailable` причина эскалации и есть недоступность ИИ — путь обязан
  не зависеть от него вовсе; персонал видит оригинал реплики гостя.
- `notify_staff_on_request_cancelled_by_guest` — на `request.status_changed`
  (`cancelled` + `initiator=guest`, spec 0025, issue #40): staff-чат узнаёт,
  что гость отменил свою заявку, кнопки исходного уведомления снимаются.
  Гостю уведомление о ЕГО СОБСТВЕННОЙ отмене при этом не шлётся.

Адресат staff-уведомления (spec 0026, issue #80): чат службы по КАТЕГОРИИ
заявки (`TenantConfig.staff_chats_by_category`), фолбэк — дефолтный чат
инсталляции (`TELEGRAM_STAFF_CHAT_ID`, аргумент `default_staff_chat_id`).
Само правило и его деградация живут в `routing.py` — общем для всех, кто пишет
персоналу (spec 0028: у напоминаний о невзятых заявках адресат тот же).
Эскалация категории не имеет (и не может иметь: половина случаев — недоступный
LLM) и всегда идёт в дефолтный чат — «уровень выше».

Идемпотентность (P-8, at-least-once ADR-005): исход фиксируется исходящим `Message`
с естественным ключом; повторная доставка события уведомление не дублирует. Сбой
ОТПРАВКИ пробрасывается — воркер ретраит с backoff (ADR-009); ключ гасит дубль на
штатной пере-доставке.
"""

from __future__ import annotations

import uuid

from hospitality.ai import closing_message, translation
from hospitality.ai.escalation import EscalationReason
from hospitality.ai.gateway.api import Deadline, LlmProvider
from hospitality.channels.common.events import ConversationEscalated
from hospitality.channels.common.guest_push import GuestNotice, GuestNoticeKind
from hospitality.channels.common.store import (
    ensure_conversation,
    load_conversation_address,
    load_request_origin_conversation,
    notification_already_sent,
    record_outbound_message,
)
from hospitality.channels.telegram import guest_fallback, keyboards, staff_card
from hospitality.channels.telegram.client import TelegramSender
from hospitality.channels.telegram.guest_delivery import deliver_to_guest
from hospitality.channels.telegram.normalize import CHANNEL
from hospitality.channels.telegram.routing import (
    ERR_TELEGRAM_STAFF_CHAT_NOT_CONFIGURED,
    category_name,
    current_correlation_id,
    log_routing,
    resolve_category,
    staff_chat_for_category,
)
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import load_tenant_config
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.events import subscribe
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)


def register(
    *,
    sender: TelegramSender,
    default_staff_chat_id: str,
    translate_provider: LlmProvider | None = None,
) -> None:
    """Подписать уведомления Telegram на доменные события (Task 0017, P-6).

    Зовётся composition root воркера (`hospitality/worker.py`); тесты зовут с
    фейк-отправителем. Замыкания связывают отправитель и ДЕФОЛТНЫЙ staff-чат с
    обработчиками — сами события их не несут; чат службы каждый подписчик
    выбирает по категории заявки (spec 0026). `translate_provider` переопределяют
    тесты (Fake); прод передаёт None → боевая модель. Один провайдер на все
    вызовы модели в уведомлениях: суть → русский для персонала (баг #71),
    статусные сообщения → язык гостя (spec 0021 П-1) и сборка текста о частичном
    выполнении (spec 0030).
    """

    async def on_request_created(event: requests_api.RequestCreated) -> None:
        await notify_staff_on_request_created(
            event,
            sender=sender,
            default_staff_chat_id=default_staff_chat_id,
            translate_provider=translate_provider,
        )

    async def on_request_status_changed(event: requests_api.RequestStatusChanged) -> None:
        # Оба уведомления идемпотентны (свои ключи): сбой второго ретраит
        # доставку события, первый на повторе гасится ключом (P-8).
        await notify_guest_on_request_closed(
            event, sender=sender, translate_provider=translate_provider
        )
        await notify_staff_on_request_cancelled_by_guest(
            event, sender=sender, default_staff_chat_id=default_staff_chat_id
        )

    async def on_conversation_escalated(event: ConversationEscalated) -> None:
        await notify_staff_on_conversation_escalated(
            event, sender=sender, default_staff_chat_id=default_staff_chat_id
        )

    subscribe(requests_api.RequestCreated, on_request_created)
    subscribe(requests_api.RequestStatusChanged, on_request_status_changed)
    subscribe(ConversationEscalated, on_conversation_escalated)


# Канонические русские шаблоны статусных сообщений гостю (spec 0021 П-1).
# Русский — исходный язык платформы; целевой язык сообщения — язык гостя
# (перевод одним вызовом), поэтому двуязычных склеек «RU / EN» здесь больше нет.
GUEST_DONE_TEXT = "Ваша заявка «{summary}» выполнена. Спасибо!"
# Заявка закрыта с примечанием персонала = выполнена частично (spec 0021 П-4:
# «частично» — исход `done`, а не отдельный статус). Штатно такой текст собирает
# модель (spec 0030); этот шаблон — деградация, поэтому он честен сам по себе:
# «выполнена» о частично выполненной заявке гость не читает даже при сбое LLM.
GUEST_DONE_PARTIAL_TEXT = (
    "Ваша заявка «{summary}» выполнена частично. Если нужно что-то ещё — напишите мне, пожалуйста."
)
GUEST_CANCELLED_TEXT = (
    "К сожалению, вашу заявку «{summary}» пришлось отменить. "
    "Если она ещё актуальна — напишите мне, пожалуйста."
)
# Отмена с причиной из списка (spec 0057 §2): свой текст, без примечания персонала.
# `other` и пустая причина — `GUEST_CANCELLED_TEXT` + «От персонала: …»; дубль
# и отмена гостем — без сообщения (`_SILENT_CANCEL_REASONS`).
_GUEST_CANCELLED_BY_REASON: dict[requests_api.CancelReason, str] = {
    requests_api.CancelReason.UNAVAILABLE: (
        "К сожалению, вашу заявку «{summary}» выполнить не получится: этого сейчас "
        "нет в наличии. Если подойдёт что-то другое — напишите мне, пожалуйста."
    ),
    requests_api.CancelReason.GUEST_DECLINED: (
        "Заявку «{summary}» закрыли — как мы поняли, она больше не нужна. "
        "Если это не так, напишите мне, пожалуйста."
    ),
    requests_api.CancelReason.NOT_PROVIDED: (
        "К сожалению, с заявкой «{summary}» отель помочь не может — такой услуги "
        "у нас нет. Если нужно что-то ещё — напишите мне, пожалуйста."
    ),
}
# Дубль: вторая такая же заявка уже в работе — «отменили» было бы неправдой.
_SILENT_CANCEL_REASONS = frozenset(
    {requests_api.CancelReason.DUPLICATE, requests_api.CancelReason.BY_GUEST}
)

# Терминальный статус → (шаблон, ключ идемпотентности). Нетерминальные переходы
# гостя не беспокоят: «взяли в работу» — внутренняя кухня службы.
GUEST_DONE_KEY_TEMPLATE = "guest:request_done:{request_id}"
_GUEST_CLOSE_TEXTS: dict[requests_api.RequestStatus, tuple[str, str]] = {
    requests_api.RequestStatus.DONE: (GUEST_DONE_TEXT, GUEST_DONE_KEY_TEMPLATE),
    requests_api.RequestStatus.CANCELLED: (
        GUEST_CANCELLED_TEXT,
        "guest:request_cancelled:{request_id}",
    ),
}


def guest_close_key(key_template: str, request_id: uuid.UUID, reopen_count: int) -> str:
    """Ключ итога гостю для закрытия заявки после `reopen_count` возвратов (spec 0080 §4).

    Выполненную возвращают в работу, и следующее «выполнена» — новое сообщение, а не
    повтор: ключ получает суффикс номера возврата. Первое закрытие — прежний ключ без
    суффикса, у уже отправленных итогов он тот же.
    """
    key = key_template.format(request_id=request_id)
    return f"{key}:{reopen_count}" if reopen_count else key


# Платформенный дефолт языка гостя, когда нет ни языка на заявке, ни конфига
# тенанта (P-11: языковые дефолты — свойство тенанта, это лишь последний рубеж).
_PLATFORM_FALLBACK_LANGUAGE = "ru"

# Потолок вызовов модели на одно событие (spec 0055 §5, #416): общий цикл воркера
# доставляет события по одному, и перевод, ждущий все попытки шлюза (≈93 с, частичное
# выполнение — вдвое дольше), держал бы за собой уведомления других гостей и служб.
NOTIFICATION_LLM_DEADLINE_SECONDS = 10.0


async def notify_staff_on_request_created(
    event: requests_api.RequestCreated,
    *,
    sender: TelegramSender,
    default_staff_chat_id: str,
    translate_provider: LlmProvider | None = None,
) -> None:
    """Уведомить чат службы о новой заявке (подписчик `request.created`).

    Адресат — чат категории заявки, фолбэк — дефолтный чат (spec 0026).
    Суть гость пишет на своём языке; персонал читает по-русски. Поэтому суть
    переводим на русский отдельным вызовом (`ai.translation`) и показываем перевод
    как «Суть», а оригинал — строкой «Гость написал» (эталон на случай осечки
    перевода, идея основателя) — обе половины только при `origin == guest_chat`
    (spec 0035 §5; заявку, заведённую персоналом, переводить не с чего). Категория
    (из конфига тенанта, уже по-русски) и номер комнаты — явными строками: по ним
    персонал действует даже без сути.
    """
    category = await resolve_category(event.category_id)
    staff_chat_id = await staff_chat_for_category(category, default_staff_chat_id)
    if not staff_chat_id:
        logger.warning(
            "telegram_staff_chat_not_configured",
            error_code=ERR_TELEGRAM_STAFF_CHAT_NOT_CONFIGURED,
            request_id=str(event.request_id),
        )
        return

    idempotency_key = f"staff:request_created:{event.request_id}"
    if await notification_already_sent(idempotency_key):
        logger.info("staff_notification_skipped_duplicate", request_id=str(event.request_id))
        return

    conversation_id = await ensure_conversation(CHANNEL, staff_chat_id)
    # Событие несёт только request_id/category_id/summary — комнату и дневной
    # номер дочитываем из заявки (как `notify_guest_on_request_closed`), иначе
    # служба не знает, куда идти (S-1, #37) и как коротко назвать заявку (S-3,
    # #38). Контракт события не расширяем ради этого (остаётся Уровень B).
    request = await requests_api.get_request(event.request_id)
    # Суть НЕ-гостевой заявки уходит в чат службы как есть (spec 0035 §5):
    # заявку, принятую по телефону, сотрудник уже написал по-русски, и перевод
    # был бы вызовом модели ради «русского на русский» — на пути, где гостя нет
    # вовсе; а строка «Гость написал» под текстом сотрудника прямо врала бы о
    # его авторстве. Источник у подписчика под рукой: заявку он и так дочитывает.
    from_guest = request.origin is requests_api.ServiceRequestOrigin.GUEST_CHAT
    summary_ru = (
        await _summary_for_staff(event.summary, translate_provider)
        if from_guest
        else event.summary.strip()
    )
    # Текст — карточка заявки (`staff_card.render`, issue #92): заголовок с дневным
    # номером `#N` (issue #38) и маркером срочности (spec 0034 §5), тело, строка
    # «Ход:». Смена статуса перерисует её, тело возьмёт из этого же текста.
    lines = [
        f"Категория: {category_name(category, event.category_id)}",
        f"Комната: {request.room_number or '—'}",
        f"Суть: {summary_ru}",
    ]
    # Оригинал — только если он отличается от перевода (гость писал не по-русски):
    # для русскоязычного гостя дублировать строку незачем.
    if from_guest and event.summary.strip() and event.summary.strip() != summary_ru:
        lines.append(f"Гость написал: {event.summary}")
    text = staff_card.render("\n".join(lines), request)
    # Отправка может упасть — тогда исключение проброшено, воркер ретраит (ключ
    # гасит дубль). Запись — только после успешной отправки (не «соврать» историей).
    # Кнопки — ноль ручного ввода (spec 0021 П-2): клавиатура статуса `new`.
    sent_id = await sender.send_message(
        staff_chat_id, text, reply_markup=keyboards.keyboard_for_status(request.id, request.status)
    )
    await record_outbound_message(
        conversation_id,
        text,
        current_correlation_id(),
        external_message_id=sent_id,
        idempotency_key=idempotency_key,
    )
    logger.info("staff_notified", request_id=str(event.request_id))
    log_routing(staff_chat_id, category, default_staff_chat_id)


# Строка причины для персонала — по-русски, без кодов (коды — в логах).
_ESCALATION_REASON_TEXTS: dict[EscalationReason, str] = {
    EscalationReason.UNKNOWN_TOOL: "Бот не смог обработать запрос.",
    EscalationReason.TOOL_EXECUTION_FAILED: "Бот не смог оформить заявку.",
    EscalationReason.LLM_UNAVAILABLE: "ИИ-консьерж недоступен — гость получил дежурный ответ.",
    EscalationReason.GUEST_REQUESTED_STAFF: "Гость попросил сотрудника — бот передал просьбу.",
    EscalationReason.EMERGENCY: (
        "Гость написал о чрезвычайной ситуации. Бот к нему НЕ подключался — "
        "распознаны только слова в сообщении. Гостю сказано не ждать ответа в чате "
        "и обратиться на ресепшен."
    ),
}

# Заголовок эскалации. У ЧП (spec 0034) он свой: сообщение о пожаре обязано
# читаться в ленте чата с первого символа, а не после третьей строки.
_ESCALATION_HEADERS: dict[EscalationReason, str] = {
    EscalationReason.EMERGENCY: "🚨 ЧП: сообщение гостя",
}
_DEFAULT_ESCALATION_HEADER = "🆘 Гостю нужен сотрудник"

# Реплика гостя обрезается: длинное сообщение упёрло бы текст в лимит Telegram
# (4096), отправка ретраилась бы впустую до ERR-EVENTS-002 — эскалация пропала бы.
_ESCALATION_QUOTE_MAX_CHARS = 400


async def notify_staff_on_conversation_escalated(
    event: ConversationEscalated,
    *,
    sender: TelegramSender,
    default_staff_chat_id: str,
) -> None:
    """Уведомить staff-чат: гостю пообещали человека (подписчик
    `conversation.escalated`, spec 0022, issue #36).

    Намеренно без LLM (перевода нет): при `llm_unavailable` причина эскалации —
    сама недоступность ИИ, путь обязан работать без него. Персонал видит
    оригинал последней реплики и суть просьбы (`action_summary` — по контракту
    инструмента уже на языке гостя); резерв — встроенный переводчик Telegram.

    Адресат — всегда ДЕФОЛТНЫЙ чат, маршрутизация по службам его не касается
    (spec 0026): категории у эскалации нет и быть не может — при `llm_unavailable`
    именно классификация и не состоялась. Дефолтный чат здесь и есть «уровень
    выше», к которому Phase 1 привяжет SLA-эскалации.
    """
    if not default_staff_chat_id:
        # Ретраить бессмысленно: конфигурация от повтора не появится. Событие
        # помечается доставленным, диагноз — по коду в логах/алертах.
        logger.warning(
            "telegram_staff_chat_not_configured",
            error_code=ERR_TELEGRAM_STAFF_CHAT_NOT_CONFIGURED,
            conversation_id=str(event.conversation_id),
            reason=event.reason.value,
        )
        return

    idempotency_key = f"staff:escalated:{event.inbound_message_id}"
    if await notification_already_sent(idempotency_key):
        logger.info(
            "staff_escalation_skipped_duplicate", conversation_id=str(event.conversation_id)
        )
        return

    conversation_id = await ensure_conversation(CHANNEL, default_staff_chat_id)
    quote = event.guest_message.strip()
    if len(quote) > _ESCALATION_QUOTE_MAX_CHARS:
        quote = quote[: _ESCALATION_QUOTE_MAX_CHARS - 1] + "…"
    lines = [
        _ESCALATION_HEADERS.get(event.reason, _DEFAULT_ESCALATION_HEADER),
        f"Чат: {event.chat_id}",
        f"Комната: {event.room_number or '—'}",
    ]
    if event.action_summary:
        lines.append(f"Просьба: {event.action_summary}")
    # .get с резервом: причина без строки (рассинхрон enum ↔ словарь) не должна
    # ронять подписчика — KeyError ретраился бы до ERR-EVENTS-002 и съел эскалацию.
    # Полноту пары стережёт тест (test_escalation.py), это второй рубеж.
    reason_line = _ESCALATION_REASON_TEXTS.get(event.reason, "Бот не смог обработать запрос.")
    lines += [f"Последняя реплика: «{quote}»", "", reason_line]
    text = "\n".join(lines)
    # Сбой отправки пробрасывается — воркер ретраит (ключ гасит дубль); запись —
    # только после успешной отправки (канон notify_staff_on_request_created).
    sent_id = await sender.send_message(default_staff_chat_id, text)
    await record_outbound_message(
        conversation_id,
        text,
        current_correlation_id(),
        external_message_id=sent_id,
        idempotency_key=idempotency_key,
    )
    logger.info(
        "staff_escalation_notified",
        conversation_id=str(event.conversation_id),
        reason=event.reason.value,
        error_code=event.error_code,
    )


async def notify_staff_on_request_cancelled_by_guest(
    event: requests_api.RequestStatusChanged,
    *,
    sender: TelegramSender,
    default_staff_chat_id: str,
) -> None:
    """Уведомить чат службы: гость отменил свою заявку (подписчик
    `request.status_changed`, spec 0025, issue #40).

    Служба видела «Новая заявка #N» и пошла бы исполнять — факт отмены обязан
    дойти. Отмены персонала не дублируются (он сделал их сам; `initiator` там
    None — прежнее поведение). Намеренно без LLM: категория и комната уже
    по-русски, суть — оригиналом гостя (для сопоставления хватает номера;
    резерв — встроенный переводчик Telegram, как у эскалаций).

    Адресат — чат категории заявки, фолбэк — дефолтный (spec 0026): отмену
    обязана увидеть та же служба, что видела создание. Карточка при этом
    перерисовывается в чате САМОГО уведомления (он мог быть другим, если
    маппинг успели сменить), а не в текущем адресате.

    Вдогонку best-effort перерисовывается карточка заявки (`staff_card`, #92):
    «отменена», причина «Гость отменил сам», кнопок нет — «Готово» по отменённой
    заявке было бы путаницей.
    """
    if event.new_status is not requests_api.RequestStatus.CANCELLED:
        return
    if event.initiator is not requests_api.RequestInitiator.GUEST:
        return
    request = await requests_api.get_request(event.request_id)
    category = await resolve_category(request.category_id)
    staff_chat_id = await staff_chat_for_category(category, default_staff_chat_id)
    if not staff_chat_id:
        # Ретраить бессмысленно: конфигурация от повтора не появится (канон
        # notify_staff_on_conversation_escalated).
        logger.warning(
            "telegram_staff_chat_not_configured",
            error_code=ERR_TELEGRAM_STAFF_CHAT_NOT_CONFIGURED,
            request_id=str(event.request_id),
        )
        return

    idempotency_key = f"staff:request_cancelled_by_guest:{event.request_id}"
    if await notification_already_sent(idempotency_key):
        logger.info("staff_cancel_skipped_duplicate", request_id=str(event.request_id))
        return

    conversation_id = await ensure_conversation(CHANNEL, staff_chat_id)
    label = f"#{request.daily_number}" if request.daily_number is not None else str(request.id)
    # Взявший в кабинете должен узнать, что идти уже не надо (issue #235). Взятие
    # кнопкой в Telegram имени не пишет — тогда строки нет.
    claimed_by = (request.claimed_by_display_name or "").strip()
    lines = [f"🚫 Гость отменил заявку {label}"]
    if claimed_by:
        lines.append(f"Взял(а): {claimed_by}")
    lines += [
        f"Категория: {category_name(category, request.category_id)}",
        f"Комната: {request.room_number or '—'}",
        f"Суть: {request.summary}",
    ]
    text = "\n".join(lines)
    # Сбой отправки пробрасывается — воркер ретраит (ключ гасит дубль); запись —
    # только после успешной отправки (канон notify_staff_on_request_created).
    sent_id = await sender.send_message(staff_chat_id, text)
    await record_outbound_message(
        conversation_id,
        text,
        current_correlation_id(),
        external_message_id=sent_id,
        idempotency_key=idempotency_key,
    )
    await staff_card.refresh(request, sender)
    logger.info("staff_cancel_notified", request_id=str(event.request_id))
    log_routing(staff_chat_id, category, default_staff_chat_id)


async def notify_guest_on_request_closed(
    event: requests_api.RequestStatusChanged,
    *,
    sender: TelegramSender,
    translate_provider: LlmProvider | None = None,
) -> None:
    """Сообщить гостю итог заявки — done/cancelled (подписчик `request.status_changed`).

    Сообщение уходит на языке гостя (spec 0021 П-1): канонический русский текст
    и, если целевой язык не русский, один вызов перевода с единственным целевым
    языком (урок #71). Сбой перевода не съедает уведомление — уходит канонический
    текст (внутри — суть словами самого гостя).

    Исключение — частичное выполнение (`done` + примечание персонала): такой текст
    собирает модель сразу на языке гостя (spec 0030), потому что склейка «шаблон +
    приписка» врала гостю («выполнена» и тут же «пылесос сломался»). Сбой модели
    деградирует к честному шаблону «выполнена частично» + «От персонала: …».
    """
    close_text = _GUEST_CLOSE_TEXTS.get(event.new_status)
    if close_text is None:
        return  # нетерминальный переход («взяли в работу») гостя не беспокоит
    if event.initiator is requests_api.RequestInitiator.GUEST:
        # Гость закрыл заявку сам (Phase 0 — только отмена, spec 0025):
        # «к сожалению, вашу заявку пришлось отменить» в ответ на собственную
        # отмену — абсурд; подтверждение он уже получил репликой модели.
        logger.info("guest_notification_skipped_guest_initiated", request_id=str(event.request_id))
        return
    template, key_template = close_text

    conversation_id = await load_request_origin_conversation(event.request_id)
    if conversation_id is None:
        # Привязки нет: заявка создана не через Telegram (например, curl-ом на API).
        logger.info("guest_notification_skipped_no_origin", request_id=str(event.request_id))
        return

    request = await requests_api.get_request(event.request_id)
    if request.reopen_count and request.status is not event.new_status:
        # Выполненную уже вернули в работу (spec 0080 §4): «выполнена» опоздало и
        # было бы неправдой. Поправку тогда не шлёт и подписчик возврата — итога не было.
        # Без возврата статус от итога не уходит: `done` и `cancelled` терминальны.
        logger.info("guest_notification_skipped_reopened", request_id=str(event.request_id))
        return
    idempotency_key = guest_close_key(key_template, request.id, request.reopen_count)
    if await notification_already_sent(idempotency_key):
        logger.info("guest_notification_skipped_duplicate", request_id=str(event.request_id))
        return

    address = await load_conversation_address(conversation_id)
    if address is None:  # pragma: no cover — привязка ссылается на существующий диалог
        return
    channel, chat_id = address

    # Причина отмены (spec 0057 §2) выбирает текст гостю, а у дубля — молчание.
    reason = (
        request.cancel_reason if event.new_status is requests_api.RequestStatus.CANCELLED else None
    )
    if reason is not None and reason in _SILENT_CANCEL_REASONS:
        logger.info(
            "guest_notification_skipped_cancel_reason",
            request_id=str(event.request_id),
            reason=reason.value,
        )
        return

    # `done` + примечание = выполнено частично (spec 0021 П-4): и шаблон другой,
    # и штатный путь другой — текст собирает модель (spec 0030).
    partial = event.new_status is requests_api.RequestStatus.DONE and bool(request.resolution_note)
    if partial:
        template = GUEST_DONE_PARTIAL_TEXT
    reason_template = _GUEST_CANCELLED_BY_REASON.get(reason) if reason is not None else None
    canonical = (reason_template or template).format(summary=request.summary)
    # Причина из списка уже сказана своим текстом — записка персонала гостю не идёт.
    if request.resolution_note and reason_template is None:
        # Примечание персонала (spec 0021 П-4): «что не сделано/почему» или причина
        # отмены. По-русски — переводится гостю вместе со всем текстом одним вызовом.
        canonical += f"\nОт персонала: {request.resolution_note}"

    target_language = request.guest_language or await _tenant_default_language()
    # Один потолок на оба вызова: сбор текста съел его — перевод не зовётся (spec 0055 §5).
    deadline = Deadline.after(NOTIFICATION_LLM_DEADLINE_SECONDS)
    composed = (
        await _compose_partial(request, target_language, translate_provider, deadline)
        if partial
        else None
    )
    if composed is not None:
        text, translated = composed, False
    else:
        text, translated = await _localize_for_guest(
            canonical,
            target_language,
            translate_provider,
            deadline,
            fallback=guest_fallback.trilingual(
                reason_template or template,
                summary=request.summary,
                staff_note=request.resolution_note if reason_template is None else None,
            ),
        )
    # Канал-осознанная доставка (spec 0027 §2, spec 0102 §4.2): telegram — push через
    # sender, web — только запись исходящего, WhatsApp — свой push с окном 24 часа.
    # Идемпотентность одна на все пути — та же строка Message с тем же ключом.
    if partial:
        kind = GuestNoticeKind.REQUEST_DONE_PARTIAL
    elif event.new_status is requests_api.RequestStatus.DONE:
        kind = GuestNoticeKind.REQUEST_DONE
    else:
        kind = GuestNoticeKind.REQUEST_CANCELLED
    delivery = await deliver_to_guest(
        conversation_id,
        channel,
        chat_id,
        GuestNotice(kind, text, request.summary, target_language),
        request=request,
        idempotency_key=idempotency_key,
        sender=sender,
    )
    if not delivery.delivered:
        return  # гостю не ушло, служба предупреждена — в историю диалога не пишем
    await record_outbound_message(
        conversation_id,
        text,
        current_correlation_id(),
        external_message_id=delivery.external_message_id,
        idempotency_key=idempotency_key,
        # Под итогом веб-чат ставит кнопки оценки (spec 0076 §4.1, §5).
        request_id=event.request_id,
    )
    logger.info(
        "guest_notified_closed",
        request_id=str(event.request_id),
        status=event.new_status.value,
        channel=channel,
        guest_language=target_language,
        translated=translated,
        # Частичное выполнение: текст собрала модель (spec 0030) или ушёл шаблон-деградация.
        partial=partial,
        composed=composed is not None,
    )


async def _compose_partial(
    request: requests_api.ServiceRequestRead,
    target_language: str,
    provider: LlmProvider | None,
    deadline: Deadline,
) -> str | None:
    """Живой текст гостю о частичном выполнении (spec 0030); None — деградировать.

    Пустой ответ модели трактуется как сбой: пустое сообщение гостю хуже
    шаблонного. Обе деградации — с warning-логом, связка с причиной по
    `correlation_id` (как у `guest_translation_failed`).
    """
    if request.resolution_note is None:  # pragma: no cover — вызывается только при partial
        return None
    try:
        text = await closing_message.compose_partial_completion(
            summary=request.summary,
            resolution_note=request.resolution_note,
            language_code=target_language,
            provider=provider,
            deadline=deadline,
        )
    except AppError as error:
        logger.warning(
            "guest_partial_message_failed", error_code=error.code, guest_language=target_language
        )
        return None
    if not text:
        logger.warning("guest_partial_message_empty", guest_language=target_language)
        return None
    return text


async def _localize_for_guest(
    canonical: str,
    target: str,
    translate_provider: LlmProvider | None,
    deadline: Deadline,
    *,
    fallback: str | None = None,
) -> tuple[str, bool]:
    """Текст гостю на целевом языке; возвращает (текст, переводили ли).

    Целевой язык считает вызывающая сторона: язык заявки → `default_language`
    тенанта (поле оживает, issue #66) → платформенный «ru». Русский не
    переводится (канон уже русский); сбой перевода — деградация к `fallback` (тот же
    текст на трёх языках, `guest_fallback.py`) или, без него, к каноническому тексту
    (§7.8: уведомление важнее перевода), с warning-логом.
    """
    if target == _PLATFORM_FALLBACK_LANGUAGE:
        return canonical, False
    try:
        translated = await translation.translate_for_guest(
            canonical, language_code=target, provider=translate_provider, deadline=deadline
        )
    except AppError as error:
        logger.warning("guest_translation_failed", error_code=error.code, guest_language=target)
        return fallback or canonical, False
    return translated, True


async def _tenant_default_language() -> str:
    """`default_language` конфига тенанта; нет конфига — платформенный «ru».

    Уведомление обязано уйти даже у ненастроенного тенанта (онбординг не
    завершён, дрейф конфига) — тот же принцип деградации, что у дневного
    номера (`requests.service._hotel_service_day`).
    """
    try:
        async with session_scope() as session:
            config = await load_tenant_config(session, current_tenant_id())
        return config.default_language
    except AppError as error:
        logger.warning("guest_language_default_unavailable", error_code=error.code)
        return _PLATFORM_FALLBACK_LANGUAGE


async def _summary_for_staff(summary: str, translate_provider: LlmProvider | None) -> str:
    """Суть заявки на русском для персонала; при сбое перевода — оригинал (деградация).

    Сбой провайдера LLM (ERR-AI-*) не должен «съесть» уведомление службе: заявка
    важнее перевода. Тогда персонал видит оригинал + категорию + комнату и всё
    равно может действовать (§7.8, тот же дух, что деградация канала)."""
    try:
        return await translation.translate_for_staff(
            summary,
            provider=translate_provider,
            deadline=Deadline.after(NOTIFICATION_LLM_DEADLINE_SECONDS),
        )
    except AppError as error:
        logger.warning("staff_summary_translation_failed", error_code=error.code)
        return summary.strip()
