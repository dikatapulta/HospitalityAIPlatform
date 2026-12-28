"""Схемы порядка записки и её исполнения (spec 0117 §4–§5, #1883): вид и способ со снимком
порядка и банкета (`memos.form_ciphertext`), намерения бухгалтерии и чтение хода исполнения.

Части `route:`, `form:` и `execute:` — подписываемое содержимое, части отметки — подтверждаемое
сверх него: их порядок и вид читает и проверка архива без программы
(`staff_portal/memos_archive_verify.py`, формат 10).
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Annotated, Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from hospitality.modules.memos.ack_schemas import ProofRead
from hospitality.modules.memos.banquet_schemas import BanquetRecord
from hospitality.modules.memos.execution_models import ExecutionKind
from hospitality.platform.memo_routes_config import (
    BANQUET_KINDS,
    KINDS_WITH_METHOD,
    ExecutionDocument,
    MemoRouteKind,
    PaymentMethod,
    RouteKey,
)
from hospitality.platform.staff_confirm import (
    ConfirmationMethod,
    ConfirmationSubject,
    content_sha256,
)

DOCUMENT_NUMBER_MAX_CHARS: Final = 40
EXECUTION_REASON_MAX_CHARS: Final = 1000
ROUTE_PREFIX: Final = "route:"
FORM_PREFIX: Final = "form:"
EXECUTE_PREFIX: Final = "execute:"

# Номер — строкой отчёта и ячейкой листа: без переносов.
_Number = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=DOCUMENT_NUMBER_MAX_CHARS,
        pattern=r"^[^\r\n]*$",
    ),
]
_Reason = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=EXECUTION_REASON_MAX_CHARS),
]


class RouteStepRecord(BaseModel):
    """Шаг подписи порядка в снимке: номер строки листа (11, 12, …) и название."""

    model_config = ConfigDict(frozen=True)

    stage: int
    title: str


class ExecutionStepRecord(BaseModel):
    """Шаг исполнения в снимке: ключ, название и документ; людей снимок не хранит — их берёт
    настройка в день отметки (ADR-038)."""

    model_config = ConfigDict(frozen=True)

    key: str
    title: str
    document: ExecutionDocument | None


class MemoForm(BaseModel):
    """Вид порядка, способ оплаты и снимок шагов — шифртекстом в `memos.form_ciphertext`. У
    черновика — вид и способ; шаги, а у банкета и расчёт пишет отправка, и дальше правка настройки
    записку не меняет. Способ — у денежной записки и у снабжения банкета. Записки, отправленные до
    выплат, вида не несут — они денежные."""

    model_config = ConfigDict(frozen=True)

    kind: MemoRouteKind = MemoRouteKind.PAYMENT
    method: PaymentMethod | None = None
    steps: tuple[RouteStepRecord, ...] = ()
    chain: tuple[ExecutionStepRecord, ...] = ()
    banquet: BanquetRecord | None = None

    @model_validator(mode="after")
    def _fields_belong_to_kind(self) -> Self:
        if (self.kind in KINDS_WITH_METHOD) != (self.method is not None):
            raise ValueError("only a payment or a banquet supply form carries a method")
        if self.banquet is not None and self.kind not in BANQUET_KINDS:
            raise ValueError("only a banquet form carries a banquet")
        return self

    @property
    def own_route(self) -> bool:
        """Маршрут — только шаги порядка: ни этапов сотрудников, ни выбора автора."""
        return self.kind is not MemoRouteKind.PAYMENT

    def parts(self) -> list[str]:
        """Части подписываемого содержимого — последними (`codec.content_parts`). Вид порядка
        среди них не назван: его ключ — `memos.template_key` — в содержимом уже есть."""
        banquet = () if self.banquet is None else self.banquet.form_parts()
        return [
            *(f"{ROUTE_PREFIX}{step.stage}:{step.title}" for step in self.steps),
            *([] if self.method is None else [f"{FORM_PREFIX}method:{self.method.value}"]),
            *(f"{FORM_PREFIX}{part}" for part in banquet),
            *(
                f"{EXECUTE_PREFIX}{place}:{step.key}:"
                f"{'' if step.document is None else step.document.value}:{step.title}"
                for place, step in enumerate(self.chain, start=1)
            ),
        ]


class DoneIntent(BaseModel):
    """«Исполнено» на открытом шаге; на шаге с документом номер обязателен."""

    model_config = ConfigDict(frozen=True)
    kind: Literal[ExecutionKind.DONE] = ExecutionKind.DONE
    step_key: RouteKey
    number: _Number | None = None
    reason: None = None


class CorrectIntent(BaseModel):
    """«Исправить номер»: новый номер и причина; прежний остаётся в истории."""

    model_config = ConfigDict(frozen=True)
    kind: Literal[ExecutionKind.CORRECTED] = ExecutionKind.CORRECTED
    step_key: RouteKey
    number: _Number
    reason: _Reason


class ReopenIntent(BaseModel):
    """«Снять отметку», поставленную по ошибке: шаг снова открыт."""

    model_config = ConfigDict(frozen=True)
    kind: Literal[ExecutionKind.REOPENED] = ExecutionKind.REOPENED
    step_key: RouteKey
    number: None = None
    reason: _Reason


class CancelIntent(BaseModel):
    """«Снять с исполнения»: денег по записке не выдадут; необратимо."""

    model_config = ConfigDict(frozen=True)
    kind: Literal[ExecutionKind.CANCELLED] = ExecutionKind.CANCELLED
    step_key: RouteKey
    number: None = None
    reason: _Reason


ExecutionIntent = Annotated[
    DoneIntent | CorrectIntent | ReopenIntent | CancelIntent, Field(discriminator="kind")
]


class ExecutionState(enum.StrEnum):
    OPEN = "open"  # ждёт отметки шага `step_key`
    DONE = "done"  # отмечены все шаги
    CANCELLED = "cancelled"  # снята с исполнения


class ExecutionSummary(BaseModel):
    """Где исполнение согласованной записки — строке реестра: без имён, номеров и причин."""

    state: ExecutionState
    # Открытый шаг и с какого времени он ждёт; исполнена или снята — None.
    step_key: str | None = None
    step_title: str | None = None
    waiting_since: datetime | None = None


class MarkEvent(BaseModel):
    """Снятие с исполнения вместе с мероприятием банкета (spec 0117 §6): подтверждение одно на все
    его записки, и предмет у него — мероприятие. `parts` — закрываемая версия, хэш новых данных или
    причины и по строке на записку; строка снятой — `line` её собственной отметки. Так каждую
    отметку проверяют без соседних записок: `execution_state.row_subject` и проверка архива."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    action: str
    parts: tuple[str, ...]

    def subject(self, tenant_id: uuid.UUID) -> ConfirmationSubject:
        return ConfirmationSubject(
            tenant_id=tenant_id,
            record_id=self.id,
            action=self.action,
            content_sha256=content_sha256(*self.parts),
        )

    @staticmethod
    def line(own: ConfirmationSubject) -> str:
        """Отметка записки в общем подтверждении: `own` — предмет, который был бы у неё одной."""
        return f"{own.record_id}:{own.content_sha256}"


class ExecutionMarkRead(ProofRead):
    """Строка истории исполнения: каждая отметка, исправление и снятие — со своим подтверждением."""

    seq: int
    step_key: str
    kind: ExecutionKind
    number: str | None
    reason: str | None
    user_id: uuid.UUID
    method: ConfirmationMethod
    marked_at: datetime
    signer_name: str
    signer_job_title: str | None


class ExecutionStepRead(BaseModel):
    """Шаг исполнения: действующая отметка с нынешним номером. `executor_ids` — кто на шаге в
    настройке сейчас; в архиве — пусто."""

    key: str
    title: str
    document: ExecutionDocument | None
    done: ExecutionMarkRead | None
    number: str | None
    executor_ids: list[uuid.UUID] = []


class ExecutionRead(ExecutionSummary):
    """Исполнение на карточке и в архиве: шаги по порядку и вся история. `intact` False — в базе
    не хватает отметки или открытый шаг записан не тот, что следует из отметок."""

    steps: list[ExecutionStepRead]
    history: list[ExecutionMarkRead]
    intact: bool


class ExecutionOutcome(ExecutionSummary):
    """Что сделала отметка — кабинету для уведомлений: автор, кому теперь отмечать."""

    number: str
    kind: ExecutionKind
    marked_step_title: str
    author_id: uuid.UUID
    executor_ids: list[uuid.UUID]
