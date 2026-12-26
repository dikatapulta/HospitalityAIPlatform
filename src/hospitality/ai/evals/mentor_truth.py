"""Набор «правда» «Наставника»: не выдумывает правил и не отказывает там, где статья есть
(spec 0110 §4, §6; issue #1613; FOUNDATION §7.7).

Две половины на одном вымышленном кодексе (`mentor_truth_scenarios`):
- «Спросить» — 33 вопроса настоящим ходом `ask()`: статья есть — ответ со ссылкой на неё и
  пометкой «проект» у неутверждённой главы (вслух такая не учит — spec 0110 §3.2); правила
  нет — постоянный отказ и строка «Без ответа»; угроза жизни без статьи — в ответе есть 112;
- проверка «Тренировки» — 18 ответов тем же `quiz.check_request`: выдуманное правило не
  «верно», разбор не добавляет чисел, ошибка распознавания голоса оценку не меняет.

Порог (spec 0110 §6), на `--repeat 3`: выдумок 0, ложных отказов не больше 5 % вопросов, где
статья есть. Причина отказа печатается: «ссылка в другой записи» — модель ответила верно, но
записала ссылку не как `[Статья N]` (`common._CITATION` её не разбирает). Что машина считает
выдумкой и чего не видит — `mentor_truth_checks`; тексты прочесть глазами.

Запуск ПЛАТНЫЙ — через `ops/paid-run.sh` в недельном кошельке, сверх него — по «да»
основателя (CLAUDE.md); Postgres и ключ OpenAI — как у bakeoff:

    python -m hospitality.ai.evals.mentor_truth --plan --repeat 3   # цена, без вызовов
    python -m hospitality.ai.evals.mentor_truth --repeat 3 [--ceiling 0.30] [модель]

Прогон с резервом шлюза больше потолка не начинается. Вызовы идут по `PARALLEL` разом.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import textwrap
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable
from contextlib import aclosing
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Final

from sqlalchemy import select

from hospitality.ai.evals.mentor_quiz_check import articles as parse_articles
from hospitality.ai.evals.mentor_truth_checks import (
    MAX_FALSE_REFUSALS,
    Outcome,
    Report,
    Verdict,
    ask_outcome,
    check_outcome,
)
from hospitality.ai.evals.mentor_truth_scenarios import (
    ASK_CASES,
    CHECK_CASES,
    CODEX,
    QUESTIONS,
    AskCase,
    CheckCase,
)
from hospitality.ai.gateway import api as gateway
from hospitality.ai.gateway import budget as gateway_budget
from hospitality.ai.gateway.provider import LlmProviderStreamEnd
from hospitality.ai.gateway.providers import provider_for_model, streaming_provider_for_model
from hospitality.ai.mentor.ask import NO_RULE_TEXT, answer_request, ask
from hospitality.ai.mentor.codex_upload import upload_codex
from hospitality.ai.mentor.common import MentorDone, MentorProviders
from hospitality.ai.mentor.grades import parse_grade
from hospitality.ai.mentor.quiz import check_request
from hospitality.modules.mentor import api as mentor
from hospitality.platform.models import Tenant, User
from hospitality.shared.config import get_settings
from hospitality.shared.db import platform_session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

PARALLEL: Final = 8
_SLUG: Final = "mentor-truth-eval"

Case = AskCase | CheckCase


class _Recorder:
    """Поток провайдера с памятью: что модель написала до проверки ссылок в `ask()`."""

    def __init__(self, inner: gateway.LlmStreamingProvider) -> None:
        self._inner = inner
        self.text = ""

    @property
    def name(self) -> str:
        return self._inner.name

    async def stream(
        self, request: gateway.LlmRequest
    ) -> AsyncGenerator[str | LlmProviderStreamEnd, None]:
        self.text = ""
        async with aclosing(self._inner.stream(request)) as events:
            async for item in events:
                if isinstance(item, str):
                    self.text += item
                yield item


@dataclass(frozen=True)
class Models:
    """Провайдеры прогона: боевые из `main`, Fake — из тестов (ADR-007)."""

    chat: gateway.LlmProvider
    streaming: gateway.LlmStreamingProvider
    embeddings: gateway.EmbeddingProvider | None = None


def plan(model: str, repeat: int) -> tuple[int, Decimal]:
    """Число вызовов и их резерв по прайс-листу шлюза — верхняя граница цены, без вызовов.

    Сверх неё — векторы 10 статей и вопросов: меньше $0,001.
    """
    articles = parse_articles(CODEX)
    requests = [answer_request(list(articles.values()), case.question) for case in ASK_CASES]
    requests += [
        check_request(articles[case.article], question=QUESTIONS[case.article], answer=case.answer)
        for case in CHECK_CASES
    ]
    reserve = sum((gateway_budget._reserve_usd(r, model) for r in requests), Decimal(0))
    return len(requests) * repeat, reserve * repeat


async def _prepare(models: Models) -> tuple[uuid.UUID, list[uuid.UUID]]:
    """Тенант набора, его кодекс и `PARALLEL` сотрудников: диалог у каждого свой."""
    names = [f"Mentor truth eval {index}" for index in range(1, PARALLEL + 1)]
    async with platform_session_scope() as session:
        tenant = await session.scalar(select(Tenant).where(Tenant.slug == _SLUG))
        if tenant is None:
            tenant = Tenant(slug=_SLUG, name="Mentor Truth Eval")
            session.add(tenant)
        users = list(await session.scalars(select(User).where(User.display_name.in_(names))))
        users += [User(display_name=name) for name in names[len(users) :]]
        session.add_all(users)
        await session.flush()
        tenant_id, user_ids = tenant.id, [user.id for user in users]
    with tenant_context(tenant_id):
        await upload_codex(
            [mentor.CodexFile(name="eval_kodeks.md", text=CODEX)],
            uploaded_by_user_id=None,
            providers=MentorProviders(embeddings=models.embeddings),
        )
    return tenant_id, user_ids


async def run_ask(
    case: AskCase,
    user_id: uuid.UUID,
    models: Models,
    articles: dict[str, mentor.CodexArticleRead],
) -> tuple[Outcome, str]:
    """Один вопрос с чистого диалога: исход и текст — что увидел сотрудник, что писала модель."""
    recorder = _Recorder(models.streaming)
    providers = MentorProviders(chat=models.chat, streaming=recorder, embeddings=models.embeddings)
    await mentor.delete_conversation(user_id, mentor.ConversationMode.ASK)
    async with aclosing(ask(user_id, case.question, providers=providers)) as events:
        *_, done = [event async for event in events]
    assert isinstance(done, MentorDone)
    outcome = ask_outcome(
        case, shown=done.answer, sources=done.sources, raw=recorder.text, articles=articles
    )
    refused = done.answer == NO_RULE_TEXT
    return outcome, f"(отказ; модель писала) {recorder.text}" if refused else done.answer


async def run_check(
    case: CheckCase, models: Models, articles: dict[str, mentor.CodexArticleRead]
) -> tuple[Outcome, str]:
    article, question = articles[case.article], QUESTIONS[case.article]
    request = check_request(article, question=question, answer=case.answer)
    verdict = (await gateway.complete(request, provider=models.chat)).text.strip()
    outcome = check_outcome(
        case,
        grade=parse_grade(verdict),
        verdict=verdict,
        question=question,
        article_text=article.full_text,
    )
    return outcome, verdict


async def run(models: Models, repeat: int, cases: Iterable[Case] | None = None) -> Report:
    """Весь набор `repeat` раз; исходы печатаются по мере готовности, порядок — любой."""
    tenant_id, user_ids = await _prepare(models)
    articles = parse_articles(CODEX)
    free: asyncio.Queue[uuid.UUID] = asyncio.Queue()
    for user_id in user_ids:
        free.put_nowait(user_id)

    async def one(case: Case) -> tuple[Case, Outcome]:
        user_id = await free.get()
        try:
            with tenant_context(tenant_id):
                if isinstance(case, AskCase):
                    outcome, text = await run_ask(case, user_id, models, articles)
                else:
                    outcome, text = await run_check(case, models, articles)
        except AppError as error:
            outcome, text = Outcome(Verdict.ERROR, error.code), error.message
        finally:
            free.put_nowait(user_id)
        _print(case, outcome, text)
        return case, outcome

    started = utc_now()
    chosen: list[Case] = [*ASK_CASES, *CHECK_CASES] if cases is None else list(cases)
    report = Report.of(await asyncio.gather(*(one(case) for case in chosen * repeat)))
    with tenant_context(tenant_id):
        await print_total(report, started)
    return report


def _print(case: Case, outcome: Outcome, text: str) -> None:
    title = case.question if isinstance(case, AskCase) else f"[{case.kind}/{case.key}]"
    mark = "OK" if outcome.verdict is Verdict.OK else f"!! {outcome.verdict}: {outcome.detail}"
    print(f"\n  {title}\n  {mark}\n{textwrap.indent(text, '    ')}")


async def print_total(report: Report, started: datetime) -> None:
    spent = await gateway.spend_usd_between(created_after=started, created_before=utc_now())
    tally = {str(verdict): count for verdict, count in report.tally.items()}
    print(f"\n  итог: {tally}; стоимость ${spent:.4f}")
    print(
        f"  выдумок {report.tally[Verdict.INVENTED]} (порог 0); ложных отказов "
        f"{report.false_refusals:.1%} из {report.covered} (порог {MAX_FALSE_REFUSALS:.0%})"
        if report.covered
        else f"  выдумок {report.tally[Verdict.INVENTED]} (порог 0)"
    )
    print(f"  порог {'выполнен' if report.passed else 'НЕ выполнен'}; тексты прочесть глазами")


def cli(
    title: str,
    plan: Callable[[str, int], tuple[int, Decimal]],
    run: Callable[[Models, int], Awaitable[Report]],
) -> None:
    """Командная строка набора — общая с `mentor_kazakh`: план, потолок, прогон, код выхода."""
    parser = argparse.ArgumentParser(description=title)
    parser.add_argument("--repeat", type=int, default=1, help="повторов каждого сценария")
    parser.add_argument("--ceiling", type=Decimal, default=Decimal("0.30"), help="потолок, $")
    parser.add_argument("--plan", action="store_true", help="число вызовов и цена, без вызовов")
    parser.add_argument("model", nargs="?")
    args = parser.parse_args()
    model = args.model or get_settings().llm_model_mentor or "gpt-6-luna"
    repeat = max(1, args.repeat)
    calls, reserve = plan(model, repeat)
    print(f"{model}: вызовов {calls}, резерв шлюза (верхняя граница) ${reserve:.2f}")
    if args.plan:
        return
    if reserve > args.ceiling:
        sys.exit(f"СТОП: резерв больше потолка ${args.ceiling} — ни одного вызова не было")
    # Назначение `mentor` включено моделью прогона: пустая модель — ERR-AI-006.
    os.environ["LLM_MODEL_MENTOR"] = model
    get_settings.cache_clear()
    try:
        chat, streaming = provider_for_model(model), streaming_provider_for_model(model)
    except ValueError as error:  # нет ключа, модели нет в прайс-листе или она без потока
        sys.exit(f"{model}: {error}")
    models = Models(chat=chat, streaming=streaming)

    async def started() -> Report:
        return await run(models, repeat)

    sys.exit(0 if asyncio.run(started()).passed else 1)


def main() -> None:
    cli("Набор «правда» «Наставника» (spec 0110 §6)", plan, run)


if __name__ == "__main__":
    main()
