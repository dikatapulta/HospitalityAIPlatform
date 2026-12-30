"""Ответ модели на обычный ход → итог через гейт P-9 (spec 0017.1, 0040, 0078 §3).

`turn_from_response` разбирает вызовы инструментов хода по старшинству:
сопутствующие — напоминание гостя, жалоба и сигнал «факта нет» — вынимаются до
выбора действия; `escalate_to_staff` выигрывает у любого вызова, кроме жалобы: там
человека зовёт карточка дела (spec 0119 §5); инструмент, которого
ход не выдавал, — эскалация (sec#32); каждое различное действие проходит
`prepare` инструмента и встаёт к гейту. Гейт структурный, а не текст промпта:
класс `auto` и снятый гейт (ADR-018) исполняются сразу, `confirm_guest` на
первом предложении — никогда, он ждёт «да» гостя. Модель здесь зовётся только
классификатором (`confirmation_classifier`), когда гость уже ответил на этот
же вопрос (#858).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any

from hospitality.ai import repeated_confirmation
from hospitality.ai.action_execution import (
    Companions,
    escalation_turn,
    execute_calls,
    paragraphs,
    unknown_tool_turn,
    with_companion_replies,
)
from hospitality.ai.confirmation_classifier import ConfirmationDecision, classify_confirmation
from hospitality.ai.gateway.api import Deadline, LlmMessage, LlmProvider, LlmResponse, ToolCall
from hospitality.ai.tools import (
    escalate_to_staff,
    register_complaint,
    registry,
    remind_about_request,
)
from hospitality.ai.tools.base import ConfirmationClass, ToolTurnContext
from hospitality.ai.turn_outcome import OrchestratorTurn, PendingAction, TurnKind
from hospitality.ai.unanswered_question import take_unanswered_signal
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_confirmation_gate_waived

logger = get_logger(module=__name__)


@dataclass(frozen=True)
class _Proposal:
    """Действие хода после `prepare`, до гейта P-9 (spec 0078 §3)."""

    call: PendingAction
    question: str | None  # вопрос от `prepare` (квота) важнее аргумента модели
    waived: bool  # гейт снят самим сообщением гостя (ADR-018)
    gated: bool  # ждёт «да» гостя: `confirm_guest` и гейт не снят


async def turn_from_response(
    response: LlmResponse,
    context: ToolTurnContext,
    *,
    offered: frozenset[str],
    message: str,
    history: list[LlmMessage] | None,
    provider: LlmProvider | None,
    deadline: Deadline | None,
    classified: bool = False,
) -> OrchestratorTurn:
    """Ответ модели на обычный ход → итог: реплика, эскалация, гейт P-9 или исполнение.

    `offered` — имена инструментов, выданных модели на этом ходу. Исполняется
    только их вызов (sec#32): провайдер имя по списку `tools` не сверяет, и
    выключенное флагом создание заявки модель может позвать по памяти промпта.
    Вызов вне списка — путь `unknown_tool`, как у имени вне реестра.
    `classified` — классификатор уже вынес вердикт на эту реплику гостя (ход
    подтверждения с `other`): повтор вопроса (#858) её второй раз не судит (#861).
    """
    foreign = [call for call in response.tool_calls if call.name not in offered]
    # Сопутствующие вызовы — напоминание гостя (spec 0070 §4), жалоба (spec 0119
    # §5) и сигнал «факта нет» (spec 0036 §6) — вынимаются из списка ДО выбора
    # действия и независимо от позиции: они никогда не выигрывают у действия.
    # Напоминание и дело записываются здесь же — на любом исходе хода.
    reminders, tool_calls = await remind_about_request.take_reminders(
        [call for call in response.tool_calls if call.name in offered], context
    )
    complaint, tool_calls = await register_complaint.take_complaint(tool_calls, context)
    signal, tool_calls = take_unanswered_signal(tool_calls)
    companions = Companions(signal=signal, reminders=reminders, complaint=complaint)
    turn = await _turn_of_actions(
        tool_calls,
        foreign,
        companions,
        response=response,
        context=context,
        message=message,
        history=history,
        provider=provider,
        deadline=deadline,
        classified=classified,
    )
    if complaint is None:
        return turn
    if complaint.escalation is not None:
        # Дело не записалось: «передал жалобу» было бы неправдой — зовём человека (spec 0022).
        # Срочное этого хода уже создано; вопрос об остальном не задаём: просьбы дойдут до
        # человека дословной репликой гостя.
        return replace(
            escalation_turn(complaint.escalation, question=companions.question),
            created_request_ids=turn.created_request_ids,
            llm_cost_usd=turn.llm_cost_usd,
        )
    # Починка, о которой жалоба, — к делу: заявка этого хода, напомненная им или та, что
    # гость подтвердит следующим сообщением (`PendingAction.complaint_id`).
    reminded = reminders.request_ids if reminders is not None else ()
    await register_complaint.link_requests(
        complaint.complaint_id, [*reminded, *turn.created_request_ids]
    )
    pending = turn.pending_action
    return replace(
        turn,
        complaint_id=complaint.complaint_id,
        pending_action=(
            None if pending is None else replace(pending, complaint_id=complaint.complaint_id)
        ),
    )


async def _turn_of_actions(
    tool_calls: list[ToolCall],
    foreign: Sequence[ToolCall],
    companions: Companions,
    *,
    response: LlmResponse,
    context: ToolTurnContext,
    message: str,
    history: list[LlmMessage] | None,
    provider: LlmProvider | None,
    deadline: Deadline | None,
    classified: bool,
) -> OrchestratorTurn:
    """Ход без сопутствующих вызовов: реплика, эскалация или действия у гейта P-9."""
    question = companions.question
    if not tool_calls and not foreign:
        if not companions.is_empty:
            # Ход остаётся REPLY: ничего не исполнено, подтверждать нечего.
            # Реплика — из аргументов сопутствующих вызовов, а не из свободного
            # текста модели (приоритет — `with_companion_replies`).
            return OrchestratorTurn(
                kind=TurnKind.REPLY,
                reply_text=with_companion_replies(companions, "", response.text),
                unanswered_question=question,
            )
        # Нет вызова инструмента: обычный ответ.
        return OrchestratorTurn(kind=TurnKind.REPLY, reply_text=response.text)

    # Позвать сотрудника — выигрывает у любого другого вызова хода (spec 0040):
    # потерянная рядом просьба дойдёт до человека в его карточке дословной
    # репликой, а потерянная эскалация — это обещание без эффекта (#101).
    # Сигнал рядом — исключение spec 0036 §6: гостю только реплика эскалации
    # (человек уже идёт), строка справочника пишется всё равно.
    staff_call = next((call for call in tool_calls if call.name == escalate_to_staff.NAME), None)
    if staff_call is not None:
        superseded = [
            call.name for call in [*tool_calls, *foreign] if call.name != escalate_to_staff.NAME
        ]
        if superseded:
            # След отброшенных действий (spec 0078 §3): иначе по логам не
            # отличить «модель не предложила» от «оркестратор выбросил».
            logger.info("actions_superseded_by_escalation", tools=superseded)
        logger.info("staff_escalation_requested", tool_calls=len(response.tool_calls))
        return OrchestratorTurn(
            kind=TurnKind.NEEDS_HUMAN,
            reply_text=escalate_to_staff.reply_text(staff_call.arguments, response.text),
            escalation=escalate_to_staff.escalation_context(
                staff_call.arguments, verified_room_number=context.verified_room_number
            ),
            unanswered_question=question,
        )

    # Невыданный инструмент — ничего из хода не исполняем, эскалируем (sec#32).
    # У отеля без службы эскалаций канал заменит обещание на «позвоните на
    # ресепшен» (spec 0051), и заявки, которую никто не увидит, не будет.
    if foreign:
        return unknown_tool_turn(foreign[0].name, foreign[0].arguments, question=question)

    # Каждое действие хода — своё (spec 0078): «убери номер и принеси
    # полотенца» — два вызова, и ни один не отбрасывается молча.
    actions = _distinct_actions(tool_calls)
    if len(actions) > 1:
        logger.info("actions_proposed", count=len(actions), tools=[call.name for call in actions])
    for call in actions:
        try:
            registry.confirmation_class(call.name)
        except AppError:
            # Выданное ходу имя без модуля в реестре — та же эскалация.
            return unknown_tool_turn(call.name, call.arguments, question=question)

    # Инструмент правит вызов до гейта (spec 0056 §4): квота бесплатного
    # меняет службу, штуки и вопрос, а исчерпанная без платного — отказ без
    # гейта. Дальше ход работает с ЕГО аргументами, не с модельными. Отказ
    # одного действия — его реплика в ответ, остальные идут дальше.
    proposals: list[_Proposal] = []
    refusals: list[str] = []
    for call in actions:
        prepared = await registry.prepare(call.name, call.arguments, context)
        if prepared.refusal is not None:
            logger.info("tool_call_refused_before_gate", tool=call.name)
            refusals.append(prepared.refusal)
        else:
            proposals.append(_proposal(call.name, prepared.arguments, prepared.question))
    if not proposals:
        return OrchestratorTurn(
            kind=TurnKind.REPLY,
            reply_text=with_companion_replies(companions, paragraphs(refusals), response.text),
            unanswered_question=question,
        )
    return await _gate(
        proposals,
        refusals,
        response=response,
        context=context,
        companions=companions,
        message=message,
        history=history,
        provider=provider,
        deadline=deadline,
        classified=classified,
    )


def _proposal(tool_name: str, arguments: dict[str, Any], question: str | None) -> _Proposal:
    """Действие после `prepare` → место у гейта P-9.

    Гейт может быть уже удовлетворён самим сообщением гостя — срочная заявка
    исполняется без вопроса «оформить?» (ADR-018, spec 0034 §5). Снятие
    считается ТОЛЬКО для объявленного класса `confirm_guest`: это граница
    ADR-018, и она обязана стоять в коде, а не в намерении автора инструмента.
    У `confirm_staff` (NG-4) снимать нечего и никогда; у `auto` снятие ничего не
    ускорило бы, но отбросило бы свободный текст модели — а для `auto` он и есть
    весь ответ гостю (ревью PR #291).
    """
    declared_class = registry.confirmation_class(tool_name)
    confirm_guest = declared_class is ConfirmationClass.CONFIRM_GUEST
    waived = confirm_guest and registry.confirmation_waived(tool_name, arguments)
    return _Proposal(
        call=PendingAction(tool_name=tool_name, arguments=arguments),
        question=question,
        waived=waived,
        gated=confirm_guest and not waived,
    )


async def _gate(
    proposals: Sequence[_Proposal],
    refusals: Sequence[str],
    *,
    response: LlmResponse,
    context: ToolTurnContext,
    companions: Companions,
    message: str,
    history: list[LlmMessage] | None,
    provider: LlmProvider | None,
    deadline: Deadline | None,
    classified: bool,
) -> OrchestratorTurn:
    """Гейт P-9 над действиями хода: исполнить сразу или спросить гостя (spec 0078 §3).

    Класс auto и снятый гейт исполняются сразу. На снятом гейте свободный текст
    модели гостю не показывается: промпт требует от неё на этом ходу
    вопроса-подтверждения, а вопрос «оформить заявку?» о УЖЕ созданной заявке
    был бы ложью. Реплику в таком случае даёт сам инструмент (spec 0034 §5).
    Остальные ждут «да» гостя одним пакетом: вопросы — строками одной реплики.
    """
    question = companions.question
    immediate = [proposal for proposal in proposals if not proposal.gated]
    gated = [proposal for proposal in proposals if proposal.gated]
    for proposal in immediate:
        if proposal.waived:
            logger.info("confirmation_gate_waived", tool=proposal.call.tool_name)
            record_confirmation_gate_waived(proposal.call.tool_name)
    waived_text = "" if any(proposal.waived for proposal in immediate) else response.text
    if not gated:
        return await execute_calls(
            [proposal.call for proposal in immediate],
            context=context,
            reply_text=waived_text,
            companions=companions,
            notes=refusals,
        )

    # Срочное рядом с обычными (spec 0078 §3): срочное — сейчас, остальные
    # ждут ответа гостя на том же ходу.
    created: tuple[uuid.UUID, ...] = ()
    lead: list[str] = []
    if immediate:
        done = await execute_calls(
            [proposal.call for proposal in immediate], context=context, reply_text=waived_text
        )
        if done.kind is TurnKind.NEEDS_HUMAN:
            return replace(done, unanswered_question=question)
        created, lead = done.created_request_ids, [done.reply_text]

    # Гейт P-9: не исполняем на первом предложении — переспрашиваем гостя.
    confirmation = "\n".join(
        dict.fromkeys(
            proposal.question or _confirmation_prompt(proposal.call.arguments, response.text)
            for proposal in gated
        )
    )
    first, *rest = (proposal.call for proposal in gated)
    pending = replace(first, more=tuple(rest))
    classifier_cost = Decimal(0)
    # Кроме случая, когда гость уже ответил на этот же вопрос (#858): тогда
    # реплика гостя — ход подтверждения, тем же классификатором; не `confirm` —
    # вопрос, как раньше. Вердикт на неё уже вынесен (`classified`) — второй не
    # нужен: он стоил бы вызова и мог разойтись с первым (#861).
    if not classified and repeated_confirmation.asked_just_before(history, confirmation):
        try:
            decision, reply, classifier_cost = await classify_confirmation(
                message=message,
                history=history,
                pending_action=pending,
                provider=provider,
                deadline=deadline,
            )
        except AppError as error:
            # Срочное этого хода уже создано: сбой здесь уронил бы ход в деградацию
            # канала, и заявка осталась бы без привязки к диалогу — гость не узнал бы
            # её итог (аудит PR #1045). Вопрос — как до #858; вызов шлюз уже записал.
            logger.warning("repeated_confirmation_unclassified", error_code=error.code)
            decision, reply = ConfirmationDecision.OTHER, ""
        if decision is ConfirmationDecision.CONFIRM:
            logger.info(
                "pending_action_confirmed",
                tool=pending.tool_name,
                actions=len(gated),
                repeated_question=True,
            )
            executed = await execute_calls(
                pending.calls(),
                context=context,
                reply_text=reply,
                companions=companions,
                notes=[*lead, *refusals],
            )
            return replace(
                executed,
                created_request_ids=created + executed.created_request_ids,
                llm_cost_usd=classifier_cost,
            )
    logger.info("tool_awaiting_confirmation", tool=pending.tool_name, actions=len(gated))
    return OrchestratorTurn(
        kind=TurnKind.AWAITING_CONFIRMATION,
        reply_text=with_companion_replies(
            companions, paragraphs([*lead, *refusals, confirmation]), response.text
        ),
        pending_action=pending,
        created_request_ids=created,
        unanswered_question=question,
        llm_cost_usd=classifier_cost,
    )


def _distinct_actions(tool_calls: Sequence[ToolCall]) -> list[ToolCall]:
    """Действия хода по порядку, без полных повторов (spec 0078 §3).

    Повтор — то же имя и те же аргументы: модель изредка шлёт один вызов дважды,
    и две одинаковые заявки гостю не нужны. Различие в любом аргументе — уже
    другое действие.
    """
    seen: set[str] = set()
    distinct: list[ToolCall] = []
    for call in tool_calls:
        key = json.dumps([call.name, call.arguments], ensure_ascii=False, sort_keys=True)
        if key not in seen:
            seen.add(key)
            distinct.append(call)
    if len(distinct) < len(tool_calls):
        logger.info("duplicate_actions_dropped", count=len(tool_calls) - len(distinct))
    return distinct


def _confirmation_prompt(arguments: dict[str, Any], model_text: str) -> str:
    """Вопрос-подтверждение гостю на ходе AWAITING_CONFIRMATION (гейт P-9).

    Источник — поле `confirmation_question` инструмента: модель почти всегда
    зовёт инструмент без свободного текста (замер: Sonnet и Haiku на 6 языках
    дают tool_use с пустым `text`), но аргументы заполняет надёжно и на языке
    гостя. Приоритет: аргумент → свободный текст модели (если вдруг есть) →
    оборонительная заглушка из `summary` (почти недостижима: поле обязательно
    схемой инструмента).
    """
    question = str(arguments.get("confirmation_question") or "").strip()
    return question or model_text.strip() or _fallback_confirmation(arguments)


def _fallback_confirmation(arguments: dict[str, Any]) -> str:
    """Последняя линия обороны, если модель не дала ни `confirmation_question`,
    ни свободного текста (почти недостижимо: поле обязательно схемой).

    Язык гостя здесь без ещё одного вызова LLM неизвестен, поэтому вопрос строим
    из `summary` (по контракту инструмента — уже на языке гостя) плюс номер и «?».
    Не идеальная грамматика, но без чужого языка.
    """
    summary = str(arguments.get("summary") or "").strip()
    room = str(arguments.get("room_number") or "").strip()
    if not summary:  # summary обязателен схемой (min_length=1) — путь оборонительный
        return "OK?"
    return f"{summary} — {room}?" if room and room not in summary else f"{summary}?"
