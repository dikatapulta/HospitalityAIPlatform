"""AI-инструмент: записать жалобу гостя (spec 0119 §5, issue #1939, класс `auto`).

Сопутствующий вызов, как `remind_about_request`: оркестратор вынимает его из хода до выбора
действия (`take_complaint`) в любой позиции, и у действия он не выигрывает — «в номере грязно,
это ужас!» даёт и дело, и вопрос о заявке на уборку. Поэтому модуля нет в `registry._TOOLS`.
Класс `auto` (P-9): дело — запись, а не действие от имени гостя.

Дело, его карточку и тяжесть ведёт `modules/feedback`; здесь — контракт для модели и правила хода:

- **просьба позвать человека** (`wants_person` или `escalate_to_staff` рядом) — срочность
  карточки дела, второй карточки ход не заводит. Слова гостя при этом не попадают в карточку
  эскалации, которую читает и ресепшен;
- **дело не записалось** — обычная эскалация (spec 0022): «передал» без записи гость не услышит;
- **заявка того же хода, его подтверждения и напоминания** ложится к делу (`link_requests`),
  прочие заявки гостя — нет: «принесите полотенца» не выглядят починкой кондиционера.

Аргументы разбираются мягко: жалоба ценнее метки, и кривая причина не повод её потерять.
Описания — по-английски, `guest_language` — первым: язык реплики тянется за ними (#342).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from hospitality.ai.escalation import EscalationContext, EscalationReason
from hospitality.ai.gateway.api import ToolCall, ToolSpec
from hospitality.ai.tools import escalate_to_staff
from hospitality.ai.tools.base import ConfirmationClass, GuestMessage, ToolTurnContext
from hospitality.ai.tools.create_service_request import normalize_language_code
from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.requests import api as requests_api
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

NAME: Final = "register_complaint"
CONFIRMATION_CLASS: Final = ConfirmationClass.AUTO

_Cause = feedback_api.ComplaintCause

# Последний рубеж реплики (spec 0119 §8, «Принято»): аргумента нет, язык гостя неизвестен —
# kk, ru, en с новой строки (#224). Свободный текст модели сюда не годится: он мог и не сказать,
# что жалоба передана.
_FALLBACK_REPLY: Final = (
    "Рахмет. №{number} шағым жауапты қызметкерге берілді.\n"
    "Спасибо. Жалоба №{number} передана ответственному сотруднику.\n"
    "Thank you. Complaint No. {number} has been passed to the person responsible."
)

_GIST_MAX_CHARS: Final = 500
_REPLY_MAX_CHARS: Final = 1000

_DESCRIPTION: Final = (
    "Write down a guest's complaint for the person responsible for guests. Call it when the "
    "guest is unhappy — see the Complaints section — and at most once per message. It repairs "
    "and brings nothing: if something has to be done, call create_service_request as well."
)

_CAUSE_DESCRIPTION: Final = (
    "What the complaint is about. employee — how a staff member behaved; long_wait — it took "
    "too long; safety — the guest did not feel safe; health — injury or illness; loss — "
    "belongings missing, stolen or damaged; other — unclear or none of these."
)

_REPLY_DESCRIPTION: Final = (
    "Your whole reply to the guest, in the language you put in guest_language: one short "
    "sentence of sympathy, then that you have passed the complaint to the person responsible for "
    "guests, then the answer to anything else in the message. Unless you also call an action "
    "tool, this is the ONLY text the guest sees. If wants_person is true, add that someone from "
    "the staff will come by or call the room, but not when: you do not know how soon, so not even "
    "'soon' or 'shortly' in any language. If you do not know what happened or where, add ONE "
    "question. No promise of money, a discount, a gift, punishment or a time. In Russian you "
    "speak of yourself in the masculine: 'передал', never 'передала' or 'передал(а)'."
)


@dataclass(frozen=True)
class RegisteredComplaint:
    """Жалоба хода: записанное дело или, если записать не вышло, эскалация вместо него."""

    complaint_id: uuid.UUID | None
    reply_to_guest: str
    escalation: EscalationContext | None = None


def build_spec(category_keys: Sequence[str]) -> ToolSpec:
    """Схема под службы отеля (§7.4) — без службы жалоб: жалуются не на неё."""
    return ToolSpec(
        name=NAME,
        description=_DESCRIPTION,
        input_schema={
            "type": "object",
            "properties": {
                "guest_language": {
                    "type": "string",
                    "description": (
                        "Fill this in first: the ISO 639-1 code, in lower case, of the language "
                        "of the guest's LAST message ('kk', 'ru', 'en' and so on)."
                    ),
                },
                "gist": {
                    "type": "string",
                    "maxLength": _GIST_MAX_CHARS,
                    "description": (
                        "What went wrong and where, in one or two short sentences, in the "
                        "guest's language. Only what the guest said."
                    ),
                },
                "cause": {
                    "type": "string",
                    "enum": [cause.value for cause in _Cause],
                    "description": _CAUSE_DESCRIPTION,
                },
                "about_service": {
                    "type": "string",
                    "enum": list(category_keys),
                    "description": (
                        "The hotel service the complaint is about, front desk included. Leave "
                        "it out if that is not clear."
                    ),
                },
                "is_serious": {
                    "type": "boolean",
                    "description": (
                        "true only for danger, injury, illness, theft, violence, harassment or "
                        "a threat of police or court."
                    ),
                },
                "wants_person": {
                    "type": "boolean",
                    "description": "true if the guest asks for a manager or any other person.",
                },
                "reply_to_guest": {
                    "type": "string",
                    "maxLength": _REPLY_MAX_CHARS,
                    "description": _REPLY_DESCRIPTION,
                },
            },
            "required": ["guest_language", "gist", "cause", "reply_to_guest"],
        },
    )


async def take_complaint(
    tool_calls: Sequence[ToolCall], context: ToolTurnContext
) -> tuple[RegisteredComplaint | None, list[ToolCall]]:
    """Вынуть жалобу из вызовов хода и записать дело (внутри `tenant_context`).

    Возвращает её (None — жалобы не было) и ОСТАВШИЕСЯ вызовы. Вместе с жалобой вынимается и
    `escalate_to_staff`: человека зовёт карточка дела. Несколько вызовов за ход — одно дело:
    ключ отправки у сообщения один, и второй вызов домен счёл бы повтором.
    """
    calls = [call.arguments for call in tool_calls if call.name == NAME]
    if not calls or context.guest_message is None:
        return None, list(tool_calls)
    remaining = [call for call in tool_calls if call.name not in (NAME, escalate_to_staff.NAME)]
    staff_call = next((call for call in tool_calls if call.name == escalate_to_staff.NAME), None)
    gist = _joined(calls, "gist", _GIST_MAX_CHARS)
    try:
        case = await feedback_api.open_complaint(
            await _create(calls, gist, context, context.guest_message, staff_call is not None)
        )
    except AppError as error:
        logger.warning("complaint_not_registered", error_code=error.code)
        escalation = EscalationContext(
            reason=EscalationReason.TOOL_EXECUTION_FAILED,
            error_code=error.code,
            tool_name=NAME,
            action_summary=gist or None,
            room_number=context.verified_room_number,
        )
        return RegisteredComplaint(None, "", escalation), remaining
    reply = _joined(calls, "reply_to_guest", _REPLY_MAX_CHARS, separator="\n\n")
    if staff_call is not None:
        promise = _text(staff_call.arguments, "reply_to_guest", _REPLY_MAX_CHARS)
        reply = "\n\n".join(dict.fromkeys(part for part in (reply, promise) if part))
    return (
        RegisteredComplaint(case.id, reply or _FALLBACK_REPLY.format(number=case.number)),
        remaining,
    )


async def link_requests(
    complaint_id: uuid.UUID | None, request_ids: Sequence[uuid.UUID | None]
) -> None:
    """Заявки хода — к делу. Best-effort: они уже созданы, и сбой связи не отнимает у гостя
    ответ — ответственный увидит их в деле среди других заявок гостя."""
    if complaint_id is None:
        return
    for request_id in dict.fromkeys(request_ids):
        if request_id is None:
            continue
        try:
            await feedback_api.link_request(complaint_id, request_id)
        except Exception as error:
            logger.warning(
                "complaint_request_not_linked",
                complaint_id=str(complaint_id),
                request_id=str(request_id),
                error_type=type(error).__name__,
            )


async def _create(
    calls: Sequence[Mapping[str, Any]],
    gist: str,
    context: ToolTurnContext,
    message: GuestMessage,
    staff_called: bool,
) -> feedback_api.ComplaintCreate:
    causes = [_cause(arguments) for arguments in calls]
    cause = _main_cause(causes)
    # Служба — из вызова с выбранной причиной, иначе первая названная.
    ordered = sorted(zip(causes, calls, strict=True), key=lambda pair: pair[0] is not cause)
    service_keys = [_text(arguments, "about_service", 63) for _, arguments in ordered]
    languages = [normalize_language_code(arguments.get("guest_language")) for arguments in calls]
    return feedback_api.ComplaintCreate(
        source=feedback_api.ComplaintSource.GUEST_CHAT,
        client_key=f"chat:{message.message_id}",
        text=message.text.strip()[: feedback_api.COMPLAINT_TEXT_MAX_CHARS] or None,
        gist=gist or None,
        language=next((language for language in languages if language), None),
        room_number=context.verified_room_number,
        room_confirmed=context.verified_room_number is not None,
        category_id=await _category_id(next((key for key in service_keys if key), None)),
        cause=cause,
        is_serious=any(arguments.get("is_serious") is True for arguments in calls),
        wants_person=staff_called
        or any(arguments.get("wants_person") is True for arguments in calls),
        # Причина у дела одна: жалоба на сотрудника рядом с пропажей иначе потерялась бы.
        hides_conversation=_Cause.EMPLOYEE in causes,
        stay_id=context.verified_stay_id,
        conversation_id=message.conversation_id,
    )


def _main_cause(causes: Sequence[feedback_api.ComplaintCause]) -> feedback_api.ComplaintCause:
    """Серьёзная важнее прочих, любая названная — важнее «другого»."""
    serious = [cause for cause in causes if cause in feedback_api.SERIOUS_CAUSES]
    named = [cause for cause in causes if cause is not _Cause.OTHER]
    return next(iter([*serious, *named]), _Cause.OTHER)


def _cause(arguments: Mapping[str, Any]) -> feedback_api.ComplaintCause:
    try:
        return _Cause(_text(arguments, "cause", 32))
    except ValueError:
        logger.warning("complaint_cause_unknown")
        return _Cause.OTHER


async def _category_id(key: str | None) -> uuid.UUID | None:
    if key is None:
        return None
    for category in await requests_api.list_categories():
        if category.key == key:
            return category.id
    logger.warning("complaint_service_unknown")
    return None


def _joined(
    calls: Sequence[Mapping[str, Any]], key: str, max_chars: int, *, separator: str = "\n"
) -> str:
    """Непустые значения аргумента по всем вызовам, без повторов, по порядку."""
    values = (_text(arguments, key, max_chars) for arguments in calls)
    return separator.join(dict.fromkeys(value for value in values if value))


def _text(arguments: Mapping[str, Any], key: str, max_chars: int) -> str:
    value = arguments.get(key)
    return value.strip()[:max_chars] if isinstance(value, str) else ""
