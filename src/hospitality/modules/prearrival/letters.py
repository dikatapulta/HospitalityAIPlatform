"""Письмо до заезда — шаг воркера `send_arrival_invites` (spec 0101 §6, ADR-033 п. 6).

Одно письмо на бронь из общего ящика ресепшена (`MailboxPort`): новым письмом, без цепочки,
с адресом одношаговой отписки. Своя полоса воркера (`run_arrival_letters_lane`), а не общий
цикл: полторы сотни писем по SMTP — минуты, и доставка заявок их ждать не должна.

Проход отеля (письма не `off`, вне тихих часов):
1. кому пора — `letter_plan.due_invites`; никому — почта не расшифровывается;
2. ключ отказов тот же (`optouts.optout_key_holds`), иначе письма стоят — ERR-PREARRIVAL-008;
3. адреса — отдельным чтением порта (`fetch_arrival_contacts`) и только того отчёта, который
   сверка уже применила; правила «не пишем» — `letter_plan.plan_letters`;
4. писем за день вместе с проходом больше `daily_cap` — не уходит ни одно, алерт
   ERR-PREARRIVAL-006: токен загрузки отчёта — ещё и спусковой крючок почты отеля;
5. `dry_run` — отметка и счётчик, порт почты не зовётся; `auto` — письма по одному.

Не больше одного раза: сначала одной транзакцией ссылка и «отправляется», затем порт с ключом
повтора — id ссылки, затем исход. Отказ — ссылка гаснет, повтор идёт с новой
(`letter_plan.RETRY_AFTER`). Неясный исход и «отправляется», пережившее падение процесса, —
`unknown`, без повтора: у гостя остаётся листок. Перед каждым письмом конфиг и часы
перечитываются: выключенные письма встают посреди прохода. Отказов в проходе больше 20 % —
алерт ERR-PREARRIVAL-007. В логах — id приглашения и исход, без адреса, брони и токена.
"""

from __future__ import annotations

import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any, Final, cast

import structlog
from sqlalchemy import func, select, update
from sqlalchemy.engine import CursorResult

from hospitality.modules.prearrival.alerts import move_letters_episode
from hospitality.modules.prearrival.letter_plan import (
    PENDING,
    LetterPlan,
    PlannedLetter,
    due_invites,
    in_quiet_hours,
    plan_letters,
)
from hospitality.modules.prearrival.letter_texts import render_letter
from hospitality.modules.prearrival.links import add_arrival_link, arrival_link_url
from hospitality.modules.prearrival.models import (
    ArrivalInvite,
    ArrivalLink,
    InviteState,
    LettersEpisode,
    LinkDelivery,
    MessageState,
    PrearrivalSyncState,
)
from hospitality.modules.prearrival.optouts import opted_out, optout_key_holds
from hospitality.modules.prearrival.sync import opera_config
from hospitality.platform.config import TenantConfig, list_configured_tenant_ids
from hospitality.platform.models import Tenant
from hospitality.shared.alerting import AlertSender
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_prearrival_letters
from hospitality.shared.ports.mailbox import OutgoingMail, SendOutcome, get_mailbox
from hospitality.shared.ports.pms import get_pms
from hospitality.shared.tenancy import tenant_context

logger = get_logger(module=__name__)

# Код каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_PREARRIVAL_LETTERS_FAILED = "ERR-PREARRIVAL-005"

# Хвост адреса ссылки заезда — страница и одношаговая отписка (`channels/web/letter_optout.py`).
OPTOUT_PATH: Final = "/letters"
# «Отправляется» дольше — процесс упал посреди письма: исход неясен.
SENDING_STUCK_AFTER: Final = timedelta(minutes=10)
# Доля неушедших писем прохода, после которой — алерт (§7).
_FAILING_SHARE: Final = 0.2
_OUTCOMES: Final = {
    SendOutcome.SENT: MessageState.SENT,
    SendOutcome.FAILED: MessageState.FAILED,
    SendOutcome.UNKNOWN: MessageState.UNKNOWN,
}
# Письма дня для потолка: в `dry_run` считаются те, что ушли бы.
_COUNTED: Final = (MessageState.SENDING, MessageState.SENT, MessageState.UNKNOWN)


@dataclass(frozen=True)
class _Hotel:
    tenant_id: uuid.UUID
    name: str
    slug: str


async def send_arrival_invites(*, alert_sender: AlertSender | None = None) -> int:
    """Один проход по отелям с письмами; вернуть число ушедших писем.

    Сбой одного отеля не останавливает остальных (ERR-PREARRIVAL-005); повтор — следующий
    проход полосы.
    """
    with structlog.contextvars.bound_contextvars(correlation_id=uuid.uuid4().hex):
        async with platform_session_scope() as session:
            tenant_ids = await list_configured_tenant_ids(session)
        sent = 0
        for tenant_id in tenant_ids:
            try:
                sent += await _hotel_pass(tenant_id, alert_sender)
            except Exception:
                logger.error(
                    "arrival_letters_failed",
                    error_code=ERR_PREARRIVAL_LETTERS_FAILED,
                    tenant_id=str(tenant_id),
                    exc_info=True,
                )
        return sent


async def _hotel_pass(tenant_id: uuid.UUID, alert_sender: AlertSender | None) -> int:
    with structlog.contextvars.bound_contextvars(tenant_id=str(tenant_id)):
        config = await opera_config(tenant_id)
        if config is None or config.prearrival.messages == "off":
            return 0
        with tenant_context(tenant_id):
            now = utc_now()
            await _close_stuck(now)
            if in_quiet_hours(now, config):
                return 0
            plan = await _plan(tenant_id, config, alert_sender, now=now)
            if plan is None or await _held_by_cap(tenant_id, config, plan, alert_sender, now=now):
                return 0
            if config.prearrival.messages == "dry_run":
                await _mark_dry_run(plan, now)
                return 0
            return await _send_all(tenant_id, plan, alert_sender)


async def _plan(
    tenant_id: uuid.UUID,
    config: TenantConfig,
    alert_sender: AlertSender | None,
    *,
    now: datetime,
) -> LetterPlan | None:
    """Письма прохода; None — писать некому, нечем или нельзя."""
    async with session_scope() as session:
        state = await session.get(PrearrivalSyncState, tenant_id)
        if state is None or state.last_source_id is None:
            return None
        source_id, episode = state.last_source_id, state.letters_episode
        due = await due_invites(session, config, source_id=source_id, now=now)
    if not due:
        if episode == LettersEpisode.OVER_CAP:
            await move_letters_episode(tenant_id, alert_sender, None)
        return None
    if not await optout_key_holds():
        await move_letters_episode(
            tenant_id,
            alert_sender,
            LettersEpisode.KEY_CHANGED,
            "отказы гостей от писем прежним ключом не прочесть; письма ждут слова основателя",
        )
        return None
    if episode == LettersEpisode.KEY_CHANGED:
        await move_letters_episode(tenant_id, alert_sender, None)
    contacts = await get_pms().fetch_arrival_contacts(tenant_id)
    if contacts is None or contacts.source_id != source_id:
        return None  # отчёту больше суток или сверка новый файл ещё не применила
    async with session_scope() as session:
        plan = await plan_letters(session, config, due, contacts, now=now)
    await _remember_skips(due, plan, source_id)
    return plan


async def _remember_skips(due: list[ArrivalInvite], plan: LetterPlan, source_id: uuid.UUID) -> None:
    """«Не пишем» — до следующего отчёта; в счётчик причина идёт один раз на бронь."""
    if not plan.skipped:
        return
    async with session_scope() as session:
        await session.execute(
            update(ArrivalInvite)
            .where(
                ArrivalInvite.id.in_(list(plan.skipped)), ArrivalInvite.message_state.in_(PENDING)
            )
            .values(message_state=MessageState.SKIPPED, message_source_id=source_id)
        )
    fresh = {invite.id for invite in due if invite.message_state != MessageState.SKIPPED}
    reasons = Counter(reason for invite_id, reason in plan.skipped.items() if invite_id in fresh)
    for reason, count in reasons.items():
        record_prearrival_letters(reason, count)
    if reasons:
        logger.info("arrival_letters_skipped", **reasons)


async def _held_by_cap(
    tenant_id: uuid.UUID,
    config: TenantConfig,
    plan: LetterPlan,
    alert_sender: AlertSender | None,
    *,
    now: datetime,
) -> bool:
    """Дневной потолок: писем за день отеля вместе с проходом больше — проход стоит целиком."""
    local = now.astimezone(config.tzinfo)
    midnight = datetime.combine(local.date(), time(), tzinfo=config.tzinfo)
    dry_run = config.prearrival.messages == "dry_run"
    counted = (MessageState.DRY_RUN,) if dry_run else _COUNTED
    async with session_scope() as session:
        state = await session.get(PrearrivalSyncState, tenant_id)
        today = await session.scalar(
            select(func.count())
            .select_from(ArrivalInvite)
            .where(ArrivalInvite.message_state.in_(counted), ArrivalInvite.message_at >= midnight)
        )
    already, cap = today or 0, config.prearrival.daily_cap
    if plan.letters and already + len(plan.letters) > cap:
        await move_letters_episode(
            tenant_id,
            alert_sender,
            LettersEpisode.OVER_CAP,
            f"к отправке {len(plan.letters)}, сегодня уже {already}, потолок {cap}; не ушло ни "
            "одно — проверить отчёт заездов и токен загрузки",
        )
        return True
    if state is not None and state.letters_episode == LettersEpisode.OVER_CAP:
        await move_letters_episode(tenant_id, alert_sender, None)
    return False


async def _mark_dry_run(plan: LetterPlan, now: datetime) -> None:
    if not plan.letters:
        return
    async with session_scope() as session:
        await session.execute(
            update(ArrivalInvite)
            .where(ArrivalInvite.id.in_([letter.invite_id for letter in plan.letters]))
            .values(message_state=MessageState.DRY_RUN, message_at=now, message_source_id=None)
        )
    record_prearrival_letters("dry_run", len(plan.letters))
    logger.info("arrival_letters_dry_run", letters=len(plan.letters))


async def _send_all(
    tenant_id: uuid.UUID, plan: LetterPlan, alert_sender: AlertSender | None
) -> int:
    if not plan.letters:
        return 0
    async with platform_session_scope() as session:
        tenant = await session.get_one(Tenant, tenant_id)
        hotel = _Hotel(tenant_id, tenant.name, tenant.slug)
    outcomes: Counter[SendOutcome] = Counter()
    for letter in plan.letters:
        config = await opera_config(tenant_id)
        if (
            config is None
            or config.prearrival.messages != "auto"
            or in_quiet_hours(utc_now(), config)
        ):
            logger.info("arrival_letters_stopped_midway")
            break
        outcome = await _send_one(hotel, config, letter)
        if outcome is not None:
            outcomes[outcome] += 1
    total, sent = outcomes.total(), outcomes[SendOutcome.SENT]
    if not total:
        return 0
    logger.info(
        "arrival_letters_pass",
        backend=get_mailbox().backend,
        **{outcome.value: count for outcome, count in outcomes.items()},
    )
    failing = total - sent > total * _FAILING_SHARE
    await move_letters_episode(
        tenant_id,
        alert_sender,
        LettersEpisode.FAILING if failing else None,
        f"в проходе {total}, не ушло {total - sent}; отказ повторяется до трёх раз за два часа, "
        "дальше у гостя остаётся листок"
        if failing
        else "",
    )
    return sent


async def _send_one(
    hotel: _Hotel, config: TenantConfig, letter: PlannedLetter
) -> SendOutcome | None:
    """Одно письмо: ссылка и «отправляется» → порт → исход; None — письмо уже не нужно."""
    claimed = await _claim(letter)
    if claimed is None:
        return None
    link_id, token = claimed
    url = arrival_link_url(hotel.slug, token)
    subject, text = render_letter(
        hotel_name=hotel.name,
        arrival=letter.arrival,
        url=url,
        optout_url=url + OPTOUT_PATH,
        lang=letter.lang,
        with_form=config.prearrival.form_enabled,
    )
    mailbox = config.prearrival.mailbox
    assert mailbox is not None  # `auto` без ящика конфиг не принимает
    mail = OutgoingMail(
        to_addresses=(letter.address,),
        subject=subject,
        text=text,
        list_unsubscribe=url + OPTOUT_PATH,
    )
    try:
        result = await get_mailbox().send_message(
            hotel.tenant_id, mailbox, mail, idempotency_key=link_id.hex
        )
        outcome = result.outcome
    except Exception:  # контракт порта исключений не обещает: письмо могло уйти
        logger.error(
            "arrival_letter_broken",
            error_code=ERR_PREARRIVAL_LETTERS_FAILED,
            invite_id=str(letter.invite_id),
            exc_info=True,
        )
        outcome = SendOutcome.UNKNOWN
    await _record(letter.invite_id, link_id, outcome)
    return outcome


async def _claim(letter: PlannedLetter) -> tuple[uuid.UUID, str] | None:
    """Занять письмо: под блокировкой строки — ещё нужно ли оно, затем ссылка и «отправляется»."""
    now = utc_now()
    async with session_scope() as session:
        invite = await session.get(ArrivalInvite, letter.invite_id, with_for_update=True)
        if (
            invite is None
            or invite.state != InviteState.EXPECTED
            or invite.stay_seen_at is not None
            or invite.message_state not in PENDING
            or await opted_out(session, [letter.address_hmac])
        ):
            return None
        link_id, token = add_arrival_link(session, invite.id, delivered_via=LinkDelivery.EMAIL)
        if invite.message_state != MessageState.FAILED:
            invite.message_attempts, invite.message_first_attempt_at = 0, now
        invite.message_attempts += 1
        invite.message_state, invite.message_at = MessageState.SENDING, now
        invite.message_source_id = None
        invite.email_hmac = letter.address_hmac
    return link_id, token


async def _record(invite_id: uuid.UUID, link_id: uuid.UUID, outcome: SendOutcome) -> None:
    now = utc_now()
    async with session_scope() as session:
        await session.execute(
            update(ArrivalInvite)
            .where(
                ArrivalInvite.id == invite_id, ArrivalInvite.message_state == MessageState.SENDING
            )
            .values(message_state=_OUTCOMES[outcome], message_at=now)
        )
        if outcome is SendOutcome.FAILED:  # письма нет — ссылку никто не получил
            await session.execute(
                update(ArrivalLink).where(ArrivalLink.id == link_id).values(revoked_at=now)
            )
    record_prearrival_letters(outcome.value, 1)
    log = logger.info if outcome is SendOutcome.SENT else logger.warning
    log("arrival_letter", invite_id=str(invite_id), outcome=outcome.value)


async def _close_stuck(now: datetime) -> None:
    async with session_scope() as session:
        result = await session.execute(
            update(ArrivalInvite)
            .where(
                ArrivalInvite.message_state == MessageState.SENDING,
                ArrivalInvite.message_at < now - SENDING_STUCK_AFTER,
            )
            .values(message_state=MessageState.UNKNOWN)
        )
    stuck = cast("CursorResult[Any]", result).rowcount or 0
    if stuck:
        record_prearrival_letters("unknown", stuck)
        logger.warning("arrival_letters_stuck", letters=stuck)
