"""События модуля platform (Task 0010, P-6): канонический пример.

CANONICAL: каждый новый модуль копирует этот паттерн в свой `events.py`
(анатомия §5.2): класс события — наследник `DomainEvent` с `event_name` и
типизированной нагрузкой; подписчик — идемпотентная async-функция. Пары
(событие, обработчик) регистрирует composition root воркера
(`hospitality/worker.py`), сами модули друг о друге не знают.

`CanaryCreated` привязан к канонической тенантной таблице
`tenant_isolation_canary` (Task 0009) и служит сквозной проверкой конвейера
событий на staging (`hospitality/tools/publish_demo_event.py`, runbook deploy).
Первое настоящее бизнес-событие появится с модулем requests (Task 0012).

`SuperadminActed` — уведомление основателю о входе и действиях суперадмина
(spec 0044 §6); подписчик — `platform/superadmin_alerts.py`.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import ClassVar

from pydantic import Field
from sqlalchemy import func, select

from hospitality.platform.models import StaffRole, TenantIsolationCanary
from hospitality.shared.db import session_scope
from hospitality.shared.events import DomainEvent
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


class CanaryCreated(DomainEvent):
    """CANONICAL: образец доменного события — факт «создана канарейка»."""

    event_name: ClassVar[str] = "canary.created"

    canary_id: uuid.UUID
    note: str


async def echo_canary_created(event: CanaryCreated) -> None:
    """CANONICAL: образец идемпотентного подписчика (P-8).

    Идемпотентность — через естественный ключ эффекта (`echo:<canary_id>`):
    повторная доставка того же события находит уже созданный эффект и выходит.
    Подписчик выполняется в `tenant_context` события, поэтому `session_scope`
    здесь — обычный тенантный канон, без специальных приседаний.
    """
    echo_note = f"echo:{event.canary_id}"
    async with session_scope() as session:
        already_echoed = await session.scalar(
            select(func.count())
            .select_from(TenantIsolationCanary)
            .where(TenantIsolationCanary.note == echo_note)
        )
        if already_echoed:
            logger.info("canary_echo_skipped", canary_id=str(event.canary_id))
            return
        session.add(TenantIsolationCanary(note=echo_note))
    logger.info("canary_echoed", canary_id=str(event.canary_id))


class SuperadminActionKind(enum.StrEnum):
    """Что сделал суперадмин — по одному тексту уведомления на значение."""

    LOGIN = "login"
    LOGIN_BAD_CODE = "login_bad_code"
    PASSWORD_RESET_ISSUED = "password_reset_issued"  # noqa: S105 — имя события, не пароль
    # Ссылку нового пароля выдал менеджер отеля, а не суперадмин (#944) — тот же
    # путь уведомления основателю, свой текст.
    MANAGER_PASSWORD_RESET_ISSUED = "manager_password_reset_issued"  # noqa: S105 — имя события, не пароль
    MEMBER_ERASED = "member_erased"
    # Новый менеджер отеля (#970): приглашение уровня «Менеджер» и смена уровня до
    # него — кем бы ни были сделаны (`staff_manager_grants`), свой текст.
    MANAGER_INVITE_ISSUED = "manager_invite_issued"
    MEMBER_MADE_MANAGER = "member_made_manager"
    # Хранитель архива служебных записок (spec 0088 §3, `staff_memo_archive`).
    MEMO_ARCHIVE_KEEPER_SET = "memo_archive_keeper_set"
    MEMO_ARCHIVE_KEEPER_REMOVED = "memo_archive_keeper_removed"
    # Суперадмин скачал архив записок месяца как хранитель по умолчанию (#1358).
    MEMO_ARCHIVE_EXPORTED = "memo_archive_exported"
    # Доступ к табелю (spec 0096 §8, `staff_timesheet_access`).
    TIMESHEET_ACCESS_SET = "timesheet_access_set"
    TIMESHEET_ACCESS_REMOVED = "timesheet_access_removed"
    # Доступ к бюджетам подразделений (spec 0093 §6, `staff_budget_access`).
    BUDGET_ACCESS_SET = "budget_access_set"
    BUDGET_ACCESS_REMOVED = "budget_access_removed"
    # Оператор платформы (spec 0097 §2, §5): первый конфиг отеля и правка профиля.
    HOTEL_CONNECTED = "hotel_connected"
    HOTEL_PROFILE_SAVED = "hotel_profile_saved"
    CREATED_ON_SERVER = "created_on_server"
    FACTOR_RESET_ON_SERVER = "factor_reset_on_server"
    PASSWORD_SET_ON_SERVER = "password_set_on_server"  # noqa: S105 — имя события, не пароль


class SuperadminActed(DomainEvent):
    """Вход или действие суперадмина — уведомление основателю (spec 0044 §6).
    Тот же путь у сброса пароля менеджером (#944), у нового менеджера отеля
    (#970) и у оператора платформы над отелем (spec 0097 §5): `actor_user_id` —
    тот, кто действовал.

    Публикуется в той же транзакции, что само действие: не записалось
    событие — не случилось и действие. Логинов и имён в нагрузке нет — текст
    уходит в Telegram за границу (закон о ПД РК, ст. 12); `target_role` —
    роль сотрудника, над которым действовали, `user_id` — для поиска в логе.
    """

    event_name: ClassVar[str] = "staff.superadmin_acted"

    kind: SuperadminActionKind
    occurred_at: datetime
    actor_user_id: uuid.UUID
    target_user_id: uuid.UUID | None = None
    target_role: StaffRole | None = None
    # Сколько приглашений выпущено одним действием (#970: «Пригласить списком»);
    # у остальных видов — 1, и у событий до этого поля тоже.
    count: int = Field(default=1, ge=1)
