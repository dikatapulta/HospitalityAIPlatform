"""Ход вопроса «Помощнику» (spec 0094 §3): вопрос сотрудника → ответ по справке и ссылка.

Одна реплика — один вызов шлюза (назначение `staff_help`, своя модель и потолок отеля,
ADR-024), принудительный инструмент `staff_help_reply`, без потока и без цикла
инструментов. Системный промпт `staff_help_v1` — инструкция, страницы каталога и справка
отеля — одинаков для всех сотрудников отеля и целиком идёт префиксом кэша. История —
реплики разговора из браузера (§6: сервер его не хранит); последняя реплика — снимок
учётки, текущая страница ключом каталога и вопрос. Имени, логина и названия отеля в
запросе нет.

Разбор ответа (§3 п. 5): `article = null` — постоянный текст «Не знаю», вопрос — в «Без
ответа», страница отбрасывается; страница вне доступных сотруднику — отброшена
(`staff_help.page_dropped`), как и маршрут «Провести по шагам», закрытый ему (§12,
`staff_help.tour_dropped`); аргументы не прошли схему, оборваны или модель отказалась —
текст «Сейчас недоступен» (`staff_help.bad_reply`). Ошибки шлюза (ERR-AI-001/002/003/006)
уходят вызывающему: текст по коду выбирает кабинет (§3 п. 6).

Переключатель отеля, модель назначения, отметку согласия `anthropic_help` и дневной лимит
сотрудника проверяет вызывающий до `ask()` (§3 п. 1). Текстов вопроса и ответа в логах нет.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Final, Literal

from hospitality.ai.gateway import api as gateway
from hospitality.ai.prompts import load_prompt
from hospitality.ai.staff_help import catalog, guide, tours, unanswered
from hospitality.ai.staff_help.catalog import CatalogPage, PageLink
from hospitality.ai.staff_help.models import QUESTION_MAX_CHARS
from hospitality.ai.staff_help.snapshot import build_snapshot, render_snapshot
from hospitality.ai.staff_help.tours import TourStepView
from hospitality.ai.tools import staff_help_reply
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_staff_help_question

logger = get_logger(module=__name__)

PROMPT_NAME: Final = "staff_help_v2"
# Spec 0094 §3: ответ ≤ 600 знаков; с вынужденным `tool_choice` Haiku 5.5 не думает.
MAX_TOKENS: Final = 600
HISTORY_MAX_TURNS: Final = 6
ANSWER_MAX_CHARS: Final = 1000

# Постоянные тексты сервера (spec 0094 §8, запись founder-review PR #1367): «не знаю»
# модель не пишет — она могла бы смягчить его до догадки.
UNKNOWN_TEXT: Final = (
    "В справке этого нет, а угадывать не буду. Вопрос записал — ответ добавим в справку. "
    "Пока спросите коллегу или менеджера."
)
UNAVAILABLE_TEXT: Final = "Помощник сейчас недоступен. Попробуйте через пару минут."

Outcome = Literal["answered", "unanswered", "error"]


@dataclass(frozen=True)
class HistoryTurn:
    """Прошлая пара разговора из браузера: вопрос и показанный ответ."""

    question: str
    answer: str


@dataclass(frozen=True)
class HelpAnswer:
    reply: str
    link: PageLink | None
    unanswered: bool
    # Шаги «Провести по шагам» со ссылками для отеля сотрудника (§12); пусто — кнопки нет.
    tour: tuple[TourStepView, ...] = ()


def build_system(config: TenantConfig) -> str:
    """Системный промпт отеля — он же префикс кэша: одинаков для всех его сотрудников."""
    pages = "\n".join(f"- {page.key}: {page.about}" for page in hotel_pages(config))
    walks = "\n".join(
        f"- {tour.key} (page {tour.page}): {tour.about}" for tour in tours.hotel_tours(config)
    )
    articles = guide.render_guide(guide.articles_for(config))
    return (
        load_prompt(PROMPT_NAME)
        .replace("{pages}", pages or "(none)")
        .replace("{tours}", walks or "(none)")
        .replace("{guide}", articles or "(empty)")
    )


def hotel_pages(config: TenantConfig) -> list[CatalogPage]:
    """Страницы, которые у отеля бывают хоть у кого-то: раздел включён и открыт набором.

    Уровень сотрудника сюда не входит — иначе перечень разбил бы кэш между сотрудниками.
    """
    return [page for page in catalog.CATALOG if catalog.hotel_allows(page, config)]


def build_request(
    config: TenantConfig,
    *,
    account: str,
    current_page: str | None,
    question: str,
    history: Sequence[HistoryTurn] = (),
) -> gateway.LlmRequest:
    """Запрос одного вопроса — один на кабинет и на evals."""
    system = build_system(config)
    messages: list[gateway.LlmMessage] = []
    for turn in list(history)[-HISTORY_MAX_TURNS:]:
        messages.append(gateway.LlmMessage(role="user", content=_question(turn.question)))
        messages.append(
            gateway.LlmMessage(role="assistant", content=turn.answer[:ANSWER_MAX_CHARS] or "—")
        )
    messages.append(
        gateway.LlmMessage(
            role="user",
            content=(
                f"<account>\n{account}\n</account>\n"
                f"<current_page>{current_page or 'none'}</current_page>\n"
                f"{_question(question)}"
            ),
        )
    )
    return gateway.LlmRequest(
        system=system,
        system_cache_prefix=system,
        messages=messages,
        tools=[
            staff_help_reply.build_spec(
                [article.key for article in guide.articles_for(config)],
                [page.key for page in hotel_pages(config)],
                [tour.key for tour in tours.hotel_tours(config)],
            )
        ],
        forced_tool=staff_help_reply.NAME,
        max_tokens=MAX_TOKENS,
        purpose="staff_help",
    )


async def ask(  # noqa: PLR0913 — вопрос, разговор и страница приходят с одного запроса
    staff: StaffContext,
    config: TenantConfig,
    *,
    question: str,
    history: Sequence[HistoryTurn] = (),
    page_path: str | None = None,
    provider: gateway.LlmProvider | None = None,
) -> HelpAnswer:
    """Ответ сотруднику (внутри `tenant_context` его отеля, P-4)."""
    question = question.strip()[:QUESTION_MAX_CHARS]
    if not question:
        raise ValueError("ask: empty question")
    available = await catalog.available_pages(staff, config)
    snapshot = await build_snapshot(staff, config, available)
    current = catalog.current_page_key(page_path or "", staff.tenant_slug, available)
    request = build_request(
        config,
        account=render_snapshot(snapshot),
        current_page=current,
        question=question,
        history=history,
    )
    try:
        response = await gateway.complete_whole(request, provider=provider)
    except AppError as error:
        if error.code != gateway.ERR_AI_INCOMPLETE_ANSWER:
            record_staff_help_question("error")
            raise
        return _bad_reply("incomplete")
    call = next((c for c in response.tool_calls if c.name == staff_help_reply.NAME), None)
    reply = staff_help_reply.parse(call.arguments) if call is not None else None
    if reply is None:
        return _bad_reply("schema" if call is not None else "no_tool_call")
    if reply.article is not None and reply.article not in _article_keys(config):
        return _bad_reply("unknown_article")
    if reply.article is None:
        await unanswered.record_unanswered(question)
        return _finish("unanswered", UNKNOWN_TEXT, None, article=None, page=None, dropped=False)
    if not reply.reply:
        return _bad_reply("empty")
    page = next((p for p in available if p.key == reply.page), None)
    dropped = reply.page is not None and page is None
    if dropped:
        logger.warning("staff_help.page_dropped", page=reply.page)
    link = catalog.link(page, staff.tenant_slug) if page is not None else None
    tour = tours.open_tour(reply.tour, available)
    if reply.tour is not None and tour is None:
        logger.warning("staff_help.tour_dropped", tour=reply.tour)
    answer = _finish(
        "answered", reply.reply, link, article=reply.article, page=reply.page, dropped=dropped
    )
    if tour is None:
        return answer
    logger.info("staff_help.tour_offered", tour=tour.key)
    return replace(answer, tour=tours.steps_view(tour, staff.tenant_slug))


def _article_keys(config: TenantConfig) -> frozenset[str]:
    return frozenset(article.key for article in guide.articles_for(config))


def _question(text: str) -> str:
    return f"<question>\n{text[:QUESTION_MAX_CHARS]}\n</question>"


def _bad_reply(reason: str) -> HelpAnswer:
    logger.warning("staff_help.bad_reply", reason=reason)
    record_staff_help_question("error")
    return HelpAnswer(reply=UNAVAILABLE_TEXT, link=None, unanswered=False)


def _finish(  # noqa: PLR0913 — поля строки лога `staff_help.answered`
    outcome: Outcome,
    text: str,
    link: PageLink | None,
    *,
    article: str | None,
    page: str | None,
    dropped: bool,
) -> HelpAnswer:
    logger.info(
        "staff_help.answered",
        article=article,
        page=page,
        page_dropped=dropped,
        unanswered=outcome == "unanswered",
    )
    record_staff_help_question(outcome)
    return HelpAnswer(reply=text, link=link, unanswered=outcome == "unanswered")
