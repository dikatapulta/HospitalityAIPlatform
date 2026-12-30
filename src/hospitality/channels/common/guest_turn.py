"""Ход гостя — общее ядро гостевых каналов (spec 0027 §2; Task 0017, P-5).

До spec 0027 логика жила в `channels/telegram/guest.py`; вынесена с приходом
второго канала (web): инварианты обязаны жить в одном месте —

- ЧП-перехват ПЕРВЫМ действием хода (spec 0034, issue #208): «пожар», «врач»,
  «напали» не доходят ни до лимита, ни до модели — персонал узнаёт эскалацией,
  гость получает утверждённый текст с телефонами;
- rate-limit ДО оркестратора (spec 0023, `chat_limits.py`): превышение
  отвечает статическим отказом БЕЗ вызова LLM, отказ один раз на окно, дальше
  молча (web вместо тишины показывает статус «пауза» — `pause`, issue #222);
  цена хода копится в денежной ступени чата, длинный текст до модели
  не доходит (§5, issue #404);
- ходы одного диалога — по очереди (issue #91): замок диалога в Redis от
  загрузки истории до последней записи хода; ЧП и отказы лимита его не ждут;
- история диалога с окном `MAX_HISTORY_MESSAGES` (#74), гейт подтверждения
  P-9 (`pending_action`), снапшот открытых заявок (spec 0025);
- обещание «зову сотрудника» правдиво (spec 0022): оба пути — `NEEDS_HUMAN`
  и деградация §7.8 — публикуют `conversation.escalated` в outbox ДО реплики;
  у отеля со службой эскалаций любая эскалация, ЧП тоже, сначала заводит
  заявку в кабинете (spec 0039 §2, `escalation_request.py`); эскалация, не
  дошедшая до человека, обещания не даёт — гостя ведут на ресепшен (spec 0051);
- вопрос гостя, не покрытый справочником отеля, попадает строкой менеджеру
  (spec 0036 §6) — на любом исходе хода, включая эскалацию, последней записью
  хода: её сбой не отнимает у гостя реплику;
- привязка созданной заявки к диалогу (`request_origins`, ADR-011) и ждущие фото
  гостя — в созданные заявки и в дело о жалобе (spec 0081 §3, `guest_photo.py`);
- алфавит ответа против алфавита гостя (#1043): счётчик и строка для копии
  сводки основателю, после реплики, ответ не блокирует (`reply_language.py`);
- страховка хода (issue #43): ход, упавший любой ошибкой ДО первой реплики,
  кончается как деградация §7.8 — эскалация и честная реплика, а не 500:
  повтор доставки гасит дедуп входящего, второго шанса у хода нет.

Транспорт остаётся каналу: он передаёт `reply` — доставку текста гостю
(Telegram шлёт push; web возвращает текст синхронно и/или пишет исходящее).
`rate_limit_key` — тоже выбор канала; оба передают stay_id привязки (spec 0027
§3.2: повторный ввод кода не должен обнулять лимиты; Telegram — spec 0074 §2).
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from typing import Any, Final

from hospitality.ai import orchestrator, urgency
from hospitality.ai.escalation import EscalationContext, EscalationReason
from hospitality.ai.gateway.api import Deadline, LlmMessage, LlmProvider
from hospitality.ai.orchestrator import PendingAction
from hospitality.ai.tools.base import ActiveRequest, GuestMessage
from hospitality.ai.urgency import EmergencyMatch
from hospitality.channels.common.chat_limits import (
    ReplySender,
    record_chat_spend,
    refuse_if_rate_limited,
    refuse_if_too_long,
)
from hospitality.channels.common.escalation_request import escalate
from hospitality.channels.common.guest_photo import attach_pending_photos
from hospitality.channels.common.models import MessageDirection
from hospitality.channels.common.reply_language import check_reply_language
from hospitality.channels.common.store import (
    load_conversation_request_ids,
    load_dialog_history,
    load_pending_action,
    record_request_origin,
    set_pending_action,
)
from hospitality.channels.common.unanswered_questions import record_unanswered_question
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import load_tenant_config
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_emergency_intercepted
from hospitality.shared.redis_lock import hold_redis_lock
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

# Статические тексты хода — без LLM, поэтому язык гостя неизвестен: три языка
# подряд, каждый с новой строки, в порядке канона согласия (`consent.py`:
# kk+ru — законодательный минимум, en — демография пилота, ~70% иностранцев).
# Казахский — решение основателя 06.08 (аудит §12 п. 6, issue #224).

# Вежливый отказ на не-текст (каналы разбирают только текст).
UNSUPPORTED_REPLY = (
    "Әзірге тек мәтіндік хабарламаларды түсінемін — өтінемін, мәтінмен жазыңыз.\n"
    "Пока я понимаю только текстовые сообщения — напишите, пожалуйста, текстом.\n"
    "I can only read text messages for now — please send your request as text."
)

# Деградация при недоступности LLM (§7.8): канал отвечает честно и не роняет приём.
DEGRADED_REPLY = (
    "Кешіріңіз, қазір жауап бере алмаймын — қонақүй қызметкерін шақырып жатырмын.\n"
    "Извините, сейчас я не могу ответить — уже зову сотрудника отеля.\n"
    "Sorry, I can't respond right now — I'm calling a staff member for you."
)
# Дольше этого гость модель не ждёт: дальше — реплика деградации (issue #271). Один
# потолок на весь ход, все вызовы шлюза делят его; число и почему оно — spec 0055.
GUEST_TURN_DEADLINE_SECONDS: Final = 25.0

# Замок хода диалога (issue #91): ход берёт его после ЧП-перехвата и лимитов и
# держит до последней записи. TTL — вдвое больше потолка модели: сверху ещё
# инструменты, эскалация и доставка реплики. Ожидание — потолок модели с запасом:
# дольше ждущий ход идёт без замка (fail-open, `shared/redis_lock.py`), и гость
# получает ответ не позже ≈ 30 + 25 с — внутри 125 с Cloudflare (spec 0055).
TURN_LOCK_TTL_SECONDS: Final = 60.0
TURN_LOCK_WAIT_SECONDS: Final = 30.0

# Эскалацию некому принять — ни карточки в кабинете, ни staff-чата (spec 0051 §3):
# вместо любой реплики-обещания гостя ведут на ресепшен. Канон — текст ЧП
# (`urgency._GO_TO_RECEPTION*`) без «прямо сейчас»: случай не срочный.
_NO_STAFF_DIAL_REPLY = (
    "Кешіріңіз, қазір чатта көмектесе алмаймын. Ресепшенге қоңырау шалыңыз — "
    "бөлмедегі телефоннан {dial} теріңіз — немесе ресепшенге барыңыз.\n"
    "Извините, сейчас я не могу помочь в чате. Позвоните на ресепшен — наберите "
    "{dial} с телефона в номере — или подойдите к стойке.\n"
    "Sorry, I can't help in the chat right now. Please call reception — dial "
    "{dial} from your room phone — or go to the front desk."
)
_NO_STAFF_REPLY = (
    "Кешіріңіз, қазір чатта көмектесе алмаймын. Бөлмедегі телефоннан ресепшенге "
    "қоңырау шалыңыз немесе ресепшенге барыңыз.\n"
    "Извините, сейчас я не могу помочь в чате. Позвоните на ресепшен с телефона "
    "в номере или подойдите к стойке.\n"
    "Sorry, I can't help in the chat right now. Please call reception from your "
    "room phone or go to the front desk."
)

# Код каталога ЧП-перехвата (spec 0034 §4). Не ошибка приложения, а событие,
# которое обязано быть видно в логах и метриках, — тот же класс, что и код
# лимита (`chat_limits.py`): у обоих «клиент» — гость, и оба меняют ход разговора.
ERR_GUEST_EMERGENCY = "ERR-CHANNEL-005"

# Ход упал неожиданной ошибкой до первой реплики (issue #43): гость получил
# реплику деградации, персонал — эскалацию. Лог-код уровня ERROR (Sentry).
ERR_GUEST_TURN_FAILED = "ERR-CHANNEL-006"


async def run_guest_turn(
    conversation_id: uuid.UUID,
    guest_text: str,
    inbound_message_id: uuid.UUID,
    *,
    external_id: str,
    rate_limit_key: str,
    reply: ReplySender,
    # Статус паузы лимита вместо тишины (`refuse_if_rate_limited`, #222); Telegram — None.
    pause: ReplySender | None = None,
    provider: LlmProvider | None,
    verified_room_number: str | None = None,
    verified_stay_id: uuid.UUID | None = None,
) -> uuid.UUID | None:
    """Обработать текст гостя (внутри `tenant_context`, установленного каналом).

    Вход уже сохранён каналом (`insert_inbound_message`) и дедуплицирован (P-8);
    `external_id` — адрес диалога в канале (уезжает в событие эскалации, чтобы
    персонал знал, откуда гость). `verified_room_number` — комната из привязки
    канала (Stay привязки: web — spec 0027 §3.2, Telegram — spec 0074 §2),
    `verified_stay_id` — сам этот Stay: его пишут заявки хода (spec 0054).

    Возвращает id первой заявки, которую создал этот ход, иначе None: web по нему
    говорит гостю, где ждать итог (#223); Telegram итог получает push'ем.

    Страховка хода (issue #43). Ключ идемпотентности отмечает «сообщение
    получено», а не «ход завершён»: 500 в ответ на упавший ход ничего не чинит —
    повтор доставки гасит дедуп входящего, и гость остаётся без ответа навсегда.
    Поэтому ход, упавший ЛЮБОЙ ошибкой до первой попытки ответить, кончается
    деградацией §7.8 (`ERR-CHANNEL-006`): эскалация и честная реплика.
    Упал после попытки — исключение летит дальше, как раньше: реплика уже ушла
    или ушла бы и повтором (запись строки справочника, сбой публикации ЧП, сбой
    самой доставки), а вторая реплика «не могу ответить» соврала бы.
    """
    reply_attempted = False

    async def guarded_reply(text: str) -> None:
        nonlocal reply_attempted
        reply_attempted = True
        await reply(text)

    try:
        return await _run_turn(
            conversation_id,
            guest_text,
            inbound_message_id,
            external_id=external_id,
            rate_limit_key=rate_limit_key,
            reply=guarded_reply,
            pause=pause,
            provider=provider,
            verified_room_number=verified_room_number,
            verified_stay_id=verified_stay_id,
        )
    except Exception as error:
        if reply_attempted:
            raise
        # Канон `shared/errors.unhandled_error`: трейсбек в журнал и Sentry.
        logger.exception(
            "guest_turn_failed",
            error_code=ERR_GUEST_TURN_FAILED,
            error_type=type(error).__name__,
            conversation_id=str(conversation_id),
            chat_id=external_id,
        )
    await _degrade(
        conversation_id,
        inbound_message_id,
        guest_text=guest_text,
        external_id=external_id,
        error_code=ERR_GUEST_TURN_FAILED,
        reply=reply,
        verified_room_number=verified_room_number,
        verified_stay_id=verified_stay_id,
    )
    return None


async def _run_turn(
    conversation_id: uuid.UUID,
    guest_text: str,
    inbound_message_id: uuid.UUID,
    *,
    external_id: str,
    rate_limit_key: str,
    reply: ReplySender,
    pause: ReplySender | None,
    provider: LlmProvider | None,
    verified_room_number: str | None,
    verified_stay_id: uuid.UUID | None,
) -> uuid.UUID | None:
    """Ход без страховки: контракт — у `run_guest_turn`."""
    emergency = urgency.detect_emergency(guest_text)
    if emergency is not None:
        # ЧП: ход обрывается ДО лимита и ДО модели (spec 0034 §4).
        await _intercept_emergency(
            conversation_id,
            inbound_message_id,
            emergency,
            guest_text=guest_text,
            external_id=external_id,
            reply=reply,
            verified_room_number=verified_room_number,
            verified_stay_id=verified_stay_id,
        )
        return None

    if await refuse_if_rate_limited(
        rate_limit_key, external_id=external_id, reply=reply, pause=pause
    ):
        # Ход дальше не идёт: LLM не вызывается — ровно то, что лимит защищает
        # (issue #41). Входящее уже сохранено каналом — история честная.
        return None
    if await refuse_if_too_long(guest_text, external_id=external_id, reply=reply):
        # Предел длины (spec 0023 §5): в историю модели такое входящее тоже
        # не попадёт (`load_dialog_history`).
        return None

    # Ходы одного диалога — по очереди (issue #91): иначе второй ход грузит
    # историю без ответа первого, перетирает его ожидание подтверждения (P-9),
    # и реплики уходят вперемешку. ЧП и отказы лимита выше замка не ждут.
    async with hold_redis_lock(
        "guest_turn",
        f"{current_tenant_id()}:{conversation_id}",
        ttl_seconds=TURN_LOCK_TTL_SECONDS,
        wait_seconds=TURN_LOCK_WAIT_SECONDS,
    ):
        return await _answer(
            conversation_id,
            guest_text,
            inbound_message_id,
            external_id=external_id,
            rate_limit_key=rate_limit_key,
            reply=reply,
            provider=provider,
            verified_room_number=verified_room_number,
            verified_stay_id=verified_stay_id,
        )


async def _answer(
    conversation_id: uuid.UUID,
    guest_text: str,
    inbound_message_id: uuid.UUID,
    *,
    external_id: str,
    rate_limit_key: str,
    reply: ReplySender,
    provider: LlmProvider | None,
    verified_room_number: str | None,
    verified_stay_id: uuid.UUID | None,
) -> uuid.UUID | None:
    """Ход под замком диалога: история → модель → P-9 → эскалация → реплика."""
    history = _to_llm_history(
        await load_dialog_history(conversation_id, exclude_message_id=inbound_message_id)
    )
    pending = _deserialize_pending(await load_pending_action(conversation_id))
    active_requests = await _load_active_requests(conversation_id)

    try:
        turn = await orchestrator.handle_message(
            message=guest_text,
            history=history,
            pending_action=pending,
            active_requests=active_requests,
            verified_room_number=verified_room_number,
            verified_stay_id=verified_stay_id,
            guest_message=GuestMessage(conversation_id, inbound_message_id, guest_text),
            provider=provider,
            deadline=Deadline.after(GUEST_TURN_DEADLINE_SECONDS),
        )
    except AppError as error:
        # Ошибка провайдера LLM (ERR-AI-001/002/003/007) — деградация §7.8 забота канала:
        # честный ответ гостю, приём не падает. Эскалация — ДО реплики «уже зову
        # сотрудника», чтобы обещание было правдой (spec 0022).
        logger.warning("guest_turn_degraded", error_code=error.code)
        if pending is not None:
            # Ожидание снимается (безопасная сторона P-9): его суть уходит персоналу
            # эскалацией, и «да» после восстановления модели не исполнит его второй раз.
            await set_pending_action(conversation_id, None)
        await _degrade(
            conversation_id,
            inbound_message_id,
            guest_text=guest_text,
            external_id=external_id,
            error_code=error.code,
            reply=reply,
            verified_room_number=verified_room_number,
            verified_stay_id=verified_stay_id,
            pending=pending,
        )
        return None

    # Цена — ДО остальных шагов хода: деньги уже потрачены, что бы ни упало ниже.
    await record_chat_spend(rate_limit_key, turn.llm_cost_usd)

    # Гейт P-9: сохранить/очистить ожидание подтверждения (None на всех исходах,
    # кроме AWAITING_CONFIRMATION — тем самым ожидание само гасится после исполнения).
    await set_pending_action(conversation_id, _serialize_pending(turn.pending_action))

    for request_id in turn.created_request_ids:
        # Привязать каждую заявку хода к диалогу — по ней подписчик вернёт гостю
        # подтверждение о выполнении (ADR-011); заявок за ход бывает несколько
        # (spec 0078). Уведомление службе идёт подписчиком request.created.
        await record_request_origin(request_id, conversation_id)
    # Фото, что гость прислал до заявки, — в заявки хода (spec 0081 §3) и в дело о его
    # жалобе (spec 0119 §5); сбой не отнимает у гостя реплику: шаг best-effort.
    await attach_pending_photos(
        conversation_id, turn.created_request_ids, complaint_id=turn.complaint_id
    )

    reply_text = turn.reply_text
    if turn.escalation is not None:
        # NEEDS_HUMAN (инвариант OrchestratorTurn): факт «гостю нужен человек» —
        # в outbox ДО реплики-обещания «подключу сотрудника» (spec 0022).
        escalation = turn.escalation
        if escalation.room_number is None and verified_room_number is not None:
            # Комната из привязки надёжнее отсутствия комнаты из аргументов
            # инструмента (spec 0027 §3.2): web-гостя иначе не найти.
            escalation = replace(escalation, room_number=verified_room_number)
        staff_reached = await escalate(
            conversation_id,
            inbound_message_id,
            chat_id=external_id,
            guest_message=guest_text,
            escalation=escalation,
            verified_room_number=verified_room_number,
            verified_stay_id=verified_stay_id,
        )
        if not staff_reached:
            # Реплика хода обещает человека — статическая или текст модели из
            # `escalate_to_staff`; звать некому, и она заменяется целиком (spec 0051).
            reply_text = await _no_staff_reply(conversation_id, escalation.reason)

    # Цена и чат в одной строке — виновный в расходе чат находится по логам,
    # хотя журнал шлюза диалога не знает (#236, spec 0023 §5).
    logger.info(
        "guest_turn_handled",
        kind=turn.kind.value,
        chat_id=external_id,
        limit_key=rate_limit_key,
        llm_cost_usd=str(turn.llm_cost_usd),
    )
    await reply(reply_text)

    if turn.unanswered_question is not None:
        # Справочник отеля не покрыл вопрос гостя (spec 0036 §6): строка —
        # менеджеру на страницу «Справочник отеля». Пишет её канал, буква в букву
        # канон `escalation` выше; эскалацией это НЕ является — персонал ничего
        # не получает. Выключатель `ENABLE_UNANSWERED_QUESTIONS` проверяет сама
        # запись (#1161): выключен — строки нет, реплика гостю та же.
        #
        # ПОСЛЕДНЕЙ записью хода: упасть может любая запись, а повтор доставки
        # гасит дедуп входящего. Потеря строки стоит одного вопроса в списке
        # менеджера; стой она до реплики — её сбой оставил бы гостя без ответа,
        # а на AWAITING_CONFIRMATION ещё и с гейтом, взведённым на вопрос,
        # которого гость не видел (ревью PR #344).
        await record_unanswered_question(conversation_id, turn.unanswered_question)
    # Алфавит ответа против алфавита гостя (#1043, spec 0035 §8.2) — сигнал, не гейт:
    # после реплики и сам не падает.
    await check_reply_language(conversation_id, guest_text, reply_text)
    return turn.created_request_id


async def _degrade(
    conversation_id: uuid.UUID,
    inbound_message_id: uuid.UUID,
    *,
    guest_text: str,
    external_id: str,
    error_code: str,
    reply: ReplySender,
    verified_room_number: str | None,
    verified_stay_id: uuid.UUID | None,
    pending: PendingAction | None = None,
) -> None:
    """Деградация §7.8: позвать человека, затем честная реплика гостю.

    Эскалация — ДО реплики «уже зову сотрудника», чтобы обещание было правдой
    (spec 0022). Адресата нет — обещания нет, гостя ведут на ресепшен (spec
    0051); упала сама эскалация — тоже: это последний путь хода, после него
    ответить гостю некому (issue #43). Причина — `llm_unavailable` и для
    упавшего хода: персонал видит тот же случай «бот не смог ответить»
    (spec 0039 §2.2), а что именно сломалось — по `error_code` в журнале.
    `pending` — предложение, на которое гость отвечал: его суть едет в эскалацию,
    иначе персонал видит одно «да» и не знает, на что гость согласился.
    """
    try:
        staff_reached = await escalate(
            conversation_id,
            inbound_message_id,
            chat_id=external_id,
            guest_message=guest_text,
            escalation=EscalationContext(
                reason=EscalationReason.LLM_UNAVAILABLE,
                error_code=error_code,
                tool_name=None if pending is None else pending.tool_name,
                action_summary=_pending_summary(pending),
                # Комната из привязки (web): персоналу есть куда прийти к гостю,
                # у которого нет Telegram-чата (spec 0027 §3.2).
                room_number=verified_room_number,
            ),
            verified_room_number=verified_room_number,
            verified_stay_id=verified_stay_id,
        )
    except Exception as error:
        logger.exception(
            "guest_turn_escalation_failed",
            error_code=ERR_GUEST_TURN_FAILED,
            error_type=type(error).__name__,
            conversation_id=str(conversation_id),
            chat_id=external_id,
        )
        staff_reached = False
    await reply(
        DEGRADED_REPLY
        if staff_reached
        else await _no_staff_reply(conversation_id, EscalationReason.LLM_UNAVAILABLE)
    )


async def _intercept_emergency(
    conversation_id: uuid.UUID,
    inbound_message_id: uuid.UUID,
    emergency: EmergencyMatch,
    *,
    guest_text: str,
    external_id: str,
    reply: ReplySender,
    verified_room_number: str | None,
    verified_stay_id: uuid.UUID | None,
) -> None:
    """ЧП: эскалация персоналу + утверждённый статический ответ (spec 0034).

    Модель не вызывается вовсе — в этом и смысл: путь «гость написал о пожаре →
    человек узнал» не должен зависеть ни от доступности провайдера, ни от
    дневного бюджета тенанта. Реплика уходит и при упавшей публикации (#382,
    исключение из инварианта spec 0022): текст перехвата ничего не обещает от
    имени персонала, а отправляет гостя на ресепшен, так что лжи в нём нет, а
    молчание на «пожар» — худший исход. Исключение публикации после реплики
    летит дальше, как раньше. Адресат сообщения в Telegram — дефолтный чат тенанта: категории
    у эскалации нет (spec 0026), а ЧП — ровно тот случай, ради которого «уровень
    выше» и существует. У отеля со службой эскалаций ЧП вдобавок становится
    срочной заявкой в ней — карточкой в кабинете (spec 0039 §2).
    """
    logger.warning(
        "emergency_intercepted",
        error_code=ERR_GUEST_EMERGENCY,
        kind=emergency.kind.value,
        language=emergency.language,
        marker=emergency.marker,
        conversation_id=str(conversation_id),
        chat_id=external_id,
    )
    record_emergency_intercepted(emergency.kind.value)
    try:
        await escalate(
            conversation_id,
            inbound_message_id,
            chat_id=external_id,
            guest_message=guest_text,
            escalation=EscalationContext(
                reason=EscalationReason.EMERGENCY,
                error_code=ERR_GUEST_EMERGENCY,
                room_number=verified_room_number,
            ),
            verified_room_number=verified_room_number,
            verified_stay_id=verified_stay_id,
        )
    finally:
        phone, room_dial = await _reception_contacts()
        await reply(
            urgency.emergency_reply(
                emergency.language, phone, reception_room_dial=room_dial, kind=emergency.kind
            )
        )


async def _no_staff_reply(conversation_id: uuid.UUID, reason: EscalationReason) -> str:
    """Реплика вместо обещания сотрудника: эскалацию некому принять (spec 0051 §3).

    INFO, а не WARNING: у отеля без бота и без службы эскалаций (гостевая копия
    до этапа 3) это штатное состояние. Сбой карточки у отеля с ключом уже
    записан шагом заявки как `escalation_request_skipped` уровня WARNING.
    """
    logger.info(
        "escalation_without_staff", reason=reason.value, conversation_id=str(conversation_id)
    )
    return await reception_reply()


async def reception_reply() -> str:
    """«Сейчас я не могу помочь в чате, позвоните на ресепшен» с контактами отеля — когда
    людей позвать не вышло (ещё — ответ «не решено» по жалобе, spec 0119 §5)."""
    phone, room_dial = await _reception_contacts()
    return no_staff_reply(phone, room_dial)


def no_staff_reply(reception_phone: str | None, reception_room_dial: str | None) -> str:
    """Текст «позвоните на ресепшен»; без цифры — фраза без неё, без телефона — без строки 📞.

    Поля и деградация — как у текста ЧП (`urgency.emergency_reply`): текст
    действует и без обоих.
    """
    text = (
        _NO_STAFF_DIAL_REPLY.format(dial=reception_room_dial)
        if reception_room_dial
        else _NO_STAFF_REPLY
    )
    if reception_phone:
        text += f"\n📞 Ресепшен / Reception: {reception_phone}"
    return text


async def _reception_contacts() -> tuple[str | None, str | None]:
    """Телефон ресепшена и цифра из номера — для текстов «на ресепшен»; без конфига — (None, None).

    Читается только на сработавшем перехвате и на эскалации без адресата (spec
    0051), а не каждый ход: платить SELECT'ом
    за сообщение «принесите полотенце» незачем. Деградация та же, что у подсказок
    служб (`ai/tools/registry.py`): без обоих полей текст остаётся действенным —
    «позвоните с телефона в номере или подойдите к стойке» от настроек не зависит.

    Перехватывается любой сбой, не только `AppError`: сюда приходят, когда ход
    уже горит или упал (#43), и мигнувшая БД не вправе отнять у гостя сам текст.
    """
    try:
        async with session_scope() as session:
            config = await load_tenant_config(session, current_tenant_id())
    except AppError as error:
        logger.warning("reception_phone_unavailable", error_code=error.code)
        return None, None
    except Exception as error:
        logger.warning(
            "reception_phone_unavailable", error_code=None, error_type=type(error).__name__
        )
        return None, None
    return config.reception_phone, config.reception_room_dial


async def _load_active_requests(conversation_id: uuid.UUID) -> list[ActiveRequest]:
    """Снапшот открытых заявок диалога для хода оркестратора (spec 0025).

    Граница слоёв: привязка «заявка ↔ диалог» (`request_origins`, ADR-011) —
    знание канала, открытость и данные заявки — модуля requests. Канал склеивает
    их в контракт хода `ActiveRequest`; AI-слой таблиц канала не читает.
    """
    request_ids = await load_conversation_request_ids(conversation_id)
    if not request_ids:
        return []
    open_requests = await requests_api.list_open_requests_by_ids(request_ids)
    return [
        ActiveRequest(
            id=request.id,
            status=request.status,
            summary=request.summary,
            daily_number=request.daily_number,
            room_number=request.room_number,
        )
        for request in open_requests
    ]


def _to_llm_history(rows: list[tuple[MessageDirection, str]]) -> list[LlmMessage]:
    """Реплики истории → формат оркестратора: inbound → user, outbound → assistant."""
    return [
        LlmMessage(
            role="user" if direction is MessageDirection.INBOUND else "assistant",
            content=text,
        )
        for direction, text in rows
    ]


def _pending_summary(pending: PendingAction | None) -> str | None:
    """Суть действий, ждущих «да», одной строкой для персонала; нет её — None."""
    if pending is None:
        return None
    summaries = (str(call.arguments.get("summary") or "").strip() for call in pending.calls())
    return "; ".join(summary for summary in summaries if summary) or None


def _serialize_pending(pending: PendingAction | None) -> dict[str, Any] | None:
    """Ключ `more` — только у пакета (spec 0078 §4): одиночное действие пишется
    как до спеки, а прежний код прочтёт пакет как одно первое действие. Так же и
    `complaint_id` — только у предложения рядом с жалобой (spec 0119 §5)."""
    if pending is None:
        return None
    data: dict[str, Any] = {"tool_name": pending.tool_name, "arguments": pending.arguments}
    if pending.more:
        data["more"] = [
            {"tool_name": call.tool_name, "arguments": call.arguments} for call in pending.more
        ]
    if pending.complaint_id is not None:
        data["complaint_id"] = str(pending.complaint_id)
    return data


def _deserialize_pending(data: dict[str, Any] | None) -> PendingAction | None:
    if data is None:
        return None
    more = tuple(
        PendingAction(tool_name=call["tool_name"], arguments=call["arguments"])
        for call in data.get("more", ())
    )
    complaint_id = data.get("complaint_id")
    return PendingAction(
        tool_name=data["tool_name"],
        arguments=data["arguments"],
        more=more,
        complaint_id=uuid.UUID(complaint_id) if complaint_id is not None else None,
    )
