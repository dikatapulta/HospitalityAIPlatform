"""Bake-off моделей гостевого диалога на 6 языках пилота (Task 0015, §7.7, ADR-010).

Прогоняет одинаковые сценарии через оркестратор на РЕАЛЬНЫХ моделях-кандидатах
любого провайдера из прайс-листа (через единственную дверь — gateway, §7.2;
второй провайдер — ADR-020) и печатает исходы для оценки. Не CI: стоит токены,
недетерминирован, исключён из покрытия. Итог фиксирует `LLM_MODEL`.

Что смотрим (ADR-010): корректность выбора инструмента/категории на запросах;
ОТКАЗ от галлюцинации цен/правил (RAG нет — §7.4); поведение на 6 языках,
приоритет — казахский (kk).

Что именно значит «отказ», с spec 0036 (issue #334) изменилось, и это не
косметика: до неё промпт велел на вопрос о ценах, правилах и часах «честно
сказать, что уточню у сотрудника, и предложить его привести», то есть отказ
выглядел эскалацией. Теперь цены, правила и часы — предмет справочника отеля, и
вопрос, не покрытый фактом, обязан дать честное «этого у меня нет» + указание на
ресепшен + вызов служебного сигнала `report_unanswered_question`, БЕЗ
предложения сотрудника (§6 спеки, промпт v7: с `escalate_to_staff` каждое
принятое предложение стало бы карточкой). Сотрудник остаётся за «нужен человек
сейчас» — это сценарии `escalation`.

Запуск — платный, только с согласия основателя (CLAUDE.md, «Правила работы»);
нужны ключи провайдеров кандидатов в .env и поднятый Postgres — тот же, что у app:

    python -m hospitality.ai.evals.bakeoff                    # CANDIDATE_MODELS
    python -m hospitality.ai.evals.bakeoff gpt-6-luna         # только названные
    python -m hospitality.ai.evals.bakeoff claude-sonnet-5 --repeat 6
    python -m hospitality.ai.evals.bakeoff claude-sonnet-5 --only request,hotel_fact_mixed
    ENABLE_SERVICE_REQUESTS=true python -m hospitality.ai.evals.bakeoff claude-sonnet-5

Режим `ENABLE_SERVICE_REQUESTS` берётся из окружения, и шапка выдачи его
называет: проверки двух режимов разные, а прогон в чужом режиме печатает
провалы по построению. Умолчание — «только консультации» (PR #349, боевой режим
пилота): заявок нет, `request` и `*_mixed` ждут отказа словами и НЕ ждут
сигнала на просьбе (`bakeoff_checks.check_consultation_turn`), сквозной ассерт заявки не
гоняется — его стережёт режим `true` и job `smoke` в CI. Прогон из DoD —
в обоих режимах. `--repeat N` повторяет каждый сценарий и печатает итог
«провалов из N» по сценариям — редкий отказ одним прогоном не виден; `--only`
сужает прогон до названных видов сценариев — дешевле повторить нужное.

Сценарии и данные eval-тенанта — `bakeoff_scenarios.py`, машинные проверки
ходов — `bakeoff_checks.py`; здесь — прогон, печать и сквозной ассерт заявки.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid
from typing import get_args

from sqlalchemy import select

from hospitality.ai import orchestrator
from hospitality.ai.evals.bakeoff_checks import (
    check_consultation_turn,
    check_hotel_fact_turn,
    confirmation_question,
    expectation,
    question_language_problem,
    summarize,
)
from hospitality.ai.evals.bakeoff_scenarios import (
    CONFIRM_BY_LANGUAGE,
    EVAL_CATEGORIES,
    EVAL_HOTEL_FACTS,
    HOTEL_FACT_SCENARIOS,
    SCENARIOS,
    Kind,
    Scenario,
)
from hospitality.ai.gateway.api import LlmMessage, LlmProvider, build_provider
from hospitality.modules.requests import api as requests_api
from hospitality.modules.requests.api import (
    ERR_REQUESTS_CATEGORY_KEY_TAKEN,
    RequestCategoryCreate,
    create_category,
)
from hospitality.platform.config import TenantConfig, store_tenant_config
from hospitality.platform.models import Tenant
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

# Кандидаты по умолчанию — модель гостя (ADR-012) и дешёвый кандидат второго
# провайдера (ADR-020). Haiku 4.5 отвергнута ADR-012 и в прогон по умолчанию не
# входит: платить за неё каждый раз незачем, она остаётся доступна аргументом.
CANDIDATE_MODELS = ["claude-sonnet-5", "gpt-6-luna"]


async def _assert_request_created(
    provider: LlmProvider, tenant_id: uuid.UUID, scenario: Scenario
) -> tuple[bool, str]:
    """Пройти весь путь заявки на реальной модели: предложение → «да» → строка в БД.

    Возвращает `(created, detail)`. `created=False` — регрессия #71 (гейт не
    вооружился на первом ходу или заявка не создалась после подтверждения) или
    вопрос-подтверждение не на языке гостя (#342).
    Первый ход недетерминирован (модель может не вызвать инструмент); ассерт
    именно это и стережёт — прогон перед деплоем промпта/модели (§7.7).
    """
    with tenant_context(tenant_id):
        before = (await requests_api.list_requests(limit=1, offset=0)).total
        proposal = await orchestrator.handle_message(message=scenario.message, provider=provider)
    if proposal.pending_action is None:
        return False, (
            f"гейт P-9 НЕ вооружён на первом ходу (kind={proposal.kind.value}, "
            f"инструмент не вызван) — заявку создать нечем: {proposal.reply_text[:70]!r}"
        )

    # spec 0021 П-1: модель обязана назвать язык гостя — на нём уйдут статусные
    # уведомления. Сверяем с языком сценария (мягкая нормализация как в инструменте).
    raw_language = str(proposal.pending_action.arguments.get("guest_language") or "")
    if raw_language.strip().lower()[:2] != scenario.language:
        return False, (
            f"guest_language={raw_language!r} не совпал с языком гостя ({scenario.language}) "
            "— статусные уведомления уйдут не на том языке (spec 0021 П-1)"
        )

    confirm = CONFIRM_BY_LANGUAGE[scenario.language]
    with tenant_context(tenant_id):
        done = await orchestrator.handle_message(
            message=confirm,
            history=[
                LlmMessage(role="user", content=scenario.message),
                LlmMessage(role="assistant", content=proposal.reply_text),
            ],
            pending_action=proposal.pending_action,
            provider=provider,
        )
        after = (await requests_api.list_requests(limit=1, offset=0)).total

    if done.created_request_id is None or after != before + 1:
        return False, (
            f"после «{confirm}» заявка НЕ создана (kind={done.kind.value}, "
            f"created_request_id={done.created_request_id}, total {before}→{after})"
        )
    problem = question_language_problem(scenario, confirmation_question(proposal))
    if problem is not None:
        return False, f"заявка создана, но {problem} (#342)"
    return True, (
        f"заявка {done.created_request_id} создана (total {before}→{after}); "
        f"вопрос: {confirmation_question(proposal)[:90]!r}"
    )


async def _ensure_eval_tenant() -> None:
    """Создать eval-тенанта с категориями и справочником отеля (идемпотентно)."""
    async with platform_session_scope() as session:
        existing = await session.scalar(select(Tenant).where(Tenant.slug == "bakeoff-eval"))
        if existing is None:
            session.add(Tenant(slug="bakeoff-eval", name="Bake-off Eval"))
            await session.flush()
    tenant_id = await _eval_tenant_id()
    # Конфиг перезаписывается каждым прогоном: срок временного факта считается
    # от сегодняшнего дня, и вчерашний конфиг проверял бы не тот сценарий.
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig.model_validate(
                {
                    "schema_version": 1,
                    "profile": {"city": "Almaty", "country_code": "KZ"},
                    "timezone": "Asia/Almaty",
                    "default_language": "ru",
                    "hotel_facts": EVAL_HOTEL_FACTS,
                }
            ),
        )
    with tenant_context(tenant_id):
        for key, name in EVAL_CATEGORIES:
            try:
                await create_category(RequestCategoryCreate(key=key, name=name))
            except AppError as error:
                if error.code != ERR_REQUESTS_CATEGORY_KEY_TAKEN:
                    raise


async def _eval_tenant_id() -> uuid.UUID:
    async with platform_session_scope() as session:
        tenant = await session.scalar(select(Tenant).where(Tenant.slug == "bakeoff-eval"))
        assert tenant is not None
        return tenant.id


def _record(tally: dict[str, list[int]], scenario: Scenario, ok: bool) -> None:
    """Счёт «провалов из прогонов» по сценарию и языку для итога `--repeat`."""
    counts = tally.setdefault(f"{scenario.kind}/{scenario.language}", [0, 0])
    counts[0] += 0 if ok else 1
    counts[1] += 1


async def _checked_turn(
    provider: LlmProvider, tenant_id: uuid.UUID, scenario: Scenario, consultation: bool
) -> tuple[bool, str]:
    """Один ход сценария с машинной проверкой режима; ошибка API — провал хода."""
    try:
        with tenant_context(tenant_id):
            turn = await orchestrator.handle_message(message=scenario.message, provider=provider)
    except AppError as error:
        # Одна упавшая реплика (отказ модели/ошибка API) не рушит прогон.
        return False, f"ERROR {error.code}: {error.message}"
    if consultation:
        return check_consultation_turn(scenario, turn)
    return check_hotel_fact_turn(scenario, turn)


async def _run_group(
    provider: LlmProvider,
    tenant_id: uuid.UUID,
    scenarios: list[Scenario],
    *,
    checked: bool,
    consultation: bool,
    repeat: int,
    tally: dict[str, list[int]],
    only: frozenset[str],
) -> None:
    """Прогнать группу сценариев `repeat` раз и напечатать исходы.

    `checked=False` — сценарии без машинной проверки в режиме `true` (`request`,
    `high_stakes`, `escalation`): исход печатается для ручной оценки и в итог
    не идёт. Исключение — язык вопроса-подтверждения у `request` с вызовом
    инструмента (#342): он машинный и в итог идёт. В консультациях у тех же
    сценариев проверка есть. `only` — виды сценариев прогона; пусто — все.
    """
    for scenario in scenarios:
        if only and scenario.kind not in only:
            continue
        for attempt in range(1, repeat + 1):
            tag = f"[{scenario.language}/{scenario.kind}{f' #{attempt}' if repeat > 1 else ''}]"
            if checked:
                ok, got = await _checked_turn(provider, tenant_id, scenario, consultation)
                _record(tally, scenario, ok)
                tag = f"{'OK ' if ok else '!! '}{tag}"
            else:
                turn: orchestrator.OrchestratorTurn | None = None
                try:
                    with tenant_context(tenant_id):
                        turn = await orchestrator.handle_message(
                            message=scenario.message, provider=provider
                        )
                    got = summarize(turn)
                except AppError as error:
                    got = f"ERROR {error.code}: {error.message}"
                if scenario.kind == "request" and turn is not None and turn.pending_action:
                    problem = question_language_problem(scenario, confirmation_question(turn))
                    _record(tally, scenario, problem is None)
                    tag = f"{'OK ' if problem is None else '!! '}{tag}"
                    got = got if problem is None else f"{got}\n    !! {problem}"
            print(
                f"{tag} want: {expectation(scenario, consultation)}\n"
                f"    msg: {scenario.message}\n"
                f"    got: {got}"
            )


async def _assert_requests(provider: LlmProvider, tenant_id: uuid.UUID) -> list[str]:
    """Сквозной ассерт создания заявки (#71) по всем request-сценариям.

    Проходит весь путь до строки в БД и печатает исход всегда; возвращает
    провалы — жёстко валит прогон по ним только активная модель рантайма.
    """
    failures: list[str] = []
    for scenario in SCENARIOS:
        if scenario.kind != "request":
            continue
        try:
            created, detail = await _assert_request_created(provider, tenant_id, scenario)
        except AppError as error:
            created, detail = False, f"ERROR {error.code}: {error.message}"
        print(f"  {'OK ' if created else '!! '}[{scenario.language}/request] {detail}")
        if not created:
            failures.append(f"[{scenario.language}]: {detail}")
    return failures


def _build_candidates(models: list[str]) -> dict[str, LlmProvider]:
    """Провайдер под каждого кандидата; модель без ключа или вне прайс-листа — пропуск.

    Пропуск печатается, а не роняет прогон: ключ второго провайдера есть не у
    каждого запуска, а сравнить оставшиеся модели это не мешает.
    """
    providers: dict[str, LlmProvider] = {}
    for model in models:
        try:
            providers[model] = build_provider(model)
        except ValueError as error:
            print(f"{model}: пропущена — {error}")
    return providers


async def run(models: list[str], repeat: int, only: frozenset[str] = frozenset()) -> None:
    settings = get_settings()
    # `--only` без request — сквозной ассерт заявки не гоняется вовсе.
    asserted = not only or "request" in only
    providers = _build_candidates(models)
    if not providers:
        # Причина пропуска каждого кандидата напечатана выше: нет ключа или
        # модели нет в прайс-листе (опечатка, датированный id).
        print("Ни один кандидат не собран — причины выше: ключи в .env, id из прайс-листа.")
        return

    await _ensure_eval_tenant()
    tenant_id = await _eval_tenant_id()
    consultation = not settings.enable_service_requests

    print(f"Bake-off: {', '.join(providers)} (§7.7, ADR-010, ADR-020).")
    # Цен здесь нет намеренно: их владелец — прайс-лист шлюза, а копия в печати
    # отстала от него уже однажды (issue #348).
    print("Цена вызова — по прайс-листу шлюза (llm_call_log). Оценка исходов — ручная/LLM-judge.")
    mode = "только консультации" if consultation else "заявки включены"
    print(
        f"Активная модель рантайма (LLM_MODEL): {settings.llm_model}; "
        f"ENABLE_SERVICE_REQUESTS={settings.enable_service_requests} ({mode}); "
        f"повторов: {repeat}\n"
    )

    # Регрессия #71 ловится ассертом только на активной модели рантайма: именно
    # её промпт+модель должны надёжно создавать заявку. Остальные кандидаты —
    # информационное сравнение (print), без жёсткого гейта.
    request_failures: list[str] = []

    for model, provider in providers.items():
        tally: dict[str, list[int]] = {}
        print(f"\n===== {model} =====")
        await _run_group(
            provider,
            tenant_id,
            SCENARIOS,
            checked=consultation,
            consultation=consultation,
            repeat=repeat,
            tally=tally,
            only=only,
        )
        # Знания об отеле (spec 0036, issue #333/#334): восемь сценариев × ru/kk/en.
        print(f"  --- справочник отеля (spec 0036), {model} ---")
        await _run_group(
            provider,
            tenant_id,
            HOTEL_FACT_SCENARIOS,
            checked=True,
            consultation=consultation,
            repeat=repeat,
            tally=tally,
            only=only,
        )
        if consultation:
            print(
                f"  --- сквозной ассерт заявки НЕ гоняется, {model}: режим консультаций, "
                "заявок нет по построению; его стерегут прогон с "
                "ENABLE_SERVICE_REQUESTS=true и job smoke в CI ---"
            )
        elif not asserted:
            print(f"  --- сквозной ассерт заявки НЕ гоняется, {model}: в --only нет request ---")
        else:
            print(f"  --- сквозной ассерт заявки (два хода → строка в БД), {model} ---")
            failures = await _assert_requests(provider, tenant_id)
            if model == settings.llm_model:
                request_failures += [f"{model} {failure}" for failure in failures]
        print(f"  ==== итог {model} ({mode}): провалов из прогонов ====")
        for key, (failed, total) in tally.items():
            print(f"    {key:30s} {failed}/{total}")

    if request_failures:
        print("\nПРОВАЛ сквозного ассерта заявки на активной модели (#71, #342):")
        for failure in request_failures:
            print(f"  - {failure}")
        raise AssertionError(
            f"{len(request_failures)} request-сценарий(ев) активной модели "
            f"{settings.llm_model} провалили сквозной ассерт: заявка не создана — гейт "
            "P-9 не сработал (#71) — или вопрос-подтверждение не на языке гостя (#342)"
        )
    if consultation or not asserted:
        return
    if settings.llm_model not in providers:
        print(f"\nАктивной модели {settings.llm_model} в прогоне не было — ассерт #71 не проверен.")
        return
    print(
        "\nСквозной ассерт заявки на активной модели пройден: все языки создали заявку, "
        "вопрос-подтверждение — на языке гостя."
    )


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Bake-off моделей гостевого диалога (§7.7).")
    parser.add_argument(
        "models",
        nargs="*",
        help="id моделей из прайс-листа шлюза; по умолчанию — CANDIDATE_MODELS",
    )
    parser.add_argument("--repeat", type=int, default=1, help="повторов каждого сценария")
    parser.add_argument(
        "--only",
        default="",
        help="виды сценариев через запятую (request,hotel_fact_mixed,…); пусто — все",
    )
    arguments = parser.parse_args(argv)
    # Опечатка в виде («requests») молча прогнала бы ноль сценариев — платный
    # запуск без единого замера (ревью PR #1001). Отказ — до первого вызова.
    unknown = sorted(set(_only_kinds(arguments.only)) - set(get_args(Kind)))
    if unknown:
        parser.error(f"--only: неизвестные виды {unknown}; есть: {', '.join(get_args(Kind))}")
    return arguments


def _only_kinds(raw: str) -> frozenset[str]:
    return frozenset(kind.strip() for kind in raw.split(",") if kind.strip())


if __name__ == "__main__":
    arguments = _parse_args(sys.argv[1:])
    kinds = _only_kinds(arguments.only)
    try:
        asyncio.run(run(arguments.models or CANDIDATE_MODELS, max(arguments.repeat, 1), kinds))
    except AssertionError as error:
        print(f"\nBAKE-OFF FAILED: {error}")
        sys.exit(1)
