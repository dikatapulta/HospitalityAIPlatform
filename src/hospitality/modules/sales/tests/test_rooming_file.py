"""«Скачать для Opera» и памятка «Поправить в PMS руками» (spec 0100 §2, #1521).

Файл «импортирует» Fake-адаптер PMS: он, как Opera, только создаёт брони, поэтому гость, дважды
попавший в файл, виден второй бронью (`rooming_guests`).

F811 отключён на файл: фикстура-параметр называется как реимпортированная фикстура.
"""

# ruff: noqa: F811

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from datetime import date, timedelta
from typing import Any, Protocol

import pytest

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.group_models import PmsRowStatus, SalesRoomingRow
from hospitality.modules.sales.rooming_compose import compose_rooming
from hospitality.modules.sales.rooming_state import carry_marks, pms_state
from hospitality.modules.sales.tests.conftest import Hotel, create, hotel_today, rooms_inquiry
from hospitality.modules.sales.tests.test_rooming import _csv, _d
from hospitality.platform.staff_actions import StaffAction, list_actor_actions
from hospitality.shared.db import utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context
from tests.conftest import fake_pms  # noqa: F401  (фикстура)

BLOCK = "ACME0410"
IN, OUT = date(2027, 3, 1), date(2027, 3, 4)
Status = PmsRowStatus


class RoomingPms(Protocol):
    """Что тест видит у Fake-адаптера фикстуры: модуль не импортирует `integrations/`."""

    def reject_rooming_guest(self, last_name: str, reason: str) -> None: ...
    def accept_rooming_guest(self, last_name: str) -> None: ...
    def import_rooming_list(self, content: bytes) -> dict[str, str | None]: ...
    def rooming_guests(self, block_code: str) -> list[str]: ...


# --- Без базы: что держит PMS и что идёт в файл ---------------------------------


def _row(
    last: str,
    status: PmsRowStatus | None = None,
    *,
    check_in: date | None = IN,
    room: str | None = "DBL",
    mate: str | None = None,
    line: int = 1,
) -> SalesRoomingRow:
    return SalesRoomingRow(
        id=uuid.uuid4(),
        line=line,
        last_name=last,
        first_name=None,
        room_type=room,
        check_in=check_in,
        check_out=OUT,
        roommate=mate,
        pms_status=status,
    )


def _upload(versions: list[list[SalesRoomingRow]], *rows: SalesRoomingRow) -> None:
    """Новая версия списка — с переносом отметок, как `upload_rooming`."""
    carry_marks(versions, rows)
    versions.append(list(rows))


def _state(
    versions: Sequence[Sequence[SalesRoomingRow]],
) -> tuple[dict[str, date | None], set[str]]:
    """Гость последней версии → заезд, который держит PMS; и кого из PMS убрать."""
    state = pms_state(versions)
    return (
        {
            row.last_name: state.guests[row.id].row.check_in
            for row in versions[-1]
            if row.id in state.guests
        },
        {item.row.last_name for item in state.gone},
    )


def _marks(versions: Sequence[Sequence[SalesRoomingRow]]) -> list[PmsRowStatus | None]:
    return [row.pms_status for row in versions[-1]]


def test_changed_guest_goes_to_the_memo_and_back() -> None:
    """Сменил даты дважды и вернулся: PMS всё время держит первые даты, в файл он не попадает."""
    late, later = IN + timedelta(days=1), IN + timedelta(days=2)
    versions = [[_row("Петров", Status.ACCEPTED)]]
    _upload(versions, _row("Петров", check_in=late))
    _upload(versions, _row("Петров", check_in=later))
    assert _marks(versions) == [Status.MANUAL]
    assert _state(versions) == ({"Петров": IN}, set())
    assert compose_rooming(3, versions[-1]).rows == ()

    _upload(versions, _row("Петров"))
    assert _marks(versions) == [Status.ACCEPTED]

    # Исправил в PMS — дальше она держит новые даты.
    _upload(versions, _row("Петров", check_in=late))
    versions[-1][0].pms_status = Status.ACCEPTED
    assert _state(versions) == ({"Петров": late}, set())


def test_replaced_guest_is_renamed_only_if_the_pms_had_the_first_one() -> None:
    versions = [[_row("Смирнов", Status.ACCEPTED), _row("Орлов", Status.REJECTED, room="TWN")]]
    versions[0][1].pms_reason = "нет TWN"
    _upload(versions, _row("Кузнецов"), _row("Зайцев", room="TWN"))
    renamed, new = versions[-1]
    assert (renamed.pms_status, new.pms_status, new.pms_reason) == (Status.MANUAL, None, None)
    assert [row.last_name for row in compose_rooming(2, versions[-1]).rows] == ["Зайцев"]


def test_removed_guest_stays_in_the_memo_until_cleared_or_returned() -> None:
    versions = [[_row("Иванов", Status.ACCEPTED), _row("Петров", Status.ACCEPTED, room="TWN")]]
    _upload(versions, _row("Иванов"))
    _upload(versions, _row("Иванов"), _row("Новый", room="SGL"))
    # Две версии спустя убранный всё ещё в PMS.
    assert _state(versions) == ({"Иванов": IN}, {"Петров"})

    # Вернулся в список с другими датами — та же бронь, а не новая.
    late = IN + timedelta(days=1)
    _upload(versions, _row("Иванов"), _row("Петров", check_in=late, room="TWN"))
    assert _state(versions) == ({"Иванов": IN, "Петров": IN}, set())
    assert versions[-1][1].pms_status is Status.MANUAL


def test_cleared_mark_means_the_pms_does_not_have_the_guest() -> None:
    """Менеджер снял ошибочную отметку: гость новый. Снял с изменённого — прежняя бронь лишняя."""
    versions = [[_row("Иванов", Status.ACCEPTED), _row("Петров", Status.ACCEPTED)]]
    _upload(versions, _row("Иванов"), _row("Петров", check_in=IN + timedelta(days=1)))
    for row in versions[-1]:
        row.pms_status = None
    assert _state(versions) == ({}, {"Петров"})
    assert len(compose_rooming(2, versions[-1]).rows) == 2


def test_file_rows_roommates_codes_and_skipped_lines() -> None:
    rows = [
        _row("Иванов", Status.ACCEPTED, mate="Сидоров", line=2),
        _row("Сидоров", line=3),
        _row("Белов", room="Стандарт", mate="Чернов", line=4),
        _row("Чернов", line=5),
        _row("", line=6),
        _row("Безднёв", check_in=None, line=7),
        _row("Гость (обезличен)", line=8),
    ]
    found = compose_rooming(2, rows)
    assert [(r.last_name, r.record_number, r.share_with, r.room_type) for r in found.rows] == [
        ("Сидоров", 20_002, None, "DBL"),
        ("Белов", 20_003, None, None),
        ("Чернов", 20_004, 20_003, "DBL"),
    ]
    assert (found.skipped_lines, found.plain_types) == ((6, 7, 8), ("Стандарт",))
    assert [(new.last_name, held.last_name) for new, held in found.joins] == [("Сидоров", "Иванов")]


# --- С базой: группа, Fake-импорт, права --------------------------------------


def _line(last: str, start: date, *, shift: int = 0) -> str:
    return f"{last};;DBL;{_d(start + timedelta(days=shift))};{_d(start + timedelta(days=3))};;"


async def _mark(
    hotel: Hotel,
    group_id: uuid.UUID,
    rows: Sequence[sales_api.RoomingRowRead],
    status: PmsRowStatus | None,
    reason: str | None = None,
) -> None:
    mark = sales_api.PmsMark(row_ids=[row.id for row in rows], status=status, reason=reason)
    await sales_api.mark_rooming_pms(hotel.rooms, group_id, mark)


async def _import(hotel: Hotel, group_id: uuid.UUID, pms: RoomingPms) -> dict[str, str | None]:
    """Менеджер скачал файл, загрузил в PMS и отметил результат по строкам."""
    exported = await sales_api.export_rooming_file(hotel.rooms_head, group_id)
    result = pms.import_rooming_list(exported.content)
    card = await sales_api.get_group(hotel.rooms, group_id)
    assert card.rooming is not None
    for row in card.rooming.rows:
        if row.last_name in result:
            reason = result[row.last_name]
            status = Status.REJECTED if reason else Status.ACCEPTED
            await _mark(hotel, group_id, [row], status, reason)
    return result


async def _group(hotel: Hotel, *, block: str | None = BLOCK) -> tuple[uuid.UUID, date]:
    group = await create(hotel, rooms_inquiry(30))
    if block is not None:
        with tenant_context(hotel.tenant_id):
            await sales_api.mark_milestone(
                hotel.rooms,
                group.id,
                sales_api.MilestoneMark(key=sales_api.MilestoneKey.OPERA_BLOCK, value=block),
            )
    return group.id, hotel_today() + timedelta(days=30)


async def test_opera_took_27_of_30_and_the_next_file_has_three(
    hotel: Hotel, fake_pms: RoomingPms
) -> None:
    group_id, start = await _group(hotel)
    names = [f"Гость{number:02}" for number in range(30)]
    refused = names[:3]
    for name in refused:
        fake_pms.reject_rooming_guest(name, "нет категории в блоке")
    with tenant_context(hotel.tenant_id):
        await sales_api.upload_rooming(
            hotel.rooms, group_id, _csv(*(_line(name, start) for name in names))
        )
        first = await _import(hotel, group_id, fake_pms)
        assert len(first) == 30 and [name for name, reason in first.items() if reason] == refused

        for name in refused:
            fake_pms.accept_rooming_guest(name)
        state = await sales_api.rooming_file_state(hotel.rooms_head, group_id)
        assert (state.guests, state.listed, state.fixes, state.training) == (3, 30, [], True)
        assert list(await _import(hotel, group_id, fake_pms)) == refused

        # Второй файл никого не удвоил, третьего нет.
        assert fake_pms.rooming_guests(BLOCK) == names
        with pytest.raises(AppError) as nothing:
            await sales_api.export_rooming_file(hotel.rooms_head, group_id)
        exports = await list_actor_actions(
            hotel.rooms_head.user_id,
            frozenset({StaffAction.SALES_EXPORT_GUESTS}),
            since=utc_now() - timedelta(minutes=5),
        )
    assert nothing.value.code == sales_api.ERR_SALES_ROOMING_FILE_REFUSED
    assert "nothing_new" in nothing.value.message and "Гость" not in nothing.value.message
    assert sorted(item.rows_count or 0 for item in exports) == [3, 30]


async def test_second_version_sends_only_new_guests_and_a_memo(
    hotel: Hotel, fake_pms: RoomingPms
) -> None:
    group_id, start = await _group(hotel)
    v1 = ("Иванов", "Петров", "Смирнов", "Уехавший")
    with tenant_context(hotel.tenant_id):
        rows = [_line(name, start) for name in v1[:3]]
        await sales_api.upload_rooming(
            hotel.rooms, group_id, _csv(*rows, _line("Уехавший", start, shift=2))
        )
        await _import(hotel, group_id, fake_pms)
        await sales_api.upload_rooming(
            hotel.rooms,
            group_id,
            _csv(
                _line("Иванов", start),
                _line("Петров", start, shift=1),
                _line("Кузнецов", start),
                "Новый;;SGL;;;Иванов;",
            ),
        )
        state = await sales_api.rooming_file_state(hotel.rooms_head, group_id)
        found = {
            (fix.kind, fix.before.last_name, fix.after and fix.after.last_name): fix
            for fix in state.fixes
        }
        assert set(found) == {
            ("changed", "Петров", "Петров"),
            ("replaced", "Смирнов", "Кузнецов"),
            ("removed", "Уехавший", None),
            ("share", "Иванов", "Новый"),
        }
        assert list(await _import(hotel, group_id, fake_pms)) == ["Новый"]

        # «Исправлено в PMS» и «Убран из PMS» закрывают памятку.
        gone = found[("removed", "Уехавший", None)]
        with pytest.raises(AppError) as wrong:
            await _mark(hotel, group_id, [gone.before], Status.ACCEPTED)
        await _mark(hotel, group_id, [gone.before], None)
        for key in (("changed", "Петров", "Петров"), ("replaced", "Смирнов", "Кузнецов")):
            after = found[key].after
            assert after is not None
            await _mark(hotel, group_id, [after], Status.ACCEPTED)
        done = await sales_api.rooming_file_state(hotel.rooms_head, group_id)
    assert wrong.value.code == sales_api.ERR_SALES_INVALID_TRANSITION
    assert (done.fixes, done.problem) == ([], sales_api.RoomingFileProblem.NOTHING_NEW)
    assert fake_pms.rooming_guests(BLOCK) == sorted([*v1, "Новый"])


async def test_removed_after_a_change_leaves_the_memo_for_good(
    hotel: Hotel, fake_pms: RoomingPms
) -> None:
    """Гость сменил даты, а потом его убрали: отметки снимаются со всех его строк — иначе он
    вернулся бы в памятку из средней версии."""
    group_id, start = await _group(hotel)
    stays = _line("Иванов", start)
    with tenant_context(hotel.tenant_id):
        await sales_api.upload_rooming(
            hotel.rooms, group_id, _csv(stays, _line("Петров", start, shift=1))
        )
        await _import(hotel, group_id, fake_pms)
        await sales_api.upload_rooming(
            hotel.rooms, group_id, _csv(stays, _line("Петров", start, shift=2))
        )
        await sales_api.upload_rooming(hotel.rooms, group_id, _csv(stays))
        [gone] = (await sales_api.rooming_file_state(hotel.rooms_head, group_id)).fixes
        assert (gone.kind, gone.before.check_in) == ("removed", start + timedelta(days=1))
        await _mark(hotel, group_id, [gone.before], None)
        assert (await sales_api.rooming_file_state(hotel.rooms_head, group_id)).fixes == []


async def _refusal(actor: sales_api.SalesActor, group_id: uuid.UUID) -> AppError:
    with pytest.raises(AppError) as caught:
        await sales_api.export_rooming_file(actor, group_id)
    return caught.value


async def test_who_may_download_and_what_is_missing(hotel: Hotel, fake_pms: RoomingPms) -> None:
    group_id, start = await _group(hotel, block=None)
    booking = await create(hotel, rooms_inquiry(3))
    head = hotel.rooms_head
    with tenant_context(hotel.tenant_id):
        assert "no_list" in (await _refusal(head, group_id)).message
        await sales_api.upload_rooming(hotel.rooms, group_id, _csv(_line("Иванов", start)))
        assert "no_block" in (await _refusal(head, group_id)).message
        await sales_api.mark_milestone(
            hotel.rooms,
            group_id,
            sales_api.MilestoneMark(
                key=sales_api.MilestoneKey.OPERA_BLOCK, value="заведу в понедельник утром"
            ),
        )
        refused = await _refusal(head, group_id)
        codes: dict[str, Any] = {
            "member": (await _refusal(hotel.rooms, group_id)).code,
            "viewer": (await _refusal(hotel.viewer, group_id)).code,
            "events": (await _refusal(hotel.events, group_id)).code,
            "booking": (await _refusal(head, booking.id)).code,
        }
        exports = await list_actor_actions(
            head.user_id,
            frozenset({StaffAction.SALES_EXPORT_GUESTS}),
            since=utc_now() - timedelta(minutes=5),
        )
    assert (refused.status_code, "bad_block" in refused.message) == (409, True)
    assert codes == {
        "member": sales_api.ERR_SALES_FORBIDDEN,
        "viewer": sales_api.ERR_SALES_FORBIDDEN,
        "events": sales_api.ERR_SALES_NOT_FOUND,
        "booking": sales_api.ERR_SALES_INVALID_TRANSITION,
    }
    assert exports == []  # отказ строки журнала не оставляет


async def test_the_file_has_only_what_the_import_needs(hotel: Hotel, fake_pms: RoomingPms) -> None:
    """Примечание менеджера (бывает о здоровье) из отдела не уходит."""
    group_id, start = await _group(hotel)
    line = f"Иванов;Иван;DBL;{_d(start)};{_d(start + timedelta(days=2))};;аллергия на орехи"
    with tenant_context(hotel.tenant_id):
        await sales_api.upload_rooming(hotel.rooms, group_id, _csv(line))
        exported = await sales_api.export_rooming_file(hotel.rooms_head, group_id)
    [row] = json.loads(exported.content)["rows"]
    assert set(row) == {
        "record_number",
        "last_name",
        "first_name",
        "arrival",
        "departure",
        "room_type",
        "share_with",
    }
    assert "аллергия" not in exported.content.decode()
