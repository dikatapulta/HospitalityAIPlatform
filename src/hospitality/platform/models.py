"""ORM-модели модуля platform (Task 0008/0009, FOUNDATION §9, ADR-003, ADR-008).

`Tenant` — корень мультитенантности: единица изоляции данных и конфигурации
(GLOSSARY: «Тенант»). Сама таблица `tenants` — НЕ тенантная (это реестр
тенантов), поэтому `tenant_id` и RLS на ней нет.

`TenantIsolationCanary` — канонический образец тенантной таблицы (Task 0009):
новые тенантные модели копируют её паттерн, а миграции — RLS-блок из
`alembic/versions/0002_tenant_rls_canon.py`.

Staff-идентичность (spec 0033 §3.1, ADR-008 §1) — платформенный мир ВНЕ RLS,
как `tenants`: эти таблицы устанавливают контекст тенанта и работают до/поверх
него (login, membership many-to-many, platform_admin). Компенсация — доступ
только из кода `platform/` (граница R-5). `TenantMembership` и `StaffInvite`
несут `tenant_id` без RLS — whitelist-исключение из P-4 (ADR-008 §6), список —
в docstring миграции 0017.

`StaffActionLog` — журнал изменений кабинета (spec 0041): тенантная таблица
по канону `TenantIsolationCanary`, живёт в ядре, потому что действия рождаются
в двух модулях (`requests`, `guests`), а соседей они не импортируют. Функции —
`platform/staff_actions.py`.

Секреты — только хэши (ADR-008, канон guests/models.py):
- `UserIdentity.secret_hash` — argon2id (пароль выбирает человек — медленный
  memory-hard хэш обязателен);
- `StaffSession.token_hash` / `StaffInvite.token_hash` /
  `StaffPasswordReset.token_hash` — SHA-256 (энтропия токена 256 бит; нужен
  индексируемый детерминизм для выборки по токену).
Исключение — `StaffSecondFactor.totp_secret`: секрет кода из приложения
хэшировать нельзя, код сервер считает сам (spec 0044 §7).
"""

from __future__ import annotations

import enum
import uuid
from collections.abc import Iterable
from datetime import date, datetime
from typing import Any, Final

from sqlalchemy import (
    BigInteger,
    Date,
    Enum,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Uuid,
    false,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.shared.db import Base, UTCDateTime, utc_now
from hospitality.shared.tenancy import current_tenant_id


class Tenant(Base):
    __tablename__ = "tenants"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    # slug — стабильный человекочитаемый идентификатор (URL, конфиги, сиды);
    # name — отображаемое название, может меняться свободно.
    slug: Mapped[str] = mapped_column(String(63), unique=True)
    name: Mapped[str] = mapped_column(String(255))
    # Конфигурация тенанта (§6, Task 0011): форму задаёт схема TenantConfig,
    # читать/писать только через load_tenant_config/store_tenant_config
    # (platform/config.py). NULL = онбординг не завершён.
    config: Mapped[dict[str, Any] | None] = mapped_column(JSONB(), default=None)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)


class TenantIsolationCanary(Base):
    """CANONICAL: образец тенантной таблицы (Task 0009, P-4, ADR-003).

    Вечный якорь обязательного теста изоляции (`tests/test_tenant_isolation.py`,
    отдельный блокирующий шаг CI) и образец для копирования в каждую новую
    тенантную таблицу. В проде пуста — бизнес-данных не несёт.

    Канон тенантной модели:
    - `tenant_id` NOT NULL с FK на `tenants.id` и индексом;
    - default берёт тенанта из `tenant_context` — забыть проставить нельзя,
      а подлог чужого tenant_id всё равно отвергает RLS-политика (WITH CHECK);
    - в миграции таблица получает RLS-блок (ENABLE + FORCE + политика) —
      см. канонический комментарий в миграции 0002.
    """

    __tablename__ = "tenant_isolation_canary"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    note: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


# ---------------------------------------------------------------------------
# Staff-идентичность (spec 0033 §3.1, ADR-008 §1) — платформенный мир вне RLS.
# ---------------------------------------------------------------------------


class UserStatus(enum.StrEnum):
    """Статус личности сотрудника (ADR-008 §1).

    Деактивация — одно действие: вход закрыт, сессии погашены, членства
    отозваны, аудит-запись остаётся (`staff_auth.deactivate_user`). Удаления
    User в v1 нет — история действий должна оставаться атрибутируемой.

    `ERASED` — «стёрта суперадмином» (spec 0044 §5): то же, что отключена, плюс
    учётки нет в «Сотрудниках» и стёрт хэш пароля. Код проверяет «не `ACTIVE`»,
    поэтому стёртая закрыта везде, где закрыта отключённая.
    """

    ACTIVE = "active"
    DEACTIVATED = "deactivated"
    ERASED = "erased"


class UserIdentityKind(enum.StrEnum):
    """Способ входа сотрудника (ADR-008 §1, инвариант б).

    Создаются `PASSWORD` (логин отеля) и `OPERATOR` — логин оператора платформы,
    `external_id` — сам логин, уникален на платформе (spec 0097 §2, ADR-008 §1,
    ревизия 16.12.2026); `OIDC` и `TELEGRAM` — зарезервированные значения
    контракта, веток кода нет (P-1): SSO — новый kind и шаг login-flow, привязка
    Telegram сотрудника — follow-up после серии 0033. Колонка — `VARCHAR(16)` без
    CHECK: новое значение миграции не требует.
    """

    PASSWORD = "password"  # noqa: S105 — способ входа, не пароль
    OPERATOR = "operator"
    OIDC = "oidc"
    TELEGRAM = "telegram"


class MembershipStatus(enum.StrEnum):
    """Статус членства сотрудника в тенанте (ADR-008 §1)."""

    ACTIVE = "active"
    REVOKED = "revoked"


class BudgetAccess(enum.StrEnum):
    """Отметка доступа к бюджетам подразделений на членстве (spec 0093 §6)."""

    CONTROLLER = "controller"  # ведёт подразделения и лимиты, видит все бюджеты
    VIEWER = "viewer"  # «наблюдатель»: видит все бюджеты, не меняет


class StaffRole(enum.StrEnum):
    """Уровень сотрудника в отеле — одна из двух настроек членства (spec 0045 §2).

    Вторая настройка — службы (`TenantMembership.service_keys`): какие заявки
    человек ведёт. Матрица уровень × действие — `docs/RBAC.md`. Роль живёт на
    членстве и одна на членство (ADR-008 §1). Роли на службу нет (NG-7):
    ресепшен — это служба с ключом `staff_auth.RECEPTION_SERVICE_KEY`, а не роль;
    прежняя роль `receptionist` переведена миграцией 0033 в `staff` + ресепшен.
    """

    STAFF = "staff"
    SENIOR = "senior"
    MANAGER = "manager"


# Должность сотрудника на членстве (spec 0077 §5.1): «Заместитель генерального директора
# по …» помещается, строка листа — нет больше двух.
MAX_JOB_TITLE_CHARS: Final = 120
# Имя учётки (`users.display_name`) — та же граница, что у имени в приглашении (#1335).
MAX_DISPLAY_NAME_CHARS: Final = 255
# Этапы подписи служебных записок — номера 1…9 (spec 0077 §3.0, #1278): на членстве и в
# приглашении (#1328).
MAX_MEMO_STAGE: Final = 9


class AiRecipient(enum.StrEnum):
    """Получатель данных ИИ-раздела — пункт бланка согласия сотрудника (spec 0082 §2.1).

    Отметка на членстве (`TenantMembership.ai_consents`) значит «согласие на передачу
    этому получателю подписано»; какой раздел к какому получателю — `staff_portal/ai_consent.py`.
    """

    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    # «Предложить ответ» в «Продажах» (spec 0098 §7): тоже Anthropic, но свой пункт 6 бланка —
    # пункт 3 подписан за идеи и «Оформить» и новую кнопку не открывает (канон `ANTHROPIC_HELP`).
    ANTHROPIC_SALES = "anthropic_sales"
    # «Помощник» (spec 0094 §6) — тот же Anthropic, но отдельный пункт 4 бланка: галочка
    # пункта 3 подписана за идеи и «Оформить» и новый раздел не открывает. Влезает в
    # VARCHAR(16) колонки — миграции нет.
    ANTHROPIC_HELP = "anthropic_help"
    # Голос в «Тренировке» «Наставника» (spec 0110 §8): пункт 5 бланка — новая категория
    # данных, а не новый получатель ИИ: речь распознаёт сервер отеля, за границу звук идёт
    # только транзитом через Cloudflare, как весь кабинет. От отметок ИИ не зависит.
    VOICE = "voice"
    # «Ответы на отзывы» (spec 0111 §4): тоже Anthropic, но свой пункт 8 бланка, как у
    # `ANTHROPIC_SALES`. Без «s» на конце — предел колонки VARCHAR(16).
    ANTHROPIC_REVIEWS = "anthropic_review"

    @classmethod
    def known(cls, values: Iterable[str]) -> frozenset[AiRecipient]:
        """Отметки из колонки; незнакомое значение (запись нового образа после отката)
        не читается как согласие — пропускается."""
        known = {member.value for member in cls}
        return frozenset(cls(value) for value in values if value in known)


# Единственное место истины для enum-колонок staff-мира: значения — .value
# членов; native_enum=False — обычный VARCHAR без CHECK (расширение состава
# значений, например ролей в RBAC v1, — правка кода, а не ALTER TYPE; тот же
# довод, что у RequestStatus и StayStatus).
_user_status_column_type = Enum(
    UserStatus,
    name="user_status",
    native_enum=False,
    length=16,
    values_callable=lambda members: [member.value for member in members],
)
_user_identity_kind_column_type = Enum(
    UserIdentityKind,
    name="user_identity_kind",
    native_enum=False,
    length=16,
    values_callable=lambda members: [member.value for member in members],
)
_membership_status_column_type = Enum(
    MembershipStatus,
    name="membership_status",
    native_enum=False,
    length=16,
    values_callable=lambda members: [member.value for member in members],
)
_staff_role_column_type = Enum(
    StaffRole,
    name="staff_role_key",
    native_enum=False,
    length=32,
    values_callable=lambda members: [member.value for member in members],
)
_budget_access_column_type = Enum(
    BudgetAccess,
    name="budget_access",
    native_enum=False,
    length=16,
    values_callable=lambda members: [member.value for member in members],
)
# Ключ службы = `request_categories.key` (String(63) там же).
_service_keys_column_type = ARRAY(String(63))


class User(Base):
    """Личность сотрудника отеля или платформы (ADR-008 §1, GLOSSARY).

    Платформенная сущность БЕЗ `tenant_id` (инвариант а: сети отелей и
    `platform_admin` несовместимы с полем тенанта у пользователя); связь с
    тенантами — только через `TenantMembership`. Гость — НЕ User (GLOSSARY).
    `display_name` — PII (docs/PII_REGISTRY.md). `is_platform_admin` — флаг
    оператора платформы вне тенантов, а не членство (ADR-008 §1).
    """

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    display_name: Mapped[str] = mapped_column(String(255))
    status: Mapped[UserStatus] = mapped_column(_user_status_column_type, default=UserStatus.ACTIVE)
    is_platform_admin: Mapped[bool] = mapped_column(default=False)
    # Когда учётку стёрли (spec 0044 §5): от него срок отеля до обезличивания (spec 0105 §2.1).
    erased_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)


class UserIdentity(Base):
    """Способ входа сотрудника — зеркало `GuestIdentity` (ADR-008 §1, инвариант б).

    Для `kind=password` `external_id` — `<tenant_id>:<LOGIN>`, логин отеля
    (spec 0037 §6; собирает и разбирает строку только пара функций
    `staff_credentials.password_external_id`/`parse_password_external_id`),
    `secret_hash` — argon2id; plaintext пароля в БД не попадает никогда. Один
    User — много способов входа; добавление/удаление способа не трогает User.
    Уникальность `(kind, external_id)` — на всю платформу, и для пароля она
    же даёт уникальность логина внутри отеля без колонки `tenant_id`.
    """

    __tablename__ = "user_identities"
    __table_args__ = (
        Index("uq_user_identities_kind_external", "kind", "external_id", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[UserIdentityKind] = mapped_column(_user_identity_kind_column_type)
    external_id: Mapped[str] = mapped_column(String(255))
    secret_hash: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class TenantMembership(Base):
    """Членство сотрудника в тенанте — здесь живёт роль (ADR-008 §1).

    `tenant_id` БЕЗ RLS — whitelist-исключение из P-4 (ADR-008 §6, docstring
    миграции 0017): членство проверяется до установки контекста тенанта.
    Одна роль на членство; отзыв членства закрывает доступ к тенанту на
    следующей же проверке запроса (`staff_auth.require_role`), сессии User
    при этом продолжают жить — они принадлежат личности, не членству.
    """

    __tablename__ = "tenant_memberships"
    __table_args__ = (
        Index("uq_tenant_memberships_user_tenant", "user_id", "tenant_id", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True
    )
    role_key: Mapped[StaffRole] = mapped_column(_staff_role_column_type)
    # Службы — ключи категорий заявок отеля (spec 0045 §2): строками, потому что
    # FK из платформенного мира на тенантную таблицу под RLS не ставится. У
    # менеджера пусто. Умолчание в БД — ради старого образа при откате.
    service_keys: Mapped[list[str]] = mapped_column(
        _service_keys_column_type, default=list, server_default=text("'{}'")
    )
    # Отметки согласия на ИИ-разделы — значения `AiRecipient` (spec 0082 §2.1): ставит
    # менеджер по подписанной бумаге. Пусто — согласия нет; умолчание в БД — ради отката.
    ai_consents: Mapped[list[str]] = mapped_column(
        ARRAY(String(16)), default=list, server_default=text("'{}'")
    )
    # Хранитель архива служебных записок (spec 0088 §3): ставит только суперадмин
    # (`staff_memo_archive`). Умолчание в БД — ради отката.
    memo_archive_keeper: Mapped[bool] = mapped_column(default=False, server_default=false())
    status: Mapped[MembershipStatus] = mapped_column(
        _membership_status_column_type, default=MembershipStatus.ACTIVE
    )
    invited_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    # Должность для печатного листа служебной записки (spec 0077 §5.1): пишет менеджер
    # (`staff_job_titles`), пусто — None. PII сотрудника, в логи не пишется; прав не даёт.
    job_title: Mapped[str | None] = mapped_column(String(MAX_JOB_TITLE_CHARS))
    # Этап подписи служебных записок (spec 0077 §3, #1278): пишет менеджер
    # (`staff_memo_stages`); None — получателем не бывает. «Обязательный» сам встаёт в
    # записки тех, у кого этап ниже. Умолчание в БД — ради отката.
    memo_stage: Mapped[int | None] = mapped_column(SmallInteger())
    memo_stage_required: Mapped[bool] = mapped_column(default=False, server_default=false())
    # Отметка «Руководство» (spec 0077 §6, #1394): пишет менеджер вместе с этапом, действует
    # только у `senior` — объяснение у такого требует лишь руководство с этапом выше.
    memo_leadership: Mapped[bool] = mapped_column(default=False, server_default=false())
    # Доступ к бюджетам подразделений (spec 0093 §6): контролёр или наблюдатель; ставит только
    # суперадмин по приказу отеля (PR 2 серии). Уровень (`role_key`) прав на бюджет не даёт.
    budget_access: Mapped[BudgetAccess | None] = mapped_column(_budget_access_column_type)
    # Отметка доступа к «Продажам» (spec 0098 §9, spec 0108 §3): `rooms:member`, `events:head`,
    # `viewer`, `accountant`, `+export_pd` — значение и права — `sales_access.py`, пишет
    # `staff_sales_access`. Пусто — раздела нет; умолчание в БД — ради отката.
    sales_access: Mapped[list[str]] = mapped_column(
        ARRAY(String(32)), default=list, server_default=text("'{}'")
    )
    # Доступ к табелю (spec 0096 §8): значение `TimesheetAccess` или None — раздела нет.
    # Ставит только суперадмин (`staff_timesheet_access`); уровень прав на табель не даёт.
    timesheet_access: Mapped[str | None] = mapped_column(String(16))
    # «Ответы на отзывы» (spec 0111 §4): раздел открыт сотруднику. Ставит менеджер отеля
    # (`staff_reviews_access`), как доступ к «Продажам». Умолчание в БД — ради отката.
    reviews_access: Mapped[bool] = mapped_column(default=False, server_default=false())
    # Учётку стёрли только в этом отеле (ADR-008 §1, ревизия 23.12.2026, #162): у неё есть
    # действующее членство в другом. Строки нет в «Сотрудниках», от этого момента проход
    # ретеншна считает срок отеля (spec 0105 §2.2). Стёртую целиком метит `users.erased_at`.
    erased_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)


class StaffSession(Base):
    """Серверная сессия кабинета персонала (ADR-008 §1, spec 0033 §3.3).

    Названа `staff_sessions` (не `sessions`) — симметрия с `guest_sessions`.
    Принадлежит User, а не членству: активный тенант — атрибут запроса
    (slug в пути кабинета), membership проверяется на каждом запросе.

    `expires_at` — absolute-предел (создание + STAFF_SESSION_ABSOLUTE_TTL_DAYS);
    idle-предел проверяется по `last_used_at` (+ STAFF_SESSION_IDLE_TTL_DAYS),
    активность его продлевает (запись — не чаще раза в несколько минут, канон
    `GuestSession.last_used_at`). Без «Запомнить меня» (`remembered=False`,
    spec 0073) предел — STAFF_SESSION_SHORT_IDLE_MINUTES, и по нему сессия не
    истекает, а запирается. Отвергнуто — stateless JWT (ADR-008 §1):
    мгновенный отзыв при деактивации всё равно требует похода в хранилище.
    """

    __tablename__ = "staff_sessions"
    __table_args__ = (Index("uq_staff_sessions_token_hash", "token_hash", unique=True),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    # SHA-256 hex (64 символа) от opaque-токена ≥ 256 бит (канон GuestSession).
    token_hash: Mapped[str] = mapped_column(String(64))
    last_used_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    # Вход и действия человека — без фоновых опросов, которые у запомненной сессии двигают
    # `last_used_at` (spec 0114 §8). NULL — сессия старше колонки, действий с тех пор не было.
    last_acted_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), default=utc_now)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime())
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    # «Запомнить меня» (spec 0073): False — после короткого простоя сессия
    # запирается. Умолчание — короткая: забытый флаг не даёт 30 дней.
    remembered: Mapped[bool] = mapped_column(default=False, server_default=false())


class StaffInvite(Base):
    """Одноразовое приглашение сотрудника (spec 0033 §3.4, ADR-008 §1).

    Provisioning-артефакт, НЕ способ входа: по принятии всегда создаёт нового
    User + `UserIdentity(password)` с логином из приглашения + membership
    (spec 0037 §4). `tenant_id` без RLS — то же whitelist-исключение
    P-4, что у `TenantMembership`. Ссылку менеджер передаёт сам (WhatsApp/
    лично) — email-порт не нужен. Отзыв — `revoked_at` и `expires_at = now`
    (второе — для старого образа при откате): держателю ссылки отозванный и
    истёкший неразличимы, а список менеджера истёкший показывает с «Новой
    ссылкой», отозванный — нет (#944). «Новая ссылка» меняет `token_hash` и
    срок в той же строке — прежняя ссылка гаснет сама.
    """

    __tablename__ = "staff_invites"
    __table_args__ = (Index("uq_staff_invites_token_hash", "token_hash", unique=True),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True
    )
    role_key: Mapped[StaffRole] = mapped_column(_staff_role_column_type)
    # Службы будущего членства (spec 0045 §6) — переносятся в него при принятии.
    service_keys: Mapped[list[str]] = mapped_column(
        _service_keys_column_type, default=list, server_default=text("'{}'")
    )
    # Имя приглашаемого — PII (docs/PII_REGISTRY.md): становится display_name
    # созданного User.
    invited_name: Mapped[str] = mapped_column(String(255))
    # Логин сотрудника, заданный менеджером (spec 0037 §4) — PII. NULL только у
    # строк до миграции 0028 и от старого образа при откате: такое приглашение
    # мёртвое, как истёкшее (`staff_invites._pending`).
    login: Mapped[str | None] = mapped_column(String(12))
    # Должность и этап подписи записок будущего членства (#1328, миграция 0090) — при
    # принятии переходят в него, должность (PII) в приглашении стирается. Умолчание в
    # БД — ради отката.
    job_title: Mapped[str | None] = mapped_column(String(MAX_JOB_TITLE_CHARS))
    memo_stage: Mapped[int | None] = mapped_column(SmallInteger())
    memo_stage_required: Mapped[bool] = mapped_column(default=False, server_default=false())
    # SHA-256 hex от одноразового токена ссылки (в ссылке — plaintext, в БД — хэш).
    token_hash: Mapped[str] = mapped_column(String(64))
    invited_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime())
    accepted_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    accepted_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    # Отзыв менеджером (миграция 0072); NULL у живых и истёкших.
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


class StaffSecondFactor(Base):
    """Второй фактор суперадмина — секрет кода из приложения (spec 0044 §3, §7).

    Строка есть только у учётки с `is_platform_admin`: без неё суперадмин не
    войдёт вовсе (fail-closed). `totp_secret` — base32, открытым: хэшировать
    нельзя, код считает сервер (`platform/totp.py`); почему не шифруется —
    spec 0044 §7. `last_used_step` — шаг последнего принятого кода: код того
    же или более раннего шага — повтор, отказ. Платформенная таблица без
    `tenant_id` и RLS, как `users`.
    """

    __tablename__ = "staff_second_factors"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    totp_secret: Mapped[str] = mapped_column(String(64))
    last_used_step: Mapped[int | None] = mapped_column(BigInteger())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)


class StaffPasswordReset(Base):
    """Одноразовая ссылка нового пароля, выданная суперадмином (spec 0044 §4).

    Привязана к идентичности `kind=password`, а не к отелю: отель виден из её
    `external_id`, поэтому `tenant_id` здесь нет и нового исключения P-4 тоже.
    Погашенная (новой ссылкой, стиранием) и истёкшая неразличимы —
    `expires_at = now`, как у `StaffInvite`. В БД только SHA-256 токена.
    """

    __tablename__ = "staff_password_resets"
    __table_args__ = (Index("uq_staff_password_resets_token_hash", "token_hash", unique=True),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    identity_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_identities.id", ondelete="CASCADE"), index=True
    )
    token_hash: Mapped[str] = mapped_column(String(64))
    issued_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime())
    used_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)


# ---------------------------------------------------------------------------
# Журнал изменений кабинета (spec 0041) — тенантная таблица, канон RLS.
# ---------------------------------------------------------------------------


class StaffAction(enum.StrEnum):
    """Что сделал сотрудник — строка журнала изменений (spec 0041 §2.2).

    Подписи для менеджера живут на странице (`staff_portal/changes.py`), здесь
    только значения колонки. VARCHAR без CHECK (довод `StaffRole`): новое
    действие (отметка оплаты, spec 0038 §7) — правка кода, а не ALTER.
    """

    REQUEST_CREATED = "request_created"
    REQUEST_CLAIMED = "request_claimed"
    REQUEST_DONE = "request_done"
    REQUEST_CANCELLED = "request_cancelled"
    # Передача заявки (spec 0042): вернуть в очередь и сменить службу.
    REQUEST_RETURNED = "request_returned"
    REQUEST_TRANSFERRED = "request_transferred"
    # «Направить» невзятую заявку сотруднику (spec 0053 §4а, #856); кому — не здесь.
    REQUEST_DIRECTED = "request_directed"
    # Отметка «Оплачено» у заказа в номер (spec 0038 Р-2, spec 0041 §2.2).
    REQUEST_PAYMENT_MARKED = "request_payment_marked"
    # «Оплачено» по уведомлению провайдера об онлайн-оплате (spec 0112 §5) — без человека.
    REQUEST_PAID_ONLINE = "request_paid_online"
    # Выполненную вернули в работу (spec 0080 §2): закрытие было ошибкой.
    REQUEST_REOPENED = "request_reopened"
    STAY_CHECKED_IN = "stay_checked_in"
    STAY_CHECKED_OUT = "stay_checked_out"
    STAY_MOVED = "stay_moved"
    STAY_EXTENDED = "stay_extended"
    STAY_CODE_REISSUED = "stay_code_reissued"
    # Поздний выезд и «Вернуть выезд в 12:00» — час в день выезда (spec 0060 §2.4).
    STAY_CHECKOUT_TIME_CHANGED = "stay_checkout_time_changed"
    # Автовыезд по сроку (spec 0043 §2.3) — действие без личности: пишет воркер,
    # в журнале — «автоматически».
    STAY_AUTO_CHECKED_OUT = "stay_auto_checked_out"
    # Сверка со снимком Opera (spec 0058 §2.5) — тоже без личности, тем же воркером.
    STAY_PMS_CHECKED_IN = "stay_pms_checked_in"
    STAY_PMS_LINKED = "stay_pms_linked"
    STAY_PMS_MOVED = "stay_pms_moved"
    STAY_PMS_EXTENDED = "stay_pms_extended"
    STAY_PMS_CHECKED_OUT = "stay_pms_checked_out"
    # Реквизиты для АВР (spec 0049 Р-10): правка поля и «Проверено» — над
    # запросом, «Что» — его заявка; значений полей в журнале нет.
    ACT_REQUISITES_EDITED = "act_requisites_edited"
    ACT_REQUISITES_CHECKED = "act_requisites_checked"
    # Черновик АВР по кнопке бухгалтера (spec 0086 Р-8): «Что» — заявка запроса.
    WORK_COMPLETION_ACT_CREATED = "work_completion_act_created"
    # Ответ ресторана на запрос столика (spec 0064 §6 PR 3): «Что» — заявка брони.
    TABLE_BOOKING_ANSWERED = "table_booking_answered"
    # Менеджер загрузил сцену 3D-витрины (spec 0069 §2.1): «Что» — пусто, версия — в логе.
    SHOWROOM_SCENE_REPLACED = "showroom_scene_replaced"
    # Новый менеджер отеля (#970): приглашение уровня «Менеджер» — по одному, списком
    # (строка на каждое) или «Новой ссылкой» — и смена уровня до него. «Что» — пусто:
    # кого — по `user_id` в логе (`platform/staff_manager_grants.py`).
    MANAGER_INVITE_ISSUED = "manager_invite_issued"
    MEMBER_MADE_MANAGER = "member_made_manager"
    # Действия «Сотрудников» под паролем того, кто действует (sec#30): снятие уровня
    # «Менеджер», ссылка нового пароля, отключение. «Что» — пусто, как у нового менеджера.
    MANAGER_ROLE_REMOVED = "manager_role_removed"
    MEMBER_PASSWORD_RESET_ISSUED = "member_password_reset_issued"  # noqa: S105 — имя действия
    MEMBER_DEACTIVATED = "member_deactivated"
    # Хранитель архива служебных записок (spec 0088 §3): назначает и снимает суперадмин.
    # «Что» — пусто: кого — по `user_id` в логе (`platform/staff_memo_archive.py`).
    MEMO_ARCHIVE_KEEPER_SET = "memo_archive_keeper_set"
    MEMO_ARCHIVE_KEEPER_REMOVED = "memo_archive_keeper_removed"
    # Суперадмин скачал архив месяца или выгрузку за период (spec 0088 §3, sec#47): второй
    # канал к менеджерам помимо пуша. «Что» — пусто; что скачано — строка выгрузки в «Архиве».
    MEMO_ARCHIVE_SUPERADMIN_EXPORT = "memo_archive_superadmin_export"
    # Доступ к табелю (spec 0096 §8): ставит, меняет и снимает суперадмин.
    # «Что» — пусто: кого — по `user_id` в логе (`platform/staff_timesheet_access.py`).
    TIMESHEET_ACCESS_SET = "timesheet_access_set"
    TIMESHEET_ACCESS_REMOVED = "timesheet_access_removed"
    # Доступ к бюджетам подразделений (spec 0093 §6) — так же, суперадмином; «Что» — пусто
    # (`platform/staff_budget_access.py`).
    BUDGET_ACCESS_SET = "budget_access_set"
    BUDGET_ACCESS_REMOVED = "budget_access_removed"
    # «Изменить имя» в «Сотрудниках» (#1335): «Что» — было → стало, чья — `subject_user_id`.
    MEMBER_RENAMED = "member_renamed"
    # Рычаги маршрута записок под паролем того, кто действует (sec#44): должность и этап
    # подписи — «Что» было → стало, чья — `subject_user_id`; сброс подписи — только чья.
    MEMBER_JOB_TITLE_CHANGED = "member_job_title_changed"
    MEMBER_MEMO_STAGE_CHANGED = "member_memo_stage_changed"
    MEMBER_SIGNATURE_RESET = "member_signature_reset"
    # Приглашение уровня ниже «Менеджера» с должностью или этапом и «Новая ссылка» у него
    # (sec#44): «Что» — пусто, как у приглашения менеджера.
    SEAT_INVITE_ISSUED = "seat_invite_issued"
    SEAT_INVITE_REISSUED = "seat_invite_reissued"
    # Шаблон «Возврат депозита» (spec 0095 §3, sec#44): «Что» — пусто, настройка — на странице.
    MEMO_DEPOSIT_TEMPLATE_SAVED = "memo_deposit_template_saved"
    # Порядок денежной записки и люди исполнения (spec 0117 §3): «Что» — пусто, как у шаблона.
    MEMO_ROUTES_SAVED = "memo_routes_saved"
    # Кто утверждает записки — подтверждает правку после своей подписи (spec 0095 §5.2, #1957).
    MEMO_APPROVERS_SAVED = "memo_approvers_saved"
    # Остальные действия менеджера в «Сотрудниках» и «Шаблонах записок» — без пароля, но
    # со строкой (sec#44): уровень и службы, согласия на ИИ — «Что» было → стало, чья —
    # `subject_user_id`; приглашение без места в записках, его «Новая ссылка», отзыв любого
    # приглашения, шаблоны записок и логотип для печати — «Что» пусто.
    MEMBER_ACCESS_CHANGED = "member_access_changed"
    MEMBER_AI_CONSENTS_CHANGED = "member_ai_consents_changed"
    STAFF_INVITE_ISSUED = "staff_invite_issued"
    STAFF_INVITE_REISSUED = "staff_invite_reissued"
    INVITE_REVOKED = "invite_revoked"
    MEMO_TEMPLATES_SAVED = "memo_templates_saved"
    MEMO_LOGO_CHANGED = "memo_logo_changed"
    # Знак кабинета, фон или подпись иконки (spec 0115): «Что» — пусто, сам знак — в шапке.
    CABINET_MARK_CHANGED = "cabinet_mark_changed"
    # Фон кабинета на телефоне (spec 0115 §8): «Что» — пусто, сам фон — в карточке.
    CABINET_PHONE_BACKGROUND_CHANGED = "cabinet_phone_background_changed"
    # Журнал выгрузок «Продаж» (spec 0108 §3): что выгружено и сколько строк — без содержимого.
    SALES_EXPORT_GUESTS = "sales_export_guests"
    SALES_EXPORT_CLIENTS = "sales_export_clients"
    SALES_EXPORT_ATTACHMENT = "sales_export_attachment"
    SALES_EXPORT_FINANCE = "sales_export_finance"
    # «Показать данные» анкеты до заезда (spec 0104 §5): «Что» — бронь; самих данных нет.
    PREARRIVAL_DOCUMENT_SHOWN = "prearrival_document_shown"
    # Доступ к «Ответам на отзывы» (spec 0111 §4) даёт и снимает менеджер: чья учётка —
    # `subject_user_id`. Настройки раздела (подпись, запреты, образцы) — «Что» пусто.
    REVIEWS_ACCESS_SET = "reviews_access_set"
    REVIEWS_ACCESS_REMOVED = "reviews_access_removed"
    REVIEW_SETTINGS_SAVED = "review_settings_saved"
    # Человек изменил тяжесть жалобы (spec 0119 §4): «Что» — карточка дела, слов гостя нет.
    COMPLAINT_SEVERITY_CHANGED = "complaint_severity_changed"


_staff_action_column_type = Enum(
    StaffAction,
    name="staff_action",
    native_enum=False,
    length=32,
    values_callable=lambda members: [member.value for member in members],
)


class StaffActionLog(Base):
    """Строка журнала изменений: кто, когда, что и над чем (spec 0041 §2.1).

    Пишется той же сессией, что само действие, — откат действия откатывает и
    строку. Объект действия — снапшоты (`#N`, служба, комната), а не join:
    журнал свидетельствует «как было в момент действия». `request_id`/`stay_id`
    без FK — ядро не ссылается на таблицы модулей. Текстов гостя здесь нет по
    построению: `with_note` говорит только, что примечание было. Имена сотрудников —
    только у «Изменено имя» (#1335): было и стало, иначе строка не отвечает, что сменили;
    должность, этап подписи, уровень и службы, согласия на ИИ — так же было и стало (sec#44).
    Срок хранения — как у текстов гостей (spec 0032), удаляет джоба ретеншна.
    """

    __tablename__ = "staff_action_log"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, default=current_tenant_id
    )
    occurred_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    # Пара «FK + снапшот», как у `claimed_by_*` заявки; логин — PII
    # (docs/PII_REGISTRY.md), NULL — учётка без логина отеля.
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    actor_login: Mapped[str | None] = mapped_column(String(12))
    action: Mapped[StaffAction] = mapped_column(_staff_action_column_type)
    request_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    stay_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    # Номер `#N` уникален только внутри дня — без дня его не отличить.
    request_daily_number: Mapped[int | None] = mapped_column(Integer())
    request_service_day: Mapped[date | None] = mapped_column(Date())
    category_name: Mapped[str | None] = mapped_column(String(255))
    # У передачи заявки `category_name` — откуда, `category_name_to` — куда
    # (spec 0042 §2.3, миграция 0031) — по образцу пары комнат переселения.
    category_name_to: Mapped[str | None] = mapped_column(String(255))
    # Служба строки — id категории (без FK, как `request_id`), та же пара
    # «откуда / куда»: по ней старший видит строки своих служб (spec 0045 §3,
    # миграция 0034). Подпись для этого не годится — она не уникальна и
    # меняется. Строки до 0034 — NULL: их видят только менеджер и ресепшен.
    category_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    category_id_to: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    # У переселения `room_number` — откуда, `room_number_to` — куда.
    room_number: Mapped[str | None] = mapped_column(String(20))
    room_number_to: Mapped[str | None] = mapped_column(String(20))
    nights: Mapped[int | None] = mapped_column(SmallInteger())
    with_note: Mapped[bool] = mapped_column(default=False, server_default=false())
    # «Изменено имя» (#1335, миграция 0091): чья учётка, имя было и стало — PII
    # (docs/PII_REGISTRY.md), по обращению уволенного — NULL (subject-requests-staff §7).
    # Та же пара — должность, этап подписи, уровень и службы, согласия на ИИ (sec#44), место в
    # порядках записок (#1917; без человека — только `subject_name_to`: что изменилось).
    subject_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    subject_name: Mapped[str | None] = mapped_column(String(255))
    subject_name_to: Mapped[str | None] = mapped_column(String(255))
    # Сколько строк выгружено (журнал выгрузок «Продаж», spec 0108 §3, миграция 0117).
    rows_count: Mapped[int | None] = mapped_column(Integer())
    # Чьи данные документа показаны (spec 0104 §5, миграция 0152): номер брони снимком — PII.
    booking_ref: Mapped[str | None] = mapped_column(String(64))


# Единственное чтение журнала — день тенанта, новые сверху (страница
# `/staff/{slug}/changes`), и удаление ретеншна по `occurred_at`.
Index(
    "ix_staff_action_log_tenant_id_occurred_at",
    StaffActionLog.tenant_id,
    StaffActionLog.occurred_at.desc(),
)
