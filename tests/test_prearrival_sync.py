"""Сверка заездов, выпуск ссылки заезда и срок хранения (spec 0101 §3–§5, §7).

Отчёт заездов кладёт Fake-адаптер, сверку зовёт тот же шаг, что воркер. Вход гостя по
ссылке — `test_prearrival_entry.py`.
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from prometheus_client import REGISTRY
from sqlalchemy import select

from hospitality.integrations.pms import FakePmsAdapter
from hospitality.modules.guests import api as guests_api
from hospitality.modules.guests.models import Stay
from hospitality.modules.prearrival import api as prearrival_api
from hospitality.modules.prearrival.models import ArrivalInvite, InviteState, LinkDelivery
from hospitality.shared.db import session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context
from tests.conftest import (  # noqa: F401  (реимпорт общих фикстур для pytest)
    canonical_database,
    migrated_database_name,
)
from tests.prearrival_hotel import (  # noqa: F401  (фикстуры для pytest)
    add_hotel,
    check_in_booking,
    check_out_booking,
    hotel,
    invite_links,
    invites,
    issue,
    pms,
    report,
    today,
)


async def test_report_rows_in_horizon_become_invites(pms: FakePmsAdapter, hotel: uuid.UUID) -> None:
    day = today()
    await report(
        pms,
        hotel,
        ("A1", day),
        ("A2", day + timedelta(days=1)),
        ("LATE", day - timedelta(days=1)),  # бизнес-дата Opera отстаёт до ночного аудита
        ("FAR", day + timedelta(days=2)),  # за горизонтом `days_ahead = 1`
        ("OLD", day - timedelta(days=2)),
    )

    found = await invites(hotel)

    assert set(found) == {"A1", "A2", "LATE"}
    assert found["A2"].arrival_date == day + timedelta(days=1)
    assert {i.state for i in found.values()} == {InviteState.EXPECTED}


async def test_same_report_twice_counts_no_miss(pms: FakePmsAdapter, hotel: uuid.UUID) -> None:
    await report(pms, hotel, ("A1", today()), ("A2", today()))
    await report(pms, hotel, ("B1", today()))
    await prearrival_api.sync_arrivals_from_pms()  # тот же source_id — ноль действий

    found = await invites(hotel)
    assert {found[ref].missed_snapshots for ref in ("A1", "A2")} == {1}


async def test_booking_gone_from_two_reports_expires_with_links(
    pms: FakePmsAdapter, hotel: uuid.UUID
) -> None:
    await report(pms, hotel, ("A1", today()), ("A2", today()))
    await issue(hotel, "A1")
    await report(pms, hotel, ("A2", today()))
    assert (await invites(hotel))["A1"].state == InviteState.EXPECTED  # один пропуск — живо

    await report(pms, hotel, ("A2", today()))

    found = await invites(hotel)
    assert (found["A1"].state, found["A2"].state) == (InviteState.EXPIRED, InviteState.EXPECTED)
    assert all(link.revoked_at is not None for link in await invite_links(hotel, found["A1"].id))


async def test_booking_in_house_lives_until_check_out(
    pms: FakePmsAdapter, hotel: uuid.UUID
) -> None:
    await report(pms, hotel, ("A1", today()))
    await check_in_booking(pms, hotel, "305", "A1")
    await report(pms, hotel, ("B1", today()))
    await report(pms, hotel, ("B1", today()))  # заселённой брони в отчёте заездов нет — в доме есть

    seen = (await invites(hotel))["A1"]
    assert (seen.state, seen.stay_seen_at is not None) == (InviteState.EXPECTED, True)

    await check_out_booking(pms, hotel, "A1")
    await prearrival_api.sync_arrivals_from_pms()
    assert (await invites(hotel))["A1"].state == InviteState.EXPIRED


async def test_stay_that_never_came_expires_after_arrival_plus_one(
    pms: FakePmsAdapter, hotel: uuid.UUID
) -> None:
    with tenant_context(hotel):
        async with session_scope() as session:
            session.add(
                ArrivalInvite(booking_ref="NOSHOW", arrival_date=today() - timedelta(days=2))
            )
            session.add(ArrivalInvite(booking_ref="LATE", arrival_date=today() - timedelta(days=1)))

    await prearrival_api.sync_arrivals_from_pms()  # без нового отчёта: правило по часам

    found = await invites(hotel)
    assert (found["NOSHOW"].state, found["LATE"].state) == (
        InviteState.EXPIRED,
        InviteState.EXPECTED,
    )


async def test_rescheduled_booking_comes_back(pms: FakePmsAdapter, hotel: uuid.UUID) -> None:
    await report(pms, hotel, ("A1", today()))
    await report(pms, hotel, ("B1", today()))
    await report(pms, hotel, ("B1", today()))
    assert (await invites(hotel))["A1"].state == InviteState.EXPIRED

    await report(pms, hotel, ("A1", today() + timedelta(days=1)))

    revived = (await invites(hotel))["A1"]
    assert (revived.state, revived.arrival_date) == (
        InviteState.EXPECTED,
        today() + timedelta(days=1),
    )


async def test_empty_report_is_no_miss(pms: FakePmsAdapter, hotel: uuid.UUID) -> None:
    """Файл без строк в горизонте — сбой выгрузки, а не «все брони пропали» (#1551)."""
    await report(pms, hotel, ("A1", today()))
    await issue(hotel, "A1")
    await report(pms, hotel)
    await report(pms, hotel, ("FAR", today() + timedelta(days=3)))  # строки — только за горизонтом
    await report(pms, hotel)

    found = (await invites(hotel))["A1"]
    assert (found.state, found.missed_snapshots) == (InviteState.EXPECTED, 0)
    assert all(link.revoked_at is None for link in await invite_links(hotel, found.id))


async def test_booking_back_on_same_date_revives_without_old_stay(
    pms: FakePmsAdapter, hotel: uuid.UUID
) -> None:
    """Погашенная бронь снова в отчёте с той же датой — живая, без прежнего проживания (#1551)."""
    await report(pms, hotel, ("A1", today()))
    await issue(hotel, "A1", LinkDelivery.PAPER)
    await report(pms, hotel, ("B1", today()))
    await report(pms, hotel, ("B1", today()))
    with tenant_context(hotel):
        async with session_scope() as session:
            invite = (
                await session.scalars(
                    select(ArrivalInvite).where(ArrivalInvite.booking_ref == "A1")
                )
            ).one()
            assert invite.state == InviteState.EXPIRED
            # Заселили и отменили заселение: след прежнего проживания остался в приглашении.
            invite.stay_seen_at = utc_now()
            invite.attached_stay_id = uuid.uuid4()

    await report(pms, hotel, ("A1", today()), ("B1", today()))

    revived = (await invites(hotel))["A1"]
    assert (revived.state, revived.arrival_date, revived.missed_snapshots) == (
        InviteState.EXPECTED,
        today(),
        0,
    )
    assert (revived.stay_seen_at, revived.attached_stay_id, revived.expired_at) == (
        None,
        None,
        None,
    )
    old_paper = (await invite_links(hotel, revived.id))[0]
    assert old_paper.revoked_at is not None  # прежний листок погашен, новый выпускается
    assert await issue(hotel, "A1", LinkDelivery.PAPER)


async def test_matched_ratio_counts_yesterdays_arrivals(
    pms: FakePmsAdapter, hotel: uuid.UUID
) -> None:
    yesterday = today() - timedelta(days=1)
    with tenant_context(hotel):
        async with session_scope() as session:
            session.add(
                ArrivalInvite(
                    booking_ref="SEEN",
                    arrival_date=yesterday,
                    stay_seen_at=utc_now() - timedelta(days=1),
                )
            )
            session.add(ArrivalInvite(booking_ref="MISSED", arrival_date=yesterday))

    await prearrival_api.sync_arrivals_from_pms()

    ratio = REGISTRY.get_sample_value("prearrival_matched_ratio", {"tenant_id": str(hotel)})
    assert ratio == 0.5


async def test_report_without_links_still_measures(
    pms: FakePmsAdapter, canonical_database: None
) -> None:
    """Этап «отчёт заездов без листков» (§7): приглашения есть, ссылок не выпустить."""
    quiet = await add_hotel("hotel-no-links", links=False)
    manual = await add_hotel("hotel-manual", links=False, pms_source="manual")
    pms.set_arrivals(manual, [])
    await report(pms, quiet, ("A1", today()))
    await report(pms, manual, ("M1", today()))

    assert set(await invites(quiet)) == {"A1"}
    assert await invites(manual) == {}
    with pytest.raises(AppError) as error:
        await issue(quiet, "A1")
    assert error.value.code == prearrival_api.ERR_PREARRIVAL_LINKS_DISABLED


async def test_reprint_revokes_previous_paper_only(pms: FakePmsAdapter, hotel: uuid.UUID) -> None:
    await report(pms, hotel, ("A1", today()))
    await issue(hotel, "A1", LinkDelivery.EMAIL)
    await issue(hotel, "A1", LinkDelivery.PAPER)
    await issue(hotel, "A1", LinkDelivery.PAPER)

    links = await invite_links(hotel, (await invites(hotel))["A1"].id)

    assert [(link.delivered_via, link.revoked_at is None) for link in links] == [
        (LinkDelivery.EMAIL, True),
        (LinkDelivery.PAPER, False),
        (LinkDelivery.PAPER, True),
    ]


async def test_expired_invite_gets_no_link(pms: FakePmsAdapter, hotel: uuid.UUID) -> None:
    await report(pms, hotel, ("A1", today()))
    await report(pms, hotel, ("B1", today()))
    await report(pms, hotel, ("B1", today()))

    with pytest.raises(AppError) as error:
        await issue(hotel, "A1")
    assert error.value.code == prearrival_api.ERR_PREARRIVAL_INVITE_NOT_FOUND


async def test_retention_follows_stay_and_arrival_date(
    pms: FakePmsAdapter, hotel: uuid.UUID
) -> None:
    await report(pms, hotel, ("FREE", today()), ("HOUSE", today()), ("GONE", today()))
    await issue(hotel, "FREE")
    await check_in_booking(pms, hotel, "305", "HOUSE")
    await check_in_booking(pms, hotel, "306", "GONE")
    with tenant_context(hotel):
        async with session_scope() as session:
            stay_ids = {
                stay.pms_booking_ref: stay.id for stay in await session.scalars(select(Stay))
            }
            for invite in await session.scalars(select(ArrivalInvite)):
                invite.attached_stay_id = stay_ids.get(invite.booking_ref)
            await session.flush()
            gone = await session.get(Stay, stay_ids["GONE"])
            assert gone is not None
            await session.delete(gone)  # ретеншн guests удалил Stay — срок от выезда вышел

    with tenant_context(hotel):
        deleted = await prearrival_api.delete_expired_invites(utc_now() + timedelta(days=2))
        assert await guests_api.existing_stay_ids({stay_ids["HOUSE"]}) == {stay_ids["HOUSE"]}

    assert deleted == 2
    assert set(await invites(hotel)) == {"HOUSE"}
