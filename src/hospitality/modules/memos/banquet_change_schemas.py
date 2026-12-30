"""Схемы изменения и отмены мероприятия и графика банкетов (spec 0117 §6, #1902).

Сумм в графике нет ни в одном поле: строку показывают службам, которым к запискам и к карточке
мероприятия доступа нет.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from hospitality.modules.memos.ack_schemas import ProofRead
from hospitality.modules.memos.banquet_models import BanquetChangeKind
from hospitality.modules.memos.banquet_schemas import BanquetEvent, BanquetInput, BanquetPlace
from hospitality.platform.staff_confirm import ConfirmationMethod

BANQUET_REASON_MAX_CHARS = 1000


class ChangeBanquetIntent(BaseModel):
    """«Изменить мероприятие»: новые данные целиком, как в форме «Новый банкет»."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["change"] = "change"
    event: BanquetInput


class CancelBanquetIntent(BaseModel):
    """«Отменить мероприятие»: причина — на карточках закрытых записок."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["cancel"] = "cancel"
    reason: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=BANQUET_REASON_MAX_CHARS),
    ]


BanquetIntent = Annotated[ChangeBanquetIntent | CancelBanquetIntent, Field(discriminator="kind")]


class ClosedMemo(BaseModel):
    """Отправленная записка, которую закрыли вместе с мероприятием, — кабинету для уведомлений.
    `taken_off` — была согласована и снята с исполнения, иначе отозвана; `user_ids` — до кого она
    дошла: подписанты, бухгалтерия открытого шага и отметившие прежние; автора среди них нет."""

    memo_id: uuid.UUID
    number: str
    taken_off: bool
    user_ids: list[uuid.UUID]


class BanquetOutcome(BaseModel):
    """Что сделало действие: закрытые записки и три новых черновика в порядке отправки (у отмены —
    пусто)."""

    kind: BanquetChangeKind
    closed: list[ClosedMemo]
    memo_ids: list[uuid.UUID]


class BanquetClosed(ProofRead):
    """Мероприятие записки изменили или отменили, и записка больше не действует, — всем, кто её
    видит. `reason` — у отмены; `replacement` — записка, занявшая место этой, только автору:
    остальные увидят её, когда она до них дойдёт."""

    kind: BanquetChangeKind
    changed_at: datetime
    signer_name: str
    signer_job_title: str | None
    method: ConfirmationMethod
    reason: str | None = None
    replacement: BanquetPlace | None = None


class CalendarBanquet(BaseModel):
    """Строка графика: мероприятие без сумм. `pending` — ещё на согласовании: строка есть, только
    когда отель попросил такие показывать. `memo_id` — записка мероприятия, только у его автора
    (#1927): из строки он открывает её, чтобы изменить или отменить; остальным записки не ведут."""

    event: BanquetEvent
    pending: bool
    memo_id: uuid.UUID | None = None
