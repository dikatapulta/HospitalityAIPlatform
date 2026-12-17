"""Отметка доступа к разделу «Продажи» на членстве и полномочия по ней (spec 0098 §9,
spec 0108 §3, ADR-030).

Раздел открывает не уровень (`StaffRole`) и не служба, а отметка
`TenantMembership.sales_access`. Отметка несёт уровень по отделу — `member` «сотрудник» или
`head` «руководитель», — и два уровня на оба отдела: `viewer` «смотрит» и `accountant`
«бухгалтер». Уровень — набор **полномочий** по умолчанию (`SalesPermission`, таблица spec 0108
§3); менеджер отеля снимает или добавляет отдельное полномочие поверх уровня. Отметки нет —
раздела нет (404). Ставит её менеджер отеля (`staff_sales_access.set_member_sales_access`).

Здесь только значение отметки, без базы: его читают `staff_auth` (`StaffContext`) и модуль
`sales`. В колонке — строки `rooms:member`, `events:head`, `viewer`, `accountant`,
`+export_pd`, `-confirm_payment`. Незнакомую строку (её записал образ новее) чтение
пропускает, как `AiRecipient.known`: откат доступа не расширяет.

Поправка поверх уровня одна на человека, а не на отдел: человек почти всегда в одном отделе,
а «оставить подтверждение оплаты только бухгалтеру» — снять полномочие у сотрудников. Добавленное
действует только в отделах, где у человека есть уровень `member` или `head`: «смотрит»
и бухгалтер правами сотрудника отдела поправкой не обрастают. `work` уровнем и задаётся —
поправкой его не дать и не снять.
"""

from __future__ import annotations

import enum
from collections.abc import Iterable
from typing import Final, Self

from pydantic import BaseModel, ConfigDict, model_validator

VIEWER_MARK: Final = "viewer"
ACCOUNTANT_MARK: Final = "accountant"
_ADD: Final = "+"
_REMOVE: Final = "-"


class SalesDepartment(enum.StrEnum):
    """Отдел продаж (spec 0098 §1): номеров — группы, агентства, корпоративные клиенты;
    банкетных залов — мероприятия (spec 0099)."""

    ROOMS = "rooms"
    EVENTS = "events"


class SalesLevel(enum.StrEnum):
    """Уровень в отделе: `member` ведёт запросы, `head` ещё назначает, утверждает и настраивает."""

    MEMBER = "member"
    HEAD = "head"


class SalesPermission(enum.StrEnum):
    """Полномочие по действию (spec 0108 §3). «Взять себе», передать своё и видеть деньги
    своих запросов — часть `work`, а не отдельные полномочия."""

    WORK = "work"
    ASSIGN = "assign"
    APPROVE_PRICE = "approve_price"
    CONFIRM_PAYMENT = "confirm_payment"
    TRANSFER_ACCOUNTING = "transfer_accounting"
    EXPORT_PD = "export_pd"
    FINANCE = "finance"
    SETTINGS = "settings"


_P = SalesPermission
LEVEL_PERMISSIONS: Final[dict[SalesLevel, frozenset[SalesPermission]]] = {
    SalesLevel.MEMBER: frozenset({_P.WORK, _P.CONFIRM_PAYMENT, _P.TRANSFER_ACCOUNTING}),
    SalesLevel.HEAD: frozenset(SalesPermission),
}
VIEWER_PERMISSIONS: Final = frozenset({_P.FINANCE})
ACCOUNTANT_PERMISSIONS: Final = frozenset({_P.CONFIRM_PAYMENT, _P.TRANSFER_ACCOUNTING, _P.FINANCE})
OVERRIDABLE: Final = frozenset(SalesPermission) - {_P.WORK}


class SalesAccess(BaseModel):
    """Отметка одного сотрудника: уровень в каждом отделе (None — не в отделе), «смотрит»,
    «бухгалтер» и поправки поверх уровня."""

    model_config = ConfigDict(frozen=True)

    rooms: SalesLevel | None = None
    events: SalesLevel | None = None
    viewer: bool = False
    accountant: bool = False
    added: frozenset[SalesPermission] = frozenset()
    removed: frozenset[SalesPermission] = frozenset()

    @model_validator(mode="after")
    def _overrides(self) -> Self:
        if not (self.added | self.removed) <= OVERRIDABLE:
            raise ValueError("work is given by the level, not by an override")
        if self.added & self.removed:
            raise ValueError("a permission is either added or removed")
        return self

    @classmethod
    def from_marks(cls, marks: Iterable[str]) -> SalesAccess:
        """Отметка из колонки; незнакомая строка пропускается."""
        levels: dict[str, SalesLevel] = {}
        flags = {VIEWER_MARK: False, ACCOUNTANT_MARK: False}
        overrides: dict[str, set[SalesPermission]] = {_ADD: set(), _REMOVE: set()}
        for mark in marks:
            if mark in flags:
                flags[mark] = True
                continue
            sign, key = mark[:1], mark[1:]
            if sign in overrides and key in OVERRIDABLE:
                overrides[sign].add(SalesPermission(key))
                continue
            department, _, level = mark.partition(":")
            # Две строки одного отдела (правка руками) — действует старшая.
            if (
                department in SalesDepartment
                and level in SalesLevel
                and levels.get(department) is not SalesLevel.HEAD
            ):
                levels[department] = SalesLevel(level)
        # Одно полномочие и снято, и добавлено (правка руками) — действует снятие.
        added = frozenset(overrides[_ADD] - overrides[_REMOVE])
        return cls(
            rooms=levels.get(SalesDepartment.ROOMS),
            events=levels.get(SalesDepartment.EVENTS),
            viewer=flags[VIEWER_MARK],
            accountant=flags[ACCOUNTANT_MARK],
            added=added,
            removed=frozenset(overrides[_REMOVE]),
        )

    def marks(self) -> list[str]:
        """Строки колонки в постоянном порядке: одинаковая отметка — одинаковая строка в БД."""
        marks = [
            f"{department.value}:{level.value}"
            for department in SalesDepartment
            if (level := self.level(department)) is not None
        ]
        if self.viewer:
            marks.append(VIEWER_MARK)
        if self.accountant:
            marks.append(ACCOUNTANT_MARK)
        marks += [f"{_ADD}{p.value}" for p in SalesPermission if p in self.added]
        marks += [f"{_REMOVE}{p.value}" for p in SalesPermission if p in self.removed]
        return marks

    def level(self, department: SalesDepartment) -> SalesLevel | None:
        return self.rooms if department is SalesDepartment.ROOMS else self.events

    def permissions(self, department: SalesDepartment) -> frozenset[SalesPermission]:
        """Полномочия в отделе: набор уровня, «смотрит» и «бухгалтера», поправки поверх."""
        level = self.level(department)
        granted: frozenset[SalesPermission] = frozenset()
        if level is not None:
            granted = LEVEL_PERMISSIONS[level] | self.added
        if self.viewer:
            granted |= VIEWER_PERMISSIONS
        if self.accountant:
            granted |= ACCOUNTANT_PERMISSIONS
        return granted - self.removed

    def has(self, permission: SalesPermission, department: SalesDepartment) -> bool:
        return permission in self.permissions(department)

    @property
    def has_any(self) -> bool:
        """Раздел у сотрудника есть: хоть один отдел, «смотрит» или «бухгалтер»."""
        return self.viewer or self.accountant or bool(self.departments)

    @property
    def departments(self) -> frozenset[SalesDepartment]:
        """Отделы, где у сотрудника есть уровень."""
        return frozenset(d for d in SalesDepartment if self.level(d) is not None)

    @property
    def visible_departments(self) -> frozenset[SalesDepartment]:
        """Отделы, запросы которых сотрудник видит: свои, а у «смотрит» и бухгалтера — оба."""
        return frozenset(SalesDepartment) if self.viewer or self.accountant else self.departments

    def can_view(self, department: SalesDepartment) -> bool:
        return department in self.visible_departments

    def can_edit(self, department: SalesDepartment) -> bool:
        return self.has(SalesPermission.WORK, department)

    def is_head(self, department: SalesDepartment) -> bool:
        return self.level(department) is SalesLevel.HEAD
