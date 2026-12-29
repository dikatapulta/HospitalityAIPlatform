"""Путь закупки (spec 0093 §4) — пара служебной записки, своего маршрута нет (NG-8).

Кабинет (`staff_portal`) зовёт эти функции в той же транзакции, что действие записки
(ADR-027 §3), поэтому они берут сессию вызывающего:

- `create_purchase` / `update_purchase` / `save_purchase` — черновик записки «О закупке» и
  закупка в `draft`; оформляет только распорядитель действующего подразделения;
- `reserve_on_send` — отправка записки: под блокировкой строки подразделения считается
  «свободно», пишется превышение, закупка → `pending`. Вторая отправка ждёт первую и видит
  её сумму. Автор к отправке обязан остаться распорядителем. Без подписанта не отправить: «на
  ознакомление» закупку не одобряет. При `overrun = controller` превышение требует контролёра
  бюджета среди подписантов, и не автора. Там же отмечаются пройденные пороги (§5);
- `on_memo_status` — последняя подпись → `approved`; отказ, «на переделку», отзыв,
  «на ознакомление» → `released`, сумма свободна. Повтор и запоздавший исход не меняют
  ничего: записка ведёт себя по своим правилам, а расхождение уходит в лог.

«Закупка завершена» (`complete_purchase`) — своя транзакция: распорядитель или контролёр
закрывает одобренную, когда она куплена и оплачена. Пока оплат из учёта нет, вся её сумма
остаётся в расходе — «Оплачено» (§3). Чтение пары, копия «на основе» и
сверка воркера — `purchase_pair.py`.
"""

from __future__ import annotations

import enum
import uuid
from collections.abc import Collection
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.budgets.access import (
    BudgetViewer,
    load_viewer,
    not_an_owner,
    not_found,
    overrun_needs_controller,
    wrong_state,
)
from hospitality.modules.budgets.alerts import record_crossed
from hospitality.modules.budgets.models import (
    BudgetArticle,
    Department,
    DepartmentOwner,
    Purchase,
    PurchaseState,
)
from hospitality.modules.budgets.numbers import ZERO, compute_numbers, paid_by_purchase
from hospitality.modules.budgets.periods import budget_scope, hotel_config, hotel_today
from hospitality.modules.budgets.schemas import PurchaseInput, PurchaseRead, PurchaseRow
from hospitality.platform.budget_config import BudgetOverrun
from hospitality.platform.field_encryption import decrypt_field, encrypt_field, field_aad
from hospitality.platform.staff_budget_access import active_controller_ids
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.logging import get_logger

if TYPE_CHECKING:
    from hospitality.platform.staff_auth import StaffContext

logger = get_logger(module=__name__)

_TABLE = "purchases"
_DESCRIPTION = "description_ciphertext"
# Записка закупки ещё не закрыта: черновик или на подписи.
OPEN_STATES = (PurchaseState.DRAFT, PurchaseState.PENDING)


class MemoOutcome(enum.StrEnum):
    """Чем закончилась записка закупки — кабинет переводит статус записки сюда."""

    APPROVED = "approved"  # последняя подпись
    NOT_APPROVED = "not_approved"  # отказ, «на переделку», отзыв, «на ознакомление» (`issued`)


def _seal(tenant_id: uuid.UUID, row_id: uuid.UUID, text: str) -> bytes:
    return encrypt_field(text, field_aad(tenant_id, _TABLE, row_id, _DESCRIPTION))


def read_purchase(row: Purchase) -> PurchaseRead:
    return PurchaseRead(
        id=row.id,
        memo_id=row.memo_id,
        memo_number=row.memo_number,
        department_id=row.department_id,
        article_id=row.article_id,
        author_id=row.author_id,
        period_start=row.period_start,
        amount=row.amount,
        description=decrypt_field(
            row.description_ciphertext, field_aad(row.tenant_id, _TABLE, row.id, _DESCRIPTION)
        ),
        state=row.state,
        over_limit_by=row.over_limit_by,
        sent_at=row.sent_at,
        approved_at=row.approved_at,
        released_at=row.released_at,
        closed_at=row.closed_at,
    )


async def _check_fields(session: AsyncSession, staff: StaffContext, data: PurchaseInput) -> None:
    """Оформляет распорядитель действующего подразделения; статья — действующая или никакой."""
    viewer = await load_viewer(session, staff)
    department = await session.get(Department, data.department_id)
    if department is None or data.department_id not in viewer.owned:
        raise not_found()
    if not department.is_active:
        raise wrong_state()
    if data.article_id is not None:
        article = await session.get(BudgetArticle, data.article_id)
        if article is None or not article.is_active:
            raise not_found()


async def locked_purchase(session: AsyncSession, memo_id: uuid.UUID) -> Purchase | None:
    """Закупка записки под блокировкой — после блокировки самой записки (её держит вызывающий)."""
    return await session.scalar(
        select(Purchase).where(Purchase.memo_id == memo_id).with_for_update()
    )


async def create_purchase(
    session: AsyncSession, staff: StaffContext, memo_id: uuid.UUID, data: PurchaseInput
) -> PurchaseRead:
    """Закупка в `draft` к черновику записки (§4 п. 2)."""
    await _check_fields(session, staff, data)
    row_id = uuid.uuid4()
    row = Purchase(
        id=row_id,
        memo_id=memo_id,
        department_id=data.department_id,
        article_id=data.article_id,
        author_id=staff.user_id,
        amount=data.amount,
        description_ciphertext=_seal(staff.tenant_id, row_id, data.description),
        state=PurchaseState.DRAFT,
    )
    session.add(row)
    await session.flush()
    await session.refresh(row)
    logger.info("budgets.purchase_drafted", purchase_id=str(row.id), memo_id=str(memo_id))
    return read_purchase(row)


async def update_purchase(
    session: AsyncSession, staff: StaffContext, memo_id: uuid.UUID, data: PurchaseInput
) -> PurchaseRead:
    """Правка полей закупки — только автором и только в черновике."""
    row = await locked_purchase(session, memo_id)
    if row is None or row.author_id != staff.user_id:
        raise not_found()
    if row.state is not PurchaseState.DRAFT:
        raise wrong_state()
    await _check_fields(session, staff, data)
    row.department_id = data.department_id
    row.article_id = data.article_id
    row.amount = data.amount
    row.description_ciphertext = _seal(staff.tenant_id, row.id, data.description)
    await session.flush()
    await session.refresh(row)
    return read_purchase(row)


async def save_purchase(
    session: AsyncSession, staff: StaffContext, memo_id: uuid.UUID, data: PurchaseInput
) -> PurchaseRead:
    """Поля формы к черновику записки: закупки ещё нет — создать, есть — поправить."""
    if await locked_purchase(session, memo_id) is None:
        return await create_purchase(session, staff, memo_id, data)
    return await update_purchase(session, staff, memo_id, data)


async def _require_owner(session: AsyncSession, row: Purchase) -> None:
    owner = await session.scalar(
        select(DepartmentOwner.id).where(
            DepartmentOwner.department_id == row.department_id,
            DepartmentOwner.user_id == row.author_id,
        )
    )
    if owner is None:
        raise not_an_owner()


async def reserve_on_send(
    session: AsyncSession,
    memo_id: uuid.UUID,
    *,
    memo_number: str,
    signer_ids: Collection[uuid.UUID],
) -> PurchaseRead | None:
    """Отправка записки занимает сумму (§4 п. 3). Не закупка — None; повтор — как есть."""
    row = await locked_purchase(session, memo_id)
    if row is None:
        return None
    if row.state is PurchaseState.PENDING:
        return read_purchase(row)
    if row.state is not PurchaseState.DRAFT:
        raise wrong_state()
    if not signer_ids:
        raise AppError(
            code=VALIDATION_ERROR_CODE,
            message="Закупку должен подписать хотя бы один получатель.",
            status_code=422,
            details=[{"field": "recipient_ids", "reason": "no_signer"}],
        )
    await _require_owner(session, row)
    config = await hotel_config(row.tenant_id)
    sent_at = utc_now()
    scope = budget_scope(hotel_today(config, sent_at), config.budgets)
    # FOR NO KEY UPDATE: отправки одного подразделения идут по очереди, а вставки строк,
    # ссылающихся на подразделение (KEY SHARE), блокировку не ждут.
    department = await session.scalar(
        select(Department).where(Department.id == row.department_id).with_for_update(key_share=True)
    )
    if department is None or not department.is_active:
        raise wrong_state()
    numbers = (await compute_numbers(session, [row.department_id], scope))[row.department_id]
    over = row.amount - numbers.free
    if over > 0 and config.budgets.overrun is BudgetOverrun.CONTROLLER:
        controllers = await active_controller_ids(row.tenant_id, signer_ids)
        if not controllers - {row.author_id}:
            raise overrun_needs_controller()
    row.state = PurchaseState.PENDING
    row.memo_number = memo_number
    row.period_start = scope.current
    row.sent_at = sent_at
    row.over_limit_by = over if over > 0 else None
    await session.flush()
    await session.refresh(row)
    await record_crossed(session, [row.department_id], config)
    logger.info(
        "budgets.purchase_reserved",
        purchase_id=str(row.id),
        department_id=str(row.department_id),
        over_limit=over > 0,
    )
    return read_purchase(row)


def move_by_outcome(row: Purchase, outcome: MemoOutcome) -> bool:
    """Перевести закупку по исходу записки; False — исход этому состоянию не подходит."""
    if outcome is MemoOutcome.APPROVED and row.state is PurchaseState.PENDING:
        row.state = PurchaseState.APPROVED
        row.approved_at = utc_now()
        return True
    if outcome is MemoOutcome.NOT_APPROVED and row.state in OPEN_STATES:
        row.state = PurchaseState.RELEASED
        row.released_at = utc_now()
        return True
    return False


async def on_memo_status(
    session: AsyncSession, memo_id: uuid.UUID, outcome: MemoOutcome
) -> PurchaseRead | None:
    """Исход записки закупки (§4 п. 4). Не закупка — None."""
    row = await locked_purchase(session, memo_id)
    if row is None:
        return None
    if not move_by_outcome(row, outcome):
        repeat = (outcome, row.state) in {
            (MemoOutcome.APPROVED, PurchaseState.APPROVED),
            (MemoOutcome.NOT_APPROVED, PurchaseState.RELEASED),
        }
        if not repeat:
            # Записку не ломаем: её путь — правила записки; страховка воркера сверит.
            logger.warning(
                "budgets.purchase_out_of_sync",
                purchase_id=str(row.id),
                state=row.state.value,
                outcome=outcome.value,
            )
        return read_purchase(row)
    await session.flush()
    await session.refresh(row)
    logger.info("budgets.purchase_moved", purchase_id=str(row.id), state=row.state.value)
    return read_purchase(row)


async def complete_purchase(staff: StaffContext, purchase_id: uuid.UUID) -> PurchaseRead:
    """«Закупка завершена» (§4 п. 6): одобренная → `closed`, сумма остаётся в расходе."""
    async with session_scope() as session:
        viewer = await load_viewer(session, staff)
        row = await session.scalar(
            select(Purchase).where(Purchase.id == purchase_id).with_for_update()
        )
        if row is None or not viewer.can_complete(row.department_id):
            raise not_found()
        if row.state is not PurchaseState.APPROVED:
            raise wrong_state()
        row.state = PurchaseState.CLOSED
        row.closed_at = utc_now()
        row.closed_by_id = staff.user_id
        await session.flush()
        await session.refresh(row)
        logger.info("budgets.purchase_closed", purchase_id=str(row.id))
        return read_purchase(row)


def _visible(viewer: BudgetViewer, staff: StaffContext, row: Purchase) -> bool:
    """Строку видят по подразделению (§6); черновик — только его автор, как черновик записки.
    Отозванный до отправки черновик не видит никто: «Не одобрена» о нём было бы неправдой."""
    if not viewer.can_view(row.department_id):
        return False
    if row.sent_at is None:
        return row.state is PurchaseState.DRAFT and row.author_id == staff.user_id
    return True


async def get_purchase(staff: StaffContext, purchase_id: uuid.UUID) -> PurchaseRead:
    async with session_scope() as session:
        viewer = await load_viewer(session, staff)
        row = await session.get(Purchase, purchase_id)
        if row is None or not _visible(viewer, staff, row):
            raise not_found()
        return read_purchase(row)


async def list_purchases(
    staff: StaffContext, *, department_id: uuid.UUID | None = None
) -> list[PurchaseRow]:
    """Закупки видимых подразделений, новые сверху, с оплаченным по каждой; черновики — только
    автору."""
    async with session_scope() as session:
        viewer = await load_viewer(session, staff)
        if department_id is not None:
            viewer.require_view(department_id)
        query = select(Purchase).order_by(Purchase.created_at.desc())
        if department_id is not None:
            query = query.where(Purchase.department_id == department_id)
        rows = [row for row in await session.scalars(query) if _visible(viewer, staff, row)]
        paid = await paid_by_purchase(session, [row.id for row in rows])
        return [
            PurchaseRow(**dict(read_purchase(row)), paid=paid.get(row.id, ZERO)) for row in rows
        ]
