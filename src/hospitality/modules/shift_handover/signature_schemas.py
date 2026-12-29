"""Схемы подписей смены на границе модуля (R-6; spec 0103 §6, #1564): состав смены, подпись,
«Ждут моей подписи» и строка списка подписантов."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Final

from pydantic import BaseModel, ConfigDict

from hospitality.modules.shift_handover.models import HandoverStatus
from hospitality.modules.shift_handover.signature_models import SignatureMethod, SignatureSide

MAX_REMARK_CHARS: Final = 300


class Roster(BaseModel):
    """Состав смены по строкам бланка: id сдающих и принимающих; None — строка пуста."""

    model_config = ConfigDict(frozen=True)

    out: tuple[uuid.UUID | None, ...]
    into: tuple[uuid.UUID | None, ...]

    def side_of(self, user_id: uuid.UUID) -> SignatureSide | None:
        if user_id in self.out:
            return SignatureSide.OUT
        if user_id in self.into:
            return SignatureSide.IN
        return None


class SignatureRead(BaseModel):
    """Подпись редакции: снимок имени и должности на момент подписи."""

    model_config = ConfigDict(frozen=True)

    side: SignatureSide
    user_id: uuid.UUID
    name: str
    job_title: str | None
    method: SignatureMethod
    remark: str | None
    signed_at: datetime


class SignerOption(BaseModel):
    """Кого можно поставить в состав смены: служба ресепшена любого уровня и менеджер."""

    model_config = ConfigDict(frozen=True)

    user_id: uuid.UUID
    name: str
    job_title: str | None


class AwaitingSignature(BaseModel):
    """Строка «Ждут моей подписи»: передача, редакция под подпись и сторона подписанта.
    `status` `closed` — смену уже закрыли другие, поздняя подпись ложится к той же редакции."""

    model_config = ConfigDict(frozen=True)

    handover_id: uuid.UUID
    shift_date: date
    shift_key: str
    shift_label: str
    status: HandoverStatus
    revision: int
    code: str
    side: SignatureSide
