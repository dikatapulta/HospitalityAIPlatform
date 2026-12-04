"""Эскалация заводит заявку (spec 0039 §2, issue #292) — шаги 1–2 из §2.6.

У отеля с заданной службой эскалаций (`TenantConfig.escalation_category_key`)
каждая эскалация — ЧП, «ИИ не ответил», «бот не смог оформить» — становится
заявкой в этой службе с `origin=escalation`. Так она получает всё, что у заявки
уже есть: «Взять» с именем взявшего, «Готово», «Отменить» с причиной,
просрочку, бейдж «🚨 срочно», место в очереди кабинета и в сводке дня. У отеля
без бота это единственный путь, по которому персонал вообще узнаёт о госте,
которому нужен человек: подписчик Telegram без чата молчит (`ERR-TELEGRAM-002`).

Порядок — §2.6: сначала заявка (своя транзакция, best-effort), затем строка
эскалации со ссылкой на неё и outbox (`publish_escalation`), затем — уже в ходе
гостя — ответ гостю. Шаг заявки не мешает эскалации НИКАКИМ исключением:
spec 0034 обещает пути ЧП независимость от посторонних сбоев, и у отеля с
Telegram ЧП-сообщение обязано уйти в чат, даже если код заявок упал.

Привязки к диалогу (`request_origins`, ADR-011) у такой заявки нет намеренно
(§2.7): гостю не придёт «ваша заявка выполнена» в ответ на ЧП, модель не увидит
её среди активных заявок диалога, гость не отменит её через бота.

Заявка заводится прямо в ходе гостя, а не подписчиком outbox: очередь воркера
на путь «гость → кабинет» не влияет (§2.6).

`escalate` отвечает, дошла ли эскалация до человека (spec 0051): по ответу ход
гостя решает, можно ли обещать сотрудника или гостя надо вести на ресепшен.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import tzinfo
from typing import Final

from hospitality.ai.escalation import EscalationContext, EscalationReason
from hospitality.channels.common.events import list_escalation_request_ids, publish_escalation
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import (
    TENANT_NOT_CONFIGURED_ERROR_CODE,
    TenantConfig,
    load_tenant_config,
)
from hospitality.shared.config import get_settings
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_escalation_request, record_escalation_unaddressed
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)


@dataclass(frozen=True)
class _CardStep:
    """Итог шага заявки: что записать в строку эскалации и ждёт ли случай карточкой.

    `request_id` — только НОВАЯ карточка: строка эскалации ссылается на неё (§2.6).
    `card_waiting` — в кабинете есть карточка этого случая, новая или невзятая
    прежняя (дедупликация §2.5): у такой эскалации адресат есть (spec 0051).
    """

    request_id: uuid.UUID | None
    card_waiting: bool


_NO_CARD: Final = _CardStep(request_id=None, card_waiting=False)


@dataclass(frozen=True)
class _CardTemplate:
    """Как эскалация с этой причиной выглядит заявкой (spec 0039 §2.2)."""

    summary: str
    is_urgent: bool


# Таблица §2.2 — единственное место шаблонов. Причина без строки здесь — ошибка
# теста (`test_every_escalation_reason_has_a_card_template`), а не молчаливый
# пропуск; в проде её ловит общий перехват шага и пишет `cause=unexpected`.
# `{text}` — дословная реплика гостя без перевода: уведомления переводят только
# `origin=guest_chat` (spec 0035 §5), а у `llm_unavailable` модели и нет.
_CARD_TEMPLATES: Final[dict[EscalationReason, _CardTemplate]] = {
    EscalationReason.EMERGENCY: _CardTemplate("ЧП — сообщение гостя: «{text}»", is_urgent=True),
    EscalationReason.LLM_UNAVAILABLE: _CardTemplate(
        "Бот не смог ответить, гость ждёт сотрудника: «{text}»", is_urgent=False
    ),
    EscalationReason.UNKNOWN_TOOL: _CardTemplate(
        "Бот не смог оформить просьбу, гость ждёт сотрудника: «{text}»", is_urgent=False
    ),
    EscalationReason.TOOL_EXECUTION_FAILED: _CardTemplate(
        "Бот не смог оформить просьбу, гость ждёт сотрудника: «{text}»", is_urgent=False
    ),
    # spec 0040 (#101): модель позвала сотрудника инструментом. Суть просьбы —
    # в подробностях («Что бот понял»): на ходе «да» реплика гостя — только «да».
    EscalationReason.GUEST_REQUESTED_STAFF: _CardTemplate(
        "Гость просит сотрудника: «{text}»", is_urgent=False
    ),
}
_DETAILS_TEMPLATE: Final = "Что бот понял: {action_summary}"
# Новая просьба поверх невзятой карточки (§2.5, #863) — строкой в её подробности:
# время по часам отеля, слова гостя дословно и, если есть, что понял бот. Каждая
# часть — в пределе сути карточки, чтобы одна строка не съела все подробности.
_ADDENDUM_TEMPLATE: Final = "Ещё в {time}: «{{text}}»"

# Пределы полей `ServiceRequestCreate` (summary / details / room_number). Схема —
# граница модуля requests и отвергла бы длинное значение целиком; здесь текст
# гостя обрезается с «…», чтобы длинное сообщение не стоило карточки. Сверку
# со схемой держит тест `test_card_limits_match_request_schema`.
_SUMMARY_MAX_CHARS: Final = 500
_DETAILS_MAX_CHARS: Final = 4000
_ROOM_MAX_CHARS: Final = 20


async def escalate(
    conversation_id: uuid.UUID,
    inbound_message_id: uuid.UUID,
    *,
    chat_id: str,
    guest_message: str,
    escalation: EscalationContext,
    verified_room_number: str | None,
    verified_stay_id: uuid.UUID | None,
) -> bool:
    """Позвать человека: заявка (если отель задал службу) → факт эскалации в outbox.

    Вызывается ДО реплики гостю (инвариант spec 0022). Шаг заявки исключений
    наружу не пропускает; исключение `publish_escalation` — пропускает, как
    раньше: обещания гостю не будет — страховка хода (`guest_turn`, #43)
    отправит его на ресепшен, а карточка в кабинете уже есть.

    True — у эскалации есть адресат-человек (spec 0051 §2): карточка в кабинете
    (новая или невзятая прежняя) или staff-чат Telegram. Условие чата — то же,
    что у подписчика (`notify_staff_on_conversation_escalated`): пустой
    `TELEGRAM_STAFF_CHAT_ID` — сообщение не уходит никуда. False — обещать гостю
    сотрудника нельзя. Факт эскалации публикуется в обоих случаях: он нужен
    сводке дня, а при пустом чате подписчик пишет `ERR-TELEGRAM-002`.

    `verified_stay_id` — Stay привязки гостя (веб — spec 0027, Telegram —
    spec 0074): карточка записывает его (spec 0054).

    Адресата нет — счётчик `escalations_unaddressed_total` до публикации: её
    исключение не должно прятать случай от алертера (ERR-OPS-024, issue #1050).
    """
    card = await _open_escalation_request(
        conversation_id,
        guest_message=guest_message,
        escalation=escalation,
        verified_room_number=verified_room_number,
        verified_stay_id=verified_stay_id,
    )
    staff_reached = card.card_waiting or bool(get_settings().telegram_staff_chat_id)
    if not staff_reached:
        record_escalation_unaddressed(escalation.reason.value)
    await publish_escalation(
        conversation_id,
        inbound_message_id,
        chat_id=chat_id,
        guest_message=guest_message,
        escalation=escalation,
        request_id=card.request_id,
    )
    return staff_reached


async def _open_escalation_request(
    conversation_id: uuid.UUID,
    *,
    guest_message: str,
    escalation: EscalationContext,
    verified_room_number: str | None,
    verified_stay_id: uuid.UUID | None,
) -> _CardStep:
    """Шаг 1 §2.6: завести заявку; `_NO_CARD` — карточки нет (причина — в журнале).

    Перехватывается ЛЮБОЕ исключение, а не только `AppError`: `create_request`
    штатно пробрасывает `IntegrityError`, а ещё есть собственный код шага
    (конфиг, поиск категории, дедупликация, шаблоны). Текст исключения в журнал
    не идёт — только имя класса: шаг ловит любое исключение, а его текст может
    нести `summary` с текстом гостя (до #346 так делал `IntegrityError` —
    параметрами SQL; §8). Уровень — WARNING, а не ERROR: ERROR-лог становится событием
    Sentry, и SDK прикладывает к нему тело запроса гостя (#433). Сбой виден
    метрикой `escalation_requests_total{outcome="failed"}`; по её приросту алертер
    шлёт ERR-OPS-015 в канал команды (#434).
    """
    reason = escalation.reason.value
    try:
        return await _try_open(
            conversation_id,
            guest_message=guest_message,
            escalation=escalation,
            verified_room_number=verified_room_number,
            verified_stay_id=verified_stay_id,
        )
    except AppError as error:
        logger.warning(
            "escalation_request_skipped",
            cause=error.code,
            reason=reason,
            conversation_id=str(conversation_id),
        )
    except Exception as error:  # best-effort: путь эскалации не зависит от кода заявок (§2.6)
        logger.warning(
            "escalation_request_skipped",
            cause="unexpected",
            error_type=type(error).__name__,
            reason=reason,
            conversation_id=str(conversation_id),
        )
    record_escalation_request("failed")
    return _NO_CARD


async def _try_open(
    conversation_id: uuid.UUID,
    *,
    guest_message: str,
    escalation: EscalationContext,
    verified_room_number: str | None,
    verified_stay_id: uuid.UUID | None,
) -> _CardStep:
    reason = escalation.reason.value
    config = await _escalation_config()
    category_key = config.escalation_category_key if config is not None else None
    if config is None or category_key is None:
        # Поведение до spec 0039 (§2.3): только эскалация. Норма для отелей,
        # которым хватает Telegram, и для staging.
        logger.info(
            "escalation_request_skipped",
            cause="no_category_key",
            reason=reason,
            conversation_id=str(conversation_id),
        )
        record_escalation_request("disabled")
        return _NO_CARD

    template = _CARD_TEMPLATES[escalation.reason]
    unclaimed_id = await _unclaimed_escalation_request(
        conversation_id, urgent_only=template.is_urgent
    )
    if unclaimed_id is not None:
        appended = await requests_api.append_request_details(
            unclaimed_id, _addendum(guest_message, escalation, config.tzinfo)
        )
        if appended is not None:
            logger.info(
                "escalation_request_deduplicated",
                request_id=str(unclaimed_id),
                reason=reason,
                conversation_id=str(conversation_id),
            )
            record_escalation_request("deduplicated")
            return _CardStep(request_id=None, card_waiting=True)
        # Карточку взяли между поиском и дописыванием или подробности полны —
        # новая просьба получает свою карточку, а не пропадает.
        logger.info(
            "escalation_request_not_deduplicated",
            request_id=str(unclaimed_id),
            reason=reason,
            conversation_id=str(conversation_id),
        )

    category_id = await _category_id(category_key)
    if category_id is None:
        # Ключ задан, а службы у отеля нет (удалили руками): обращение не
        # падает, гость получает прежний ответ (§2.3). Онбординг такой ключ не
        # записывает, поэтому это дрейф данных, а не настройка.
        logger.warning(
            "escalation_request_skipped",
            cause="category_missing",
            error_code=requests_api.ERR_REQUESTS_CATEGORY_NOT_FOUND,
            reason=reason,
            conversation_id=str(conversation_id),
        )
        record_escalation_request("failed")
        return _NO_CARD

    created = await requests_api.create_request(
        _card(category_id, template, guest_message, escalation, verified_room_number),
        stay_id=verified_stay_id,
    )
    logger.info(
        "escalation_request_created",
        request_id=str(created.id),
        reason=reason,
        is_urgent=created.is_urgent,
        conversation_id=str(conversation_id),
    )
    record_escalation_request("created")
    return _CardStep(request_id=created.id, card_waiting=True)


def _addendum(guest_message: str, escalation: EscalationContext, tz: tzinfo) -> str:
    """Строка новой просьбы для подробностей невзятой карточки (§2.5, #863)."""
    said = _fill(
        _ADDENDUM_TEMPLATE.format(time=utc_now().astimezone(tz).strftime("%H:%M")),
        guest_message.strip(),
        _SUMMARY_MAX_CHARS,
    )
    action_summary = (escalation.action_summary or "").strip()
    if not action_summary:
        return said
    understood = _fill(_DETAILS_TEMPLATE, action_summary, _SUMMARY_MAX_CHARS, key="action_summary")
    return f"{said}. {understood}"


def _card(
    category_id: uuid.UUID,
    template: _CardTemplate,
    guest_message: str,
    escalation: EscalationContext,
    verified_room_number: str | None,
) -> requests_api.ServiceRequestCreate:
    """Заявка по таблице §2.2: суть — шаблон с репликой, подробности — что понял бот."""
    action_summary = (escalation.action_summary or "").strip()
    return requests_api.ServiceRequestCreate(
        category_id=category_id,
        origin=requests_api.ServiceRequestOrigin.ESCALATION,
        summary=_fill(template.summary, guest_message.strip(), _SUMMARY_MAX_CHARS),
        details=(
            _fill(_DETAILS_TEMPLATE, action_summary, _DETAILS_MAX_CHARS, key="action_summary")
            if action_summary
            else None
        ),
        room_number=_room(verified_room_number, escalation.room_number),
        is_urgent=template.is_urgent,
    )


async def _category_id(category_key: str) -> uuid.UUID | None:
    """Id категории тенанта по ключу; None — такой службы у отеля нет."""
    for category in await requests_api.list_categories():
        if category.key == category_key:
            return category.id
    return None


async def _escalation_config() -> TenantConfig | None:
    """Конфиг тенанта для службы эскалаций; тенант без конфига — её нет (не ошибка).

    Незавершённый онбординг (служебный smoke-тенант, демо) по определению не
    задал службу — это `no_category_key`, а не сбой. Прочие отказы конфига
    (ERR-PLATFORM-006 — конфиг не проходит схему) — наружу, в `failed`.
    """
    try:
        async with session_scope() as session:
            config = await load_tenant_config(session, current_tenant_id())
    except AppError as error:
        if error.code != TENANT_NOT_CONFIGURED_ERROR_CODE:
            raise
        return None
    return config


async def _unclaimed_escalation_request(
    conversation_id: uuid.UUID, *, urgent_only: bool
) -> uuid.UUID | None:
    """Самая новая невзятая (`new`) эскалационная заявка диалога (§2.5).

    Несрочную просьбу держит любая — срочная или нет; ЧП (`urgent_only`) — только
    срочная (#1288): гость, повторивший «искрит розетка» вторым сообщением, давал
    вторую срочную карточку, а ЧП поверх невзятой несрочной обязано стать срочной.

    Держит только `new`: такая карточка и так видна в очереди. Взятую могли не
    закрыть — у неё нет ни срока, ни напоминания (#120), и одна забытая
    «Готово» молча съела бы все следующие эскалации этого диалога. Для ЧП это
    значит: после «Взять» новое ЧП снова получает свою карточку.

    Два сообщения одного гостя, обработанные одновременно, могут оба не
    увидеть друг друга и дать две карточки: замок на диалог ради этого не
    заводится — лишняя карточка закрывается в два касания, а замок на пути ЧП
    был бы новой точкой отказа.

    Самая новая, а не первая: если подробности первой полны, следующая просьба
    завела свою карточку (`append_request_details` → None), и дописывать дальше
    надо в неё, а не каждый раз заводить ещё одну.
    """
    request_ids = await list_escalation_request_ids(conversation_id)
    if not request_ids:
        return None
    for request in reversed(await requests_api.list_open_requests_by_ids(request_ids)):
        if request.status is requests_api.RequestStatus.NEW and (
            request.is_urgent or not urgent_only
        ):
            return request.id
    return None


def _fill(template: str, value: str, limit: int, *, key: str = "text") -> str:
    """Подставить значение в шаблон, обрезав его с «…», чтобы итог влез в `limit`."""
    free = limit - len(template.format(**{key: ""}))
    if len(value) > free:
        value = value[: free - 1] + "…"
    return template.format(**{key: value})


def _room(verified: str | None, from_context: str | None) -> str | None:
    """Комната карточки: из привязки канала, иначе из контекста эскалации (§2.2).

    Контекст несёт сырой аргумент несостоявшегося вызова инструмента — он мог и
    не пройти схему (ради этого вызов и упал). Комната длиннее поля заявки — не
    комната: лучше карточка без комнаты, чем карточки нет вовсе.
    """
    for candidate in (verified, from_context):
        if candidate and len(candidate) <= _ROOM_MAX_CHARS:
            return candidate
    return None
