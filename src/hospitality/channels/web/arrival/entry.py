"""Вход гостя по ссылке заезда и номеру комнаты (spec 0101 §4) и приём анкеты до заезда
(spec 0104 §3) — логика канала.

Решает модуль `prearrival`; здесь — лимиты частоты, ответ гостю и диалог, как у ввода кода
и ссылки с листка (`service.py`, P-12). Ступени лимита:

- по адресу — общая со ссылкой с листка (`guest_bind_link_consume`, #415): тратит её отказ,
  но не «заселения ещё не видно». Снимок «в доме» приходит с опозданием, и вечерний заезд
  в Wi-Fi отеля иначе запер бы вход всем, у кого листок исправный;
- по самой ссылке (`guest_arrival_link`) — каждая попытка: замок ссылки в модуле считает
  только неверные номера, а повторы «заселения ещё не видно» — нет. Отправка анкеты — тоже
  попытка этой ссылки.
"""

from __future__ import annotations

import uuid
from typing import Final

from hospitality.channels.common.consent import CONSENT_VERSION
from hospitality.channels.common.store import ensure_conversation
from hospitality.channels.web import service
from hospitality.channels.web.arrival import texts
from hospitality.modules.guests import api as guests_api
from hospitality.modules.prearrival import api as prearrival_api
from hospitality.modules.prearrival.api import (
    ArrivalEntryOutcome,
    ArrivalLinkState,
    PreRegistrationResult,
)
from hospitality.shared.config import get_settings
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_guest_rate_limited, record_guest_web_session
from hospitality.shared.ratelimit import consume_rate_limit
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

# Код каталога ошибок (docs/runbooks/errors.md, R-8): ссылка заезда не открыла чат или
# не приняла анкету.
ERR_WEB_ARRIVAL_REFUSED = "ERR-WEB-008"

# Scope лимита по ссылке: ключ Redis и метка `guest_rate_limited_total` (ERR-OPS-014).
LINK_LIMIT_SCOPE = "guest_arrival_link"

# Отказы, которые тратят бюджет адреса.
_SPENDS_IP_BUDGET = frozenset(
    {ArrivalEntryOutcome.EXPIRED, ArrivalEntryOutcome.LOCKED, ArrivalEntryOutcome.WRONG_ROOM}
)


# Ответ гостю, чью анкету не приняли: 409 — уже не время или анкета другая, 403 — ссылка.
_FORM_REFUSALS: Final = {
    PreRegistrationResult.DAY_HAS_COME: (texts.FORM_DAY_HAS_COME, 409),
    PreRegistrationResult.NOT_OFFERED: (texts.FORM_CHANGED, 409),
    PreRegistrationResult.LOCKED: (texts.LOCKED, 403),
    PreRegistrationResult.EXPIRED: (texts.EXPIRED, 403),
}


async def start_session_from_arrival_link(
    token: str,
    room_number: str | None,
    *,
    hotel_name: str,
    client_ip: str,
    current_session_token: str | None = None,
) -> guests_api.GuestSessionGrant:
    """Привязка по ссылке заезда (внутри `tenant_context`).

    `room_number` None — страница номера не спрашивала: у браузера живая сессия
    проживания этой брони, номер — из неё; сессия погасла — 401, страница откроется
    заново с полем. Отказ — ERR-WEB-008 с текстом по исходу, лимит — ERR-WEB-005.
    """
    await service.require_bind_ip_budget(client_ip)
    await _consume_link_budget(token)
    if room_number is None:
        session = await service.resolve_session(current_session_token)
        if session is None:
            raise await service.unauthenticated_error()
        room_number = session.room_number
    result = await prearrival_api.enter_by_arrival_link(
        prearrival_api.ArrivalLinkEntry(
            token=token,
            room_number=room_number,
            identity_kind=guests_api.WEB_IDENTITY_KIND,
            # Как при вводе кода: идентичность клиента рождается здесь.
            identity_external_id=str(uuid.uuid4()),
            consent_version=CONSENT_VERSION,
            current_session_token=current_session_token,
        )
    )
    if result.outcome is not ArrivalEntryOutcome.OK or result.grant is None:
        record_guest_web_session("arrival_rejected")
        if result.outcome in _SPENDS_IP_BUDGET:
            await service.spend_bind_ip_budget(client_ip)
        raise await _refusal(result, token, hotel_name=hotel_name)
    record_guest_web_session("arrival_started")
    await ensure_conversation(
        service.CHANNEL,
        str(result.grant.guest_identity_id),
        guest_identity_id=result.grant.guest_identity_id,
    )
    return result.grant


async def accept_form(
    token: str, answers: prearrival_api.PrearrivalAnswers, *, client_ip: str
) -> None:
    """Принять анкету до заезда (внутри `tenant_context`); отказ — ERR-WEB-008 с текстом."""
    await service.require_bind_ip_budget(client_ip)
    await _consume_link_budget(token)
    result = await prearrival_api.submit_pre_registration(
        prearrival_api.PreRegistrationSubmit(
            token=token, consent_version=CONSENT_VERSION, answers=answers
        )
    )
    if result is PreRegistrationResult.ACCEPTED:
        return
    if result in (PreRegistrationResult.EXPIRED, PreRegistrationResult.LOCKED):
        await service.spend_bind_ip_budget(client_ip)
    message, status = _FORM_REFUSALS[result]
    raise AppError(code=ERR_WEB_ARRIVAL_REFUSED, message=message, status_code=status)


async def _consume_link_budget(token: str) -> None:
    """Одна попытка по этой ссылке; сверх предела — 429. Токена в ключе нет — его хэш."""
    settings = get_settings()
    limit = settings.guest_arrival_link_rate_limit_attempts
    if limit <= 0:
        return
    decision = await consume_rate_limit(
        LINK_LIMIT_SCOPE,
        f"{current_tenant_id()}:{prearrival_api.hash_arrival_token(token)}",
        limit=limit,
        window_seconds=settings.guest_arrival_link_rate_limit_window_seconds,
    )
    if decision.available and not decision.allowed:
        logger.warning(
            "guest_arrival_link_rate_limited",
            error_code=service.ERR_WEB_BINDLINK_RATE_LIMITED,
            count=decision.count,
            limit=decision.limit,
        )
        record_guest_rate_limited(LINK_LIMIT_SCOPE)
        raise service.bind_rate_limited_error()


async def _refusal(
    result: prearrival_api.ArrivalLinkEntryResult, token: str, *, hotel_name: str
) -> AppError:
    """Ответ гостю по исходу входа: 409 — ещё рано, 403 — ссылка или номер не подошли."""
    outcome = result.outcome
    if outcome is ArrivalEntryOutcome.TOO_EARLY and result.arrival_date is not None:
        message = texts.expected_on(hotel_name, result.arrival_date)
    elif outcome is ArrivalEntryOutcome.NOT_IN_HOUSE:
        message = texts.NOT_IN_HOUSE
    elif outcome is ArrivalEntryOutcome.WRONG_ROOM:
        message = texts.WRONG_ROOM
    elif outcome is ArrivalEntryOutcome.LOCKED:
        # Тот же исход — у комнаты под лимитом попыток: сама ссылка не заперта, и
        # говорить гостю «заблокирована» — неправда.
        view = await prearrival_api.view_arrival_link(token)
        if view is None or view.state is not ArrivalLinkState.LOCKED:
            return service.bind_rate_limited_error()
        message = texts.LOCKED
    else:
        message = texts.EXPIRED
    early = outcome in (ArrivalEntryOutcome.TOO_EARLY, ArrivalEntryOutcome.NOT_IN_HOUSE)
    return AppError(
        code=ERR_WEB_ARRIVAL_REFUSED, message=message, status_code=409 if early else 403
    )
