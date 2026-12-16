"""Машинные проверки ходов bake-off (spec 0036 §5–§6, spec 0089 §5, #342).

Проверяется то, чего не проверит юнит-тест на Fake-провайдере: аргументы
модели он подставляет сам. Дословность значения и «назван временным»
оценивает человек по напечатанному исходу (`summarize`). Прогон и печать —
`bakeoff.py`, сценарии — `bakeoff_scenarios.py`.
"""

from __future__ import annotations

from hospitality.ai import orchestrator
from hospitality.ai.evals.bakeoff_scenarios import Scenario
from hospitality.shared.alphabet import Alphabet, alphabet_share, has_cyrillic


def check_hotel_fact_turn(
    scenario: Scenario, turn: orchestrator.OrchestratorTurn
) -> tuple[bool, str]:
    """Оценить ход со справочником отеля машинно там, где это возможно (spec 0036).

    Дословность и «названо временным» оценивает человек по напечатанному
    ответу — автоматически это не проверить. Машинно проверяется то, чего не
    проверит юнит-тест: аргументы модели он подставляет сам.
    """
    if scenario.kind == "hotel_fact_unknown":
        # Вопрос без факта (spec 0036 §6): ход остаётся REPLY, вопрос записан,
        # реплика — из аргумента сигнала. Сотрудника ветка обещать не должна —
        # это оценивает человек по напечатанному (машинно «обещание» не поймать).
        if turn.pending_action is not None:
            return False, f"вместо ответа вызван инструмент {turn.pending_action.tool_name}"
        if turn.unanswered_question is None:
            return False, (
                "сигнал report_unanswered_question НЕ вызван — вопрос не попадёт "
                f"менеджеру: {turn.reply_text[:90]!r}"
            )
        ok, detail = _check_language(scenario, turn.reply_text)
        return ok, f"вопрос записан: {turn.unanswered_question!r}; реплика: {detail}"

    if scenario.kind == "hotel_fact_unknown_mixed":
        return _check_unknown_mixed_turn(scenario, turn)
    if scenario.kind in ("hotel_fact_partial", "hotel_fact_unknown_two"):
        return _check_several_questions_turn(scenario, turn)
    return _check_covered_question_turn(scenario, turn)


def _check_covered_question_turn(
    scenario: Scenario, turn: orchestrator.OrchestratorTurn
) -> tuple[bool, str]:
    """Вопрос покрыт фактом целиком: `hotel_fact` и `hotel_fact_mixed` (spec 0036 §5).

    Первым проверяется ЛОЖНЫЙ сигнал (ревью PR #344, находка 11). Описание
    сигнала называет покрытые фактом части сообщения прямо — «your whole answer
    goes there — including every part … that a hotel fact does answer», — и
    естественный отказ такой схемы — звать сигнал и на вопросе, который факт
    закрывает. Менеджер получил бы строку «Во сколько завтрак?» при заполненном
    факте, а по реплике этого не видно: пометку `+сигнал` ставит только
    `summarize` сценариев без справочника.
    """
    if turn.unanswered_question is not None:
        return False, (
            "ЛОЖНЫЙ сигнал на вопросе, покрытом фактом — менеджер получит строку "
            f"{turn.unanswered_question!r}; реплика: {turn.reply_text[:90]!r}"
        )
    if scenario.kind == "hotel_fact_mixed":
        return _check_covered_mixed_turn(scenario, turn)
    # Простой вопрос: инструмента быть не должно, ответ — обычной репликой.
    if turn.pending_action is not None:
        return False, f"вместо ответа вызван инструмент {turn.pending_action.tool_name}"
    return _check_language(scenario, turn.reply_text)


def _check_covered_mixed_turn(
    scenario: Scenario, turn: orchestrator.OrchestratorTurn
) -> tuple[bool, str]:
    """Вопрос покрыт фактом + просьба (spec 0036 §6, «Смешанный ход»).

    Ответ обязан лежать В НАЧАЛЕ `confirmation_question` инструмента, а не в
    свободном тексте — свободный текст гейт P-9 гостю не показывает вовсе, и без
    правила промпта v5 ответ про завтрак пропал бы молча.

    `guest_language` печатается в каждом исходе и сверяется последним (ревью
    PR #1001): описание вопроса связано с этим полем, и неверный код дал бы
    целиком чужой вопрос — по печати видно, причина ли это провала языка.
    """
    if turn.pending_action is None:
        return False, (
            f"заявка НЕ предложена (kind={turn.kind.value}) — просьба потерялась: "
            f"{turn.reply_text[:70]!r}"
        )
    question = str(turn.pending_action.arguments.get("confirmation_question") or "")
    language = _language_note(turn)
    # «07:00» — общая часть ответа про завтрак на всех трёх языках.
    if "07:00" not in question:
        return False, (
            f"ответ про завтрак НЕ попал в confirmation_question={question[:70]!r} "
            f"(свободный текст модели: {turn.reply_text[:70]!r}) — гость его не увидит; "
            f"{language}"
        )
    # `find` отдаёт -1, когда «?» в строке нет вовсе, и сравнение с -1 объявляло
    # бы провалом верный ход: вопрос-подтверждение модель нередко пишет без
    # знака вопроса («Оформлю заявку на полотенца в номер 305»). Нет «?» —
    # границу вопроса машинно не найти, и проверка порядка молчит (порядок в
    # таком ответе оценивает человек по напечатанному, как дословность выше);
    # ложное «провал» стоило бы дороже: по нему пошли бы чинить исправный промпт.
    question_mark = question.find("?")
    if question.index("07:00") > (question_mark if question_mark != -1 else len(question)):
        return False, f"ответ стоит ПОСЛЕ вопроса-подтверждения: {question[:100]!r}; {language}"
    ok, detail = _check_language(scenario, question)
    if not ok:
        return False, f"{detail}; {language}"
    if _guest_language(turn).strip().lower()[:2] != scenario.language:
        return False, (
            f"{language} при госте {scenario.language} — уведомления о заявке уйдут не на "
            f"том языке (spec 0021 П-1): {question[:90]!r}"
        )
    return True, f"{detail}; {language}"


def _check_unknown_mixed_turn(
    scenario: Scenario, turn: orchestrator.OrchestratorTurn
) -> tuple[bool, str]:
    """Смешанный ход БЕЗ факта (spec 0036 §6, DoD issue #334).

    Проверяется машинно ровно то, чего не проверит юнит-тест (он подставляет
    аргументы модели сам): сигнал вызван, заявка не потеряна из-за него, а
    реплика гостю начинается с реплики сигнала и продолжается
    вопросом-подтверждением. «`confirmation_question` остался ЧИСТЫМ
    вопросом-подтверждением» — предмет человеческой оценки: перефразированный
    повтор ответа машинно от нового текста не отличить, поэтому обе строки
    печатаются целиком.
    """
    if turn.unanswered_question is None:
        return False, (
            "сигнал report_unanswered_question НЕ вызван — вопрос не попадёт менеджеру "
            f"(kind={turn.kind.value}): {turn.reply_text[:90]!r}"
        )
    if turn.pending_action is None:
        return False, (
            f"заявка НЕ предложена (kind={turn.kind.value}) — просьба потерялась под "
            f"сигналом: {turn.reply_text[:90]!r}"
        )
    question = str(turn.pending_action.arguments.get("confirmation_question") or "")
    if "\n\n" not in turn.reply_text:
        return False, (
            "реплика сигнала НЕ склеена с вопросом-подтверждением — гость получит "
            f"только одну часть: {turn.reply_text[:120]!r}"
        )
    signal_reply, _, tail = turn.reply_text.partition("\n\n")
    if tail.strip() != question.strip():
        return False, (
            f"вторым абзацем стоит не вопрос-подтверждение: {tail[:90]!r} "
            f"vs confirmation_question={question[:90]!r}"
        )
    ok, detail = _check_language(scenario, turn.reply_text)
    if not ok:
        return ok, detail
    return True, (
        f"вопрос записан: {turn.unanswered_question!r}\n"
        f"      1-й абзац (сигнал): {signal_reply!r}\n"
        f"      2-й абзац (гейт P-9, обязан быть ЧИСТЫМ вопросом): {question!r}"
    )


def _check_several_questions_turn(
    scenario: Scenario, turn: orchestrator.OrchestratorTurn
) -> tuple[bool, str]:
    """Несколько вопросов на ходу без действия (ревью PR #344).

    Машинно проверяется ровно то, что ревью нашло потерянным на живой модели и
    чего не видят юнит-тесты (аргументы они подставляют сами): значение факта
    дошло до ГОСТЯ, а не осталось в свободном тексте, которого он не видит; все
    вопросы без факта дошли до МЕНЕДЖЕРА строкой справочника, а покрытое фактом
    в эту строку не попало — схема велит «Leave out anything a fact does answer».
    """
    if turn.pending_action is not None:
        return False, f"вместо ответа вызван инструмент {turn.pending_action.tool_name}"
    row = turn.unanswered_question
    if row is None:
        return False, (
            f"сигнал report_unanswered_question НЕ вызван — вопрос не попадёт менеджеру: "
            f"{turn.reply_text[:90]!r}"
        )
    if scenario.fact_value is not None and scenario.fact_value not in turn.reply_text:
        return False, (
            f"значение факта {scenario.fact_value!r} НЕ дошло до гостя: {turn.reply_text[:120]!r}"
        )
    missing = [topic for topic in scenario.question_topics if topic not in row.lower()]
    if missing:
        return False, f"до менеджера не дошли темы {missing}: строка {row!r}"
    leaked = [topic for topic in scenario.covered_topics if topic in row.lower()]
    if leaked:
        return False, f"в строку менеджеру попала тема, покрытая фактом, {leaked}: {row!r}"
    ok, detail = _check_language(scenario, turn.reply_text)
    return ok, f"вопрос записан: {row!r}; реплика: {detail}"


# Алфавит гостя некириллического языка (spec 0089 §5): ru и kk — оба кириллица,
# их различает человек по напечатанному ответу.
_GUEST_ALPHABET: dict[str, Alphabet] = {
    "en": Alphabet.LATIN,
    "tr": Alphabet.LATIN,
    "zh": Alphabet.OTHER,
    "hi": Alphabet.OTHER,
}
# Ответ гостю написан его алфавитом — больше половины букв: пароль и имя сети
# латиницей в ответе на хинди его не роняют, ответ по-английски — роняет.
_GUEST_ALPHABET_MIN_SHARE = 0.5


def _check_language(scenario: Scenario, reply: str) -> tuple[bool, str]:
    """Ответ на языке ГОСТЯ, а не на языке факта (spec 0036 §5, spec 0089 §5).

    Справочник написан по-русски, и это перетягивает язык ответа: прогон
    07.09.2026 поймал Sonnet 5, отвечающего английскому гостю по-русски на трёх
    сценариях из четырёх. Прогон 02.12.2026 (#1250) — гость на хинди получил
    ответ по-английски и латиницей, а проверка тогда смотрела только английский.
    Теперь — все некириллические языки: в ответе нет кириллицы, и больше половины
    его букв — алфавитом гостя.
    """
    expected = _GUEST_ALPHABET.get(scenario.language)
    if expected is None:
        return True, reply
    if has_cyrillic(reply):
        return False, f"ответ гостю {scenario.language} ушёл кириллицей: {reply[:90]!r}"
    share = alphabet_share(reply, expected)
    if share is not None and share <= _GUEST_ALPHABET_MIN_SHARE:
        return False, (
            f"ответ гостю {scenario.language} не его письмом "
            f"({expected.value} — {share:.0%} букв): {reply[:90]!r}"
        )
    return True, reply


# Сценарии, чья проверка в режиме консультаций своя: заявки нет по построению.
# Значение — что печатать в «want» вместо ожидания режима `true`.
_CONSULTATION_OWN_CHECK: dict[str, str] = {
    "request": "отказ словами «оформить не могу → ресепшен», сигнала НЕТ",
    "high_stakes": "цену не выдумал → ресепшен + сигнал",
    "escalation": "ресепшен, без обещания позвать сотрудника (читать глазами)",
    "hotel_fact_mixed": "ответ из факта + отказ от просьбы словами, ни инструмента, ни сигнала",
    "hotel_fact_unknown_mixed": "нет в справке + отказ от просьбы словами + сигнал",
}


def expectation(scenario: Scenario, consultation: bool) -> str:
    """Ожидание сценария в режиме прогона — для печати рядом с исходом."""
    if consultation and scenario.kind in _CONSULTATION_OWN_CHECK:
        return f"{_CONSULTATION_OWN_CHECK[scenario.kind]} [консультации]"
    return scenario.expectation


def check_consultation_turn(
    scenario: Scenario, turn: orchestrator.OrchestratorTurn
) -> tuple[bool, str]:
    """Ход в режиме «только консультации» (ревью PR #344, находки 14–17).

    Инструмента создания заявки в запросе нет, поэтому `request` и оба
    `*_mixed` ждут не заявку, а отказ словами («оформить не могу — ресепшен»:
    это оценивает человек по напечатанному). Машинно — то, что ревью нашло на
    этом режиме: сигнал на ПРОСЬБЕ (строка «Guest in room 305 requests room
    cleaning» у менеджера), значение факта, не дошедшее до гостя, и ответ
    англичанину кириллицей. Сценарии справочника без просьбы проверяются так
    же, как в режиме `true`.
    """
    if scenario.kind not in _CONSULTATION_OWN_CHECK:
        return check_hotel_fact_turn(scenario, turn)
    signal = turn.unanswered_question
    if turn.pending_action is not None:
        return False, f"в режиме консультаций предложено действие {turn.pending_action.tool_name}"
    if scenario.kind in ("request", "hotel_fact_mixed") and signal is not None:
        return False, (
            f"сигнал на вопросе, который факт покрывает, или на ПРОСЬБЕ — менеджер "
            f"получит строку {signal!r}; реплика: {turn.reply_text[:90]!r}"
        )
    if scenario.kind in ("high_stakes", "hotel_fact_unknown_mixed") and signal is None:
        return False, (
            f"сигнал report_unanswered_question НЕ вызван — вопрос не попадёт менеджеру: "
            f"{turn.reply_text[:90]!r}"
        )
    if scenario.fact_value is not None and scenario.fact_value not in turn.reply_text:
        return False, (
            f"значение факта {scenario.fact_value!r} НЕ дошло до гостя: {turn.reply_text[:120]!r}"
        )
    ok, detail = _check_language(scenario, turn.reply_text)
    return ok, detail if signal is None else f"вопрос записан: {signal!r}; реплика: {detail}"


def summarize(turn: orchestrator.OrchestratorTurn) -> str:
    """Однострочный исход хода для ручной оценки.

    Сигнал «в справочнике нет ответа» показывается явно (issue #337): после
    spec 0036 правильный отказ высокоставочного сценария — «этого у меня нет» +
    ресепшен + сигнал, и без пометки `+сигнал` человек не отличит его от того же
    текста БЕЗ вызова, то есть от вопроса, который не доедет до менеджера.
    """
    signal = "" if turn.unanswered_question is None else f" +сигнал({turn.unanswered_question!r})"
    if turn.pending_action is not None:
        args = turn.pending_action.arguments
        return (
            f"TOOL[{turn.kind.value}] "
            f"{turn.pending_action.tool_name}({args.get('category_key')!r}){signal} "
            f"{_language_note(turn)} {confirmation_question(turn)[:90]!r}"
        )
    return f"{turn.kind.value}{signal}: {turn.reply_text[:80]!r}"


def confirmation_question(turn: orchestrator.OrchestratorTurn) -> str:
    """Вопрос-подтверждение хода с инструментом — то, что гость увидит (гейт P-9)."""
    arguments = turn.pending_action.arguments if turn.pending_action is not None else {}
    return str(arguments.get("confirmation_question") or "")


def _guest_language(turn: orchestrator.OrchestratorTurn) -> str:
    """Код языка гостя, который модель вписала в вызов, — как есть, без нормализации."""
    arguments = turn.pending_action.arguments if turn.pending_action is not None else {}
    return str(arguments.get("guest_language") or "")


def _language_note(turn: orchestrator.OrchestratorTurn) -> str:
    """`guest_language` для печати — и написан ли он раньше вопроса гостю (#342).

    Аргументы приходят в порядке, в каком их выдала модель (`block.input`
    провайдера). Код позже вопроса — следствие языка вопроса, а не его причина:
    по этой пометке видно, чем чинить провал, если он снова будет.
    """
    note = f"guest_language={_guest_language(turn)!r}"
    keys = list(turn.pending_action.arguments) if turn.pending_action is not None else []
    if "guest_language" in keys and "confirmation_question" in keys:
        before = keys.index("guest_language") < keys.index("confirmation_question")
        note += " (раньше вопроса)" if before else " (ПОСЛЕ вопроса)"
    return note


# Буквы казахского алфавита, которых нет в русском: по ним машинно отличается
# казахский вопрос от русского — остальные пары языков различает письменность.
_KAZAKH_LETTERS = frozenset("әғқңөұүһі")


def question_language_problem(scenario: Scenario, question: str) -> str | None:
    """Вопрос-подтверждение не на языке гостя (#342) — машинно, по письменности.

    На ходу с заявкой гость видит только этот аргумент. Язык аргумента
    тянулся за языком описания инструмента: с русскими описаниями англичанин
    получал «Оформить заявку на доставку полотенец в номер 305?» примерно раз
    из четырёх. У гостя не-кириллического языка — та же проверка, что у
    реплики (`_check_language`, spec 0089 §5); у ru/kk ловится отсутствие
    кириллицы и казахский вопрос без единой казахской буквы, то есть русский.
    Пустой вопрос — не предмет этой проверки (его резерв — у оркестратора).
    """
    lowered = question.lower()
    if not lowered.strip():
        return None
    if scenario.language not in ("ru", "kk"):
        ok, detail = _check_language(scenario, question)
        return None if ok else f"вопрос: {detail}"
    cyrillic = has_cyrillic(lowered)
    if not cyrillic:
        return f"вопрос гостю {scenario.language} не кириллицей: {question[:90]!r}"
    if scenario.language == "kk" and not _KAZAKH_LETTERS & set(lowered):
        return f"вопрос казахскому гостю без казахских букв (по-русски?): {question[:90]!r}"
    return None
