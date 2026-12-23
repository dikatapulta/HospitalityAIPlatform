"""Pydantic-схемы границ модуля prearrival (spec 0101 §4, R-6).

ORM-объекты наружу не выходят; `tenant_id` задаёт контекст (P-4). Токен ссылки заезда
в открытом виде — только во входе гостя (`ArrivalLinkEntry`) и в итоге выпуска.
"""

from __future__ import annotations

import enum
from datetime import date

from pydantic import BaseModel, Field

from hospitality.modules.guests.api import GuestIdentityKind, GuestSessionGrant


class ArrivalEntryOutcome(enum.StrEnum):
    """Исход входа по ссылке заезда — опора ответа гостю (#1552) и метрики."""

    OK = "ok"
    # До дня заезда: страница «ждём вас {дата}» — ни сессии, ни модели (§4 п. 1).
    TOO_EARLY = "too_early"
    # Проживания брони ещё нет: «Чат откроется через несколько минут после заселения…».
    NOT_IN_HOUSE = "not_in_house"
    WRONG_ROOM = "wrong_room"
    # Ссылка заперта неверными номерами или комната под лимитом попыток.
    LOCKED = "locked"
    # Ссылки нет, погашена, приглашение погасло, проживание брони закрылось.
    EXPIRED = "expired"


class ArrivalLinkEntry(BaseModel):
    """Вход гостя: токен из ссылки и номер комнаты; поля сессии — как у `GuestSessionBind`."""

    # token_urlsafe(32) — 43 символа; потолок с запасом, длиннее — не наш токен.
    token: str = Field(min_length=1, max_length=128)
    room_number: str = Field(min_length=1, max_length=20)
    identity_kind: GuestIdentityKind = GuestIdentityKind.WEB
    identity_external_id: str = Field(min_length=1, max_length=128)
    consent_version: str = Field(min_length=1, max_length=16)
    current_session_token: str | None = None


class ArrivalLinkEntryResult(BaseModel):
    """Итог входа: сессия — только у `ok`; дата заезда — для страницы «ждём вас»."""

    outcome: ArrivalEntryOutcome
    arrival_date: date | None = None
    grant: GuestSessionGrant | None = None
