"""Отправка в WhatsApp через Cloud API (spec 0097 §4, ADR-029).

`WhatsAppSender` — узкий порт отправки, как `TelegramSender`: боевая реализация ходит
в Graph API, тесты подставляют запоминающий фейк (канал — не порт ядра, Fake-адаптер
не обязателен, FOUNDATION §8). Порт только шлёт и пробрасывает сбой: сеть — исключением
httpx, ответ-ошибку Meta — `WhatsAppApiError` с кодом Meta, без номера гостя и токена.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Final, Protocol

import httpx

from hospitality.shared.config import Settings

# Окно 24 часа закрыто: свободный текст не принят, нужен шаблон (spec 0097 §2).
META_WINDOW_CLOSED_CODE: Final = 131047
# Ограничения частоты Meta: приложение, номер, пара «номер — получатель», спам-лимит.
# Приходят и с HTTP 4xx, но проходят сами — их повторяют, а не считают отказом.
META_THROTTLING_CODES: Final = frozenset({4, 80007, 130429, 131048, 131056})

# Как у Telegram: ответ гостю не подвешивает вебхук, повтор — этажом выше (дожим).
_SEND_TIMEOUT_SECONDS: Final = 10.0
_TEXT_LIMIT: Final = 4096
_BUTTON_BODY_LIMIT: Final = 1024


class WhatsAppApiError(Exception):
    """Ответ-ошибка Cloud API: HTTP-статус, код и заголовок ошибки Meta."""

    def __init__(self, *, status_code: int, meta_code: int | None, title: str) -> None:
        super().__init__(f"WhatsApp Cloud API {status_code}: {meta_code} {title}")
        self.status_code = status_code
        self.meta_code = meta_code
        self.title = title

    @property
    def window_closed(self) -> bool:
        return self.meta_code == META_WINDOW_CLOSED_CODE

    @property
    def permanent(self) -> bool:
        """Meta отказала по существу (шаблон не одобрен, номер недоступен) — повтор не поможет."""
        return (
            400 <= self.status_code < 500
            and self.status_code != 429
            and self.meta_code not in META_THROTTLING_CODES
        )


class WhatsAppSender(Protocol):
    """Порт отправки; каждый метод возвращает wamid отправленного (или None)."""

    async def send_text(self, to: str, text: str) -> str | None: ...

    async def send_buttons(
        self, to: str, text: str, buttons: Sequence[tuple[str, str]]
    ) -> str | None:
        """Текст с кнопками ответа (до трёх; пара — id и надпись)."""
        ...

    async def send_template(
        self, to: str, name: str, language: str, parameters: Sequence[str]
    ) -> str | None:
        """Одобренный шаблон; `parameters` — значения `{{1}}`, `{{2}}`… тела."""
        ...


class HttpxWhatsAppSender:
    """Боевая отправка: `POST {base}/{version}/{phone_number_id}/messages`.

    `transport` — точка подмены для тестов (httpx.MockTransport).
    """

    def __init__(
        self,
        *,
        access_token: str,
        phone_number_id: str,
        api_base_url: str,
        api_version: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._access_token = access_token
        self._url = f"{api_base_url.rstrip('/')}/{api_version}/{phone_number_id}/messages"
        self._transport = transport

    async def send_text(self, to: str, text: str) -> str | None:
        return await self._post(
            to, {"type": "text", "text": {"body": text[:_TEXT_LIMIT], "preview_url": False}}
        )

    async def send_buttons(
        self, to: str, text: str, buttons: Sequence[tuple[str, str]]
    ) -> str | None:
        interactive = {
            "type": "button",
            "body": {"text": text[:_BUTTON_BODY_LIMIT]},
            "action": {
                "buttons": [
                    {"type": "reply", "reply": {"id": button_id, "title": title}}
                    for button_id, title in buttons
                ]
            },
        }
        return await self._post(to, {"type": "interactive", "interactive": interactive})

    async def send_template(
        self, to: str, name: str, language: str, parameters: Sequence[str]
    ) -> str | None:
        template: dict[str, Any] = {"name": name, "language": {"code": language}}
        if parameters:
            template["components"] = [
                {
                    "type": "body",
                    "parameters": [{"type": "text", "text": value} for value in parameters],
                }
            ]
        return await self._post(to, {"type": "template", "template": template})

    async def _post(self, to: str, message: dict[str, Any]) -> str | None:
        body = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": to}
        async with httpx.AsyncClient(
            timeout=_SEND_TIMEOUT_SECONDS, transport=self._transport
        ) as client:
            response = await client.post(
                self._url,
                json={**body, **message},
                headers={"Authorization": f"Bearer {self._access_token}"},
            )
        payload = _json(response)
        if response.status_code >= 400:
            error = payload.get("error") if isinstance(payload, dict) else None
            error = error if isinstance(error, dict) else {}
            code = error.get("code")
            raise WhatsAppApiError(
                status_code=response.status_code,
                meta_code=code if isinstance(code, int) else None,
                title=str(error.get("message") or response.reason_phrase)[:200],
            )
        messages = payload.get("messages") if isinstance(payload, dict) else None
        first = messages[0] if isinstance(messages, list) and messages else None
        wamid = first.get("id") if isinstance(first, dict) else None
        return str(wamid) if wamid else None


def _json(response: httpx.Response) -> object:
    try:
        return response.json()
    except ValueError:
        return None


def build_whatsapp_sender(settings: Settings) -> WhatsAppSender:
    """Боевой отправитель из настроек окружения; пустые настройки ловит `service`."""
    return HttpxWhatsAppSender(
        access_token=settings.whatsapp_access_token,
        phone_number_id=settings.whatsapp_phone_number_id,
        api_base_url=settings.whatsapp_api_base_url,
        api_version=settings.whatsapp_api_version,
    )
