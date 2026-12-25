"""Алерты самозаселения в канал команды (spec 0101 §7): общий отправитель и эпизод писем.

Канон — `guests.pms_sync`: один алерт на входе в эпизод, ✅ — на выходе; не ушёл — ERROR в
логе, шаг идёт дальше. Эпизод писем помнит `prearrival_sync_state.letters_episode`: дневной
потолок (ERR-PREARRIVAL-006), отказы транспорта (-007), смена ключа отказов (-008).
"""

from __future__ import annotations

import uuid
from typing import Final

import structlog

from hospitality.modules.prearrival.models import LettersEpisode, PrearrivalSyncState
from hospitality.shared.alerting import NO_CORRELATION_ID, AlertSender, format_alert
from hospitality.shared.config import get_settings
from hospitality.shared.db import session_scope
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

# Коды каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_PREARRIVAL_LETTERS_OVER_CAP = "ERR-PREARRIVAL-006"
ERR_PREARRIVAL_LETTERS_FAILING = "ERR-PREARRIVAL-007"
ERR_PREARRIVAL_LETTERS_KEY_CHANGED = "ERR-PREARRIVAL-008"

_EPISODES: Final = {
    LettersEpisode.OVER_CAP: (
        ERR_PREARRIVAL_LETTERS_OVER_CAP,
        "письма до заезда придержаны: их больше дневного потолка",
    ),
    LettersEpisode.FAILING: (
        ERR_PREARRIVAL_LETTERS_FAILING,
        "письма до заезда не уходят: отказов больше 20 %",
    ),
    LettersEpisode.KEY_CHANGED: (
        ERR_PREARRIVAL_LETTERS_KEY_CHANGED,
        "письма до заезда остановлены: ключ шифрования полей сменился или пропал",
    ),
}


async def move_letters_episode(
    tenant_id: uuid.UUID,
    alert_sender: AlertSender | None,
    episode: LettersEpisode | None,
    detail: str = "",
) -> None:
    """Перейти в эпизод писем (None — всё в порядке); алерт — только при смене эпизода."""
    async with session_scope() as session:
        state = await session.get(PrearrivalSyncState, tenant_id, with_for_update=True)
        if state is None or state.letters_episode == episode:
            return
        previous, state.letters_episode = state.letters_episode, episode
    if episode is not None:
        error_code, title = _EPISODES[episode]
        logger.warning("arrival_letters_episode", error_code=error_code, episode=episode.value)
        emoji = "🔴"
    else:
        assert previous is not None  # иначе эпизод не сменился бы
        error_code, _ = _EPISODES[previous]
        logger.info("arrival_letters_episode_over", episode=previous.value)
        title, emoji = "письма до заезда снова уходят как обычно", "✅"
        detail = detail or "делать ничего не нужно"
    await send_prearrival_alert(
        alert_sender, tenant_id, error_code=error_code, title=title, detail=detail, emoji=emoji
    )


async def send_prearrival_alert(
    alert_sender: AlertSender | None,
    tenant_id: uuid.UUID,
    *,
    error_code: str,
    title: str,
    detail: str,
    emoji: str,
) -> None:
    """Сообщение в канал команды; тракт не настроен — ничего, не ушло — ERROR в логе."""
    if alert_sender is None:
        return
    settings = get_settings()
    correlation_id = structlog.contextvars.get_contextvars().get("correlation_id")
    text = format_alert(
        error_code=error_code,
        title=title,
        detail=detail,
        environment=settings.sentry_environment,
        runbook_url=settings.alert_runbook_url,
        emoji=emoji,
        tenant=str(tenant_id),
        correlation_id=str(correlation_id or NO_CORRELATION_ID),
    )
    try:
        await alert_sender(text)
    except Exception:
        logger.error("prearrival_alert_failed", error_code=error_code, exc_info=True)
