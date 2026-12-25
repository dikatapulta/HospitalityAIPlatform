"""Инструмент оценки новости города для отдела продаж (spec 0100 §7, ADR-030, п. 6).

Канон `staff_help_reply`: объявление для модели и разбор аргументов. Класс `auto` (P-9) —
побочных эффектов нет: оценка лишь показывается менеджеру. Вызов принудительный — свободного
текста мимо схемы не бывает. Порядок полей — порядок генерации: сначала «почему», потом вердикт.

Новость — чужой текст, и он может просить модель написать менеджеру что угодно. Поэтому ответ
со ссылкой, почтой или телефоном не принимается целиком (`parse` — `None`): новость остаётся без
оценки, а адрес из чужого текста не попадает на экран словами программы.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from hospitality.ai.gateway.api import ToolSpec
from hospitality.ai.tools.base import ConfirmationClass
from hospitality.modules.sales import api as sales_api

NAME: Final = "rate_news_item"
CONFIRMATION_CLASS: Final = ConfirmationClass.AUTO
CREATES_REQUEST: Final = False

_CONTACT: Final = re.compile(
    r"://|www\.|@|\b[a-zа-яё0-9-]+\.(?:kz|ru|com|net|org|info|io|me|рф|қаз)\b|(?:\d[\s()\-]*){10,}",
    re.IGNORECASE,
)

SPEC: Final = ToolSpec(
    name=NAME,
    description=(
        "Record whether the news item can lead to a sale for the hotel's sales department. "
        "Always call it exactly once."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "why": {
                "type": "string",
                "maxLength": sales_api.MAX_RATING_TEXT,
                "description": (
                    "In Russian, one or two short sentences for the sales manager: why this can "
                    "or cannot lead to a sale. Only facts from the news item."
                ),
            },
            "useful": {
                "type": "boolean",
                "description": "true only if a hotel sales manager could act on this news.",
            },
            "department": {
                "type": ["string", "null"],
                "enum": [*(d.value for d in sales_api.SalesDepartment), None],
                "description": (
                    "rooms — accommodation for groups and companies; events — halls, "
                    "conferences, banquets. The one it helps more; null when not useful."
                ),
            },
            "action": {
                "type": "string",
                "maxLength": sales_api.MAX_RATING_TEXT,
                "description": (
                    "In Russian, one short sentence: what the manager can do next. "
                    "Empty string when not useful."
                ),
            },
        },
        "required": ["why", "useful", "department", "action"],
        "additionalProperties": False,
    },
)


class _Arguments(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True, str_strip_whitespace=True)

    why: str = Field(min_length=1, max_length=sales_api.MAX_RATING_TEXT)
    useful: bool = Field(strict=True)
    department: sales_api.SalesDepartment | None = None
    action: str = Field(default="", max_length=sales_api.MAX_RATING_TEXT)

    @field_validator("why", "action")
    @classmethod
    def _no_contacts(cls, value: str) -> str:
        if _CONTACT.search(value):
            raise ValueError("rating must not carry links or contacts")
        return " ".join(value.split())

    @model_validator(mode="after")
    def _useful_has_action(self) -> _Arguments:
        if self.useful and not self.action:
            raise ValueError("useful news needs an action")
        return self


def parse(arguments: Mapping[str, Any]) -> sales_api.NewsRating | None:
    """Аргументы модели → оценка; невалидные — `None`."""
    try:
        checked = _Arguments.model_validate(dict(arguments))
    except ValidationError:
        return None
    return sales_api.NewsRating(
        useful=checked.useful,
        department=checked.department if checked.useful else None,
        why=checked.why,
        action=checked.action if checked.useful else None,
    )
