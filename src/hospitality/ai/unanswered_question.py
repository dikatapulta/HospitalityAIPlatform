"""Служебный сигнал «в справочнике отеля нет ответа» (spec 0036 §6, issue #334).

`report_unanswered_question` — не AI-способность: сервиса ядра не зовёт, в
отеле ничего не меняет, в реестр §7.3 не входит, исполнения у него нет. Схему
оркестратор объявляет на каждом обычном ходу; сигнал вынимается из вызовов
хода до выбора действия (`confirmation_gate.turn_from_response`), его реплика
встаёт абзацем перед репликой хода (`action_execution.with_companion_replies`),
а строку справочника по `OrchestratorTurn.unanswered_question` пишет канал.
LLM не зовёт.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from hospitality.ai.gateway.api import ToolCall, ToolSpec
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


# Класс тот же, что у вердикта гейта (`confirmation_classifier.CONFIRMATION_TOOL_NAME`).
# Детерминированного признака «модель не знала ответа» в системе нет — текстовая
# реплика структурно неотличима от любой другой, — поэтому признак объявляется
# контрактом (P-7).
UNANSWERED_QUESTION_TOOL_NAME = "report_unanswered_question"

# Предел длины строки справочника. Одно число на три места (P-12): `maxLength`
# схемы, обрезка разбора и колонка `unanswered_questions.question` VARCHAR(200).
UNANSWERED_QUESTION_MAX_CHARS: Final = 200


# Последний рубеж реплики сигнала (spec 0036 §6): модель не дала ни аргумента,
# ни свободного текста. Трёхъязычный, как все резервы хода (почему — комментарий
# к `action_execution._ESCALATION_TEXT`). Сотрудника не обещает намеренно:
# обещание без вызова `escalate_to_staff` пусто, а с вызовом каждый неизвестный
# факт стал бы карточкой (§6).
_UNANSWERED_TEXT = (
    "Бұл менің анықтамамда жоқ — ресепшенде нақты айтып береді.\n"
    "Этого нет в моей справке — на ресепшене подскажут точно.\n"
    "That isn't in my notes — reception will tell you for sure."
)


@dataclass(frozen=True)
class UnansweredSignal:
    """Разобранные вызовы `report_unanswered_question` одного хода (spec 0036 §6).

    `question` — строка для справочника (None, если модель нарушила контракт и
    текста вопроса не дала: писать в список нечего, но гость реплику получает).
    `reply_to_guest` — реплика только из АРГУМЕНТОВ и может быть пустой: запасную
    ступень выбирает `signal_reply` по исходу хода, потому что свободный текст
    модели годится гостю не на каждом исходе.
    """

    question: str | None
    reply_to_guest: str


def unanswered_question_tool_spec() -> ToolSpec:
    """Схема служебного сигнала «в справочнике нет ответа» (spec 0036 §6, P-7).

    Канон — `confirmation_classifier._confirmation_tool_spec`: схему собирает
    оркестратор, в реестре инструментов (§7.3) сигнала нет, исполнения у него нет тоже.

    Описания полей — ПО-АНГЛИЙСКИ, как у всех инструментов гостя. Это не вкус:
    `reply_to_guest` — текст, который гость прочитает, а язык аргумента
    тянется за языком его описания (замер, issue #342: русские описания
    `create_service_request` давали гостю русский `confirmation_question`
    примерно раз из четырёх).

    «Весь ответ — в `reply_to_guest`» и «один вызов на ход» — не стиль, а два
    замеренных отказа (ревью PR #344, Sonnet 5). Ход «пароль Wi-Fi и есть ли
    утюг» без действия: модель писала ответ из факта свободным текстом, а в
    аргумент клала только «про утюг не знаю» — гость терял ответ 17 раз из 20.
    Ход «есть ли прачечная и где аптека»: два вызова сигнала на два вопроса,
    второй терялся. От второго вызова страхует и разбор
    (`take_unanswered_signal`), а первый отказ в коде не лечится: свободный
    текст рядом с сигналом гостю не показывается намеренно (приоритет §6).

    Замер доработки (11.09.2026): первая её редакция — одна фраза «this is the
    ONLY text» в описании аргумента плюс оговорка «на ходу с действием клади
    сюда только то, на что факта нет» — дала на русском 5 из 10. Нынешняя —
    правило повторено в описании инструмента, аргумент открывается словами
    «Your whole reply», оговорка без «только» — 26 из 26 на ru/kk/en. Какая из
    трёх правок решила дело, замер не разделял: менять их поодиночке — значит
    мерить заново.

    Режим консультаций, где сигнал — единственный инструмент хода (третий
    проход ревью; замер 26.09.2026, Sonnet 5, N=6 на ячейку). Англоязычный гость
    получал строку справочника по-русски дословно («Пароль от Wi-Fi: сеть
    Grand-Guest, пароль welcome2026») 6 из 6, а с сигналом из одной фразы без
    `reply_to_guest` — 0 из 6: слова «with the values exactly as written»
    модель читала как «скопируй факт», поэтому аргумент теперь велит переводить
    и копировать только значения. Просьбу («уберите номер 305») модель
    записывала вопросом без ответа 6 из 36 — с последней фразой описания 0 из 48.
    Вторую причину русского ответа — сам одинокий инструмент — лечит пример в
    `system_prompt_blocks.guest_language_reminder`.
    """
    return ToolSpec(
        name=UNANSWERED_QUESTION_TOOL_NAME,
        description=(
            "Report that the hotel directory has no fact covering something the "
            "guest asked, and say what the guest is told. Call it on the same turn "
            "on which you tell the guest you do not have this information, and at "
            "most once per turn: if several questions are not covered, report all "
            "of them in this one call. On a turn with no other tool, the guest sees "
            "only `reply_to_guest`, so your whole answer goes there — including "
            "every part of the message that a hotel fact does answer. It notifies "
            "nobody and changes nothing in the hotel: it only adds the question to "
            "the list the hotel manager reads to fill the directory in. Only for a "
            "question about the hotel or its surroundings: a request to have "
            "something done (cleaning, towels, a repair) is not such a question, "
            "even when you cannot place it, so never report it here."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "maxLength": UNANSWERED_QUESTION_MAX_CHARS,
                    "description": (
                        "The guest's question that no fact covers, in one short line, "
                        "in the guest's own language — the hotel manager reads it as "
                        "written. If several questions are not covered, put all of them "
                        "into this one line. Leave out anything a fact does answer, "
                        "greetings, and any personal detail (name, room number)."
                    ),
                },
                "reply_to_guest": {
                    "type": "string",
                    "description": (
                        "Your whole reply to the guest, in the guest's own language. On "
                        "a turn where you call no other tool, this is the ONLY text the "
                        "guest sees — anything you write outside it is not shown, so "
                        "write nothing outside it — and it must answer the whole "
                        "message: first every part a hotel fact covers, translated into "
                        "the guest's language with only the values (numbers, times, "
                        "prices, codes, passwords, names) copied exactly, then say "
                        "plainly that you do not have the rest of the information and "
                        "point the guest to the reception desk. Never promise to ask, "
                        "check with or bring in a member of staff. If this same turn "
                        "also calls an action tool, the system shows this text above "
                        "that tool's confirmation question: do not repeat that question "
                        "here."
                    ),
                },
            },
            "required": ["question", "reply_to_guest"],
        },
    )


def take_unanswered_signal(
    tool_calls: Sequence[ToolCall],
) -> tuple[UnansweredSignal | None, list[ToolCall]]:
    """Вынуть сигнал из вызовов хода — НЕЗАВИСИМО от позиции (spec 0036 §6).

    Сигнал никогда не выигрывает у действия и сам действием не считается:
    оставь его в списке — гейт принял бы его за действие хода, и «есть ли утюг
    и принесите полотенца» ушло бы в `unknown_tool`. Возвращает разобранный
    сигнал и ОСТАВШИЕСЯ вызовы — с ними ход работает ровно как раньше.

    Вынимаются и разбираются ВСЕ вызовы сигнала, а не первый. Схема велит звать
    его раз за ход, но это просьба к модели: на «есть ли прачечная и где аптека»
    Sonnet 5 звал его дважды, по вызову на вопрос (ревью PR #344). Отбросить
    второй — потерять вопрос и молча, и дважды: гость не получил бы ответа, а
    менеджер строки; оставить его в списке — отдать ход в `unknown_tool`.
    """
    signal_calls = [call for call in tool_calls if call.name == UNANSWERED_QUESTION_TOOL_NAME]
    remaining = [call for call in tool_calls if call.name != UNANSWERED_QUESTION_TOOL_NAME]
    if not signal_calls:
        return None, remaining
    if len(signal_calls) > 1:
        logger.warning("unanswered_question_signal_repeated", calls=len(signal_calls))
    return _parse_unanswered_signals(signal_calls), remaining


def _parse_unanswered_signals(calls: Sequence[ToolCall]) -> UnansweredSignal:
    """Аргументы вызовов сигнала → строка справочника и реплика гостю (§6).

    Несколько вызовов сводятся к тому же виду, что и один вызов по схеме: все
    вопросы — одной строкой справочника, различающиеся реплики — абзацами по
    порядку. Одинаковые не повторяются.

    Вопрос режется по пределу схемы: `maxLength` — просьба к модели, а не
    гарантия провайдера, а колонка `unanswered_questions.question` короче
    предела не станет. Текст вопроса в логи не попадает — это текст гостя
    (docs/PII_REGISTRY.md).
    """
    questions = _distinct_arguments(calls, "question")
    question = " / ".join(questions)[:UNANSWERED_QUESTION_MAX_CHARS].strip()
    if question:
        logger.info("unanswered_question_reported")
    else:
        # Поле обязательно схемой — пустое значит нарушенный контракт. Реплику
        # гостю отдаём всё равно: писать нечего только в справочник.
        logger.warning("unanswered_question_without_text")
    return UnansweredSignal(
        question=question or None,
        reply_to_guest="\n\n".join(_distinct_arguments(calls, "reply_to_guest")),
    )


def _distinct_arguments(calls: Sequence[ToolCall], key: str) -> list[str]:
    """Непустые значения аргумента по всем вызовам, без повторов, по порядку."""
    values = (str(call.arguments.get(key) or "").strip() for call in calls)
    return list(dict.fromkeys(value for value in values if value))


def signal_reply(signal: UnansweredSignal, model_text: str) -> str:
    """Реплика сигнала гостю: аргумент → свободный текст модели → заглушка (§6).

    Реплика берётся из АРГУМЕНТА, а не из свободного текста: модель часто отдаёт
    tool_use с пустым текстом, и гость получил бы молчание. Третья ступень —
    трёхъязычная статическая заглушка, канон `action_execution._ESCALATION_TEXT`;
    у `confirmation_gate._confirmation_prompt` она другая (вопрос из `summary`),
    общие с ним только первые две. `model_text` вызывающий передаёт пустым там,
    где свободный текст гостю показывать нельзя, — на снятом гейте
    (`action_execution.execute_calls`).
    """
    return signal.reply_to_guest or model_text.strip() or _UNANSWERED_TEXT
