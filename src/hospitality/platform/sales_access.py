"""Отметка доступа к разделу «Продажи» на членстве (spec 0098 §9, ADR-030, #1512).

Раздел открывает не уровень (`StaffRole`) и не служба, а отметка
`TenantMembership.sales_access`: по отделу — `member` «сотрудник» или `head`
«руководитель», и отдельно `viewer` «смотрит». Сотрудник ведёт запросы своего отдела —
все, не только свои (подмена в отпуске), и общих клиентов; руководитель ещё утверждает цену,
ставит планы и правит настройки; `viewer` видит оба отдела, ничего не меняет. Отметки нет —
раздела нет (404). Ставит её менеджер отеля (`staff_sales_access.set_member_sales_access`,
экран «Сотрудники» — кабинет, #1513).

Здесь только значение отметки, без базы: его читают `staff_auth` (`StaffContext`) и модуль
`sales`. В колонке — строки `rooms:member`, `events:head`, `viewer`. Незнакомую строку (её
записал образ новее) чтение пропускает, как `AiRecipient.known`: откат доступа не расширяет.
"""

from __future__ import annotations

import enum
from collections.abc import Iterable
from typing import Final

from pydantic import BaseModel, ConfigDict

VIEWER_MARK: Final = "viewer"


class SalesDepartment(enum.StrEnum):
    """Отдел продаж (spec 0098 §1): номеров — группы, агентства, корпоративные клиенты;
    банкетных залов — мероприятия (spec 0099)."""

    ROOMS = "rooms"
    EVENTS = "events"


class SalesLevel(enum.StrEnum):
    """Уровень в отделе: `member` ведёт запросы, `head` ещё утверждает цену и ставит планы."""

    MEMBER = "member"
    HEAD = "head"


class SalesAccess(BaseModel):
    """Отметка одного сотрудника: уровень в каждом отделе (None — не в отделе) и «смотрит»."""

    model_config = ConfigDict(frozen=True)

    rooms: SalesLevel | None = None
    events: SalesLevel | None = None
    viewer: bool = False

    @classmethod
    def from_marks(cls, marks: Iterable[str]) -> SalesAccess:
        """Отметка из колонки; незнакомая строка пропускается."""
        levels: dict[str, SalesLevel] = {}
        viewer = False
        for mark in marks:
            if mark == VIEWER_MARK:
                viewer = True
                continue
            department, _, level = mark.partition(":")
            # Две строки одного отдела (правка руками) — действует старшая.
            if (
                department in SalesDepartment
                and level in SalesLevel
                and levels.get(department) is not SalesLevel.HEAD
            ):
                levels[department] = SalesLevel(level)
        return cls(
            rooms=levels.get(SalesDepartment.ROOMS),
            events=levels.get(SalesDepartment.EVENTS),
            viewer=viewer,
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
        return marks

    def level(self, department: SalesDepartment) -> SalesLevel | None:
        return self.rooms if department is SalesDepartment.ROOMS else self.events

    @property
    def has_any(self) -> bool:
        """Раздел у сотрудника есть: хоть один отдел или «смотрит»."""
        return self.viewer or bool(self.departments)

    @property
    def departments(self) -> frozenset[SalesDepartment]:
        """Отделы, где сотрудник ведёт запросы."""
        return frozenset(d for d in SalesDepartment if self.level(d) is not None)

    @property
    def visible_departments(self) -> frozenset[SalesDepartment]:
        """Отделы, запросы которых сотрудник видит: свои, а у «смотрит» — оба."""
        return frozenset(SalesDepartment) if self.viewer else self.departments

    def can_view(self, department: SalesDepartment) -> bool:
        return department in self.visible_departments

    def can_edit(self, department: SalesDepartment) -> bool:
        return self.level(department) is not None

    def is_head(self, department: SalesDepartment) -> bool:
        return self.level(department) is SalesLevel.HEAD
