"""Инструмент «Помощника» кабинета: ответ сотруднику по справке (spec 0094 §3 п. 4).

Канон `create_service_request`: объявление для модели и разбор аргументов. Класс `auto`
(P-9) — побочных эффектов нет: ответ лишь показывается сотруднику, а запись «Без ответа»
делает `ai/staff_help/ask.py` по `article = null`. Вызов принудительный — свободного текста
мимо схемы не бывает. Порядок полей — порядок генерации: язык первым, он задаёт язык
ответа (уроки #812, #1001).

Перечни `article`, `page` и `tour` — статьи, страницы и маршруты «Провести по шагам» отеля,
одинаковые для всех его сотрудников: инструменты входят в префикс кэша, и перечень по уровню
сотрудника разбил бы кэш (§3 п. 3). Страницу и маршрут, закрытые этому сотруднику, отбрасывает
сервер (§12). Кривые аргументы — `None`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from hospitality.ai.gateway.api import ToolSpec
from hospitality.ai.tools.base import ConfirmationClass

NAME: Final = "staff_help_reply"
CONFIRMATION_CLASS: Final = ConfirmationClass.AUTO
CREATES_REQUEST: Final = False

MAX_REPLY_CHARS: Final = 600

_DESCRIPTION: Final = (
    "Answer the employee's question about the staff cabinet. Always call it: with the guide "
    "article the answer is based on, or with article null when the guide has no answer."
)


class StaffHelpReply(BaseModel):
    """Аргументы вызова после проверки; порядок полей — порядок генерации."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    language: Literal["ru", "kk"]
    article: str | None
    reply: str = Field(max_length=MAX_REPLY_CHARS)
    page: str | None = None
    # Маршрут «Провести по шагам» (§12): шаги — в каталоге `ai/staff_help/tours.py`.
    tour: str | None = None

    @field_validator("reply", mode="before")
    @classmethod
    def _strip(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


def build_spec(
    article_keys: Sequence[str], page_keys: Sequence[str], tour_keys: Sequence[str]
) -> ToolSpec:
    """Объявление с перечнями статей, страниц и маршрутов отеля."""
    return ToolSpec(
        name=NAME,
        description=_DESCRIPTION,
        input_schema={
            "type": "object",
            "properties": {
                "language": {
                    "type": "string",
                    "enum": ["ru", "kk"],
                    "description": "Language of the employee's question; the reply is in it.",
                },
                "article": {
                    "type": ["string", "null"],
                    "enum": [*article_keys, None],
                    "description": (
                        "Key of the guide article the answer comes from; null when the guide "
                        "does not answer the question or it is not about the cabinet."
                    ),
                },
                "reply": {
                    "type": "string",
                    "maxLength": MAX_REPLY_CHARS,
                    "description": (
                        "The answer: 1-4 sentences or up to 5 steps, button names exactly as "
                        "in the guide, in «guillemets». Empty when article is null."
                    ),
                },
                "page": {
                    "type": ["string", "null"],
                    "enum": [*page_keys, None],
                    "description": (
                        "Catalog page that shows where to do it — only one of the pages "
                        "available to this employee; null when none fits."
                    ),
                },
                "tour": {
                    "type": ["string", "null"],
                    "enum": [*tour_keys, None],
                    "description": (
                        "Step-by-step tour through exactly the task asked about, only if its "
                        "page is available to this employee; null otherwise."
                    ),
                },
            },
            "required": ["language", "article", "reply", "page", "tour"],
        },
    )


def parse(arguments: Mapping[str, Any]) -> StaffHelpReply | None:
    """Аргументы модели → ответ; невалидные — `None`."""
    try:
        return StaffHelpReply.model_validate(dict(arguments))
    except ValidationError:
        return None
