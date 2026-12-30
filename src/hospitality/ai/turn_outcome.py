"""Исход хода оркестратора — типизированный результат `handle_message` (P-7).

Лист-модуль: части хода (`confirmation_gate`, `confirmation_classifier`,
`action_execution`) берут эти типы отсюда, а не из оркестратора, который сам
импортирует их, — иначе импорт по кругу. Публичный контракт прежний:
`orchestrator.TurnKind`, `orchestrator.PendingAction`,
`orchestrator.OrchestratorTurn` (реэкспорт там; README модуля, «Публичный
API»). LLM не зовёт.
"""

from __future__ import annotations

import enum
import uuid
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any

from hospitality.ai.escalation import EscalationContext


class TurnKind(enum.StrEnum):
    """Исход обработки одного сообщения гостя."""

    REPLY = "reply"  # обычный текстовый ответ
    AWAITING_CONFIRMATION = "awaiting_confirmation"  # предложено действие, ждём «да» гостя
    ACTION_DONE = "action_done"  # инструмент исполнен, заявка создана
    # Гостю нужен человек: не смогли исполнить или модель позвала сотрудника
    # инструментом `escalate_to_staff` (spec 0040).
    NEEDS_HUMAN = "needs_human"


@dataclass(frozen=True)
class PendingAction:
    """Предложенный, но не исполненный вызов инструмента (гейт P-9).

    Хранится вызывающей стороной между ходами; его наличие на следующем ходу —
    сигнал «гость отвечает на подтверждение». На `confirm` исполняются именно
    эти сохранённые `tool_name` + `arguments` — не пересказ модели.

    `more` — остальные действия того же вопроса (spec 0078): гость подтверждает
    их одним ответом, и исполняются все, по порядку `calls()`.

    `complaint_id` — дело о жалобе того же хода (spec 0119 §5): заявка, созданная на «да»,
    ляжет к нему.
    """

    tool_name: str
    arguments: dict[str, Any]
    more: tuple[PendingAction, ...] = ()
    complaint_id: uuid.UUID | None = None

    def calls(self) -> tuple[PendingAction, ...]:
        """Все действия вопроса по порядку предложения, каждое — без `more`."""
        return (replace(self, more=()), *self.more)


@dataclass(frozen=True)
class OrchestratorTurn:
    """Типизированный результат обработки сообщения (P-7).

    Инвариант: `escalation` задан ⟺ `kind is NEEDS_HUMAN` — вызывающая сторона
    (канал) обязана донести факт до персонала (spec 0022), иначе «зову
    сотрудника» — ложь (issue #36).

    `unanswered_question` — вопрос гостя, на который в справочнике отеля не
    нашлось факта (spec 0036 §6). Заполняется на ЛЮБОМ исходе, где модель
    вызвала сигнал, — включая эскалацию: справочник пополняется независимо от
    того, чем кончился ход. Строку пишет канал, буква в букву как `escalation`
    выше: таблица лежит в `channels/common` рядом с `conversation_escalations`
    (P-12, R-10). Машинной проверки этой границы нет — направление
    `ai → channels` контрактом импорт-линтера не закрыто (сиблинги через «:» в
    контракте слоёв `pyproject.toml`); держит канон, а не линтер.
    """

    kind: TurnKind
    reply_text: str
    pending_action: PendingAction | None = None
    # Заявки, созданные этим ходом, по порядку: по каждой канал пишет привязку
    # `request_origins`. Больше одной — пакет (spec 0078) или срочная рядом с
    # ждущими подтверждения; бывают и у `awaiting_confirmation`, и у эскалации.
    created_request_ids: tuple[uuid.UUID, ...] = ()
    escalation: EscalationContext | None = None
    unanswered_question: str | None = None
    # Дело о жалобе, к которому относится ход (spec 0119 §5): записано на нём или на ходе,
    # чьё предложение гость подтвердил. Канал кладёт к делу ждущие фото гостя.
    complaint_id: uuid.UUID | None = None
    # Сумма `cost_usd` вызовов шлюза за ход — каналу для денежной ступени
    # лимита чата (spec 0023 §5, issue #404): журнал шлюза диалога не знает.
    llm_cost_usd: Decimal = Decimal(0)

    @property
    def created_request_id(self) -> uuid.UUID | None:
        """Первая заявка хода — подсказке веб-гостю «где ждать итог» хватает одной (#223)."""
        return self.created_request_ids[0] if self.created_request_ids else None
