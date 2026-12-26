"""Кто что видит и делает в бюджетах (spec 0093 §6) и коды ошибок модуля.

Доступ — отметка на членстве (`controller` | `viewer`, `platform/staff_budget_access`) и
список распорядителей подразделения; уровень (`StaffRole`) прав не даёт, у менеджера и
суперадмина без отметки особых прав нет. Чужое подразделение и закупка отвечают
ERR-BUDGET-001, как несуществующие. Отметка читается по базе на каждом действии.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.budgets.models import DepartmentOwner
from hospitality.platform.models import BudgetAccess
from hospitality.platform.staff_budget_access import budget_access
from hospitality.shared.errors import AppError
from hospitality.shared.ports.accounting.core import AccountingFileProblem

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

ERR_BUDGET_NOT_FOUND: Final = "ERR-BUDGET-001"
ERR_BUDGET_WRONG_STATE: Final = "ERR-BUDGET-002"
ERR_BUDGET_OVERRUN_NEEDS_CONTROLLER: Final = "ERR-BUDGET-003"
# Проход воркера «закупки ↔ записки» не прошёл (§4, «Страховка») — код зовёт кабинет.
ERR_BUDGET_PAIR_CHECK_FAILED: Final = "ERR-BUDGET-004"
ERR_BUDGET_EXPENSES_FILE: Final = "ERR-BUDGET-005"

# «Загрузить оплаты» (§7): почему файл не разобран — без содержимого строки (в ней контрагент).
_FILE_PROBLEMS: Final = {
    AccountingFileProblem.FORMAT: "это не таблица CSV или Excel (.xlsx)",
    AccountingFileProblem.SIZE: "файл слишком большой",
    AccountingFileProblem.COLUMNS: "не нашлись колонки номера документа, даты и суммы",
    AccountingFileProblem.VALUE: "дата, сумма или номер документа не подходят",
}


def not_found() -> AppError:
    return AppError(code=ERR_BUDGET_NOT_FOUND, message="Запись не найдена.", status_code=404)


def wrong_state() -> AppError:
    # Повтор из второй вкладки или действие не по состоянию (§4).
    return AppError(
        code=ERR_BUDGET_WRONG_STATE,
        message="Запись уже изменилась — обновите страницу.",
        status_code=409,
    )


def not_an_owner() -> AppError:
    # Черновик писал распорядитель, а к отправке его из распорядителей убрали (§6).
    return AppError(
        code=ERR_BUDGET_NOT_FOUND,
        message=(
            "Вы больше не распорядитель бюджета этого подразделения — закупку отправит "
            "нынешний распорядитель."
        ),
        status_code=404,
    )


def overrun_needs_controller() -> AppError:
    # `overrun = controller` (§4): превышение разрешает только контролёр бюджета в маршруте.
    return AppError(
        code=ERR_BUDGET_OVERRUN_NEEDS_CONTROLLER,
        message="Закупка превышает лимит: добавьте в получатели контролёра бюджета.",
        status_code=409,
    )


def expenses_file_error(problem: AccountingFileProblem, line: int | None) -> AppError:
    """ERR-BUDGET-005: класс причины и номер строки, ничего не записано."""
    where = "" if line is None else f" (строка {line})"
    return AppError(
        code=ERR_BUDGET_EXPENSES_FILE,
        message=f"Файл оплат не загружен: {_FILE_PROBLEMS[problem]}{where}.",
        status_code=422,
        details=[{"problem": problem.value, "line": line}],
    )


@dataclass(frozen=True)
class BudgetViewer:
    """Права сотрудника на бюджеты отеля на момент действия."""

    user_id: uuid.UUID
    access: BudgetAccess | None
    owned: frozenset[uuid.UUID]  # подразделения, где он распорядитель

    @property
    def is_controller(self) -> bool:
        return self.access is BudgetAccess.CONTROLLER

    @property
    def sees_all(self) -> bool:
        """Контролёр и наблюдатель видят все подразделения отеля."""
        return self.access is not None

    @property
    def has_access(self) -> bool:
        """Есть ли у него раздел «Бюджеты» вообще (§6: остальным — 404)."""
        return self.sees_all or bool(self.owned)

    def can_view(self, department_id: uuid.UUID) -> bool:
        return self.sees_all or department_id in self.owned

    def can_complete(self, department_id: uuid.UUID) -> bool:
        """«Закупка завершена»: распорядитель своего подразделения или контролёр."""
        return self.is_controller or department_id in self.owned

    def require_controller(self) -> None:
        if not self.is_controller:
            raise not_found()

    def require_all(self) -> None:
        """Весь отель разом (Excel, вкладка «К оплате») — контролёру и наблюдателю."""
        if not self.sees_all:
            raise not_found()

    def require_view(self, department_id: uuid.UUID) -> None:
        if not self.can_view(department_id):
            raise not_found()


async def load_viewer(session: AsyncSession, staff: StaffContext) -> BudgetViewer:
    """Отметка — по базе платформы, распорядительство — по таблице модуля в этой сессии."""
    access = await budget_access(staff.user_id, staff.tenant_id)
    owned = await session.scalars(
        select(DepartmentOwner.department_id).where(DepartmentOwner.user_id == staff.user_id)
    )
    return BudgetViewer(user_id=staff.user_id, access=access, owned=frozenset(owned))
