"""Стирание ответов анкеты до заезда по сроку (spec 0104 §4) и сторож над ним.

Ответы стираются при первом из пяти событий. Два — кнопки ресепшена (`forms.py`), сразу.
Три — срок, их закрывает шаг ретеншна `erase_due_forms` раз в час, рядом с данными о
проживании (`channels/common/retention_steps.py`):

- бронь пропала из отчётов заездов — приглашение погасло;
- кончился день `arrival + 1` по поясу отеля;
- прошли сутки, как гость вошёл в чат по ссылке заезда.

Срок (`_due`) считается по приглашению каждый раз, а не хранится: дату заезда Opera
переносит. Выключенная анкета и отель без Opera срока не отменяют — шаг идёт у всех.

Сторож смотрит на результат, а не на прогон (канон ERR-OPS-017): `refresh_form_overdue_metrics`
отдаёт в `/metrics` просрочку самой старой нестёртой анкеты отеля, и алертер шлёт
ERR-PREARRIVAL-013, когда та пережила срок на сутки, — почему бы шаг её ни оставил.
"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta, tzinfo
from typing import Final

from sqlalchemy import select

from hospitality.modules.prearrival.form_models import (
    FormExpiry,
    PreRegistration,
    PreRegistrationOutcome,
)
from hospitality.modules.prearrival.forms import close_form
from hospitality.modules.prearrival.models import ArrivalInvite, InviteState
from hospitality.platform.config import list_tenant_ids, load_tenant_config
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_prearrival_form, set_prearrival_form_overdue
from hospitality.shared.tenancy import current_tenant_id, tenant_context

logger = get_logger(module=__name__)

# Столько ответы живут после входа гостя в чат (§4).
KEPT_AFTER_ATTACH: Final = timedelta(hours=24)


async def erase_due_forms(now: datetime | None = None) -> int:
    """Стереть ответы анкет, чей срок наступил (внутри `tenant_context`); вернуть их число."""
    moment = now or utc_now()
    zone = await _hotel_zone()
    erased: list[tuple[str, FormExpiry]] = []
    async with session_scope() as session:
        for form, invite in await session.execute(_OPEN_FORMS.with_for_update(of=PreRegistration)):
            due_at, because = _due(invite, zone)
            if due_at > moment:
                continue
            close_form(
                session,
                form,
                outcome=PreRegistrationOutcome.EXPIRED,
                now=moment,
                expired_because=because,
            )
            erased.append((str(form.invite_id), because))
    for invite_id, because in erased:
        record_prearrival_form(PreRegistrationOutcome.EXPIRED.value)
        logger.info("pre_registration_expired", invite_id=invite_id, because=because.value)
    return len(erased)


async def refresh_form_overdue_metrics() -> None:
    """Просрочка самой старой нестёртой анкеты каждого отеля — в `/metrics`; нет — 0.

    Обновлятор scrape: подключает `app.py`. Канон — `refresh_guest_text_age_metrics`:
    недоступная БД стирает снимок целиком, для алертера это «не знаю».
    """
    try:
        async with platform_session_scope() as session:
            tenant_ids = await list_tenant_ids(session)
        now = utc_now()
        overdue: dict[str, float] = {}
        for tenant_id in tenant_ids:
            with tenant_context(tenant_id):
                overdue[str(tenant_id)] = await _overdue_seconds(now)
    except Exception:  # диагностический путь: /metrics обязан отдаваться и без БД
        logger.warning("prearrival_form_overdue_unavailable", exc_info=True)
        set_prearrival_form_overdue({})
        return
    set_prearrival_form_overdue(overdue)


_OPEN_FORMS: Final = (
    select(PreRegistration, ArrivalInvite)
    .join(ArrivalInvite, ArrivalInvite.id == PreRegistration.invite_id)
    .where(PreRegistration.payload_ciphertext.is_not(None))
)


async def _overdue_seconds(now: datetime) -> float:
    async with session_scope() as session:
        invites = [invite for _, invite in await session.execute(_OPEN_FORMS)]
    if not invites:
        return 0.0
    zone = await _hotel_zone()
    return max(0.0, *((now - _due(invite, zone)[0]).total_seconds() for invite in invites))


def _due(invite: ArrivalInvite, zone: tzinfo) -> tuple[datetime, FormExpiry]:
    """Когда ответы пора стереть и почему — первое из трёх событий срока."""
    day_end = datetime.combine(invite.arrival_date + timedelta(days=2), time.min, tzinfo=zone)
    events = [(day_end.astimezone(UTC), FormExpiry.DAY_PASSED)]
    if invite.state is InviteState.EXPIRED:
        events.append((invite.expired_at or invite.updated_at, FormExpiry.BOOKING_GONE))
    if invite.attached_at is not None:
        events.append((invite.attached_at + KEPT_AFTER_ATTACH, FormExpiry.STAY_ATTACHED))
    return min(events, key=lambda event: event[0])


async def _hotel_zone() -> tzinfo:
    """Пояс отеля; конфиг не читается — UTC: стирание не ждёт починки конфига."""
    try:
        async with platform_session_scope() as session:
            return (await load_tenant_config(session, current_tenant_id())).tzinfo
    except AppError:
        return UTC
