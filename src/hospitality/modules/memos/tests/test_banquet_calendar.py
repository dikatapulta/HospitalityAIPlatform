"""График банкетов (spec 0117 §6, §9, §11; #1902): только три утверждённые записки последней версии,
сумм нет, служба из списка видит график, но не записку; ссылка на записку — только автору
(#1927)."""

from __future__ import annotations

from datetime import date

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.tests import banquet
from hospitality.modules.memos.tests.banquet import (
    CANCEL,
    DAY,
    EVENT,
    KITCHEN,
    SERVICE,
    SUPPLY,
    approved,
    change,
    close,
    created,
    sent,
    set_up,
    sign,
)
from hospitality.modules.memos.tests.conftest import Hotel, act, make_hotel
from hospitality.modules.memos.tests.payment import SEND, ids, mark, refusal
from hospitality.platform.memo_routes_config import MemoBanquetSettings
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.tenancy import tenant_context
from tests.passkey_authenticator import staff_member

NOT_FOUND = (memos_api.ERR_MEMO_NOT_FOUND, "")
REJECT = memos_api.RejectIntent(comment="Дорого")


def _settings(hotel: Hotel, **changes: object) -> MemoBanquetSettings:
    return MemoBanquetSettings.model_validate(
        {
            "author_ids": ids(hotel.author),
            "standard_approver_id": hotel.boss.user_id,
            **changes,
        }
    )


async def _shown(
    hotel: Hotel, staff: StaffContext | None = None, month: date = DAY
) -> list[tuple[str, int, bool]]:
    """Строки графика: день с временем, гостей и пометка «на согласовании»."""
    with tenant_context(hotel.tenant_id):
        rows = await memos_api.banquet_calendar(staff or hotel.author, month)
    return [(f"{row.event.day} {row.event.start}", row.event.guests, row.pending) for row in rows]


async def test_three_approved_memos_of_the_latest_version(hotel: Hotel) -> None:
    """Двух подписанных мало; изменённое пропадает до новых подписей; отменённого нет."""
    await set_up(hotel)
    memos = await sent(hotel)
    for kind in (SERVICE, KITCHEN):
        await sign(hotel, kind, memos[kind])
        assert await _shown(hotel) == []
    await sign(hotel, SUPPLY, memos[SUPPLY])
    assert await _shown(hotel) == [("2027-02-14 18:00", 101, False)]
    # Бухгалтерия сняла одну с исполнения — деньги и сам банкет разные вещи.
    off = memos_api.CancelIntent(step_key="kassa", reason="Оплатили иначе")
    await mark(hotel, hotel.outsider, memos[SUPPLY], off)
    assert len(await _shown(hotel)) == 1

    moved = await close(hotel, memos[SERVICE], change(day="2027-02-27"))
    assert await _shown(hotel) == []
    for kind, memo_id in zip((SERVICE, KITCHEN, SUPPLY), moved.memo_ids, strict=True):
        await act(hotel, hotel.author, memo_id, SEND)
        await sign(hotel, kind, memo_id)
    assert await _shown(hotel) == [("2027-02-27 18:00", 150, False)]
    await close(hotel, moved.memo_ids[0], CANCEL)
    assert await _shown(hotel) == []


async def test_pending_ones_are_marked_when_the_hotel_asks(hotel: Hotel) -> None:
    """С настройкой изменённое стоит с пометкой. Черновики, которых никто не видел, отказ и отзыв
    всех трёх — не «на согласовании»."""
    await set_up(hotel, memo_banquets=_settings(hotel, calendar_shows_pending=True))
    memos = await created(hotel)
    assert await _shown(hotel) == []
    for memo_id in memos.values():
        await act(hotel, hotel.author, memo_id, SEND)
    assert await _shown(hotel) == [("2027-02-14 18:00", 101, True)]
    moved = await close(hotel, memos[SERVICE], change())
    assert await _shown(hotel) == [("2027-02-14 18:00", 150, True)]
    service, kitchen, supply = moved.memo_ids
    await act(hotel, hotel.author, kitchen, SEND)
    await act(hotel, hotel.senior, kitchen, REJECT)
    assert await _shown(hotel) == []
    again = await close(hotel, service, change())  # по отказу — те же данные
    assert len(await _shown(hotel)) == 1
    with tenant_context(hotel.tenant_id):
        for place, memo_id in enumerate(again.memo_ids, start=1):
            await memos_api.withdraw(hotel.author, memo_id)
            assert len(await _shown(hotel)) == (place < 3)


async def test_month_is_the_hotels(hotel: Hotel) -> None:
    """Границы месяца — по поясу отеля, внутри — по времени; в другом отеле и месяце пусто."""
    await set_up(hotel)
    late = await approved(hotel, day="2027-01-31", start="23:30", guests=30)
    await approved(hotel, day="2027-02-01", start="00:30", guests=40)
    await approved(hotel, day="2027-02-01", start="00:00", guests=50)
    assert await _shown(hotel) == [("2027-02-01 00:00", 50, False), ("2027-02-01 00:30", 40, False)]
    assert await _shown(hotel, month=date(2027, 1, 5)) == [("2027-01-31 23:30", 30, False)]
    assert await _shown(hotel, month=date(2027, 3, 1)) == []
    foreign = await make_hotel("hotel-calendar-other")
    await set_up(foreign)
    assert await _shown(foreign) == []
    call = memos_api.get_memo(foreign.boss, late[SERVICE])
    assert await refusal(foreign, call) == NOT_FOUND


async def test_who_sees_the_calendar(hotel: Hotel) -> None:
    """Люди порядков и названные службы — да; менеджер вне порядков, прочие и чужой отель — нет.
    Служба из списка к самой записке доступа не получает, и сумм в её строке нет."""
    await set_up(hotel, memo_banquets=_settings(hotel, calendar_service_keys=("kitchen",)))
    memos = await approved(hotel)
    stranger, manager = [
        (await staff_member(hotel.tenant_id, hotel.slug, role=role)).context
        for role in (StaffRole.STAFF, StaffRole.MANAGER)
    ]
    cook = stranger.model_copy(update={"service_keys": frozenset({"kitchen", "bar"})})
    barman = stranger.model_copy(update={"service_keys": frozenset({"bar"})})
    in_routes = (hotel.author, hotel.signer_a, hotel.signer_b, hotel.senior, hotel.boss)
    config = await banquet.config_of(hotel)
    for staff in (*in_routes, hotel.other_manager, cook):
        assert memos_api.sees_calendar(staff, config)
        assert len(await _shown(hotel, staff)) == 1
    # Кассир — не человек порядка: шаги бухгалтерии общие на все записки.
    for staff in (stranger, barman, manager, hotel.outsider):
        assert not memos_api.sees_calendar(staff, config)
        call = memos_api.banquet_calendar(staff, DAY)
        assert await refusal(hotel, call) == NOT_FOUND
    for memo_id in memos.values():
        assert await refusal(hotel, memos_api.get_memo(cook, memo_id)) == NOT_FOUND
    with tenant_context(hotel.tenant_id):
        assert await memos_api.list_memos(cook, memos_api.MemoBox.ALL) == []
        [row] = await memos_api.banquet_calendar(cook, DAY)
    assert row.model_dump(mode="json") == {
        "event": {
            "title": EVENT,
            "day": "2027-02-14",
            "start": "18:00",
            "hall": "Большой зал",
            "guests": 101,
        },
        "pending": False,
        "memo_id": None,
    }
    # Автору строка ведёт на записку мероприятия — первую из трёх (#1927).
    with tenant_context(hotel.tenant_id):
        [own] = await memos_api.banquet_calendar(hotel.author, DAY)
        [other] = await memos_api.banquet_calendar(hotel.boss, DAY)
    assert (own.memo_id, other.memo_id) == (memos[SERVICE], None)


async def test_no_flag_or_routes_no_calendar(hotel: Hotel) -> None:
    await set_up(hotel)
    for fields in ({"memo_payout_routes_enabled": False}, {"memo_routes": ()}):
        await banquet.configured(hotel, **fields)
        assert not memos_api.sees_calendar(hotel.author, await banquet.config_of(hotel))
        call = memos_api.banquet_calendar(hotel.author, DAY)
        assert await refusal(hotel, call) == NOT_FOUND
