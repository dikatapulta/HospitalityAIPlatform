"""Персистентность диалога — общая для гостевых каналов (Task 0016, spec 0027 §2).

Единственный путь записать Conversation/Message, кроме входящего фото гостя — его
пишет `guest_photo.py` (spec 0081 §6; этот файл за R-3). Каждая функция — своя транзакция
по канону P-4/P-12: вызывается внутри `tenant_context`, открывает `session_scope()`
(RLS проставляет tenant_id сама). Идемпотентность входящих (P-8) держит уникальное
ограничение `messages(tenant_id, idempotency_key)`, а не проверка-перед-вставкой:
между SELECT и INSERT возможна гонка двух доставок одного апдейта, БД её закрывает.

Канал — явный аргумент там, где он выделяет диалог (`ensure_conversation`);
остальные функции адресуются по `conversation_id`/ключам и от канала не зависят.
"""

from __future__ import annotations

import uuid
from typing import Any, NamedTuple

from sqlalchemy import and_, false, func, not_, or_, select
from sqlalchemy.exc import IntegrityError

from hospitality.channels.base import NormalizedMessage
from hospitality.channels.common.chat_limits import MAX_GUEST_MESSAGE_CHARS
from hospitality.channels.common.models import (
    Conversation,
    Message,
    MessageContentKind,
    MessageDirection,
    RequestOrigin,
)
from hospitality.modules.guests import api as guests_api
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


async def ensure_conversation(
    channel: str, external_id: str, *, guest_identity_id: uuid.UUID | None = None
) -> uuid.UUID:
    """id диалога по (канал, чат гостя); создаёт при первом сообщении (идемпотентно).

    Гонка двух первых сообщений одного чата закрывается уникальным ограничением
    `(tenant_id, channel, external_id)`: проигравший INSERT падает, повторный SELECT
    находит созданную строку. `guest_identity_id` (spec 0027 §3.2) заполняется
    только при СОЗДАНИИ (web-диалог рождается привязанным); существующий диалог
    не перепривязывается — слияние идентичностей не забота этой функции.
    """
    async with session_scope() as session:
        existing = await session.scalar(
            select(Conversation.id).where(
                Conversation.channel == channel, Conversation.external_id == external_id
            )
        )
        if existing is not None:
            return existing
        conversation = Conversation(
            channel=channel, external_id=external_id, guest_identity_id=guest_identity_id
        )
        session.add(conversation)
        try:
            await session.flush()
        except IntegrityError:
            # Диалог создала параллельная доставка между SELECT и INSERT — берём её.
            await session.rollback()
            found = await session.scalar(
                select(Conversation.id).where(
                    Conversation.channel == channel, Conversation.external_id == external_id
                )
            )
            if found is None:  # pragma: no cover — IntegrityError без строки невозможен
                raise
            return found
        return conversation.id


async def insert_inbound_message(
    conversation_id: uuid.UUID, message: NormalizedMessage, correlation_id: str
) -> uuid.UUID | None:
    """Сохранить входящее сообщение; None — дубликат доставки (второго Message нет, P-8).

    Дубликат распознаётся по нарушению уникальности `(tenant_id, idempotency_key)`:
    повторный вебхук с тем же update_id не создаёт вторую строку и не влечёт второй
    ответ гостю.
    """
    try:
        async with session_scope() as session:
            row = Message(
                conversation_id=conversation_id,
                direction=MessageDirection.INBOUND,
                content_kind=MessageContentKind(message.kind.value),
                text=message.text,
                external_message_id=message.external_message_id,
                idempotency_key=message.idempotency_key,
                correlation_id=correlation_id,
            )
            session.add(row)
            await session.flush()
            message_id = row.id
    except IntegrityError as error:
        # Имя ограничения по NAMING_CONVENTION (shared/db.py): uq_<table>_<column_0>.
        if "uq_messages_tenant_id" not in str(error):
            raise
        return None
    return message_id


async def record_outbound_message(
    conversation_id: uuid.UUID,
    text: str,
    correlation_id: str,
    *,
    external_message_id: str | None,
    idempotency_key: str | None = None,
    request_id: uuid.UUID | None = None,
) -> uuid.UUID:
    """Сохранить исходящий ответ платформы.

    Реплики гостю идемпотентности не требуют (`idempotency_key=None`, NULL —
    Postgres считает NULL-и различными). Уведомления-подписчики (Task 0017,
    P-8) передают естественный ключ (`staff:request_created:<id>`,
    `guest:request_done:<id>`) — повторная доставка события не создаёт второй
    строки: конфликт по `(tenant_id, idempotency_key)` виден вызывающему.
    `request_id` — заявка, итог которой сообщает сообщение (spec 0076 §4.1).
    """
    async with session_scope() as session:
        row = Message(
            conversation_id=conversation_id,
            direction=MessageDirection.OUTBOUND,
            content_kind=MessageContentKind.TEXT,
            text=text,
            external_message_id=external_message_id,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            request_id=request_id,
        )
        session.add(row)
        await session.flush()
        return row.id


async def load_consent_version(conversation_id: uuid.UUID) -> str | None:
    """Версия согласия, данного в этом диалоге (spec 0029 §1); None — согласия нет.

    Актуальна ли версия, решает `channels/common/consent.is_consent_current` —
    правило одно на оба канала, а хранилище у каждого своё.
    """
    async with session_scope() as session:
        return await session.scalar(
            select(Conversation.consent_version).where(Conversation.id == conversation_id)
        )


async def record_consent(conversation_id: uuid.UUID, consent_version: str) -> None:
    """Записать факт согласия на диалог (spec 0029 §1): момент + версия текста.

    Перезапись, а не история: действует последнее согласие (§1). Повторная
    доставка того же нажатия перезапишет ту же пару — операция идемпотентна
    по смыслу, отдельного ключа P-8 не требует.

    Историю ведёт запись о согласии модуля guests (spec 0032 §6): она переживает
    диалог и пишется ПЕРВОЙ — упади она, согласия на диалоге нет и гость нажмёт
    кнопку ещё раз; обратный порядок дал бы согласие без доказательства.
    """
    consent_at = utc_now()
    async with session_scope() as session:
        channel = await session.scalar(
            select(Conversation.channel).where(Conversation.id == conversation_id)
        )
    if channel is None:  # pragma: no cover — диалог только что создан
        return
    await guests_api.record_consent_evidence(
        channel=channel, consent_version=consent_version, consent_at=consent_at
    )
    async with session_scope() as session:
        conversation = await session.get(Conversation, conversation_id)
        if conversation is not None:  # pragma: no branch — диалог только что прочитан
            conversation.consent_at = consent_at
            conversation.consent_version = consent_version


async def load_pending_action(conversation_id: uuid.UUID) -> dict[str, Any] | None:
    """Прочитать состояние гейта P-9 диалога (Task 0017); None — ожидания нет."""
    async with session_scope() as session:
        pending: dict[str, Any] | None = await session.scalar(
            select(Conversation.pending_action).where(Conversation.id == conversation_id)
        )
    return pending


async def set_pending_action(
    conversation_id: uuid.UUID, pending_action: dict[str, Any] | None
) -> None:
    """Записать/очистить состояние гейта P-9 диалога (Task 0017)."""
    async with session_scope() as session:
        conversation = await session.get(Conversation, conversation_id)
        if conversation is not None:  # pragma: no branch — диалог только что создан
            conversation.pending_action = pending_action


# Сколько прошлых реплик отдаём модели как контекст. Окно намеренно ограничено
# (баг #71, находка на staging): без лимита длинный диалог (1) тянет модель
# имитировать собственные прошлые ошибки — в т.ч. галлюцинацию «заявка принята»
# без вызова инструмента; (2) безгранично растит стоимость хода (input-токены);
# (3) однажды упирается в лимит контекста. ~20 сообщений ≈ 10 ходов — достаточно
# для связного диалога консьержа, состояние подтверждения P-9 живёт отдельно
# (conversations.pending_action), а не в этой истории.
MAX_HISTORY_MESSAGES = 20


async def load_dialog_history(
    conversation_id: uuid.UUID, *, exclude_message_id: uuid.UUID
) -> list[tuple[MessageDirection, str]]:
    """Прежние текстовые реплики диалога для контекста оркестратора (Task 0017).

    Текущее входящее исключается по `exclude_message_id` (оно уже сохранено, но
    оркестратор добавит его сам). Не-текст (`unsupported`, NULL text) пропускается.
    Отдаются последние `MAX_HISTORY_MESSAGES` реплик (свежий хвост берём через
    `DESC + LIMIT`), но в хронологическом порядке — как история диалога.
    Входящие длиннее `MAX_GUEST_MESSAGE_CHARS` пропускаются: модель их не
    видела (отказ по длине, spec 0023 §5) и не должна платить за них 20 ходов.
    Входящие новее текущего тоже пропускаются: их записал канал, пока этот ход ждал
    замка, и ответит на них свой ход — иначе гость получил бы на них два ответа.
    """
    async with session_scope() as session:
        current_at = await session.scalar(
            select(Message.created_at).where(Message.id == exclude_message_id)
        )
        later_inbound = (
            and_(Message.direction == MessageDirection.INBOUND, Message.created_at > current_at)
            if current_at is not None
            else false()
        )
        rows = await session.execute(
            select(Message.direction, Message.text)
            .where(
                Message.conversation_id == conversation_id,
                Message.id != exclude_message_id,
                Message.content_kind == MessageContentKind.TEXT,
                Message.text.is_not(None),
                or_(
                    Message.direction != MessageDirection.INBOUND,
                    func.char_length(func.coalesce(Message.text, "")) <= MAX_GUEST_MESSAGE_CHARS,
                ),
                not_(later_inbound),
            )
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(MAX_HISTORY_MESSAGES)
        )
        recent = [(direction, text) for direction, text in rows if text is not None]
        recent.reverse()
        return recent


async def record_request_origin(request_id: uuid.UUID, conversation_id: uuid.UUID) -> None:
    """Привязать заявку к диалогу-источнику (Task 0017, ADR-011); идемпотентно.

    Повторная запись того же `request_id` (пере-обработка апдейта) конфликтует по
    `(tenant_id, request_id)` — берётся уже записанная привязка, второй строки нет.
    """
    try:
        async with session_scope() as session:
            session.add(RequestOrigin(request_id=request_id, conversation_id=conversation_id))
            await session.flush()
    except IntegrityError as error:
        if "uq_request_origins_tenant_id" not in str(error):
            raise
        logger.info("request_origin_already_recorded", request_id=str(request_id))


async def load_request_origin_conversation(request_id: uuid.UUID) -> uuid.UUID | None:
    """id диалога-источника заявки (Task 0017); None — привязки нет (заявка не из чата)."""
    async with session_scope() as session:
        conversation_id: uuid.UUID | None = await session.scalar(
            select(RequestOrigin.conversation_id).where(RequestOrigin.request_id == request_id)
        )
    return conversation_id


async def load_conversation_request_ids(conversation_id: uuid.UUID) -> list[uuid.UUID]:
    """id заявок, созданных из этого диалога (spec 0025) — обратная сторона
    привязки `request_origins`: опора снапшота «активные заявки диалога».
    Открытость и порядок определяет модуль requests (`list_open_requests_by_ids`),
    канал отдаёт только свои привязки (RLS ограничивает тенантом, P-4)."""
    async with session_scope() as session:
        rows = await session.scalars(
            select(RequestOrigin.request_id).where(RequestOrigin.conversation_id == conversation_id)
        )
        return list(rows)


async def load_messages_for_page(
    conversation_id: uuid.UUID,
    *,
    after_message_id: uuid.UUID | None,
    limit: int,
    include_photos: bool = False,
) -> list[Message]:
    """Текстовые сообщения диалога для страницы веб-чата (spec 0027 §3.2, poll).

    `after_message_id=None` — свежий ХВОСТ истории (последние `limit`, в
    хронологическом порядке) для первого рендера; с курсором — всё после него
    (доставка исходящих: подтверждения заявок, записанные подписчиком).
    Курсор сравнивается по (created_at, id) сообщения-курсора — id у UUID не
    монотонны. `include_photos` — ещё и фото гостя с живым файлом (spec 0081 §4).
    """
    shown = and_(Message.content_kind == MessageContentKind.TEXT, Message.text.is_not(None))
    if include_photos:
        shown = or_(
            shown,
            and_(Message.content_kind == MessageContentKind.PHOTO, Message.file_id.is_not(None)),
        )
    async with session_scope() as session:
        if after_message_id is None:
            rows = list(
                await session.scalars(
                    select(Message)
                    .where(Message.conversation_id == conversation_id, shown)
                    .order_by(Message.created_at.desc(), Message.id.desc())
                    .limit(limit)
                )
            )
            rows.reverse()
            return rows
        cursor = await session.get(Message, after_message_id)
        if cursor is None:
            return []
        rows_after = await session.scalars(
            select(Message)
            .where(
                Message.conversation_id == conversation_id,
                shown,
                or_(
                    Message.created_at > cursor.created_at,
                    and_(Message.created_at == cursor.created_at, Message.id > cursor.id),
                ),
            )
            .order_by(Message.created_at, Message.id)
            .limit(limit)
        )
        return list(rows_after)


async def load_conversation_address(conversation_id: uuid.UUID) -> tuple[str, str] | None:
    """(channel, external_id) диалога; None — диалога нет.

    Опора канал-осознанных уведомлений (spec 0027 §2): подписчик по каналу
    решает, пушить (telegram) или только записать исходящее (web — гость
    заберёт poll'ом).
    """
    async with session_scope() as session:
        row = (
            await session.execute(
                select(Conversation.channel, Conversation.external_id).where(
                    Conversation.id == conversation_id
                )
            )
        ).first()
    return None if row is None else (row[0], row[1])


# Вопросы бота с ForceReply: «что не сделано?» (spec 0021 П-4) и «почему отменяете?»
# (spec 0057 §2). Вид вопроса — второй сегмент ключа исходящего.
STAFF_PROMPT_KINDS = ("note_prompt", "cancel_prompt")
# Напоминания о невзятой и о взятой, но не закрытой заявке (spec 0028, §8): у них
# те же кнопки, что под уведомлением, и ключ `staff:<вид>:<id заявки>`.
STAFF_REMINDER_KINDS = ("request_unclaimed", "request_stalled")


async def load_request_id_for_staff_message(
    conversation_id: uuid.UUID, external_message_id: str
) -> uuid.UUID | None:
    """Заявка, к которой относится сообщение бота в staff-чате (spec 0021 П-2/П-4).

    Обратный поиск по `external_message_id` исходящего: уведомление о заявке
    (ключ `staff:request_created:<id>`), напоминание о невзятой заявке
    (`staff:request_unclaimed:<id>`, spec 0028), о взятой и не закрытой
    (`staff:request_stalled:<id>`, spec 0028 §8) или вопрос бота с ForceReply
    (`staff:note_prompt:<id>:…`, `staff:cancel_prompt:<id>:…` — spec 0057 §2) —
    id заявки парсится из ключа, отдельная таблица привязки не нужна. None —
    сообщение не наше или без ключа.
    Белый список префиксов, а не `staff:%`: в третьем сегменте других ключей
    (`staff:escalated:<message_id>`, spec 0022) — НЕ id заявки, реплай на такое
    сообщение не должен резолвиться в несуществующую заявку.

    `conversation_id` — диалог сообщения-РЕПЛАЯ, и он обязателен: адрес
    `external_message_id` уникален только внутри чата (в Telegram `message_id`
    нумеруется на каждый чат свой), а с маршрутизацией по службам (spec 0026)
    чатов у отеля шесть и счётчики идут параллельно. Без этого условия `/done`
    реплаем в чате уборки закрывал бы заявку инженерии с тем же номером
    сообщения — `done` терминален, «выполнено» уходило не тому гостю, работа
    исчезала из очереди (issue #206). Реплай физически возможен только на
    сообщение своего чата, поэтому условие не отсекает ни одного законного
    случая.
    """
    prefixes = ("request_created", *STAFF_REMINDER_KINDS, *STAFF_PROMPT_KINDS)
    found = await _staff_message_key(conversation_id, external_message_id, prefixes)
    return None if found is None else found[1]


async def load_staff_prompt(
    conversation_id: uuid.UUID, external_message_id: str
) -> tuple[str, uuid.UUID] | None:
    """Вопрос бота, на который ответил персонал: (вид из `STAFF_PROMPT_KINDS`, заявка).

    Вид берётся из ключа, а не из текста вопроса: ответ на «почему отменяете?»
    не должен закрыть заявку как «выполнено». Поиск — в диалоге реплая (#206).
    """
    return await _staff_message_key(conversation_id, external_message_id, STAFF_PROMPT_KINDS)


# Ответ бота с кнопками-кандидатами неоднозначного `#N` (spec 0021 П-2 п.5, #83):
# ключ `staff:pick:<команда>:<nonce>`. Его нет в белом списке
# `load_request_id_for_staff_message`: заявок у такого ответа несколько.
STAFF_PICK_KEY_PREFIX = "staff:pick:"


async def load_staff_pick(
    conversation_id: uuid.UUID, external_message_id: str
) -> tuple[str, str] | None:
    """Ответ с кнопками-кандидатами, под которым нажата кнопка: (ключ, текст).

    Команду несёт ключ, её примечание — текст (разбор — `telegram/staff_pick.py`).
    Поиск — в диалоге нажатия (#206). None — записи нет: ретеншн удалил её
    вместе с текстом (spec 0032) или сообщение не наше.
    """
    async with session_scope() as session:
        row = (
            await session.execute(
                select(Message.idempotency_key, Message.text)
                .where(
                    Message.conversation_id == conversation_id,
                    Message.external_message_id == external_message_id,
                    Message.direction == MessageDirection.OUTBOUND,
                    Message.idempotency_key.like(f"{STAFF_PICK_KEY_PREFIX}%"),
                )
                .order_by(Message.created_at.desc())
                .limit(1)
            )
        ).first()
    if row is None or row[0] is None or row[1] is None:
        return None
    return row[0], row[1]


async def _staff_message_key(
    conversation_id: uuid.UUID, external_message_id: str, kinds: tuple[str, ...]
) -> tuple[str, uuid.UUID] | None:
    """Исходящее бота по адресу в чате с ключом `staff:<вид>:<id заявки>…` из белого списка."""
    async with session_scope() as session:
        key = await session.scalar(
            select(Message.idempotency_key)
            .where(
                Message.conversation_id == conversation_id,
                Message.external_message_id == external_message_id,
                Message.direction == MessageDirection.OUTBOUND,
                or_(*(Message.idempotency_key.like(f"staff:{kind}:%") for kind in kinds)),
            )
            .order_by(Message.created_at.desc())
            .limit(1)
        )
    if key is None:
        return None
    parts = key.split(":")
    try:
        return parts[1], uuid.UUID(parts[2])
    except (IndexError, ValueError):
        return None


class StaffNotification(NamedTuple):
    """Уведомление о заявке в чате службы: где лежит и с каким текстом ушло."""

    chat_id: str
    message_id: str
    # Текст, как он ушёл (статус `new`); None — текст снят хранением (spec 0032).
    text: str | None


async def load_staff_notification_target(request_id: uuid.UUID) -> StaffNotification | None:
    """Уведомление staff-чата о заявке: чат, сообщение и исходный текст (spec 0021 П-2).

    Нужны ОБА адреса: кнопки перерисовываются в том чате, где лежит сообщение, а с
    маршрутизацией по службам (spec 0026) это не обязательно чат, откуда пришла
    команда. Поэтому чат берётся из диалога самого уведомления, а не из
    настроек и не из входящего. Текст — основа карточки заявки при смене статуса
    (issue #92, `telegram/staff_card.py`): перевод сути заново не зовётся. None —
    уведомление не слалось (или без external_message_id: фейк-отправитель в тестах).
    """
    async with session_scope() as session:
        row = (
            await session.execute(
                select(Conversation.external_id, Message.external_message_id, Message.text)
                .join(Conversation, Conversation.id == Message.conversation_id)
                .where(Message.idempotency_key == f"staff:request_created:{request_id}")
            )
        ).first()
    if row is None or row[0] is None or row[1] is None:
        return None
    return StaffNotification(row[0], row[1], row[2])


async def load_staff_reminder_targets(request_id: uuid.UUID) -> list[tuple[str, str]]:
    """Напоминания staff-чатам о заявке: (чат, сообщение) каждого (spec 0028, issue #235).

    Под ними те же кнопки, что под уведомлением, — после перехода их перерисовывают
    вместе с карточкой, иначе одна из клавиатур всегда протухшая. Чат — из диалога
    самого напоминания, как у `load_staff_notification_target`.
    """
    keys = [f"staff:{kind}:{request_id}" for kind in STAFF_REMINDER_KINDS]
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(Conversation.external_id, Message.external_message_id)
                .join(Conversation, Conversation.id == Message.conversation_id)
                .where(Message.idempotency_key.in_(keys))
                .order_by(Message.created_at)
            )
        ).all()
    return [(chat_id, message_id) for chat_id, message_id in rows if chat_id and message_id]


async def notification_already_sent(idempotency_key: str) -> bool:
    """Уведомление с этим ключом уже отправлено (P-8, Task 0017)?

    Ключ уникален в паре с tenant_id (ограничение messages); RLS ограничивает
    видимость текущим тенантом. Опора идемпотентности подписчиков при повторной
    доставке события.
    """
    async with session_scope() as session:
        existing = await session.scalar(
            select(Message.id).where(Message.idempotency_key == idempotency_key)
        )
    return existing is not None
