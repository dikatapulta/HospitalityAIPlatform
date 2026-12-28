"""Служебные записки: порядок подписи списком шагов и цепочки исполнения — настройка отеля
(spec 0117 §3, ADR-038, #1883).

Данные тенанта (P-11, NG-7): названия шагов, люди на них и какой документ оформляет бухгалтерия.
Виды порядка, способы оплаты и виды документа — закрытые наборы в коде. Условий, формул, сроков
и веток здесь нет и не будет (ADR-038, «Чего в настройке не будет никогда»): чего нет в схеме,
того не сохранить. Поля `TenantConfig.memo_routes_enabled`, `memo_payout_routes_enabled`,
`memo_routes` и `memo_execution_chains`; онбординг переносит все четыре (класс #177).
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

from hospitality.platform.memo_config import MAX_TEMPLATE_BODY_CHARS, MAX_TEMPLATE_TITLE_CHARS

MAX_MEMO_ROUTES: Final = 10
MAX_ROUTE_STEPS: Final = 8
MAX_CHAIN_STEPS: Final = 4
MAX_ROUTE_STEP_PEOPLE: Final = 5
# Людей во всём порядке: столько же, сколько получателей выбирает автор (`memos` — MAX_RECIPIENTS).
# Отказ — при сохранении настройки: автор, который её не видит, исправить её не может.
MAX_ROUTE_PEOPLE: Final = 15
MAX_ROUTE_TITLE_CHARS: Final = 60
MAX_ROUTE_AUTHORS: Final = 20  # «Кто подаёт» — администраторы служб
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


# Заголовок записки о выплате: его видно в списках и в реестре архива, поэтому задаёт его порядок.
RouteName = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=MAX_TEMPLATE_TITLE_CHARS,
        pattern=r"^[^\r\n]*$",
    ),
]
RouteBody = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_TEMPLATE_BODY_CHARS),
]
RouteAuthors = Annotated[tuple[uuid.UUID, ...], Field(max_length=MAX_ROUTE_AUTHORS)]


class MemoRouteKind(enum.StrEnum):
    """Вид порядка: определяет поля черновика и цепочку исполнения. Банкет — PR 4 spec 0117 §10."""

    PAYMENT = "payment"  # денежная записка: этапы spec 0077 §3, затем шаги порядка
    PAYOUT = "payout"  # экстра-выходы, бонусы, доплаты: только шаги порядка, у каждой службы свой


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
    """Порядок подписи: список шагов сверху вниз. Один человек подписывает один раз.

    У выплаты ещё заголовок записки, заготовка текста и кто её подаёт — все три обязательны; у
    денежной записки их нет: её пишет любой сотрудник своими словами."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    key: RouteKey
    kind: MemoRouteKind
    steps: tuple[MemoRouteStep, ...] = Field(min_length=1, max_length=MAX_ROUTE_STEPS)
    title: RouteName | None = None
    body: RouteBody | None = None
    author_ids: RouteAuthors = ()

    @field_validator("steps")
    @classmethod
    def _everyone_signs_once(cls, value: tuple[MemoRouteStep, ...]) -> tuple[MemoRouteStep, ...]:
        people = _people_once(tuple(user_id for step in value for user_id in step.people_ids))
        if len(people) > MAX_ROUTE_PEOPLE:
            raise ValueError(f"route people limit is {MAX_ROUTE_PEOPLE}, got {len(people)}")
        return value

    @field_validator("author_ids")
    @classmethod
    def _authors_listed_once(cls, value: tuple[uuid.UUID, ...]) -> tuple[uuid.UUID, ...]:
        return _people_once(value)

    @model_validator(mode="after")
    def _payout_is_filled(self) -> Self:
        filled = (self.title is not None, self.body is not None, bool(self.author_ids))
        if self.kind is MemoRouteKind.PAYOUT and not all(filled):
            raise ValueError("payout route needs a title, a body and authors")
        if self.kind is MemoRouteKind.PAYMENT and any(filled):
            raise ValueError("payment route has no title, body or authors")
        return self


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
    """Цепочки исполнения: по способу оплаты и одна на все выплаты (`payroll`); пустая — не
    настроена. Документ в цепочке ровно у одного шага: на нём выданы деньги. Ключ шага — один на
    все цепочки: записка помнит только его."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    cash: ExecutionChain = ()
    invoice: ExecutionChain = ()
    payroll: ExecutionChain = ()

    @field_validator("cash", "invoice", "payroll")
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

    def of(self, method: PaymentMethod | None) -> tuple[ExecutionStep, ...]:
        """Цепочка способа; None — выплата: способа у неё нет, цепочка своя."""
        if method is None:
            return self.payroll
        return self.cash if method is PaymentMethod.CASH else self.invoice

    def steps(self) -> tuple[ExecutionStep, ...]:
        return (*self.cash, *self.invoice, *self.payroll)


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
