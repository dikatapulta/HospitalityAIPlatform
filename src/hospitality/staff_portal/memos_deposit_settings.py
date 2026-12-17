"""«Шаблоны записок», карточка «Возврат депозита за банкет» — менеджер (spec 0095 §3, §8; PR 4а
серии #1397).

Настройка — данные отеля (`TenantConfig.memo_deposit_refund`, NG-7): название, заготовка,
правила удержания и люди на шагах «Проверка → Решение → На исполнение». Порядок шагов — в коде
модуля `memos` (NG-8). Карточка есть, когда у отеля включён флаг шаблона; флаг включают руками
по слову основателя (`pilot-copy.md`). Правка — только `mutate_tenant_config` под блокировкой
строки тенанта, настройка пишется целиком, как список шаблонов (`memos_templates.py`).
Люди — действующие сотрудники отеля любого уровня, без суперадмина; кто ушёл потом, отправку
записки остановит модуль (`not_a_member`). Люди на шагах решают возврат денег, поэтому
сохранение — с паролем того, кто действует (`memos_deposit_api`), и строкой журнала
«Изменён шаблон «Возврат депозита»» той же транзакцией (sec#44).
"""

from __future__ import annotations

import uuid
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from hospitality.modules.memos import api as memos_api
from hospitality.platform.config import TenantConfig, mutate_tenant_config
from hospitality.platform.memo_deposit_config import (
    DEFAULT_DEPOSIT_REFUND_BODY,
    DEFAULT_DEPOSIT_REFUND_TITLE,
    MAX_DEPOSIT_BODY_CHARS,
    MAX_DEPOSIT_STEP_PEOPLE,
    MAX_DEPOSIT_TIER_DAYS,
    MAX_DEPOSIT_TIERS,
    MAX_DEPOSIT_TITLE_CHARS,
    DepositRefundTemplate,
    DepositTier,
)
from hospitality.platform.models import StaffAction
from hospitality.platform.staff_actions import StaffActionRecord, record_staff_action
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import session_scope
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import memos_deposit_texts as dtexts
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.memos_people import Person, directory, picker_row

logger = get_logger(module=__name__)


class TierInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    within_days: int
    percent: int


class DepositSettingsInput(BaseModel):
    """Карточка целиком; пределы длины и числа — как у настройки, 422 до правки."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(max_length=MAX_DEPOSIT_TITLE_CHARS)
    # Пароль того, кто сохраняет (sec#44); проверяет `memos_deposit_api`.
    password: str | None = Field(default=None, max_length=256)
    body: str = Field(max_length=MAX_DEPOSIT_BODY_CHARS)
    tiers: list[TierInput] = Field(max_length=MAX_DEPOSIT_TIERS)
    check_ids: list[uuid.UUID] = Field(max_length=MAX_DEPOSIT_STEP_PEOPLE)
    decider_id: uuid.UUID | None = None
    execute_ids: list[uuid.UUID] = Field(max_length=MAX_DEPOSIT_STEP_PEOPLE)


def _refused(reason: str) -> AppError:
    return AppError(
        code=VALIDATION_ERROR_CODE,
        message="Request validation failed",
        status_code=422,
        details=[{"field": "memo_deposit_refund", "reason": reason}],
    )


def _active(people: dict[uuid.UUID, Person]) -> list[tuple[uuid.UUID, Person]]:
    return sorted(
        ((user_id, person) for user_id, person in people.items() if person.active),
        key=lambda item: item[1].name.casefold(),
    )


def to_template(
    body: DepositSettingsInput, people: dict[uuid.UUID, Person]
) -> DepositRefundTemplate:
    """Настройка из карточки. Пустые название или заготовка — `fill`; люди не на всех шагах
    или не действующие сотрудники отеля — `people`; правила вне пределов или не по порядку —
    `tiers` (ERR-PLATFORM-002)."""
    title, text = body.title.strip(), body.body.strip()
    if not title or not text:
        raise _refused("fill")
    active = {user_id for user_id, _ in _active(people)}
    chosen = [*body.check_ids, *body.execute_ids]
    if body.decider_id is None or not body.check_ids or not body.execute_ids:
        raise _refused("people")
    if any(user_id not in active for user_id in (*chosen, body.decider_id)):
        raise _refused("people")
    try:
        tiers = tuple(
            DepositTier(within_days=tier.within_days, percent=tier.percent) for tier in body.tiers
        )
        return DepositRefundTemplate(
            title=title,
            body=text,
            tiers=tiers,
            check_ids=tuple(body.check_ids),
            decider_id=body.decider_id,
            execute_ids=tuple(body.execute_ids),
        )
    except ValidationError as error:
        on_people = any(
            item["loc"][:1] in (("check_ids",), ("execute_ids",)) for item in error.errors()
        )
        raise _refused("people" if on_people else "tiers") from None


async def save_settings(staff: StaffContext, body: DepositSettingsInput) -> None:
    """«Сохранить шаблон»: настройка целиком под блокировкой строки тенанта; строка
    журнала — в той же транзакции, сессия — в контексте отеля (журнал под RLS)."""
    template = to_template(body, await directory(staff))
    with tenant_context(staff.tenant_id):
        async with session_scope() as session:
            await mutate_tenant_config(
                session,
                staff.tenant_id,
                lambda config: config.model_copy(update={"memo_deposit_refund": template}),
            )
            record_staff_action(
                session,
                staff.actor(),
                StaffActionRecord(action=StaffAction.MEMO_DEPOSIT_TEMPLATE_SAVED),
            )
    # Тексты, числа отеля и люди — данные отеля: в лог только сколько и кто (spec 0095 §7).
    logger.info(
        "staff.memo_deposit_template_saved",
        tiers=len(template.tiers),
        user_id=str(staff.user_id),
    )


async def settings_context(staff: StaffContext, config: TenantConfig) -> dict[str, Any] | None:
    """Карточка на «Шаблонах записок»; флаг у отеля снят — None, карточки нет."""
    if not config.memo_deposit_refund_enabled:
        return None
    template = config.memo_deposit_refund
    people = await directory(staff)
    chosen: dict[str, set[uuid.UUID]] = {"check": set(), "decide": set(), "execute": set()}
    if template is not None:
        chosen = {
            "check": set(template.check_ids),
            "decide": {template.decider_id},
            "execute": set(template.execute_ids),
        }
    candidates = [picker_row(people, user_id, person) for user_id, person in _active(people)]
    steps = (
        ("check", dtexts.STEP_CHECK, MAX_DEPOSIT_STEP_PEOPLE),
        ("decide", dtexts.STEP_DECIDE, 1),
        ("execute", dtexts.STEP_EXECUTE, MAX_DEPOSIT_STEP_PEOPLE),
    )
    return {
        "api": f"/staff/{staff.tenant_slug}/api/memos/templates/deposit",
        "title": template.title if template else DEFAULT_DEPOSIT_REFUND_TITLE,
        "body": template.body if template else DEFAULT_DEPOSIT_REFUND_BODY,
        "tiers": [tier.model_dump() for tier in template.tiers] if template else [],
        "steps": [
            {
                "key": key,
                "title": title,
                "max": limit,
                "people": [
                    {**row, "checked": uuid.UUID(row["id"]) in chosen[key]} for row in candidates
                ],
            }
            for key, title, limit in steps
        ],
        "ready": memos_api.deposit_template(config) is not None,
        "limits": {
            "title": MAX_DEPOSIT_TITLE_CHARS,
            "body": MAX_DEPOSIT_BODY_CHARS,
            "tiers": MAX_DEPOSIT_TIERS,
            "days": MAX_DEPOSIT_TIER_DAYS,
        },
        "texts": {
            "heading": dtexts.SETTINGS_TITLE,
            "intro": dtexts.SETTINGS_INTRO,
            "name": dtexts.SETTINGS_NAME,
            "body": dtexts.SETTINGS_BODY,
            "tier_days": dtexts.TIER_DAYS,
            "tier_percent": dtexts.TIER_PERCENT,
            "tier_add": dtexts.TIER_ADD,
            "tier_delete": dtexts.TIER_DELETE,
            "tiers_tail": dtexts.TIERS_TAIL,
            "steps_hint": dtexts.STEPS_HINT,
            "not_ready": dtexts.NOT_READY,
            "password": dtexts.SETTINGS_CONFIRM_LABEL,
            "password_hint": dtexts.SETTINGS_CONFIRM_HINT,
            "save": dtexts.SETTINGS_SAVE,
        },
        "messages": dtexts.SETTINGS_MESSAGES,
        "picker": {**texts.RECIPIENT_TEXTS, **dtexts.PICKER},
    }
