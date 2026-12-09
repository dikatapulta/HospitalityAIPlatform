"""Схемы чтения подтверждений: общее у строки листа подписей, выгрузки архива и строки
листа ознакомления (spec 0077 §4, §13.5). Отдельно от `schemas.py` (R-3)."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel

from hospitality.platform.staff_confirm import ConfirmationMethod, ProofStatus


class ProofRead(BaseModel):
    """Что показ обязан сказать о подтверждении (§4) — у подписи листа и у выгрузки архива."""

    # Сходится ли доказательство с нынешним содержимым; None — подтверждения ещё нет.
    proof_status: ProofStatus | None
    # Паролем: когда этот пароль задан по ссылке нового пароля (§4).
    password_reset_at: datetime | None = None
    # Ключом: ключ потом погашен новым паролем по ссылке — когда.
    key_reset_revoked_at: datetime | None = None
    # Ключом: последний сброс пароля по ссылке до привязки ключа.
    key_bound_after_reset_at: datetime | None = None


class AcknowledgementRead(ProofRead):
    """Строка листа ознакомления (§13.5): кому направлена и отметка «Ознакомлен(а)».

    `acknowledged_at` None — не отметил; `opened_at` — первое открытие записки (журнал
    просмотров): «открыл, не отметил» против «не открывал». `signer_name`,
    `signer_job_title` — имя и должность на момент отметки (§5.1), у не отметившего — None,
    показ берёт нынешнее имя."""

    user_id: uuid.UUID
    acknowledged_at: datetime | None
    method: ConfirmationMethod | None
    opened_at: datetime | None = None
    signer_name: str | None = None
    signer_job_title: str | None = None
