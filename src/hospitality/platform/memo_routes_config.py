"""Служебные записки: порядок подписи списком шагов и цепочки исполнения — настройка отеля
(spec 0117 §3, ADR-038, #1883).

Данные тенанта (P-11, NG-7): названия шагов, люди на них и какой документ оформляет бухгалтерия.
Виды порядка, способы оплаты и виды документа — закрытые наборы в коде. Условий, формул, сроков
и веток здесь нет и не будет (ADR-038, «Чего в настройке не будет никогда»): чего нет в схеме,
того не сохранить. Поля `TenantConfig.memo_routes_enabled`, `memo_routes` и
`memo_execution_chains`; онбординг переносит все три (класс #177).
"""

from __future__ import annotations

import enum
import uuid
from collections.abc import Iterable
from typing import Annotated, Final, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

MAX_MEMO_ROUTES: Final = 10
MAX_ROUTE_STEPS: Final = 8
MAX_CHAIN_STEPS: Final = 4
MAX_ROUTE_STEP_PEOPLE: Final = 5
# Людей во всём порядке: столько же, сколько получателей выбирает автор (`memos` — MAX_RECIPIENTS).
# Отказ — при сохранении настройки: автор, который её не видит, исправить её не может.
MAX_ROUTE_PEOPLE: Final = 15
MAX_ROUTE_TITLE_CHARS: Final = 60
_KEY_PATTERN: Final = r"^[a-z][a-z0-9_]{0,39}$"

RouteKey = Annotated[str, StringConstraints(pattern=_KEY_PATTERN)]
# Название стоит в подписываемой части `route:` и `execute:` и строкой на листе — без переносов.
RouteTitle = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=MAX_ROUTE_TITLE_CHARS, pattern=r"^[^\r\n]*$"
    ),
]
RoutePeople = Annotated[
    tuple[uuid.UUID, ...], Field(min_length=1, max_length=MAX_ROUTE_STEP_PEOPLE)
]


class MemoRouteKind(enum.StrEnum):
    """Вид порядка: определяет поля черновика и цепочку исполнения. Выплаты и банкет — PR 3 и 4
    spec 0117 §10."""

    PAYMENT = "payment"  # денежная записка: этапы spec 0077 §3, затем шаги порядка


class PaymentMethod(enum.StrEnum):
    """Способ оплаты: выбирает автор, цепочку исполнения по нему берёт код (ADR-038 п. 3)."""

    CASH = "cash"  # «Наличные»
    INVOICE = "invoice"  # «Счёт на оплату»


class ExecutionDocument(enum.StrEnum):
    """Документ, номер которого вписывают на шаге: он же говорит, что деньги выданы."""

    CASH_ORDER = "cash_order"  # расходный кассовый ордер
    PAYMENT_ORDER = "payment_order"  # платёжное поручение


def _people_once(value: tuple[uuid.UUID, ...]) -> tuple[uuid.UUID, ...]:
    if len(set(value)) != len(value):
        raise ValueError("listed twice")
    return value


class MemoRouteStep(BaseModel):
    """Шаг подписи: подписывают все, кто на нём указан. Действующие ли это сотрудники,
    проверяет отправка записки (ERR-PLATFORM-002 `not_a_member`)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    title: RouteTitle
    people_ids: RoutePeople


class MemoRoute(BaseModel):
    """Порядок подписи: список шагов сверху вниз. Один человек подписывает один раз."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    key: RouteKey
    kind: MemoRouteKind
    steps: tuple[MemoRouteStep, ...] = Field(min_length=1, max_length=MAX_ROUTE_STEPS)

    @field_validator("steps")
    @classmethod
    def _everyone_signs_once(cls, value: tuple[MemoRouteStep, ...]) -> tuple[MemoRouteStep, ...]:
        people = _people_once(tuple(user_id for step in value for user_id in step.people_ids))
        if len(people) > MAX_ROUTE_PEOPLE:
            raise ValueError(f"route people limit is {MAX_ROUTE_PEOPLE}, got {len(people)}")
        return value


class ExecutionStep(BaseModel):
    """Шаг исполнения: «Исполнено» ставит любой один из указанных. `key` лежит в отметках
    записки, поэтому шаг, на котором её ждут, не удаляется (`memos.route_settings`)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    key: RouteKey
    title: RouteTitle
    people_ids: RoutePeople
    document: ExecutionDocument | None = None

    @field_validator("people_ids")
    @classmethod
    def _people_listed_once(cls, value: tuple[uuid.UUID, ...]) -> tuple[uuid.UUID, ...]:
        return _people_once(value)


ExecutionChain = Annotated[tuple[ExecutionStep, ...], Field(max_length=MAX_CHAIN_STEPS)]


class ExecutionChains(BaseModel):
    """Цепочки исполнения по способу; пустая — не настроена. Документ в цепочке ровно у одного
    шага: на нём выданы деньги. Ключ шага — один на все цепочки: записка помнит только его."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    cash: ExecutionChain = ()
    invoice: ExecutionChain = ()

    @field_validator("cash", "invoice")
    @classmethod
    def _one_document(cls, value: tuple[ExecutionStep, ...]) -> tuple[ExecutionStep, ...]:
        if value and sum(step.document is not None for step in value) != 1:
            raise ValueError("exactly one step of a chain carries a document")
        return value

    @model_validator(mode="after")
    def _keys_are_unique(self) -> Self:
        keys = [step.key for step in self.steps()]
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate execution step key")
        return self

    def of(self, method: PaymentMethod) -> tuple[ExecutionStep, ...]:
        return self.cash if method is PaymentMethod.CASH else self.invoice

    def steps(self) -> tuple[ExecutionStep, ...]:
        return (*self.cash, *self.invoice)


def ensure_valid_memo_routes(
    routes: tuple[MemoRoute, ...], template_keys: Iterable[str]
) -> tuple[MemoRoute, ...]:
    """Порядков не больше десяти, ключи свои — ни с шаблонами, ни между собой не совпадают,
    порядок денежной записки один."""
    if len(routes) > MAX_MEMO_ROUTES:
        raise ValueError(f"memo routes limit is {MAX_MEMO_ROUTES}, got {len(routes)}")
    keys = [route.key for route in routes]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate memo route key")
    if taken := set(keys) & set(template_keys):
        raise ValueError(f"memo route key is taken by a template: {sorted(taken)}")
    if sum(route.kind is MemoRouteKind.PAYMENT for route in routes) > 1:
        raise ValueError("only one payment route is allowed")
    return routes
