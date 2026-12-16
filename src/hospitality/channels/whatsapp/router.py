"""HTTP-вебхук канала WhatsApp (spec 0097 §3.1, §8.4 подписи вебхуков, §11).

- Выключатель `ENABLE_WHATSAPP` снят — обе операции 404 раньше всех проверок.
- `GET` — подтверждение адреса: `hub.verify_token` сверяется с `WHATSAPP_VERIFY_TOKEN`
  постоянным временем, ответ — сам `hub.challenge` текстом.
- `POST` — подпись `X-Hub-Signature-256` (HMAC-SHA256 сырого тела ключом
  `WHATSAPP_APP_SECRET`) сверяется ДО разбора тела: чужой запрос получает 403, а не
  422 с формой полезной нагрузки. Пустой секрет или маркер отвергает всё (fail-closed).

Тенант ставит обработчик (`service.process_webhook`), а не middleware сервисного токена.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import ValidationError

from hospitality.ai.gateway.api import LlmProvider
from hospitality.channels.whatsapp.client import WhatsAppSender, build_whatsapp_sender
from hospitality.channels.whatsapp.schemas import WhatsAppWebhook, WhatsAppWebhookAck
from hospitality.channels.whatsapp.service import process_webhook
from hospitality.shared.config import get_settings
from hospitality.shared.errors import AppError, ErrorResponse
from hospitality.shared.logging import get_logger
from hospitality.shared.middleware import get_correlation_id

logger = get_logger(module=__name__)

ERR_WHATSAPP_BAD_SIGNATURE: Final = "ERR-WHATSAPP-001"

_SIGNATURE_HEADER: Final = "X-Hub-Signature-256"
_SIGNATURE_PREFIX: Final = "sha256="
_REJECTED: Final[dict[int | str, dict[str, Any]]] = {
    403: {"model": ErrorResponse, "description": "Подпись или маркер (ERR-WHATSAPP-001)"}
}


def require_whatsapp_enabled() -> None:
    """Канал выключен — маршрута как будто нет (spec 0097 §5)."""
    if not get_settings().enable_whatsapp:
        raise HTTPException(status_code=404)


def _reject(reason: str, message: str) -> AppError:
    logger.warning("whatsapp_webhook_rejected", reason=reason)
    return AppError(code=ERR_WHATSAPP_BAD_SIGNATURE, message=message, status_code=403)


def verify_signature(body: bytes, signature: str | None) -> None:
    """Подпись тела ключом приложения Meta; неверная, пустая или нет секрета — 403."""
    app_secret = get_settings().whatsapp_app_secret
    if not app_secret or not signature or not signature.startswith(_SIGNATURE_PREFIX):
        raise _reject("signature", "Invalid WhatsApp webhook signature")
    expected = hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
    provided = signature.removeprefix(_SIGNATURE_PREFIX).strip().lower()
    if not secrets.compare_digest(expected.encode(), provided.encode()):
        raise _reject("signature", "Invalid WhatsApp webhook signature")


def get_whatsapp_sender() -> WhatsAppSender:
    """Отправитель по умолчанию (тесты переопределяют через dependency_overrides)."""
    return build_whatsapp_sender(get_settings())


def get_whatsapp_orchestrator_provider() -> LlmProvider | None:
    """Провайдер хода гостя: None — боевой; тесты подставляют scripted-фейк."""
    return None


router = APIRouter(
    prefix="/channels/whatsapp",
    tags=["whatsapp"],
    dependencies=[Depends(require_whatsapp_enabled)],
)


@router.get(
    "/webhook",
    response_class=PlainTextResponse,
    summary="Подтверждение адреса вебхука WhatsApp",
    responses=_REJECTED,
)
async def whatsapp_verify(
    mode: Annotated[str | None, Query(alias="hub.mode")] = None,
    verify_token: Annotated[str | None, Query(alias="hub.verify_token")] = None,
    challenge: Annotated[str | None, Query(alias="hub.challenge", max_length=256)] = None,
) -> PlainTextResponse:
    configured = get_settings().whatsapp_verify_token
    if (
        not configured
        or mode != "subscribe"
        or verify_token is None
        or challenge is None
        or not secrets.compare_digest(verify_token.encode(), configured.encode())
    ):
        raise _reject("verify_token", "Invalid WhatsApp verify token")
    logger.info("whatsapp_webhook_verified")
    return PlainTextResponse(challenge)


@router.post("/webhook", summary="Приём вебхука WhatsApp Cloud API", responses=_REJECTED)
async def whatsapp_webhook(
    request: Request,
    sender: Annotated[WhatsAppSender, Depends(get_whatsapp_sender)],
    provider: Annotated[LlmProvider | None, Depends(get_whatsapp_orchestrator_provider)],
    signature: Annotated[str | None, Header(alias=_SIGNATURE_HEADER)] = None,
) -> WhatsAppWebhookAck:
    body = await request.body()
    verify_signature(body, signature)
    try:
        payload = WhatsAppWebhook.model_validate_json(body)
    except ValidationError:
        # Подписано Meta, но не разобрано — повтор не поможет; 200, след в журнале.
        logger.warning("whatsapp_webhook_rejected", reason="malformed")
        return WhatsAppWebhookAck()
    await process_webhook(
        payload,
        sender=sender,
        provider=provider,
        correlation_id=get_correlation_id(request) or "",
    )
    return WhatsAppWebhookAck()
