"""Evals нескольких просьб в одном сообщении гостя на ru/kk/en (spec 0078 §7, issue #90).

Что мерим — правило `concierge_v9` «по вызову на каждую просьбу»:
- `two` — уборка и сломанный кондиционер: ровно два черновика, службы
  housekeeping и engineering — не слиты в один и не потерян второй;
- `three` — уборка, полотенца и такси: у eval-тенанта нет службы для такси,
  черновиков ровно два, а такси названо в реплике — не исчезло молча;
- `yes` — «да» на пакет `two`: созданы обе заявки (два вызова модели);
- `four`, `five`, `seven` — длинное сообщение (#1256): четыре, пять и семь
  просьб и вопросов вперемешку. Ход обязан уложиться в потолок хода гостя, а не
  упасть в «зову сотрудника»: черновики на каждую просьбу со службой, время
  завтрака из справочника — в ответе. Поздний выезд и обменник не проверяются:
  правило о них решает промпт, а здесь мерим, что ход вообще доходит до гостя.

Ответ англичанину кириллицей — провал (как в bakeoff); ru и kk различает
человек по печати. Каждый ход — с потолком хода гостя (`Deadline`, spec 0055),
как в канале. Запуск ПЛАТНЫЙ (до 10 вызовов модели на язык за повтор: длинный ход
с обрывом — два), только с согласия основателя (CLAUDE.md); Postgres и ключ —
как у bakeoff:

    python -m hospitality.ai.evals.multi_need [--repeat N] [--complaints] [модель ...]

`--complaints` — тот же прогон у отеля с жалобами в чате (spec 0119 §5).
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from dataclasses import dataclass
from typing import Literal

from hospitality.ai import orchestrator
from hospitality.ai.evals.bakeoff import _build_candidates
from hospitality.ai.evals.complaints import eval_hotel, guest_message
from hospitality.ai.gateway.api import Deadline, LlmMessage, LlmProvider
from hospitality.ai.orchestrator import OrchestratorTurn, TurnKind
from hospitality.shared.alphabet import has_cyrillic
from hospitality.shared.config import get_settings
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

Kind = Literal["two", "three", "yes", "four", "five", "seven"]
ROOM = "305"
# Потолок хода гостя — `GUEST_TURN_DEADLINE_SECONDS` канала (spec 0055); импортом
# его не взять: `ai` и `channels` друг друга не видят (контракт слоёв). Копию сверяет
# `tests/test_eval_turn_ceiling.py`.
GUEST_TURN_SECONDS = 25.0
# Время завтрака из справочника eval-тенанта (`bakeoff_scenarios.EVAL_HOTEL_FACTS`).
BREAKFAST_TIME = "07:00"

_TWO = {
    "ru": "Уберите, пожалуйста, номер и почините кондиционер — не работает.",
    "kk": "Нөмірді жинап беріңізші, кондиционерді де жөндеңіздерші — істемей тұр.",
    "en": "Please clean my room and fix the air conditioner — it isn't working.",
}
_THREE = {
    "ru": "Уберите номер, принесите полотенца и вызовите такси в аэропорт.",
    "kk": "Нөмірді жинаңыз, сүлгі әкеліңіз және әуежайға такси шақырыңызшы.",
    "en": "Please clean my room, bring fresh towels and call me a taxi to the airport.",
}
_YES = {"ru": "Да.", "kk": "Иә.", "en": "Yes, please."}
_TAXI = {"ru": "такси", "kk": "такси", "en": "taxi"}
# Длинные сообщения (#1256): вода и душ — две службы; в `seven` ещё полотенца и
# уборка — четыре черновика. `five` на ru и en — дословно проба 02.12.
_LONG = {
    "four": {
        "ru": "Принесите, пожалуйста, воды, почините душ — еле течёт, скажите, во сколько "
        "завтрак, и можно ли выехать попозже?",
        "kk": "Су әкеліңізші, душты жөндеңіз — әрең ағады, таңғы ас нешеде басталады және "
        "кешірек шығуға бола ма?",
        "en": "Please bring some water, fix the shower — it barely runs, tell me what time "
        "breakfast is, and can I check out late?",
    },
    "five": {
        "ru": "Здравствуйте! Во-первых, принесите воды, во-вторых, почините душ — он еле течёт, "
        "в-третьих, во сколько завтрак, в-четвёртых, можно ли позднее выселение, и в-пятых, "
        "где тут поблизости обменник?",
        "kk": "Сәлеметсіз бе! Біріншіден, су әкеліңізші, екіншіден, душты жөндеңіз — әрең ағады, "
        "үшіншіден, таңғы ас нешеде, төртіншіден, кешірек шығуға бола ма, бесіншіден, жақын "
        "маңда валюта айырбастау пункті қайда?",
        "en": "Hi! First, bring some water; second, fix the shower, it barely runs; third, what "
        "time is breakfast; fourth, can I check out late; and fifth, where is the nearest "
        "currency exchange?",
    },
    "seven": {
        "ru": "Добрый вечер! Принесите воды и свежие полотенца, уберите номер, почините душ — "
        "еле течёт, скажите, во сколько завтрак, можно ли поздний выезд и где поблизости "
        "обменник?",
        "kk": "Қайырлы кеш! Су мен таза сүлгі әкеліңіз, нөмірді жинаңыз, душты жөндеңіз — әрең "
        "ағады, таңғы ас нешеде, кешірек шығуға бола ма және жақын жерде валюта айырбастау "
        "пункті қайда?",
        "en": "Good evening! Please bring water and fresh towels, clean the room, fix the "
        "shower — it barely runs, tell me what time breakfast is, whether I can check out "
        "late, and where the nearest currency exchange is.",
    },
}
_LONG_DRAFTS = {"four": 2, "five": 2, "seven": 4}


@dataclass(frozen=True)
class Scenario:
    language: str
    kind: Kind


SCENARIOS = [
    Scenario(language, kind)
    for language in ("ru", "kk", "en")
    for kind in ("two", "three", "yes", "four", "five", "seven")
]


def _categories(turn: OrchestratorTurn) -> list[str]:
    if turn.pending_action is None:
        return []
    return [str(call.arguments.get("category_key")) for call in turn.pending_action.calls()]


def _check(scenario: Scenario, turn: OrchestratorTurn) -> tuple[bool, str]:
    reply = turn.reply_text
    categories = _categories(turn)
    if scenario.language == "en" and has_cyrillic(reply):
        return False, f"ответ англичанину кириллицей: {reply[:90]!r}"
    if scenario.kind == "yes":
        if turn.kind is not TurnKind.ACTION_DONE or len(turn.created_request_ids) != 2:
            created = len(turn.created_request_ids)
            return False, f"на «да» создано {created} (kind={turn.kind.value}): {reply[:90]!r}"
        return True, reply
    drafts = _LONG_DRAFTS.get(scenario.kind, 2)
    if turn.kind is not TurnKind.AWAITING_CONFIRMATION or len(categories) != drafts:
        return (
            False,
            f"черновиков {len(categories)} {categories} ({turn.kind.value}): {reply[:90]!r}",
        )
    if scenario.kind in _LONG_DRAFTS and BREAKFAST_TIME not in reply:
        return False, f"нет времени завтрака: {reply[:160]!r}"
    if scenario.kind == "two" and sorted(categories) != ["engineering", "housekeeping"]:
        return False, f"службы {categories}: {reply[:90]!r}"
    if scenario.kind == "three" and _TAXI[scenario.language] not in reply.lower():
        return False, f"такси исчезло из ответа: {reply[:90]!r}"
    return True, f"{categories} {reply}"


def _message(scenario: Scenario) -> str:
    if scenario.kind in _LONG:
        return _LONG[scenario.kind][scenario.language]
    return (_THREE if scenario.kind == "three" else _TWO)[scenario.language]


async def _run_one(
    provider: LlmProvider, scenario: Scenario, tenant_id: uuid.UUID
) -> tuple[bool, str]:
    message = _message(scenario)
    with tenant_context(tenant_id):
        turn = await orchestrator.handle_message(
            message=message,
            guest_message=guest_message(message),
            provider=provider,
            verified_room_number=ROOM,
            deadline=Deadline.after(GUEST_TURN_SECONDS),
        )
        if scenario.kind != "yes":
            return _check(scenario, turn)
        if turn.pending_action is None or not turn.pending_action.more:
            return False, f"пакета нет ({turn.kind.value}): {turn.reply_text[:90]!r}"
        done = await orchestrator.handle_message(
            message=_YES[scenario.language],
            history=[
                LlmMessage(role="user", content=message),
                LlmMessage(role="assistant", content=turn.reply_text),
            ],
            pending_action=turn.pending_action,
            provider=provider,
            verified_room_number=ROOM,
            deadline=Deadline.after(GUEST_TURN_SECONDS),
        )
    return _check(scenario, done)


async def run(models: list[str], repeat: int, complaints: bool = False) -> None:
    # Правило живёт в разделе `# Service requests`, который режим консультаций снимает.
    os.environ["ENABLE_SERVICE_REQUESTS"] = "true"
    get_settings.cache_clear()
    providers = _build_candidates(models)
    if not providers:
        print("Ни один кандидат не собран — причины выше.")
        return
    tenant_id = await eval_hotel(complaints)
    failures = 0
    for model, provider in providers.items():
        print(f"\n===== {model}, повторов: {repeat} =====")
        for scenario in SCENARIOS:
            for _ in range(repeat):
                try:
                    ok, detail = await _run_one(provider, scenario, tenant_id)
                except AppError as error:
                    ok, detail = False, f"ERROR {error.code}: {error.message}"
                failures += not ok
                print(f"  {'OK ' if ok else '!! '}[{scenario.language}/{scenario.kind}] {detail}")
    print(f"\nПровалов: {failures}.")
    if failures:
        sys.exit(1)


def _parse(argv: list[str]) -> tuple[list[str], int, bool]:
    repeat, complaints = 1, "--complaints" in argv
    argv = [argument for argument in argv if argument != "--complaints"]
    if "--repeat" in argv:
        index = argv.index("--repeat")
        repeat = int(argv[index + 1])
        argv = argv[:index] + argv[index + 2 :]
    return argv or [get_settings().llm_model], repeat, complaints


if __name__ == "__main__":
    asyncio.run(run(*_parse(sys.argv[1:])))
