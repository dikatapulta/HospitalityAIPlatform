"""Результат загрузки списка гостей в PMS — отметки менеджера по строкам (spec 0098 §6, #1521).

Отметить можно строки последней версии: «В PMS», «PMS не приняла» с причиной, «Поправить в PMS
руками» или снять отметку. Ещё снимается отметка с гостя, которого в последней версии уже нет,
а PMS его держит («Убран из PMS» памятки, `rooming_state.PmsState.gone`): отметки снимаются
со всех его строк в прежних версиях, и строка уходит из памятки. Другая строка прежней версии —
002: список сменился, пока менеджер отмечал.
"""

from __future__ import annotations

import uuid

from sqlalchemy import update

from hospitality.modules.sales.access import (
    acting,
    invalid_transition,
    load_inquiry,
    lock_row,
    require_open,
    sales_config,
)
from hospitality.modules.sales.group_models import SalesRoomingRow
from hospitality.modules.sales.group_schemas import PmsMark, RoomingVersionRead
from hospitality.modules.sales.models import SalesInquiry
from hospitality.modules.sales.rooming import (
    latest_version,
    require_group,
    rows_by_version,
    version_read,
    version_rows,
)
from hospitality.modules.sales.rooming_state import pms_state
from hospitality.modules.sales.schemas import SalesActor
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)


async def mark_rooming_pms(
    actor: SalesActor, inquiry_id: uuid.UUID, mark: PmsMark
) -> RoomingVersionRead:
    """Отметить строки; повтор той же отметки ничего не меняет, кроме времени."""
    await sales_config(actor)
    async with session_scope() as session:
        await lock_row(session, SalesInquiry.id, inquiry_id)
        row = await load_inquiry(session, actor, inquiry_id, edit=True)
        require_group(row)
        require_open(row)
        latest = await latest_version(session, row.id)
        if latest is None:
            raise invalid_transition("The group has no guest list")
        ids = set(mark.row_ids)
        old = ids - {item.id for item in await version_rows(session, latest.id)}
        if old:
            state = pms_state(await rows_by_version(session, row.id))
            gone = {item.row.id: item.ids for item in state.gone}
            if mark.status is not None or not old <= gone.keys():
                raise invalid_transition("Rows are not in the latest guest list version")
            ids |= {row_id for key in old for row_id in gone[key]}
        marked = mark.status is not None
        await session.execute(
            update(SalesRoomingRow)
            .where(SalesRoomingRow.id.in_(ids))
            .values(
                pms_status=mark.status,
                pms_reason=mark.reason,
                pms_marked_at=utc_now() if marked else None,
                pms_marked_by_user_id=actor.user_id if marked else None,
            )
        )
        department = row.department
        session.expire_all()
        await session.refresh(latest)
        read = await version_read(session, latest)
    logger.info(
        "sales.rooming_pms_marked",
        inquiry_id=str(inquiry_id),
        version=read.version,
        rows=len(mark.row_ids),
        removed=len(old),
        status=mark.status.value if mark.status else None,
        **acting(actor, department),
    )
    return read
