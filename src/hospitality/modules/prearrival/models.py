"""Таблицы модуля prearrival (spec 0101 §4, ADR-033 п. 2–3) — тенантные, RLS-канон 0002.

Будущий заезд — не проживание: `Stay` до заселения не заводится. Приглашение к заезду —
запись о брони из отчёта заездов Opera; ссылки заезда — его токены (в БД — SHA-256, канон
секретов ADR-008). Адреса почты в таблицах нет: письмо до заезда хранит HMAC адреса (§6).
Ссылки на `stays` — без FK (граница модулей): `attached_stay_id` — идентификатор, его
проверяет срок хранения (`retention.py`).
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime

from sqlalchemy import Date, Enum, ForeignKey, Index, SmallInteger, String, Uuid
from sqlalchemy import text as sql_text
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.tenancy import current_tenant_id


class InviteState(enum.StrEnum):
    """Живо ли приглашение: `expired` — бронь пропала или Stay не появился (§4 п. 5)."""

    EXPECTED = "expected"
    EXPIRED = "expired"


class MessageState(enum.StrEnum):
    """Состояние письма до заезда (§6); пишет шаг `letters.py`."""

    # Письма ещё не было и решения о нём нет.
    NONE = "none"
    # По отчёту `message_source_id` не пишем (адреса нет, отказ, общий адрес); следующий
    # отчёт решение пересматривает.
    SKIPPED = "skipped"
    # Режим `dry_run`: письмо ушло бы. Включили `auto` — уйдёт, если заезд ещё впереди.
    DRY_RUN = "dry_run"
    # Ссылка записана, письмо передаётся; так и осталось — исход неясен, `unknown`.
    SENDING = "sending"
    SENT = "sent"
    # Сервер отказал, письма нет: до трёх повторов за два часа.
    FAILED = "failed"
    # Письмо могло уйти: второй раз не шлём.
    UNKNOWN = "unknown"


class LettersEpisode(enum.StrEnum):
    """Идущий алерт о письмах отеля (§6–§7): один на эпизод, ✅ — на выходе."""

    OVER_CAP = "over_cap"
    FAILING = "failing"
    KEY_CHANGED = "key_changed"


class LinkDelivery(enum.StrEnum):
    """Чем ссылка дошла до гостя — листок по брони или письмо; доверенным не считается ни один."""

    PAPER = "paper"
    EMAIL = "email"


def _enum_column[E: enum.StrEnum](enum_class: type[E], name: str) -> Enum:
    return Enum(
        enum_class,
        name=name,
        native_enum=False,
        length=16,
        values_callable=lambda members: [member.value for member in members],
    )


class ArrivalInvite(Base):
    """Приглашение к заезду — бронь из отчёта заездов (GLOSSARY, spec 0101 §4).

    `missed_snapshots` — подряд идущие отчёты без этой брони: два и брони нет в доме —
    приглашение гаснет. `stay_seen_at` — когда сверка впервые увидела проживание брони
    (опора `prearrival_matched_ratio`); `attached_stay_id` — Stay, к которому привязана
    первая ссылка заезда.
    """

    __tablename__ = "arrival_invites"
    __table_args__ = (
        Index("uq_arrival_invites_tenant_booking", "tenant_id", "booking_ref", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    booking_ref: Mapped[str] = mapped_column(String(64))
    # День заезда по календарю отеля — как в отчёте.
    arrival_date: Mapped[date] = mapped_column(Date(), index=True)
    state: Mapped[InviteState] = mapped_column(
        _enum_column(InviteState, "arrival_invite_state"), default=InviteState.EXPECTED
    )
    message_state: Mapped[MessageState] = mapped_column(
        _enum_column(MessageState, "arrival_message_state"), default=MessageState.NONE
    )
    # HMAC-SHA256 адреса (hex), на который письмо отправляли: по нему — отказ от писем.
    email_hmac: Mapped[str | None] = mapped_column(String(64))
    # Сколько раз письмо отправляли; два часа повторов — от первой попытки (§6).
    message_attempts: Mapped[int] = mapped_column(
        SmallInteger(), default=0, server_default=sql_text("0")
    )
    message_first_attempt_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    message_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    message_source_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    missed_snapshots: Mapped[int] = mapped_column(
        SmallInteger(), default=0, server_default=sql_text("0")
    )
    stay_seen_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    attached_stay_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    # Когда гость привязан: сутки спустя анкета до заезда стирается (spec 0104 §4).
    attached_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    expired_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)


class ArrivalLink(Base):
    """Ссылка заезда — токен листка по брони или письма (GLOSSARY, spec 0101 §4).

    Живых ссылок у приглашения может быть несколько: листок не гасит ссылку письма,
    повторная печать гасит прежнюю бумажную. `room_attempts` — неверные номера комнаты,
    когда проживание брони уже есть, и попытки в пути (резерв до ответа `guests`, иной исход
    его возвращает); на пределе отеля — `locked_at`.
    """

    __tablename__ = "arrival_links"
    __table_args__ = (
        Index("uq_arrival_links_tenant_token", "tenant_id", "token_hash", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    invite_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("arrival_invites.id", ondelete="CASCADE"), index=True
    )
    # SHA-256 hex от opaque-токена 256 бит — тот же хэш ложится в `stay_bind_links`.
    token_hash: Mapped[str] = mapped_column(String(64))
    delivered_via: Mapped[LinkDelivery] = mapped_column(
        _enum_column(LinkDelivery, "arrival_link_delivery")
    )
    room_attempts: Mapped[int] = mapped_column(
        SmallInteger(), default=0, server_default=sql_text("0")
    )
    locked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class ArrivalOptout(Base):
    """Отказ от писем до заезда — HMAC адреса (spec 0101 §6–§7); пишет `optouts.py`.

    Ключ HMAC — производный от ключа шифрования полей с меткой назначения и id отеля.
    Бессрочен, пока отель пользуется письмами; удаляется по обращению гостя.
    """

    __tablename__ = "arrival_optouts"
    __table_args__ = (
        Index("uq_arrival_optouts_tenant_email", "tenant_id", "email_hmac", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    email_hmac: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class PrearrivalSyncState(Base):
    """Последний применённый отчёт заездов отеля: тот же `source_id` — ноль действий (P-8).

    Без неё повтор того же отчёта считал бы пропуск брони дважды. `last_taken_at` — момент
    приёма применённого отчёта, `stale_alerted_at` — эпизод «отчёт заездов устарел»
    (ERR-PREARRIVAL-004, миграция 0140): алерт — на входе, полоса кабинета — пока он идёт.
    `letters_episode` — идущий алерт о письмах, `letters_key_check` — отпечаток ключа отказов
    от писем (0149): не совпал — письма стоят до слова основателя (§7).
    """

    __tablename__ = "prearrival_sync_state"

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True, default=current_tenant_id
    )
    last_source_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    last_applied_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    last_taken_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    stale_alerted_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    letters_episode: Mapped[LettersEpisode | None] = mapped_column(
        _enum_column(LettersEpisode, "arrival_letters_episode")
    )
    letters_key_check: Mapped[str | None] = mapped_column(String(64))
