"""ORM-модели диалога — общие для всех гостевых каналов (Task 0016, spec 0027 §2, §9).

Таблицы канал-агностичны с рождения (колонка `channel`, уникальность
`(tenant_id, channel, external_id)`): §9 объявляет Conversation/Message
сущностями ядра диалога, а не Telegram. До spec 0027 код жил в
`channels/telegram/models.py`; вынесен сюда с приходом второго канала (web) —
таблицы и миграции (0008/0009) не менялись, только модуль-владелец.

Все таблицы тенантные: канон RLS скопирован с `TenantIsolationCanary`
(`platform/models.py`, Task 0009), RLS-блок — в миграции 0008 (копия канона
0002). `tenant_id` берётся из `tenant_context` по умолчанию; подлог чужого
tenant_id отвергает RLS-политика (WITH CHECK).

Идентичность гостя (`Guest`/`GuestIdentity`) живёт в `modules/guests`
(spec 0027); связь `Conversation` → `GuestIdentity` появится аддитивной
колонкой в PR D (веб-канал), телеграм-диалоги остаются без неё до auth-only.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Enum, ForeignKey, String, Text, UniqueConstraint, Uuid
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.tenancy import current_tenant_id


class MessageDirection(enum.StrEnum):
    """Направление сообщения: входящее от гостя или исходящее от платформы."""

    INBOUND = "inbound"
    OUTBOUND = "outbound"


class MessageContentKind(enum.StrEnum):
    """Тип содержимого сохранённого сообщения (совпадает с channels.base.MessageKind).

    Хранится строкой, чтобы история диалога была самодостаточна: по ней видно,
    что гость прислал не-текст, даже если сам контент Phase 0 не разбирает.

    Состав обязан отражать `channels.base.MessageKind`: `insert_inbound_message`
    пишет `MessageContentKind(message.kind.value)`, поэтому недостающее значение
    роняет запись входящего (spec 0021 П-2: `callback` — нажатие inline-кнопки).
    Колонка — VARCHAR(16), `native_enum=False` (см. ниже), так что новое значение
    не требует миграции БД, пока укладывается в длину.
    """

    TEXT = "text"
    # Нажатие inline-кнопки персонала (callback_query): `text` = callback_data
    # (`req:<uuid>:<действие>`), а не свободный текст (spec 0021 П-2).
    CALLBACK = "callback"
    UNSUPPORTED = "unsupported"
    # Фото гостя из веб-чата (spec 0081 §6): файл — `file_id`, `text` — NULL.
    # Пишет только маршрут фото канала, нормализация входящих его не порождает,
    # поэтому в `channels.base.MessageKind` его нет.
    PHOTO = "photo"


# Единственное место истины для enum-колонок: значения — .value членов
# (SQLAlchemy по умолчанию пишет ИМЕНА — "INBOUND"; нам нужны "inbound").
# native_enum=False — обычный VARCHAR: смена состава значений остаётся миграцией
# данных, а не ALTER TYPE (тот же довод, что у RequestStatus в модуле requests).
_direction_column_type = Enum(
    MessageDirection,
    name="message_direction",
    native_enum=False,
    length=16,
    values_callable=lambda members: [member.value for member in members],
)
_content_kind_column_type = Enum(
    MessageContentKind,
    name="message_content_kind",
    native_enum=False,
    length=16,
    values_callable=lambda members: [member.value for member in members],
)


class Conversation(Base):
    """Диалог с гостем в конкретном канале (§9: сущность Conversation).

    Один диалог на пару (канал, чат гостя) у тенанта: сообщения гостя из одного
    Telegram-чата собираются в одну Conversation. `external_id` — идентификатор
    чата у провайдера (Telegram chat.id как строка).
    """

    __tablename__ = "conversations"
    # Один диалог на (tenant, channel, external_id): повторное сообщение из того
    # же чата находит существующий диалог, а не плодит новый.
    __table_args__ = (UniqueConstraint("tenant_id", "channel", "external_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    channel: Mapped[str] = mapped_column(String(32))
    external_id: Mapped[str] = mapped_column(String(128))
    # Состояние гейта подтверждения P-9 между ходами (Task 0017): предложенный, но
    # не исполненный вызов инструмента (сериализованный `ai.orchestrator.
    # PendingAction`: {"tool_name", "arguments"}). NULL = ожидания нет. Гейт должен
    # пережить два вебхука (гость просит → «оформить?» → гость «да»), поэтому живёт
    # в БД рядом с диалогом, а не в памяти процесса (ADR-011).
    pending_action: Mapped[dict[str, Any] | None] = mapped_column(JSONB())
    # Идентичность гостя (modules/guests, spec 0027 §3.2, миграция 0015):
    # веб-диалог рождается привязанным (заполняет канал web), telegram — NULL до
    # auth-only. БЕЗ FK — граница модулей (довод request_origins.request_id).
    guest_identity_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    # Согласие гостя на обработку ПД (spec 0029 §1, миграция 0016): доказательная
    # запись consent-gate'а канала telegram — у телеграм-гостя нет ни Stay, ни
    # сессии, и диалог остаётся единственной его долгоживущей сущностью.
    # NULL = согласия нет (все диалоги до миграции) → гейт при первом сообщении.
    # Web хранит своё согласие на сессии (`guest_sessions`, spec 0027): там оно
    # даётся на каждую привязку. Правило «версия актуальна» — одно на оба канала
    # (`channels/common/consent.py`).
    consent_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    consent_version: Mapped[str | None] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)


class Message(Base):
    """Одно сообщение диалога (§9: сущность Message).

    Retention (§9, issue #42, spec 0032): строки старше `messages_retention_days`
    удаляет `channels/common/retention.py` из цикла воркера; опустевшие давно не
    обновлявшиеся Conversation удаляются следом.

    Входящее несёт `idempotency_key` (ключ доставки провайдера) под уникальным
    ограничением — повторный вебхук не создаёт второго сообщения (P-8). Исходящее
    `idempotency_key` не имеет (NULL): у платформенных ответов нет внешней доставки,
    которую надо дедуплицировать, а Postgres считает NULL-и различными.
    """

    __tablename__ = "messages"
    # Идемпотентность входящих (P-8): ключ доставки уникален в пределах тенанта.
    # Namespace в ключе ("telegram:update:<id>") исключает коллизию между каналами,
    # поэтому канал в ограничение не входит. NULL (исходящие) не участвуют.
    __table_args__ = (UniqueConstraint("tenant_id", "idempotency_key"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    direction: Mapped[MessageDirection] = mapped_column(_direction_column_type)
    content_kind: Mapped[MessageContentKind] = mapped_column(_content_kind_column_type)
    # Текст сообщения; у CALLBACK — callback_data кнопки (`req:<uuid>:<действие>`).
    # NULL для не-текстовых входящих: unsupported (стикер, голос) и photo.
    text: Mapped[str | None] = mapped_column(Text())
    # Идентификатор сообщения у провайдера (Telegram message_id как строка):
    # для входящих — по нему Phase 1 восстановит reply_to; для исходящих —
    # id отправленного сообщения (если провайдер вернул).
    external_message_id: Mapped[str | None] = mapped_column(String(128))
    # Ключ идемпотентности доставки (см. __table_args__); NULL у исходящих.
    idempotency_key: Mapped[str | None] = mapped_column(String(128))
    # correlation_id запроса-вебхука (§10.2): связывает строку с её следом в логах —
    # прямая опора DoD «Message в БД с correlation_id».
    correlation_id: Mapped[str] = mapped_column(String(64))
    # Заявка, итог которой сообщает это исходящее (spec 0076 §4.1): под ним веб-чат
    # ставит кнопки оценки. Пишет только `notify_guest_on_request_closed`; NULL —
    # у всех прочих сообщений. Без FK — граница модулей (довод `RequestOrigin`).
    request_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    # Файл входящего фото гостя (spec 0081 §6, миграция 0084): строка
    # `uploaded_files` узла, только у `content_kind = photo`. SET NULL — файл
    # ушёл ретеншном раньше строки: сообщение остаётся «было фото», без файла.
    file_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("uploaded_files.id", ondelete="SET NULL"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class RequestOrigin(Base):
    """Привязка заявки к диалогу-источнику (Task 0017, ADR-011): куда вернуть гостю
    подтверждение о выполнении.

    Событие `request.status_changed` несёт только доменный `request_id` — оно не
    знает канал и чат гостя (в Phase 0 нет модуля `guests/` и идентичностей). Канал
    записывает эту привязку в момент создания заявки (`ACTION_DONE` оркестратора) и
    по ней подписчик `notify_guest_on_request_closed` находит диалог гостя. Обратная
    адресация — забота композиционного слоя, а не домена (P-2/P-5).

    `request_id` — БЕЗ FK на `service_requests`: канал не связывает свою схему с
    таблицей чужого модуля (P-2), хранит id как непрозрачную ссылку из события.
    Таблица тенантная (RLS-канон 0002). В Phase 1 вытесняется резолвом идентичности
    гостя (`guests/` + `GuestIdentity`) — тогда ADR-011 помечается superseded.
    """

    __tablename__ = "request_origins"
    # Одна привязка на заявку у тенанта: повторная запись того же request_id
    # (пере-доставка/ретрай) идемпотентна — конфликт по этому ограничению.
    __table_args__ = (UniqueConstraint("tenant_id", "request_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    # Доменный id заявки (из события request.created) — непрозрачная ссылка, без FK.
    request_id: Mapped[uuid.UUID] = mapped_column(Uuid())
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class ConversationEscalation(Base):
    """Факт «бот позвал сотрудника» — durable-счёт эскалаций (spec 0035 §6.1).

    До этой таблицы эскалация жила только событием `conversation.escalated` в
    outbox и строкой в логе, и число «сколько раз за день бот звал человека»
    взять было неоткуда. Обе альтернативы отвергнуты в §6.1: считать
    `outbox_events` значит сделать механизм доставки хранилищем событий вопреки
    ADR-005 (срок жизни строки там — настройка ретеншна, а не свойство факта),
    считать staff-уведомления в `messages` — скрытая связь и молчаливое
    занижение (при ненастроенном staff-чате уведомления нет, а эскалация была).

    `conversation_id` — `ON DELETE SET NULL`, а не `CASCADE`: ретеншн гостевых
    текстов (spec 0032) через 90 дней сносит старые диалоги, но факт «бот позвал
    человека» текста гостя не содержит и переживать ретеншн вправе. Столбец
    поэтому NULLABLE — «диалога больше нет», а не «эскалации не было».

    `reason` — обычный `String`, а НЕ канон enum-как-VARCHAR соседних колонок
    (`_direction_column_type` и рядом). Канон стоит там, где состав значений —
    живой контракт и чтение обязано отвергнуть чужое значение; здесь строка —
    архивная метка причины: `EscalationReason` вправе потерять члена (как
    ADR-013 убрал статус `assigned`), и такая правка не должна делать
    нечитаемыми строки, записанные до неё.

    Персональных данных таблица не содержит — ни текста гостя, ни имени
    (spec 0035 §12), поэтому в ретеншн гостевых текстов она не входит.
    """

    __tablename__ = "conversation_escalations"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="SET NULL"), index=True
    )
    reason: Mapped[str] = mapped_column(String(32))
    # Заявка, которую завела эта эскалация (spec 0039 §2.5, миграция 0029):
    # по ней ход гостя гасит повтор несрочной карточки. БЕЗ FK — непрозрачная
    # ссылка на таблицу чужого модуля (довод `RequestOrigin.request_id`). NULL —
    # заявки нет: служба эскалаций не задана, создание не удалось, эскалацию
    # поглотила дедупликация или строка старше миграции.
    request_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    # Счёт за сутки (`count_escalations`) фильтрует по этой колонке — индекс по
    # образцу `reserved_until` в миграции 0023.
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, index=True)


class UnansweredQuestion(Base):
    """Вопрос гостя, на который в справочнике отеля не нашлось факта (spec 0036 §6).

    Справочник заполняет отель, а знает, чего в нём не хватает, только гость:
    эта таблица — источник пополнения справочника и единственная обратная связь,
    которая делает его живым. Строку пишет канал по полю исхода
    `OrchestratorTurn.unanswered_question` — буква в букву канон
    `ConversationEscalation` выше (P-12, R-10).

    Эскалацией это НЕ является (spec 0022): «во сколько завтрак» не требует
    человека сейчас, а отель на 310 номеров, получающий уведомление на каждый
    неизвестный факт, выключит уведомления к концу первой недели.

    Ни статуса, ни «скрыть»: окно страницы «Справочник отеля» — 7 дней (§7), она
    стирает список сама, а колонка состояния потребовала бы от менеджера
    действия ради того, что и так исчезнет.

    `question` — пересказ вопроса моделью, то есть ТЕКСТ ГОСТЯ (строка в
    `docs/PII_REGISTRY.md`): ретеншн гостевых текстов (spec 0032, 90 дней) сносит
    строку по её собственному возрасту, а не только каскадом за диалогом.
    Поэтому `conversation_id` здесь — обычный `ON DELETE CASCADE` и NOT NULL, а
    не `SET NULL` соседней таблицы: та переживает ретеншн, потому что текста
    гостя не содержит, а эта содержит и пережить его не вправе.

    Идемпотентность (P-8) своего ключа не требует: строка пишется в ходе
    обработки сообщения, а повторную доставку того же сообщения отсекает выше по
    потоку уникальность `messages.idempotency_key`.
    """

    __tablename__ = "unanswered_questions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    # Предел длины — один на схему инструмента, разбор и колонку:
    # `ai.unanswered_question.UNANSWERED_QUESTION_MAX_CHARS` (P-12). Обрезку делает
    # разбор сигнала: `maxLength` схемы — просьба к модели, а не гарантия.
    question: Mapped[str] = mapped_column(String(200))
    # Оба чтения таблицы фильтруют по возрасту (окно страницы 7 дней и ретеншн
    # 90 дней) — индекс по образцу `conversation_escalations.created_at`.
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, index=True)


class GuestReplyLanguageCheck(Base):
    """Проверка алфавита одного ответа гостю (#1043, spec 0035 §8.2).

    Строку пишет ход гостя (`reply_language.check_reply_language`), когда и гость, и
    ответ написаны каждый своим алфавитом с явным большинством; несовпадение —
    `guest_alphabet <> reply_alphabet`. Читает копия утренней сводки основателю — число
    за сутки отеля, поэтому таблица, а не счётчик процесса: рестарт его обнуляет.

    Ни текста гостя, ни ссылки на диалог или гостя здесь нет — только алфавиты и
    время, поэтому носителем ПД таблица не является и ретеншна гостевых текстов
    (spec 0032) не ждёт. Найти диалог несовпадения — по событию лога
    `guest_reply_language_mismatch` с `conversation_id`.
    """

    __tablename__ = "guest_reply_language_checks"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    # Значения `shared.alphabet.Alphabet`: latin, cyrillic, other.
    guest_alphabet: Mapped[str] = mapped_column(String(16))
    reply_alphabet: Mapped[str] = mapped_column(String(16))
    # Читается только окном суток — индекс по образцу `unanswered_questions.created_at`.
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, index=True)


class GuestUndeliveredNotice(Base):
    """Итог заявки, не ушедший гостю, — для плашки в кабинете (spec 0102 §4.2, #1571).

    Пишет доставка итога (`telegram/guest_delivery.py`), когда гостю не ушло, а чата службы
    в Telegram у отеля нет: о неушедшем узнает кабинет, а не только журнал. Одна строка
    на итог — ключ от ключа итога. `resolved_at` ставит «Сообщили гостю» в кабинете или
    следующее уведомление, дошедшее до гостя по той же заявке.

    Текста гостю здесь нет — вид итога и причина; суть и комнату кабинет берёт из заявки.
    Носителем ПД таблица не является. `request_id` — без FK, как у `RequestOrigin`.
    """

    __tablename__ = "guest_undelivered_notices"
    __table_args__ = (UniqueConstraint("tenant_id", "idempotency_key"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    request_id: Mapped[uuid.UUID] = mapped_column(Uuid(), index=True)
    channel: Mapped[str] = mapped_column(String(32))
    # Значения `guest_push.GuestNoticeKind` и `guest_push.UndeliveredReason`.
    notice_kind: Mapped[str] = mapped_column(String(32))
    reason: Mapped[str] = mapped_column(String(32))
    idempotency_key: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    resolved_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
