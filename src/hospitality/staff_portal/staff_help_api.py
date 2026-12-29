"""Вопрос «Помощнику» (spec 0094 §3, PR 3 серии): `POST /staff/{slug}/api/help/ask`.

Канон `memos_format_api.py`: CSRF-щит `browser.require_json_same_origin`, личность —
`staff_auth.require_role` любого уровня. Проверки до модели (§3 п. 1), по порядку:
переключатель «Помощник» отеля и модель `LLM_MODEL_STAFF_HELP` — иначе 404, как у
выключенного раздела; отметка согласия `anthropic_help` (`ai_consent.require`, 403
ERR-AUTH-003); дневной лимит сотрудника — 50 вопросов за UTC-сутки (§5, канон
`ratelimit.consume_rate_limit` по `user_id`, как у «Наставника»), иначе 429 ERR-HELP-001.
Ход — `ai/staff_help/ask.py`; ошибки шлюза уходят конвертом с кодом (ERR-AI-002 — потолок
отеля, ERR-AI-001/003 — модель не ответила), текст сотруднику по коду выбирает
`static/staff_help.js`. Шаги «Провести по шагам» (§12) — в ответе списком со ссылками, их
ведёт `static/staff_help_tour.js`. Текстов вопроса и ответа в логах нет.
"""

from __future__ import annotations

from typing import Annotated, Final

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from hospitality.ai.gateway import api as gateway
from hospitality.ai.staff_help import ask
from hospitality.ai.staff_help.models import QUESTION_MAX_CHARS
from hospitality.platform import staff_auth
from hospitality.platform.config import TenantConfig
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.ratelimit import consume_rate_limit
from hospitality.staff_portal import ai_consent, queue, staff_help
from hospitality.staff_portal.ai_consent import AiSection
from hospitality.staff_portal.browser import require_json_same_origin

logger = get_logger(module=__name__)

router = APIRouter(prefix="/{tenant_slug}/api/help", tags=["staff-portal"])

# Код каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_HELP_DAILY_LIMIT: Final = "ERR-HELP-001"
# Вопросов у сотрудника за UTC-сутки (spec 0094 §5).
HELP_DAILY_QUESTIONS: Final = 50
_DAY_SECONDS: Final = 86_400
# Путь страницы — не длиннее адреса кабинета с вкладкой.
_PAGE_MAX_CHARS: Final = 300


def get_staff_help_provider() -> gateway.LlmProvider | None:
    """Боевой провайдер шлюза (None — по модели назначения); тесты подменяют его
    Fake-адаптером (ADR-007)."""
    return None


HelpProvider = Annotated[gateway.LlmProvider | None, Depends(get_staff_help_provider)]


# Любой уровень (docs/RBAC.md): суперадмин входит уровнем `manager`.
_any_role: Final = staff_auth.require_role(StaffRole.STAFF, StaffRole.SENIOR, StaffRole.MANAGER)


def _clean(value: str) -> str:
    # NUL Postgres не хранит, а вопрос без ответа пишется в базу (канон `mentor_api`).
    if "\x00" in value:
        raise ValueError("нулевой символ в тексте")
    return value.strip()


def _not_empty(value: str) -> str:
    if not value:
        raise ValueError("пустой вопрос")
    return value


Text = Annotated[str, AfterValidator(_clean)]


class TurnBody(BaseModel):
    """Прошлая пара разговора из браузера (§3): вопрос и показанный ответ."""

    model_config = ConfigDict(extra="forbid")

    q: Text = Field(max_length=QUESTION_MAX_CHARS)
    a: Text = Field(max_length=ask.ANSWER_MAX_CHARS)


class AskBody(BaseModel):
    """Вопрос, до шести последних пар разговора и путь текущей страницы."""

    model_config = ConfigDict(extra="forbid")

    question: Annotated[Text, AfterValidator(_not_empty)] = Field(max_length=QUESTION_MAX_CHARS)
    history: list[TurnBody] = Field(default_factory=list, max_length=ask.HISTORY_MAX_TURNS)
    page: str = Field(default="", max_length=_PAGE_MAX_CHARS)


class LinkView(BaseModel):
    href: str
    label: str


class TourStepOut(BaseModel):
    href: str
    hint: str
    text: str
    click: bool
    optional: bool


class AnswerView(BaseModel):
    reply: str
    link: LinkView | None
    unanswered: bool
    # Шаги «Провести по шагам» (spec 0094 §12); None — кнопки нет.
    tour: list[TourStepOut] | None = None


async def _require_on(staff: StaffContext) -> TenantConfig:
    """Конфиг отеля с включённым «Помощником»; выключен или нет модели — 404."""
    config = await queue.tenant_config(staff)
    if config is None or not staff_help.switched_on(config):
        raise HTTPException(status_code=404)
    return config


async def _within_daily_limit(staff: StaffContext) -> None:
    """Вопрос — в счёт дневного лимита сотрудника; Redis недоступен — вопрос идёт
    (fail-open канона `ratelimit.py`)."""
    decision = await consume_rate_limit(
        "staff_help_questions",
        f"{staff.tenant_id}:{staff.user_id}",
        limit=HELP_DAILY_QUESTIONS,
        window_seconds=_DAY_SECONDS,
    )
    if decision.available and not decision.allowed:
        # `user_id` — чтобы найти источник при ERR-OPS-019 (канон `mentor_limit.py`).
        logger.warning(
            "staff_help_limit_reached", user_id=str(staff.user_id), limit=HELP_DAILY_QUESTIONS
        )
        raise AppError(
            code=ERR_HELP_DAILY_LIMIT,
            message="Employee daily help question limit reached",
            status_code=429,
        )


@router.post("/ask", summary="«Помощник»: ответ по справке и ссылка (spec 0094 §3)")
async def ask_helper(request: Request, body: AskBody, provider: HelpProvider) -> AnswerView:
    require_json_same_origin(request)
    staff = await _any_role(request)
    config = await _require_on(staff)
    ai_consent.require(staff, AiSection.STAFF_HELP)
    await _within_daily_limit(staff)
    answer = await ask.ask(
        staff,
        config,
        question=body.question,
        history=[ask.HistoryTurn(question=turn.q, answer=turn.a) for turn in body.history],
        page_path=body.page,
        provider=provider,
    )
    link = answer.link
    return AnswerView(
        reply=answer.reply,
        link=LinkView(href=link.href, label=link.label) if link is not None else None,
        unanswered=answer.unanswered,
        tour=[TourStepOut.model_validate(step, from_attributes=True) for step in answer.tour]
        or None,
    )
