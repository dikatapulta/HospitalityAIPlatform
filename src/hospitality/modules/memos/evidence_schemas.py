"""Доказательства подписей записки для проверки без программы (spec 0088 §4.1, #1240).

Схемы отдельно от `schemas.py` (R-3). Тексты расшифрованы: наружу их отдаёт только
архив месяца хранителю, в лог они не идут.
"""

from __future__ import annotations

import uuid
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict

from hospitality.modules.memos.execution_schemas import MarkEvent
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

    `stage` — этап получателя (у автора — None). `revision` — редакция, части которой
    подтверждены (spec 0095 §5). `parts` — подтверждённое сверх содержимого записки:
    комментарий «на переделку» и отказа. `device` — None у пароля, у ключа чужой учётки и у
    нечитаемого ключа. `event` — у снятия с исполнения вместе с мероприятием банкета (spec 0117
    §6): ключ подписал изменение мероприятия, а эта отметка в нём названа."""

    model_config = ConfigDict(frozen=True)

    user_id: uuid.UUID
    stage: int | None = None
    revision: int = 1
    action: str | None
    parts: tuple[str, ...]
    proof: ConfirmationProof | None
    device: DeviceEvidence | None
    event: MarkEvent | None = None


class RevisionEvidence(BaseModel):
    """Редакция 2… записки (spec 0095 §6): её части (последние две —
    `revision:<k>` и `previous:<хэш k − 1>`) и подтверждение правившего (`memo_revise`)."""

    model_config = ConfigDict(frozen=True)

    number: int
    content: tuple[str, ...]
    user_id: uuid.UUID
    assigned_by_id: uuid.UUID | None
    action: str
    proof: ConfirmationProof
    device: DeviceEvidence | None


class MemoEvidence(BaseModel):
    """Всё, из чего собирается вызов ключа под запиской, и доказательства её листов.

    `content` — строки, которые хэширует `codec.content_hash`, в его порядке (у записки с
    редакциями — редакции 1). `acknowledgements` — лист ознакомления по id (spec 0077 §13.6):
    действие `memo_acknowledge` или пусто — не отметил; этапа и частей сверх содержимого нет.
    `revisions` — редакции 2… по номеру (spec 0095 §6), `approvals` — подтверждения утверждающих,
    подписавших раньше (§5.2 там же): действие `memo_approve_revision` или пусто. `executions` —
    отметки исполнения по порядку
    (spec 0117 §8): действие `memo_done`, `parts` — шаг, вид, номер, причина, место в истории."""

    model_config = ConfigDict(frozen=True)

    tenant_id: uuid.UUID
    memo_id: uuid.UUID
    content: tuple[str, ...]
    signatures: tuple[SignatureEvidence, ...]
    acknowledgements: tuple[SignatureEvidence, ...] = ()
    revisions: tuple[RevisionEvidence, ...] = ()
    approvals: tuple[SignatureEvidence, ...] = ()
    executions: tuple[SignatureEvidence, ...] = ()
