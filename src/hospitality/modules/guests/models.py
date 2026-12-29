"""ORM-модели модуля guests (spec 0027 §1.1, ADR-008 §3, FOUNDATION §9).

Все таблицы тенантные: канон RLS скопирован с `TenantIsolationCanary`
(`platform/models.py`), RLS-блок — в миграциях 0014 и 0027 (копия канона 0002).
`tenant_id` берётся из `tenant_context` по умолчанию; подлог чужого tenant_id
отвергает RLS-политика (WITH CHECK). Гость существует в границах тенанта —
кросс-отельного профиля нет (ADR-008, privacy).

Секреты в БД не хранятся в открытом виде (ADR-008):
- `StayAccessCode.code_hash` — bcrypt (пространство кодов мало́ — 30⁶,
  голый SHA-256 перебирается офлайн при утечке БД);
- `GuestSession.token_hash` и `StayBindLink.token_hash` — SHA-256 (энтропия
  токена 256 бит — медленный хэш не нужен, нужен индексируемый детерминизм
  для выборки по токену).
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, Enum, ForeignKey, Index, Integer, SmallInteger, String, Uuid
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.tenancy import current_tenant_id


class GuestIdentityKind(enum.StrEnum):
    """Канал/источник идентификатора гостя (ADR-008 §3, GLOSSARY).

    Создаются `WEB` (привязка веб-чата по коду заселения, spec 0027),
    `TELEGRAM` (тот же код в Telegram, `external_id` — chat_id, spec 0074) и
    `WHATSAPP` (тот же код в WhatsApp, `external_id` — ключ чата `wa-…`, а не
    номер телефона, spec 0102 §3); остальные значения — контракт модели:
    phone/email/pms — с соответствующими каналами и PMS-синхронизацией (ADR-004).
    """

    TELEGRAM = "telegram"
    WHATSAPP = "whatsapp"
    WEB = "web"
    PHONE = "phone"
    EMAIL = "email"
    PMS = "pms"


class StayStatus(enum.StrEnum):
    """Жизненный цикл проживания (ADR-008 §3).

    Spec 0027 использует `checked_in`/`checked_out`; `expected` и `cancelled` —
    контракт под кабинет персонала (#48) и PMS-синхронизацию (ADR-004), веток
    кода под них в этой серии нет (P-1).
    """

    EXPECTED = "expected"
    CHECKED_IN = "checked_in"
    CHECKED_OUT = "checked_out"
    CANCELLED = "cancelled"


class StaySource(enum.StrEnum):
    """Кто завёл и ведёт Stay (spec 0058 §2.1, ADR-004 п. 4).

    `manual` — кабинет и CLI; `pms` — сверка со снимком Opera: комнату и даты
    такого Stay снимок перезаписывает, ручной Stay снимок не трогает никогда.
    """

    MANUAL = "manual"
    PMS = "pms"


# Единственное место истины для enum-колонок: значения — .value членов;
# native_enum=False — обычный VARCHAR (смена состава значений — миграция
# данных, а не ALTER TYPE; тот же довод, что у RequestStatus).
_identity_kind_column_type = Enum(
    GuestIdentityKind,
    name="guest_identity_kind",
    native_enum=False,
    length=16,
    values_callable=lambda members: [member.value for member in members],
)
_stay_status_column_type = Enum(
    StayStatus,
    name="stay_status",
    native_enum=False,
    length=16,
    values_callable=lambda members: [member.value for member in members],
)
_stay_source_column_type = Enum(
    StaySource,
    name="stay_source",
    native_enum=False,
    length=16,
    values_callable=lambda members: [member.value for member in members],
)


class Guest(Base):
    """Человек, проживающий или проживавший в отеле (GLOSSARY: «Гость»).

    Личность отделена от идентификаторов в каналах (`GuestIdentity`, §9):
    «гость = номер телефона» — запрещённое упрощение. `display_name` — PII
    (docs/PII_REGISTRY.md), необязательное: заселение не должно упираться
    в заполнение имени.
    """

    __tablename__ = "guests"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    display_name: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)


class GuestIdentity(Base):
    """Идентификатор гостя в конкретном канале (§9, ADR-008 §3).

    Один гость — много идентификаторов; слияние дубликатов — перевешивание
    `guest_id` (модель поддерживает с первого дня, автоматика — не сейчас).
    Для `kind=web` `external_id` — UUID клиента, порождённый при привязке
    (у веба нет внешнего провайдера с готовым id); каждая успешная привязка
    (второе устройство, повторный ввод кода) — своя идентичность.
    """

    __tablename__ = "guest_identities"
    # Уникальность идентификатора — в границах тенанта (ADR-008 §3):
    # один и тот же telegram-аккаунт в двух отелях — два разных гостя.
    __table_args__ = (
        Index(
            "uq_guest_identities_tenant_kind_external",
            "tenant_id",
            "kind",
            "external_id",
            unique=True,
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    guest_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("guests.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[GuestIdentityKind] = mapped_column(_identity_kind_column_type)
    external_id: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class Stay(Base):
    """Проживание — источник истины про доступ гостя (GLOSSARY, ADR-008 §3).

    Код заселения и все гостевые сессии валидны, пока Stay в `checked_in` и
    `now < check_out_at`; продление/ранний выезд правят Stay — доступ следует
    автоматически, отдельного действия с токенами не существует.

    Время — UTC (§9); интерпретация «выезд в 12:00» — в часовом поясе отеля
    из конфига тенанта, это забота вызывающих (CLI/кабинет), не модели.
    """

    __tablename__ = "stays"
    # Один АКТИВНЫЙ Stay на комнату — свойство БД, а не только проверка кода
    # (рекомендация ревью spec 0027): второй параллельный check_in той же
    # комнаты отвергает индекс, а не гонка проверок.
    __table_args__ = (
        Index(
            "uq_stays_tenant_room_checked_in",
            "tenant_id",
            "room_number",
            unique=True,
            postgresql_where="status = 'checked_in'",
        ),
        # Бронь Opera — у одного активного Stay тенанта (spec 0058 §3, миграция 0051);
        # обычный индекс по той же паре ищет и закрытые Stay брони (§2.2).
        Index(
            "uq_stays_tenant_pms_booking_checked_in",
            "tenant_id",
            "pms_booking_ref",
            unique=True,
            postgresql_where="status = 'checked_in'",
        ),
        Index("ix_stays_tenant_pms_booking_ref", "tenant_id", "pms_booking_ref"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    guest_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("guests.id", ondelete="CASCADE"), index=True
    )
    room_number: Mapped[str] = mapped_column(String(20))
    # Источник (spec 0058 §2.1) и номер брони Opera — ПД, связь с системой отеля
    # (docs/PII_REGISTRY.md); номер есть ровно у `pms` (CHECK миграции 0051).
    source: Mapped[StaySource] = mapped_column(
        _stay_source_column_type, default=StaySource.MANUAL, server_default="manual"
    )
    pms_booking_ref: Mapped[str | None] = mapped_column(String(64))
    # Применённых снимков подряд без строки этой брони: второй — выезд (§2.2).
    pms_missed_snapshots: Mapped[int] = mapped_column(
        Integer(), default=0, server_default=sql_text("0")
    )
    status: Mapped[StayStatus] = mapped_column(_stay_status_column_type)
    # Число гостей проживания (spec 0033 §6): кнопки «1–4» и поле «другое»
    # кабинета. Вход будущих квот #124 («лимит × guests_count»).
    guests_count: Mapped[int] = mapped_column(SmallInteger(), default=1)
    check_in_at: Mapped[datetime] = mapped_column(UTCDateTime())
    check_out_at: Mapped[datetime] = mapped_column(UTCDateTime())
    # Последнее продление (spec 0062 §3): когда срок выезда вырос и каким был
    # до этого. Пишут кабинет и сверка Opera, только если новый срок позже.
    extended_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    extended_from: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)


class StayAccessCode(Base):
    """Per-stay код заселения — только bcrypt-хэш (ADR-008 §3, GLOSSARY).

    После показа при заселении код невосстановим; «гость потерял код» —
    перевыпуск (`reissue_access_code`): новый код гасит старый (`revoked_at`),
    существующие привязки и сессии продолжают жить. Собственного срока жизни
    у кода нет — валидность производна от Stay.
    """

    __tablename__ = "stay_access_codes"
    # Один активный код на Stay (ADR-008 §3): перевыпуск обязан сначала
    # погасить старый — двусмысленность «какой код действующий» исключена БД.
    __table_args__ = (
        Index(
            "uq_stay_access_codes_active_stay",
            "stay_id",
            unique=True,
            postgresql_where="revoked_at IS NULL",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    stay_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("stays.id", ondelete="CASCADE"), index=True
    )
    code_hash: Mapped[str] = mapped_column(String(128))
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class StayBindLink(Base):
    """Ссылка привязки — токен в QR листка гостю (spec 0033 §6, ADR-008 §3).

    Второе написание того же права, что у кода заселения: QR печатается на
    листке рядом с кодом и отдаётся гостю с ключом. Поэтому и свойства кода:
    многоразова в пределах Stay (семья входит одним листком), собственного
    срока нет — действует, пока Stay в `checked_in` и `now < check_out_at`;
    продление и выезд подхватываются без правки ссылки. Гаснет перевыпуском
    кода (`reissue_access_code`: потерянный листок умирает целиком) и выездом.
    Активных ссылок у Stay может быть несколько: «Показать QR» в карточке
    выпускает ещё одну, не убивая уже напечатанную.
    """

    __tablename__ = "stay_bind_links"
    __table_args__ = (
        Index("uq_stay_bind_links_tenant_token", "tenant_id", "token_hash", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    stay_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("stays.id", ondelete="CASCADE"), index=True
    )
    # SHA-256 hex (64 символа) от opaque-токена 256 бит (см. докстринг модуля).
    token_hash: Mapped[str] = mapped_column(String(64))
    # Ссылка заезда (spec 0101 §4): пришла не из рук ресепшена — новое устройство входит
    # только с номером комнаты (`attach_arrival_link`), без него — браузер с живой сессией
    # того же Stay. Листок ресепшена комнату не спрашивает (False).
    ask_room: Mapped[bool] = mapped_column(
        Boolean(), default=False, server_default=sql_text("false")
    )
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class GuestSession(Base):
    """Сессия гостевого канала после ввода кода (ADR-008 §3, GLOSSARY).

    Валидность перепроверяется НА КАЖДОМ действии (`service.resolve_session`):
    хэш найден, не отозвана, Stay в `checked_in`, `now < check_out_at` —
    «истёкшая сессия не может действовать» выполняется конструктивно (#79).
    Выезд (`check_out`) гасит все сессии Stay (Q8: grace-периода нет).

    `consent_at`/`consent_version` — согласие на обработку ПД, зафиксированное
    в момент привязки (юраудит 22.07, consent-gate вариант A): кнопка входа на
    странице совмещена с согласием, без него сессии (и вызовов LLM) нет.
    """

    __tablename__ = "guest_sessions"
    __table_args__ = (
        Index("uq_guest_sessions_tenant_token", "tenant_id", "token_hash", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    stay_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("stays.id", ondelete="CASCADE"), index=True
    )
    guest_identity_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("guest_identities.id", ondelete="CASCADE"), index=True
    )
    # SHA-256 hex (64 символа) от opaque-токена ≥ 256 бит (см. докстринг модуля).
    token_hash: Mapped[str] = mapped_column(String(64))
    # Обновляется не чаще раза в несколько минут (не писать на каждый poll) —
    # наблюдаемость мёртвых сессий, как ApiKey.last_used_at (ADR-008 §2).
    last_used_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    consent_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    consent_version: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class ConsentRecord(Base):
    """Запись о согласии гостя — доказательство, переживающее проживание
    (spec 0032 §6, #948).

    Сессия и диалог, на которых стоит согласие, уходят с ретеншном через 90 дней,
    а предъявить согласие оператор обязан и позже (Закон № 94-V ст. 25 п. 2 пп. 5;
    исковая давность — три года, ГК ст. 178 п. 1). Поэтому каждое согласие
    пишется ещё и сюда: только вставка, срок — `consent_record_retention_days`.

    Имени и идентификатора чата здесь нет намеренно: человека по комнате и датам
    находит отель по своим записям. Комната и даты — снимок Stay в момент
    согласия (продление и переселение строку не правят); у согласия Telegram до
    ввода кода заселения их нет — `NULL`. Привязка чата Telegram кодом пишет
    вторую строку, уже с комнатой: её `consent_at` — момент привязки под
    действующим согласием диалога, как у `guest_sessions`.
    """

    __tablename__ = "consent_records"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    channel: Mapped[str] = mapped_column(String(32))
    consent_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    consent_version: Mapped[str] = mapped_column(String(16))
    room_number: Mapped[str | None] = mapped_column(String(20))
    check_in_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    check_out_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class PmsSyncState(Base):
    """Состояние сверки тенанта со снимком PMS — одна строка (spec 0058 §2.2, §2.6).

    `last_applied_source_id` — последний применённый снимок: повтор того же
    `source_id` — ноль действий (ADR-004 п. 6). Строку пишет одна транзакция в
    конце прогона вместе со счётчиками пропусков Stay: оборванный прогон
    повторяется целиком. `held_closures` — выезды, придержанные защитой (§2.3),
    `discrepancies` — расхождения последнего снимка для кабинета (массив: порядок
    держит он, а не ключи объекта JSONB), `stale_alerted_at` — эпизод алерта
    «снимок устарел» (ERR-GUESTS-010).
    """

    __tablename__ = "pms_sync_state"

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True, default=current_tenant_id
    )
    last_applied_source_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    last_applied_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    held_closures: Mapped[int] = mapped_column(Integer(), default=0, server_default=sql_text("0"))
    discrepancies: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB(), default=list, server_default=sql_text("'[]'::jsonb")
    )
    stale_alerted_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
