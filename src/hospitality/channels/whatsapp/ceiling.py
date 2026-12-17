"""Потолки исходящих WhatsApp: дневной на отель и ответ ЧП одному чату (spec 0102 §4.6).

Сообщения Meta платные (spec 0102 §2): сверх бесплатной тысячи в месяц платит отель, а без
способа оплаты Meta перестаёт отправлять — и настоящие гости остаются без ответов. Канал
отвечает и тем, кого ещё не знает (экран согласия, ЧП до согласия, непривязанный гость),
поэтому исходящим нужен потолок, который не зависит от того, кто пишет:

- **дневной потолок отеля** `WHATSAPP_DAILY_OUTBOUND_LIMIT` — ответы (`outbound.py`) и
  уведомления (`push.py`) за UTC-сутки. Сверх него сообщение не уходит, WARNING
  `ERR-WHATSAPP-007`; текст ЧП (`essential`) уходит и сверх — он единственная помощь гостю,
  которого канал ещё не знает, а его частоту держит ступень ниже. Первый отказ суток —
  событие `whatsapp_outbound.ceiling_reached`, его подписчик в воркере шлёт алерт в канал
  команды (пара `TELEGRAM_ALERT_*` есть только у воркера — канон
  `platform/superadmin_alerts.py`). Дожим (`redelivery.py`) потолок не
  тратит: он повторяет уже учтённый ответ. 0 — потолок выключен (страховочный люк, как у
  лимитов spec 0023);
- **ответ ЧП одному чату** — один на окно `EMERGENCY_REPLY_INTERVAL_SECONDS`: ЧП-маркер до
  согласия и у непривязанного перехватывается раньше лимита чата (spec 0034 §4), и без этой
  ступени каждый «пожар!» с любого номера — платное сообщение. Повтор внутри окна остаётся
  без ответа: текст ЧП у гостя уже есть.

Redis недоступен — fail-open, как у всех лимитов (`shared/ratelimit.py`).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import ClassVar, Final

from hospitality.shared.alerting import AlertSender, format_alert
from hospitality.shared.config import get_settings
from hospitality.shared.db import session_scope
from hospitality.shared.events import DomainEvent, publish
from hospitality.shared.logging import get_logger
from hospitality.shared.ratelimit import consume_rate_limit
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

# Код каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_WHATSAPP_OUTBOUND_CEILING: Final = "ERR-WHATSAPP-007"

# Окно дневного потолка: бакеты fixed-window при 86400 выровнены по UTC-суткам — те же
# сутки, что у лимитов чата (`channels/common/chat_limits.py`).
_DAY_SECONDS: Final = 86_400
_CEILING_SCOPE: Final = "whatsapp_outbound_daily"

EMERGENCY_REPLY_INTERVAL_SECONDS: Final = 300
_EMERGENCY_SCOPE: Final = "whatsapp_emergency_reply"


class WhatsAppOutboundCeilingReached(DomainEvent):
    """Дневной потолок исходящих отеля выбран: первый отказ UTC-суток — повод для алерта."""

    event_name: ClassVar[str] = "whatsapp_outbound.ceiling_reached"

    limit: int


async def within_daily_ceiling(chat_id: str, *, essential: bool = False) -> bool:
    """Учесть исходящее в потолке отеля; False — не отправлять (внутри `tenant_context`).

    `essential` — текст ЧП: учитывается и уходит и сверх потолка (`sent=True` в логе).
    """
    limit = get_settings().whatsapp_daily_outbound_limit
    if limit <= 0:
        return True
    decision = await consume_rate_limit(
        _CEILING_SCOPE, str(current_tenant_id()), limit=limit, window_seconds=_DAY_SECONDS
    )
    if decision.allowed:
        return True
    logger.warning(
        "whatsapp_outbound_ceiling_reached",
        error_code=ERR_WHATSAPP_OUTBOUND_CEILING,
        chat_id=chat_id,
        count=decision.count,
        limit=limit,
        sent=essential,
    )
    if decision.first_rejection:
        await _publish_ceiling_reached(limit)
    return essential


async def _publish_ceiling_reached(limit: int) -> None:
    try:
        async with session_scope() as session:
            await publish(session, WhatsAppOutboundCeilingReached(limit=limit))
    except Exception:  # отказ уже случился; без события молчит только алерт
        logger.error(
            "whatsapp_ceiling_alert_not_queued",
            error_code=ERR_WHATSAPP_OUTBOUND_CEILING,
            limit=limit,
            exc_info=True,
        )


async def emergency_reply_allowed(chat_id: str) -> bool:
    """Ответ ЧП этому чату: первый в окне — да, повтор — нет (внутри `tenant_context`)."""
    decision = await consume_rate_limit(
        _EMERGENCY_SCOPE,
        f"{current_tenant_id()}:{chat_id}",
        limit=1,
        window_seconds=EMERGENCY_REPLY_INTERVAL_SECONDS,
    )
    if not decision.allowed:
        logger.info("whatsapp_emergency_reply_throttled", chat_id=chat_id)
    return decision.allowed


def ceiling_alert_text(limit: int, *, tenant: str, environment: str, runbook_url: str) -> str:
    return format_alert(
        error_code=ERR_WHATSAPP_OUTBOUND_CEILING,
        title="WhatsApp: дневной потолок исходящих выбран",
        detail=(
            f"за UTC-сутки ушло {limit} сообщений (WHATSAPP_DAILY_OUTBOUND_LIMIT) — ответы и "
            "уведомления гостям в WhatsApp не уходят до 00:00 UTC; веб-чат и Telegram работают"
        ),
        environment=environment,
        runbook_url=runbook_url,
        tenant=tenant,
    )


def build_ceiling_alert_handler(
    alert_sender: AlertSender | None,
) -> Callable[[WhatsAppOutboundCeilingReached], Awaitable[None]]:
    """Подписчик для `register_subscribers` воркера; отправитель — инъекцией."""

    async def alert_whatsapp_ceiling_reached(event: WhatsAppOutboundCeilingReached) -> None:
        if alert_sender is None:
            logger.warning(
                "whatsapp_ceiling_alert_skipped",
                reason="TELEGRAM_ALERT_BOT_TOKEN/TELEGRAM_ALERT_CHAT_ID не заданы",
                limit=event.limit,
            )
            return
        settings = get_settings()
        await alert_sender(
            ceiling_alert_text(
                event.limit,
                tenant=str(current_tenant_id()),
                environment=settings.sentry_environment,
                runbook_url=settings.alert_runbook_url.rsplit("/", 1)[0] + "/errors.md",
            )
        )
        logger.info("whatsapp_ceiling_alert_sent", limit=event.limit)

    return alert_whatsapp_ceiling_reached
