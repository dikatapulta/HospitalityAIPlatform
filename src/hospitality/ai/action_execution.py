"""Исполнение действий хода и реплика гостю (FOUNDATION §7.1, spec 0022, spec 0078 §4).

После гейта P-9: действия исполняются по порядку через реестр
(`execute_calls`); сбой исполнения и инструмент, которого ход не выдавал, —
эскалация к человеку, а не 5xx (`unknown_tool_turn`, spec 0022); реплика
гостю собирается из частей — реплики сопутствующих вызовов абзацами перед
репликой хода (`with_companion_replies`). LLM не зовёт.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

from hospitality.ai.escalation import EscalationContext, EscalationReason
from hospitality.ai.tools import register_complaint, registry, remind_about_request
from hospitality.ai.tools.base import ToolTurnContext
from hospitality.ai.tools.create_service_request import ERR_AI_INVALID_TOOL_CALL
from hospitality.ai.turn_outcome import OrchestratorTurn, PendingAction, TurnKind
from hospitality.ai.unanswered_question import UnansweredSignal, signal_reply
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


# Резервные реплики хода — эта, `orchestrator._DECLINED_TEXT` и
# `unanswered_question._UNANSWERED_TEXT` — на случай, если модель не дала текста
# (обычно даёт — промпт и схема классификатора его требуют). В норме язык реплики задаёт модель по
# языку гостя; у резерва языка нет, поэтому он трёхъязычный — kk, ru, en с новой
# строки, как статические тексты каналов (`guest_turn.UNSUPPORTED_REPLY`, #224).
# Резерв исполненного действия — у модуля инструмента (`DONE_TEXT`): «передаю в
# службу» для создания было бы ложью для отмены (spec 0025).
_ESCALATION_TEXT = (
    "Бір сәт, қонақүй қызметкерін қосамын.\n"
    "Секунду, я подключу сотрудника отеля.\n"
    "One moment — I'll bring in a hotel staff member."
)


@dataclass(frozen=True)
class Companions:
    """Сопутствующие вызовы хода: жалоба (spec 0119 §5), напоминание гостя (spec 0070 §4)
    и сигнал «факта нет» (spec 0036 §6).

    Все — не действия: вынимаются из вызовов хода до выбора действия, у
    действия не выигрывают, а их реплики идут абзацами перед репликой хода
    (`with_companion_replies`). На исходе-эскалации гость получает только её
    текст; жалоба и напоминание к тому моменту уже записаны, строка справочника
    пишется всё равно (`question`).
    """

    signal: UnansweredSignal | None = None
    reminders: remind_about_request.Reminders | None = None
    complaint: register_complaint.RegisteredComplaint | None = None

    @property
    def is_empty(self) -> bool:
        return self.signal is None and self.reminders is None and self.complaint is None

    @property
    def question(self) -> str | None:
        return None if self.signal is None else self.signal.question


_NO_COMPANIONS: Final = Companions()


def with_companion_replies(companions: Companions, reply: str, model_text: str) -> str:
    """Реплики сопутствующих вызовов — абзацами перед репликой хода (spec 0036 §6,
    spec 0070 §4, spec 0119 §5): сочувствие жалобе, напоминание, ответ «факта нет», затем
    реплика хода.

    Своими репликами они реплику хода не заменяют и молча не исчезают: гость
    получает все части через пустую строку. Склейку делает оркестратор, а не
    модель, — поэтому промпт и велит ей не повторять ответ внутри
    `confirmation_question` (spec 0036 §8.2). Одинаковые части не повторяются:
    без аргументов запасные ступени берут один и тот же свободный текст модели,
    и второй раз его показывать незачем.
    """
    parts: list[str] = []
    if companions.complaint is not None:
        parts.append(companions.complaint.reply_to_guest)
    if companions.reminders is not None:
        parts.append(remind_about_request.reply_text(companions.reminders, model_text))
    if companions.signal is not None:
        parts.append(signal_reply(companions.signal, model_text))
    parts.append(reply)
    return "\n\n".join(dict.fromkeys(part for part in parts if part))


async def execute_calls(
    calls: Sequence[PendingAction],
    *,
    context: ToolTurnContext,
    reply_text: str,
    companions: Companions = _NO_COMPANIONS,
    notes: Sequence[str] = (),
) -> OrchestratorTurn:
    """Исполнить действия по порядку; ошибка исполнения — эскалация, не 5xx (ERR-AI-004).

    Пустая реплика модели/классификатора — резерв `DONE_TEXT` самих инструментов
    без повторов (создание и отмена подтверждаются разными словами, spec 0025).
    `created_request_ids` заполняют только создающие инструменты: по ним канал
    пишет привязку `request_origins` — отмена её не создаёт. Сбой одного
    действия пакета (spec 0078 §4) — эскалация хода; заявки, созданные до
    сбоя, остаются у хода, чтобы канал привязал их к диалогу.

    `companions` — сопутствующие вызовы того же хода (`Companions`); на ходе
    подтверждения их не бывает (там `forced_tool` классификатора), поэтому
    умолчание пустое. Их реплики едут абзацами перед репликой хода — кроме
    исхода-эскалации, где гость получает только текст эскалации. Запасной
    ступенью их реплик служит тот же `reply_text`: на снятом гейте он пуст, и
    свободный текст модели («оформить заявку?» о уже созданной заявке) не
    просачивается к гостю и через них — там встают заглушки. `notes` — абзацы
    после реплики хода: отказы `prepare` и итог срочных действий пакета.
    """
    question = companions.question
    created: list[uuid.UUID] = []
    final_texts: list[str] = []
    fallback_texts: list[str] = []
    for call in calls:
        try:
            result = await registry.execute(call.tool_name, call.arguments, context)
        except AppError as error:
            logger.warning("tool_execution_failed", tool=call.tool_name, code=error.code)
            return OrchestratorTurn(
                kind=TurnKind.NEEDS_HUMAN,
                reply_text=_ESCALATION_TEXT,
                created_request_ids=tuple(created),
                escalation=_escalation_context(
                    EscalationReason.TOOL_EXECUTION_FAILED,
                    error.code,
                    call.tool_name,
                    call.arguments,
                ),
                unanswered_question=question,
            )
        logger.info("tool_executed", tool=call.tool_name, request_id=str(result.id))
        if registry.creates_request(call.tool_name):
            created.append(result.id)
        # Реплика инструмента важнее реплики классификатора: цену платной
        # заявки гостю называет только код (spec 0056 Р-7).
        done = registry.done_text(call.tool_name, call.arguments)
        if registry.done_text_is_final(call.tool_name, call.arguments):
            final_texts.append(done)
        else:
            fallback_texts.append(done)
    model_text = "" if final_texts else reply_text
    parts = [reply_text or paragraphs(fallback_texts)] if fallback_texts else []
    return OrchestratorTurn(
        kind=TurnKind.ACTION_DONE,
        reply_text=with_companion_replies(
            companions, paragraphs([*parts, *final_texts, *notes]), model_text
        ),
        created_request_ids=tuple(created),
        unanswered_question=question,
    )


def escalation_turn(
    escalation: EscalationContext, *, question: str | None = None
) -> OrchestratorTurn:
    """Ход, который исполнить не вышло: гостю — текст эскалации, персоналу — контекст."""
    return OrchestratorTurn(
        kind=TurnKind.NEEDS_HUMAN,
        reply_text=_ESCALATION_TEXT,
        escalation=escalation,
        unanswered_question=question,
    )


def unknown_tool_turn(
    tool_name: str, arguments: dict[str, Any], *, question: str | None = None
) -> OrchestratorTurn:
    """Вызов, который ход не выдавал или которого нет в реестре: не исполняем, эскалируем.

    Исключение spec 0036 §6: ход, кончившийся эскалацией, отдаёт гостю только
    текст эскалации — человек уже идёт, «этого нет в справке» перед этим шум.
    Строка справочника (`question`) пишется всё равно.
    """
    logger.warning("unknown_tool_call", tool=tool_name, code=ERR_AI_INVALID_TOOL_CALL)
    return escalation_turn(
        _escalation_context(
            EscalationReason.UNKNOWN_TOOL, ERR_AI_INVALID_TOOL_CALL, tool_name, arguments
        ),
        question=question,
    )


def _escalation_context(
    reason: EscalationReason, error_code: str, tool_name: str, arguments: dict[str, Any]
) -> EscalationContext:
    """Контекст эскалации из несостоявшегося вызова инструмента (spec 0022).

    `summary`/`room_number` — контракт `create_service_request` (единственный
    боевой инструмент Phase 0); у неизвестного инструмента их обычно нет — поля
    останутся None, персонал увидит последнюю реплику гостя (её несёт канал).
    """
    return EscalationContext(
        reason=reason,
        error_code=error_code,
        tool_name=tool_name,
        action_summary=_argument_str(arguments, "summary"),
        room_number=_argument_str(arguments, "room_number"),
    )


def _argument_str(arguments: dict[str, Any], key: str) -> str | None:
    """Непустое строковое значение аргумента инструмента; иначе None."""
    value = str(arguments.get(key) or "").strip()
    return value or None


def paragraphs(parts: Sequence[str]) -> str:
    """Непустые части реплики абзацами, без повторов, по порядку."""
    return "\n\n".join(dict.fromkeys(part for part in parts if part))
