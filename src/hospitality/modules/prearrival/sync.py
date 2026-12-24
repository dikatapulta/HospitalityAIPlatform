"""Сверка заездов — шаг воркера (spec 0101 §3–§4, §7).

Раз в `worker_pms_sync_interval_seconds`, следом за сверкой проживаний, воркер зовёт
`sync_arrivals_from_pms`. Механика — канон `guests.pms_sync`: тенанты — платформенной
сессией, работа — в `tenant_context` каждого (P-4), сбой одного отеля не останавливает
остальных (ERR-PREARRIVAL-001). Сверка идёт у отеля с `pms_source: opera_report` и без
выключателя ссылок: этап «отчёт заездов без листков» меряет `prearrival_matched_ratio`
до включения ссылок (§7, порядок включения). Данных гостя сверх этапа 1 нет: номер брони
и дата заезда; почту и язык строки сверка не читает.

Прогон отеля:
0. Свежесть отчёта (`freshness.py`): старше трёх интервалов — алерт ERR-PREARRIVAL-004;
   возраст — `pms_arrivals_snapshot_age_seconds`.
1. Новый отчёт (другой `source_id`, чем применённый) — его строки в горизонте
   `[сегодня − 1, сегодня + days_ahead]` по поясу отеля становятся приглашениями: новая
   бронь — новое приглашение, известная — новая дата и ноль пропусков, погашенная — снова
   живая с датой из отчёта, без прежнего проживания и с прежними ссылками погашенными (бронь
   перенесли, отменили и вернули, отчёты её теряли). Живые приглашения без строки — +1
   пропуск, но только у отчёта, где в горизонте есть хоть одна строка: файл без строк
   (сбой выгрузки или пустой горизонт) пропуском не считается, а отменённые брони гаснут
   по второму правилу шага 2. Нижний край — на день раньше: бизнес-дата Opera отстаёт до
   ночного аудита.
2. Каждый прогон — живые приглашения против дома (`guests_api.booking_refs_in_house`):
   проживание брони есть — `stay_seen_at`; нет, и брони нет в двух отчётах подряд — гаснет;
   нет, проживания так и не было, а день `arrival + 1` кончился — гаснет. Гаснет —
   `expired` и все ссылки погашены.
3. Доля броней вчерашнего заезда, чьё проживание сверка увидела в день заезда, —
   `prearrival_matched_ratio`.

Тот же отчёт повторно — ноль действий по шагу 1 (P-8): пропуск не считается дважды.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.guests import api as guests_api
from hospitality.modules.prearrival.freshness import watch_arrivals_freshness
from hospitality.modules.prearrival.models import (
    ArrivalInvite,
    ArrivalLink,
    InviteState,
    PrearrivalSyncState,
)
from hospitality.platform.config import TenantConfig, list_configured_tenant_ids, load_tenant_config
from hospitality.shared.alerting import AlertSender
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import (
    record_prearrival_invites,
    set_pms_arrivals_snapshot_ages,
    set_prearrival_matched_ratios,
)
from hospitality.shared.ports.pms import PmsArrivals, get_pms
from hospitality.shared.tenancy import tenant_context

logger = get_logger(module=__name__)

# Код каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_PREARRIVAL_SYNC_FAILED = "ERR-PREARRIVAL-001"

# Отчётов подряд без брони, после которых она гаснет, если её нет в доме (§4 п. 5).
MISSED_REPORTS_TO_EXPIRE = 2


@dataclass(frozen=True)
class _TenantPass:
    created: int = 0
    ratio: float | None = None
    # Секунд с приёма последнего отчёта; None — отчётов ещё не было.
    report_age: float | None = None


async def sync_arrivals_from_pms(*, alert_sender: AlertSender | None = None) -> int:
    """Один прогон по всем отелям с Opera; вернуть число новых приглашений.

    `alert_sender` — тракт алертов команды (канон `guests.sync_stays_from_pms`): кладёт
    композиционный корень, None — алерты не настроены, только логи.
    """
    with structlog.contextvars.bound_contextvars(correlation_id=uuid.uuid4().hex):
        async with platform_session_scope() as session:
            tenant_ids = await list_configured_tenant_ids(session)
        created = 0
        ratios: dict[str, float] = {}
        ages: dict[str, float] = {}
        for tenant_id in tenant_ids:
            try:
                tenant_pass = await _sync_tenant(tenant_id, alert_sender)
            except Exception:
                logger.error(
                    "prearrival_sync_failed",
                    error_code=ERR_PREARRIVAL_SYNC_FAILED,
                    tenant_id=str(tenant_id),
                    exc_info=True,
                )
                continue
            created += tenant_pass.created
            if tenant_pass.ratio is not None:
                ratios[str(tenant_id)] = tenant_pass.ratio
            if tenant_pass.report_age is not None:
                ages[str(tenant_id)] = tenant_pass.report_age
        set_prearrival_matched_ratios(ratios)
        set_pms_arrivals_snapshot_ages(ages)
        return created


async def _sync_tenant(tenant_id: uuid.UUID, alert_sender: AlertSender | None) -> _TenantPass:
    """Сверка одного отеля: новые приглашения, доля совпадений вчерашнего заезда, возраст."""
    with structlog.contextvars.bound_contextvars(tenant_id=str(tenant_id)):
        config = await _opera_config(tenant_id)
        if config is None:
            return _TenantPass()
        with tenant_context(tenant_id):
            arrivals = await get_pms().fetch_arrivals(tenant_id)
            now = utc_now()
            today = now.astimezone(config.tzinfo).date()
            if arrivals is not None:
                await watch_arrivals_freshness(tenant_id, arrivals, config, alert_sender, now=now)
            async with session_scope() as session:
                state = await session.get(PrearrivalSyncState, tenant_id)
                fresh = arrivals is not None and (
                    state is None or state.last_source_id != arrivals.source_id
                )
                live_refs = list(
                    await session.scalars(
                        select(ArrivalInvite.booking_ref).where(
                            ArrivalInvite.state == InviteState.EXPECTED
                        )
                    )
                )
            report_refs = [row.booking_ref for row in arrivals.rows] if arrivals else []
            in_house = await guests_api.booking_refs_in_house({*live_refs, *report_refs})
            async with session_scope() as session:
                created = 0
                if fresh and arrivals is not None:
                    created = await _apply_report(
                        session, arrivals, today=today, days_ahead=config.prearrival.days_ahead
                    )
                    await _remember_report(session, tenant_id, arrivals, now)
                expired = await _watch_live_invites(session, in_house, today=today, now=now)
                ratio = await _matched_ratio(session, config, yesterday=today - timedelta(days=1))
        record_prearrival_invites("created", created)
        record_prearrival_invites("expired", expired)
        if created or expired:
            logger.info("prearrival_sync_applied", created=created, expired=expired)
        age = (now - arrivals.taken_at).total_seconds() if arrivals is not None else None
        return _TenantPass(created=created, ratio=ratio, report_age=age)


async def _apply_report(
    session: AsyncSession, arrivals: PmsArrivals, *, today: date, days_ahead: int
) -> int:
    """Строки нового отчёта — в приглашения; живые без строки — +1 пропуск (докстринг, шаг 1)."""
    window_start, window_end = today - timedelta(days=1), today + timedelta(days=days_ahead)
    rows = {
        row.booking_ref: row.arrival
        for row in arrivals.rows
        if window_start <= row.arrival <= window_end
    }
    known = {
        invite.booking_ref: invite
        for invite in await session.scalars(
            select(ArrivalInvite).where(ArrivalInvite.booking_ref.in_(list(rows)))
        )
    }
    created = 0
    for booking_ref, arrival in rows.items():
        invite = known.get(booking_ref)
        if invite is None:
            session.add(ArrivalInvite(booking_ref=booking_ref, arrival_date=arrival))
            created += 1
        elif invite.state == InviteState.EXPECTED:
            invite.arrival_date = arrival
            invite.missed_snapshots = 0
        else:
            # Погашенная бронь снова в отчёте — приглашение снова живое; прежние ссылки
            # погашены, прежнее проживание (заселение отменили) — не его.
            invite.state = InviteState.EXPECTED
            invite.arrival_date = arrival
            invite.missed_snapshots = 0
            invite.expired_at = None
            invite.stay_seen_at = None
            invite.attached_stay_id = None
    if not rows:
        # Файл без строк в горизонте — не «все брони пропали»: пропуски не считаем.
        logger.info("prearrival_report_without_rows")
        return created
    await session.execute(
        update(ArrivalInvite)
        .where(
            ArrivalInvite.state == InviteState.EXPECTED,
            ArrivalInvite.booking_ref.not_in(list(rows)),
        )
        .values(missed_snapshots=ArrivalInvite.missed_snapshots + 1)
    )
    await session.flush()
    return created


async def _remember_report(
    session: AsyncSession, tenant_id: uuid.UUID, arrivals: PmsArrivals, now: datetime
) -> None:
    state = await session.get(PrearrivalSyncState, tenant_id)
    if state is None:
        session.add(
            PrearrivalSyncState(
                tenant_id=tenant_id, last_source_id=arrivals.source_id, last_applied_at=now
            )
        )
    else:
        state.last_source_id = arrivals.source_id
        state.last_applied_at = now


async def _watch_live_invites(
    session: AsyncSession, in_house: frozenset[str], *, today: date, now: datetime
) -> int:
    """Проживание увидено — отметка; бронь пропала или Stay не появился — гасим."""
    expired: list[uuid.UUID] = []
    for invite in await session.scalars(
        select(ArrivalInvite).where(ArrivalInvite.state == InviteState.EXPECTED)
    ):
        if invite.booking_ref in in_house:
            if invite.stay_seen_at is None:
                invite.stay_seen_at = now
            continue
        gone = invite.missed_snapshots >= MISSED_REPORTS_TO_EXPIRE
        never_came = invite.stay_seen_at is None and today > invite.arrival_date + timedelta(days=1)
        if gone or never_came:
            invite.state = InviteState.EXPIRED
            invite.expired_at = now
            expired.append(invite.id)
    if expired:
        await session.execute(
            update(ArrivalLink)
            .where(ArrivalLink.invite_id.in_(expired), ArrivalLink.revoked_at.is_(None))
            .values(revoked_at=now)
        )
    return len(expired)


async def _matched_ratio(
    session: AsyncSession, config: TenantConfig, *, yesterday: date
) -> float | None:
    """Доля броней вчерашнего заезда с проживанием, увиденным в день заезда; нет броней — None."""
    seen = list(
        await session.scalars(
            select(ArrivalInvite.stay_seen_at).where(ArrivalInvite.arrival_date == yesterday)
        )
    )
    if not seen:
        return None
    matched = sum(
        1 for at in seen if at is not None and at.astimezone(config.tzinfo).date() == yesterday
    )
    return matched / len(seen)


async def _opera_config(tenant_id: uuid.UUID) -> TenantConfig | None:
    """Конфиг отеля с Opera; None — у отеля `manual` или конфиг не читается."""
    try:
        async with platform_session_scope() as session:
            config = await load_tenant_config(session, tenant_id)
    except AppError as error:
        logger.warning(
            "prearrival_sync_config_unavailable", error_code=error.code, tenant_id=str(tenant_id)
        )
        return None
    return config if config.pms_source == "opera_report" else None
