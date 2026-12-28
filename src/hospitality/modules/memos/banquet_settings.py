"""«Порядки подписи» банкета (spec 0117 §3, §9; #1897): шаги подписи трёх записок, кто ведёт
банкеты, кто утверждает стандарт и что показывает график.

Правила людей и запись — общие с остальными порядками (`route_settings.py`): себя менеджер не
ставит ни на шаг, ни утверждать стандарт; вести банкеты сам может. Цепочек исполнения здесь нет —
они общие с денежной запиской и выплатами и правятся там. Банкеты никто не ведёт — список пуст:
новых не завести, отправленные записки идут по своему снимку.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hospitality.modules.memos.route_settings import (
    new_key,
    route_signers,
    save_routes,
    taken_keys,
    with_routes,
)
from hospitality.platform.memo_routes_config import (
    BANQUET_KINDS,
    MAX_ROUTE_STEPS,
    MemoBanquetSettings,
    MemoRoute,
    MemoRouteKind,
    MemoRouteStep,
    RouteBody,
    RouteName,
)
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.config import TenantConfig
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)


class BanquetRouteInput(BaseModel):
    """Порядок одной записки банкета: ключ не нужен — порядок каждого вида у отеля один."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: MemoRouteKind
    title: RouteName
    body: RouteBody
    steps: tuple[MemoRouteStep, ...] = Field(min_length=1, max_length=MAX_ROUTE_STEPS)

    @field_validator("kind")
    @classmethod
    def _banquet_kind(cls, value: MemoRouteKind) -> MemoRouteKind:
        if value not in BANQUET_KINDS:
            raise ValueError("not a banquet route")
        return value


class BanquetRoutesInput(MemoBanquetSettings):
    """Карточка банкетов целиком: все три порядка сразу — по двум мероприятие не оформить."""

    routes: tuple[BanquetRouteInput, ...] = Field(
        min_length=len(BANQUET_KINDS), max_length=len(BANQUET_KINDS)
    )

    @model_validator(mode="after")
    def _each_kind_once(self) -> Self:
        if {route.kind for route in self.routes} != set(BANQUET_KINDS):
            raise ValueError("every banquet route is required once")
        return self


def _with_banquets(config: TenantConfig, settings: BanquetRoutesInput) -> TenantConfig:
    """Порядок сохраняет ключ: он лежит в записках."""
    before = {route.kind: route.key for route in config.memo_routes}
    _, taken = taken_keys(config)
    routes = [
        MemoRoute(
            key=before.get(item.kind) or new_key(taken, "r"),
            kind=item.kind,
            steps=item.steps,
            title=item.title,
            body=item.body,
        )
        for item in settings.routes
    ]
    banquets = MemoBanquetSettings(
        author_ids=settings.author_ids,
        standard_approver_id=settings.standard_approver_id,
        calendar_shows_pending=settings.calendar_shows_pending,
    )
    return with_routes(config, BANQUET_KINDS, routes, memo_banquets=banquets)


def _named(config: TenantConfig) -> set[uuid.UUID]:
    """Люди карточки: подписанты трёх порядков, кто ведёт банкеты, кто утверждает стандарт."""
    approver = config.memo_banquets.standard_approver_id
    people = set(config.memo_banquets.author_ids) | ({approver} if approver else set())
    for route in config.memo_routes:
        if route.kind in BANQUET_KINDS:
            people |= route_signers(route)
    return people


async def save_banquet_routes(staff: StaffContext, settings: BanquetRoutesInput) -> None:
    """Сохранить карточку банкетов, денежную записку и выплаты не трогая."""
    await save_routes(staff, lambda config: _with_banquets(config, settings), _named)
    logger.info(
        "memo_routes_saved",
        kind="banquet",
        signing_steps=sum(len(route.steps) for route in settings.routes),
        authors=len(settings.author_ids),
        user_id=str(staff.user_id),
    )
