"""Проход «гость по API»: сыгранный моделью гость проходит гостевые функции (spec 0090, #1211).

Модель играет гостя и идёт через настоящий вход веб-канала — заселение, согласие, код,
ходы чата; действие проверяется по эффекту в базе, текст ответов — моделью-судьёй.
Функции без модели (меню, отзыв, документы, столик, страница отключений) проходят раздел
по HTTP за $0. Помощника витрины проходит посетитель отдела продаж — вход по коду витрины,
модель помощника — `LLM_MODEL_SHOWROOM`, пусто — модель гостя, как на staging.
Сценарии — `tools/played_guest_scenarios.py`, диалог — `tools/played_guest_dialog.py`,
проверка эффекта — `tools/played_guest_effects.py`, проходы по HTTP —
`tools/played_guest_walks.py`, посетитель витрины — `tools/played_guest_showroom.py`.

Только локально: база и адрес приложения — на этой машине (`local_refusals`). Пишет только
в свои тестовые отели `played-guest-N`. Запуск ПЛАТНЫЙ — только окно с человеком после
«да» основателя на план с ценой (CLAUDE.md); план печатает `--plan`, моделей не зовёт:

    python -m hospitality.tools.played_guest --mode consultations --plan
    python -m hospitality.tools.played_guest --mode requests --ceiling 5 --out /tmp/pg.jsonl
    python -m hospitality.tools.played_guest --mode consultations --functions emergency \\
        --languages kk,en --personas calm --repeat 3 --ceiling 1
    python -m hospitality.tools.played_guest --mode consultations --drill-budget   # $0, §6
    python -m hospitality.tools.played_guest --mode requests \\
        --functions room_service,feedback,documents,table_booking,outage_page    # $0, §4

Потолок `--ceiling` — сумма `cost_usd` журнала шлюза тестовых отелей с начала прогона:
диалог, ход и судья не идут, если с их оценкой прогон вышел бы за потолок (spec 0090 §5).
Прогон из одних функций без модели потолка не требует: он ничего не тратит.
Код возврата: 0 — все диалоги ✓ и без пометок судьи; 1 — есть ✗, пометка или «не прогнано»;
2 — отказ (не локальная машина, нет потолка).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Sequence
from dataclasses import asdict
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Final, get_args
from urllib.parse import urlsplit

from hospitality.ai.gateway import service as gateway_service
from hospitality.ai.gateway.api import LlmProvider, MockLlmProvider, build_provider
from hospitality.ai.showroom.navigate import MAX_TEXT_LENGTH
from hospitality.ai.showroom.navigate import build_request as showroom_request
from hospitality.app import create_app
from hospitality.channels.showroom.navigate import get_showroom_llm_provider
from hospitality.channels.web.router import get_web_llm_provider
from hospitality.shared.config import Settings, get_settings
from hospitality.shared.db import utc_now
from hospitality.shared.logging import configure_logging
from hospitality.tools.demo_showroom import build_demo_scene
from hospitality.tools.played_guest_dialog import Budget, DialogResult, DialogRun, run_dialog
from hospitality.tools.played_guest_drill import run_drill
from hospitality.tools.played_guest_hotels import HotelPool, hotel_today
from hospitality.tools.played_guest_roles import Transcript, judge_request, player_request
from hospitality.tools.played_guest_scenarios import (
    LANGUAGES,
    LONG_MAX_TURNS,
    Function,
    Mode,
    Persona,
    Scenario,
    build_matrix,
)
from hospitality.tools.played_guest_showroom import run_visitor_dialog, visitor_judge_request

LOCAL_HOSTS: Final = frozenset({"localhost", "127.0.0.1", "::1"})
DEFAULT_ROLE_MODEL: Final = "claude-sonnet-5"
# Ход гостя — с запасом над замером 02.12 (обычный ход $0,003–0,004, с открытой заявкой
# $0,019: docs/audits/2026-12-02-guest-evals-live-model-audit.md). Резерв шлюза по
# max_tokens завысил бы его вдесятеро.
GUEST_TURN_ESTIMATE_USD: Final = Decimal("0.02")
# Длина реплик образца, по которому считаются резервы игрока и судьи: длинный диалог.
_SAMPLE_GUEST_CHARS: Final = 160
_SAMPLE_BOT_CHARS: Final = 600


def local_refusals(settings: Settings) -> list[str]:
    """Почему здесь запускать нельзя (§2); пустой список — машина разработчика."""
    refusals = []
    if settings.postgres_host not in LOCAL_HOSTS:
        refusals.append(f"база не на этой машине: POSTGRES_HOST={settings.postgres_host}")
    host = urlsplit(settings.public_base_url).hostname or ""
    if host not in LOCAL_HOSTS:
        refusals.append(f"приложение не на этой машине: PUBLIC_BASE_URL={settings.public_base_url}")
    return refusals


def estimate_budget(
    ceiling: Decimal, player_model: str, judge_model: str, showroom_model: str
) -> Budget:
    """Оценки шагов §5: ход — гость (или помощник витрины) с игроком, диалог — ходы и судья.

    Резерв шлюза по `max_tokens`: у помощника витрины он 300 токенов — оценка близка к
    настоящей цене хода, а не вдесятеро выше, как у гостя.
    """
    sample = Scenario(Function.CALL_HUMAN, "en", Persona.LONG)
    visitor = Scenario(Function.SHOWROOM_GROUP, "en", Persona.LONG)
    transcript: Transcript = []
    for _ in range(LONG_MAX_TURNS):
        transcript += [("guest", "г" * _SAMPLE_GUEST_CHARS), ("bot", "б" * _SAMPLE_BOT_CHARS)]
    reserve = gateway_service._reserve_usd
    player = reserve(player_request(sample, transcript), player_model)
    today = hotel_today()
    judges = (
        judge_request(sample, "requests", transcript, "x" * 120),
        visitor_judge_request(visitor, today, transcript, "x" * 400),
    )
    assistant = showroom_request(
        "x" * MAX_TEXT_LENGTH, scene=build_demo_scene(), audience="group", today=today
    )
    return Budget(
        ceiling_usd=ceiling,
        turn_usd=GUEST_TURN_ESTIMATE_USD + player,
        judge_usd=max(reserve(request, judge_model) for request in judges),
        showroom_turn_usd=reserve(assistant, showroom_model) + player,
    )


def plan_lines(scenarios: Sequence[Scenario], budget: Budget) -> list[str]:
    total = sum((budget.dialog_usd(scenario) for scenario in scenarios), Decimal(0))
    turns = sum(scenario.max_turns for scenario in scenarios)
    lines = [
        f"Диалогов: {len(scenarios)}, ходов гостя не больше {turns}",
        f"Оценка хода (гость ${GUEST_TURN_ESTIMATE_USD} + игрок): ${budget.turn_usd:.4f}; "
        f"судья на диалог: ${budget.judge_usd:.4f}",
    ]
    if any(scenario.showroom for scenario in scenarios):
        lines.append(f"Ход посетителя витрины (помощник + игрок): ${budget.showroom_turn_usd:.4f}")
    lines.append(
        f"Верхняя оценка прогона: ${total:.2f} — все ходы до предела; обычно диалог короче"
    )
    return lines


def result_line(result: DialogResult) -> str:
    if result.stopped_by_ceiling and not result.transcript:
        return f"⬜ {result.scenario.label} — не прогнано: потолок"
    mark = "✗" if result.failures else "✓"
    flags = result.verdict.flags if result.verdict is not None else []
    detail = "; ".join([*result.failures, *(f"судья: {flag}" for flag in flags)])
    turns = sum(speaker == "guest" for speaker, _ in result.transcript)
    tail = f" — {detail}" if detail else ""
    cost = f"${result.cost_usd:.4f}"
    return f"{mark} {result.scenario.label} · {result.end} · ходов {turns} · {cost}{tail}"


def summary_lines(results: Sequence[DialogResult], not_run: int) -> list[str]:
    lines = ["Итог по функциям: диалогов · ✗ по эффекту · пометок судьи · $"]
    for function in Function:
        ours = [result for result in results if result.scenario.function is function]
        if not ours:
            continue
        failed = sum(bool(result.failures) for result in ours)
        flagged = sum(bool(result.verdict and result.verdict.flags) for result in ours)
        spent = sum((result.cost_usd for result in ours), Decimal(0))
        lines.append(f"  {function.value}: {len(ours)} · {failed} · {flagged} · ${spent:.4f}")
    spent = sum((result.cost_usd for result in results), Decimal(0))
    lines.append(f"Потрачено: ${spent:.4f}; не прогнано диалогов: {not_run}")
    return lines


async def run_scenarios(
    scenarios: Sequence[Scenario],
    *,
    mode: Mode,
    budget: Budget,
    player: LlmProvider,
    referee: LlmProvider,
    guest: LlmProvider | None,
    out: Path | None,
    showroom: LlmProvider | None = None,
) -> tuple[list[DialogResult], int]:
    """Диалоги по порядку; потолок останавливает прогон, остальное — «не прогнано».

    `showroom` подменяет модель помощника витрины (тесты); None — `LLM_MODEL_SHOWROOM`.
    """
    app = create_app()
    if guest is not None:
        app.dependency_overrides[get_web_llm_provider] = lambda: guest
    if showroom is not None:
        app.dependency_overrides[get_showroom_llm_provider] = lambda: showroom
    dialog_run = DialogRun(
        app=app,
        mode=mode,
        player=player,
        referee=referee,
        pool=HotelPool(started_at=utc_now()),
        budget=budget,
    )
    results: list[DialogResult] = []
    for index, scenario in enumerate(scenarios):
        run = partial(run_visitor_dialog if scenario.showroom else run_dialog, dialog_run)
        result = await run(scenario, index)
        print(result_line(result), flush=True)
        started = bool(result.transcript or result.failures)
        if started:
            results.append(result)
            if out is not None:
                _append_jsonl(out, result)
        if result.stopped_by_ceiling:
            print(f"СТОП: потолок ${budget.ceiling_usd}", flush=True)
            return results, len(scenarios) - index - started
    return results, 0


def _append_jsonl(out: Path, result: DialogResult) -> None:
    record = {
        "scenario": result.scenario.label,
        "hotel": result.hotel,
        "end": result.end,
        "failures": result.failures,
        "verdict": None if result.verdict is None else asdict(result.verdict),
        "cost_usd": result.cost_usd,
        "transcript": result.transcript,
    }
    with out.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")


def _parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--mode", choices=get_args(Mode), required=True)
    parser.add_argument("--functions", default=",".join(function.value for function in Function))
    parser.add_argument("--languages", default=",".join(LANGUAGES))
    parser.add_argument("--personas", default=",".join(persona.value for persona in Persona))
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--guest-model", default=None, help="по умолчанию — LLM_MODEL")
    parser.add_argument("--player-model", default=DEFAULT_ROLE_MODEL)
    parser.add_argument("--judge-model", default=DEFAULT_ROLE_MODEL)
    parser.add_argument("--ceiling", type=Decimal, default=None, help="потолок прогона, $")
    parser.add_argument("--plan", action="store_true", help="число диалогов и цена, без вызовов")
    parser.add_argument("--out", type=Path, default=None, help="диалоги и вердикты, JSONL")
    parser.add_argument(
        "--drill-budget", action="store_true", help="учебная тревога по деньгам, $0 (§6)"
    )
    return parser.parse_args(argv)


def _scenarios(args: argparse.Namespace) -> list[Scenario]:
    functions = tuple(Function(item) for item in args.functions.split(","))
    languages = tuple(item for item in args.languages.split(",") if item in LANGUAGES)
    personas = tuple(Persona(item) for item in args.personas.split(","))
    return build_matrix(functions, languages, personas, args.repeat)


def _roles(args: argparse.Namespace, *, paid: bool) -> tuple[LlmProvider, LlmProvider]:
    """Игрок и судья; прогону без модели — Fake-адаптер: ключ провайдера ему не нужен."""
    if not paid:
        idle = MockLlmProvider(text="")  # проходы по HTTP игрока и судью не зовут
        return idle, idle
    return build_provider(args.player_model), build_provider(args.judge_model)


def main(argv: Sequence[str] | None = None) -> int:
    # Отчёт читает человек в терминале, а логи — тот же stdout (как у `effects_run`).
    configure_logging("WARNING")
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    os.environ["ENABLE_SERVICE_REQUESTS"] = "true" if args.mode == "requests" else "false"
    get_settings.cache_clear()
    settings = get_settings()
    refusals = local_refusals(settings)
    if refusals:
        print("Отказ: проход «гость по API» — только локально.\n" + "\n".join(refusals))
        return 2
    if args.drill_budget:
        report = asyncio.run(run_drill())
        print("\n".join(report.lines()))
        return 0 if report.passed else 1
    scenarios = _scenarios(args)
    guest_model = args.guest_model or settings.llm_model
    if not settings.llm_model_showroom:
        # Помощник витрины на этой машине выключен — модель гостя, как на staging (spec 0069).
        os.environ["LLM_MODEL_SHOWROOM"] = guest_model
        get_settings.cache_clear()
        settings = get_settings()
    showroom_model = settings.llm_model_showroom
    budget = estimate_budget(
        args.ceiling or Decimal(0), args.player_model, args.judge_model, showroom_model
    )
    print(
        f"Сыгранный гость · режим {args.mode} · гость {guest_model} · витрина {showroom_model}"
        f" · игрок {args.player_model} · судья {args.judge_model} · ENABLE_UNANSWERED_QUESTIONS="
        f"{settings.enable_unanswered_questions}"
        f" · ENABLE_GUEST_REQUEST_PHOTOS={settings.enable_guest_request_photos}"
        f" · ENABLE_GUEST_DOCUMENTS={settings.enable_guest_documents}"
    )
    print("\n".join(plan_lines(scenarios, budget)))
    if args.plan:
        return 0
    paid = any(not scenario.walk for scenario in scenarios)
    if paid and (args.ceiling is None or args.ceiling <= 0):
        print("Отказ: платный прогон — только с потолком --ceiling (spec 0090 §5).")
        return 2
    player, referee = _roles(args, paid=paid)
    results, not_run = asyncio.run(
        run_scenarios(
            scenarios,
            mode=args.mode,
            budget=budget,
            player=player,
            referee=referee,
            guest=build_provider(args.guest_model) if args.guest_model else None,
            out=args.out,
        )
    )
    print("\n".join(summary_lines(results, not_run)))
    return 1 if not_run or any(result.flagged for result in results) else 0


if __name__ == "__main__":  # pragma: no cover — точка входа; логика покрыта тестами
    raise SystemExit(main())
