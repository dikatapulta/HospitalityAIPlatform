"""Что из списка гостей уже держит PMS — без базы (spec 0100 §2, #1521).

Импорт списка в PMS только создаёт брони: гость, загруженный раньше и сменивший даты, в файле
второй раз дал бы вторую бронь. Отметки PMS стоят на строках версий, поэтому «что в PMS»
считается проходом по версиям от первой к последней:

- строка с отметкой «В PMS» — PMS держит эту строку;
- «Поправить в PMS руками» — PMS держит прежние данные гостя (или эту же строку, если отметку
  поставил менеджер);
- строка без отметки или «PMS не приняла» — в PMS её нет; если раньше PMS держала тех же людей
  с другими данными, та бронь осталась лишней.

Гость, которого PMS держит, а в последней версии его нет, — в `gone`: его убирают руками.
Отметку о том, что убрали, ставят снятием отметок со всех его строк (`InPms.ids`).

Сопоставление соседних версий — `rooming_parse.match_versions`, как у «Что изменилось».
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from hospitality.modules.sales.group_models import PmsRowStatus, SalesRoomingRow
from hospitality.modules.sales.rooming_parse import match_versions, same_guest


@dataclass(frozen=True, slots=True)
class InPms:
    """Гость, которого держит PMS: `row` — его данные в PMS, `ids` — строки версий с отметками,
    по которым это известно."""

    row: SalesRoomingRow
    ids: tuple[uuid.UUID, ...]


@dataclass(frozen=True, slots=True)
class PmsState:
    """`guests` — по id строки последней версии; `gone` — в PMS есть, в списке уже нет."""

    guests: Mapping[uuid.UUID, InPms] = field(default_factory=dict)
    gone: tuple[InPms, ...] = ()


def _links(
    state: PmsState, before: Sequence[SalesRoomingRow], rows: Sequence[SalesRoomingRow]
) -> tuple[dict[uuid.UUID, InPms], list[InPms]]:
    """Кого из PMS продолжает каждая строка новой версии и кто остался без продолжения."""
    found = match_versions(before, rows)
    links = {
        after.id: state.guests[old.id]
        for old, after in (*found.same, *found.changed, *found.replaced)
        if old.id in state.guests
    }
    gone = [
        *state.gone,
        *(state.guests[row.id] for row in found.removed if row.id in state.guests),
    ]
    # Гостя убрали из списка и вернули, а из PMS его ещё не убирали: это та же бронь.
    back = match_versions([item.row for item in gone], found.added)
    returned = {old.id: after.id for old, after in (*back.same, *back.changed)}
    links |= {returned[item.row.id]: item for item in gone if item.row.id in returned}
    return links, [item for item in gone if item.row.id not in returned]


def pms_state(versions: Sequence[Sequence[SalesRoomingRow]]) -> PmsState:
    """Состояние по всем версиям списка, от первой к последней."""
    state = PmsState()
    before: Sequence[SalesRoomingRow] = ()
    for rows in versions:
        links, gone = _links(state, before, rows)
        guests: dict[uuid.UUID, InPms] = {}
        for row in rows:
            known = links.get(row.id)
            ids = (*(known.ids if known else ()), row.id)
            if row.pms_status is PmsRowStatus.ACCEPTED:
                guests[row.id] = InPms(row, ids)
            elif row.pms_status is PmsRowStatus.MANUAL:
                guests[row.id] = InPms(known.row if known else row, ids)
            elif known is not None and not same_guest(known.row, row):
                gone.append(known)
        state, before = PmsState(guests, tuple(gone)), rows
    return state


def carry_marks(
    versions: Sequence[Sequence[SalesRoomingRow]], rows: Sequence[SalesRoomingRow]
) -> None:
    """Отметки строкам новой версии: тот же гость — как было; вернулся к данным, которые держит
    PMS, — «В PMS»; PMS держит другие данные — «Поправить в PMS руками»; остальные — без
    отметки. Отметка, которую поставила программа, автора не имеет."""
    if not versions:
        return
    same = match_versions(versions[-1], rows).same
    for before, after in same:
        _copy(before, after)
    links, _ = _links(pms_state(versions), versions[-1], rows)
    copied = {after.id for _, after in same}
    for row in rows:
        known = links.get(row.id)
        if known is None or row.id in copied:
            continue
        if known.row.pms_status is PmsRowStatus.ACCEPTED and same_guest(known.row, row):
            _copy(known.row, row)
        else:
            row.pms_status = PmsRowStatus.MANUAL


def _copy(before: SalesRoomingRow, after: SalesRoomingRow) -> None:
    after.pms_status, after.pms_reason = before.pms_status, before.pms_reason
    after.pms_marked_at = before.pms_marked_at
    after.pms_marked_by_user_id = before.pms_marked_by_user_id
