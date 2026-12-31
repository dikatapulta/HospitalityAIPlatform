"""ORM-модели модуля feedback: оценка заявки (spec 0076 §4.1) и дело о жалобе (spec 0119 §4).

Таблицы тенантные: канон RLS скопирован с `TenantIsolationCanary`
(`platform/models.py`), RLS-блок — в миграциях 0068 и 0166 (копии канона 0002).
FK в чужие модули нет (образец `table_bookings`): оценка и дело знают заявку, её службу
и карточку по id. FK в ядро — файл фото и сотрудник, записавший жалобу.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Enum,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    false,
)
from sqlalchemy import (
    text as sql_text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.tenancy import current_tenant_id


class FeedbackRating(enum.StrEnum):
    """Оценка гостя (§2): палец вверх или вниз — без звёзд (§11)."""

    UP = "up"
    DOWN = "down"


# Канон `request_status`: VARCHAR со значениями `.value`, а не тип Postgres.
rating_column_type = Enum(
    FeedbackRating,
    name="feedback_rating",
    native_enum=False,
    length=8,
    values_callable=lambda members: [member.value for member in members],
)


class RequestFeedback(Base):
    """Одна оценка на заявку (§4.1): `(tenant_id, request_id)` уникален.

    `category_id` — служба заявки на момент оценки: сводка считает по ней без
    чужого SQL (P-2). `comment` — текст гостя, срок у spec 0032: ретеншн
    обнуляет его по `comment_at`, оценка и служба остаются. `card_request_id` —
    карточка пальца вниз в службе эскалаций; NULL — карточки нет (оценка `up`
    или шаг карточки не удался).
    """

    __tablename__ = "request_feedback"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "request_id", name="uq_request_feedback_tenant_id_request_id"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    request_id: Mapped[uuid.UUID] = mapped_column(Uuid())
    category_id: Mapped[uuid.UUID] = mapped_column(Uuid())
    rating: Mapped[FeedbackRating] = mapped_column(rating_column_type)
    comment: Mapped[str | None] = mapped_column(Text())
    comment_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    card_request_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, index=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)


class ComplaintSource(enum.StrEnum):
    """Откуда жалоба (spec 0119 §2)."""

    GUEST_CHAT = "guest_chat"
    QR_FORM = "qr_form"
    RATING = "rating"
    STAFF = "staff"


class ComplaintCause(enum.StrEnum):
    """Причина — закрытый список, один на все отели (spec 0119 §4)."""

    CLEANLINESS = "cleanliness"
    BREAKAGE = "breakage"
    NOISE = "noise"
    LONG_WAIT = "long_wait"
    EMPLOYEE = "employee"
    FOOD = "food"
    BILLING = "billing"
    SAFETY = "safety"
    HEALTH = "health"
    LOSS = "loss"
    OTHER = "other"


# Подписи персоналу (язык кабинета — русский, spec 0033): один словарь на все входы.
COMPLAINT_CAUSE_LABELS: dict[ComplaintCause, str] = {
    ComplaintCause.CLEANLINESS: "Чистота",
    ComplaintCause.BREAKAGE: "Поломка",
    ComplaintCause.NOISE: "Шум",
    ComplaintCause.LONG_WAIT: "Долго ждал",
    ComplaintCause.EMPLOYEE: "Сотрудник",
    ComplaintCause.FOOD: "Еда",
    ComplaintCause.BILLING: "Счёт и оплата",
    ComplaintCause.SAFETY: "Безопасность",
    ComplaintCause.HEALTH: "Здоровье",
    ComplaintCause.LOSS: "Пропажа или порча вещей",
    ComplaintCause.OTHER: "Другое",
}


class ComplaintSeverity(enum.StrEnum):
    NORMAL = "normal"
    SERIOUS = "serious"


class ComplaintAnswer(enum.StrEnum):
    """Что гость ответил на «Сейчас всё хорошо?»; `no_answer` вносит только сотрудник."""

    RESOLVED = "resolved"
    NOT_RESOLVED = "not_resolved"
    NO_ANSWER = "no_answer"


def _varchar_enum(members: type[enum.StrEnum], name: str) -> Enum:
    """Канон `request_status`: VARCHAR со значениями `.value`, а не тип Postgres."""
    return Enum(
        members,
        name=name,
        native_enum=False,
        length=16,
        values_callable=lambda items: [item.value for item in items],
    )


class Complaint(Base):
    """Дело о жалобе (spec 0119 §4). Состояние — у карточки `card_request_id`, не здесь.

    Id карточки выбирается до неё (Р-3 spec 0038): `card_created = false` — карточки ещё
    нет, и её дозаводит повтор или любое действие с делом. `card_urgent` — какой она должна
    быть: тяжесть `serious`, гость просит человека или ответил «не решено».
    `replaced_card_id` — прежняя карточка, которую новая ещё не сняла с очереди.

    `closed_at` пишет дело вместе со сменой карточки: по нему ищут открытое дело диалога.
    `taken_at` — первое взятие: карточка меняется, а «взяли за» считается от него.
    Тексты (`text`, `gist`, `translation_ru`, `measures`, `outcome`), `contact` и связь с гостем
    (`stay_id`, `conversation_id`) обнуляет ретеншн через 90 дней (spec 0032).
    """

    __tablename__ = "complaints"
    __table_args__ = (
        UniqueConstraint("tenant_id", "number", name="uq_complaints_tenant_id_number"),
        UniqueConstraint("tenant_id", "client_key", name="uq_complaints_tenant_id_client_key"),
        CheckConstraint(
            "(guest_answer IS NULL) = (answered_at IS NULL)", name="answer_with_its_time"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    # «Жалоба №14»: сквозной номер отеля, не дневной.
    number: Mapped[int] = mapped_column(Integer())
    source: Mapped[ComplaintSource] = mapped_column(
        _varchar_enum(ComplaintSource, "complaint_source")
    )
    # Ключ отправки: повтор — то же дело (P-8). `appended_keys` — ключи дописанных сообщений.
    client_key: Mapped[str] = mapped_column(String(64))
    appended_keys: Mapped[list[str]] = mapped_column(
        ARRAY(String(64)), default=list, server_default=sql_text("'{}'")
    )
    text: Mapped[str | None] = mapped_column(Text())
    gist: Mapped[str | None] = mapped_column(Text())
    translation_ru: Mapped[str | None] = mapped_column(Text())
    language: Mapped[str | None] = mapped_column(String(2))
    # Как ответить гостю: телефон, почта или комната — сам оставил в форме без кода.
    contact: Mapped[str | None] = mapped_column(String(200))
    room_number: Mapped[str | None] = mapped_column(String(20))
    room_confirmed: Mapped[bool] = mapped_column(Boolean(), default=False, server_default=false())
    place_key: Mapped[str | None] = mapped_column(String(32))
    # На какую службу жалуются; NULL — не ясно. Не служба жалоб: та у карточки.
    category_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    cause: Mapped[ComplaintCause] = mapped_column(_varchar_enum(ComplaintCause, "complaint_cause"))
    severity: Mapped[ComplaintSeverity] = mapped_column(
        _varchar_enum(ComplaintSeverity, "complaint_severity")
    )
    stay_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), index=True)
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), index=True)
    card_request_id: Mapped[uuid.UUID] = mapped_column(Uuid(), unique=True)
    card_created: Mapped[bool] = mapped_column(Boolean(), default=False, server_default=false())
    card_urgent: Mapped[bool] = mapped_column(Boolean(), default=False, server_default=false())
    # Гость просит, чтобы к нему подошли: карточка говорит это и тем, кому дело закрыто.
    wants_person: Mapped[bool] = mapped_column(Boolean(), default=False, server_default=false())
    # Хоть одно сообщение дела — о сотруднике или о ресепшене: диалог ресепшену закрыт. Причина у
    # дела одна, и более тяжёлая её сменила бы — поэтому отдельной меткой, а не по причине.
    hides_conversation: Mapped[bool] = mapped_column(
        Boolean(), default=False, server_default=false()
    )
    replaced_card_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    taken_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    measures: Mapped[str | None] = mapped_column(Text())
    outcome: Mapped[str | None] = mapped_column(Text())
    guest_answer: Mapped[ComplaintAnswer | None] = mapped_column(
        _varchar_enum(ComplaintAnswer, "complaint_answer")
    )
    answered_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # Кто записал со слов гостя: имя гаснет со стёртой учёткой (spec 0105).
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    created_by_display_name: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, index=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)


class ComplaintRequest(Base):
    """Заявка при деле: починка, о которой жалоба, или оценённая пальцем вниз."""

    __tablename__ = "complaint_requests"
    __table_args__ = (
        UniqueConstraint(
            "complaint_id", "request_id", name="uq_complaint_requests_complaint_request"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    complaint_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("complaints.id", ondelete="CASCADE"))
    request_id: Mapped[uuid.UUID] = mapped_column(Uuid(), index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class ComplaintPhoto(Base):
    """Фото при деле, а не при карточке: фото заявки видит каждый, кто видит карточку.

    Файл держит узел (назначение `request_photo`, канон `RequestPhoto`): он удаляет файл по
    сроку — уходит и связь.
    """

    __tablename__ = "complaint_photos"
    __table_args__ = (
        UniqueConstraint("complaint_id", "file_id", name="uq_complaint_photos_complaint_file"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    complaint_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("complaints.id", ondelete="CASCADE"))
    file_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("uploaded_files.id", ondelete="CASCADE"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
