"""Доказательства подписей записки для проверки без программы (spec 0088 §4.1, #1240).

Схемы отдельно от `schemas.py` (R-3). Тексты расшифрованы: наружу их отдаёт только
архив месяца хранителю, в лог они не идут.
"""

from __future__ import annotations

import uuid
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict

from hospitality.platform.staff_confirm import ConfirmationProof


class DeviceEvidence(BaseModel):
    """Ключ устройства, которым подтверждено, и запись о его привязке."""

    model_config = ConfigDict(frozen=True)

    public_key: str  # SubjectPublicKeyInfo, DER, base64url
    algorithm: int  # COSE
    label: str
    bound_at: AwareDatetime
    # Пароль кабинета в запомненном входе — другого способа привязки нет (ADR-008 §8).
    bound_with: Literal["password"] = "password"
    # Последний сброс пароля по ссылке до привязки ключа (spec 0077 §4).
    bound_after_reset_at: AwareDatetime | None
    revoked_at: AwareDatetime | None
    revoked_reason: str | None


class SignatureEvidence(BaseModel):
    """Строка листа: что подтверждено и чем; не ответивший — без действия и доказательства.

    `stage` — этап получателя (у автора — None). `parts` — подтверждённое сверх содержимого
    записки: комментарий «на переделку» и отказа. `device` — None у пароля, у ключа чужой
    учётки и у нечитаемого ключа."""

    model_config = ConfigDict(frozen=True)

    user_id: uuid.UUID
    stage: int | None = None
    action: str | None
    parts: tuple[str, ...]
    proof: ConfirmationProof | None
    device: DeviceEvidence | None


class MemoEvidence(BaseModel):
    """Всё, из чего собирается вызов ключа под запиской, и доказательства её листов.

    `content` — строки, которые хэширует `codec.content_hash`, в его порядке.
    `acknowledgements` — лист ознакомления по id (spec 0077 §13.6): действие
    `memo_acknowledge` или пусто — не отметил; этапа и частей сверх содержимого нет."""

    model_config = ConfigDict(frozen=True)

    tenant_id: uuid.UUID
    memo_id: uuid.UUID
    content: tuple[str, ...]
    signatures: tuple[SignatureEvidence, ...]
    acknowledgements: tuple[SignatureEvidence, ...] = ()
