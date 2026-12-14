"""Выгрузка архива за период с отбором (spec 0088 §3.1, §9; #1396): что вошло по датам отеля,
службе автора, виду и статусу; флаг, право, подтверждение именно этого отбора; строка журнала
и карточка — только у вошедших записок.

Времена записок сдвигаются в базе, как в `test_archive.py`: март 2026 для прогона прошлый.
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from datetime import date, timedelta

import pytest
from sqlalchemy import update

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos import selection as selection_module
from hospitality.modules.memos.models import Memo
from hospitality.modules.memos.tests.conftest import IP, Hotel, configure, sent_memo
from hospitality.modules.memos.tests.test_archive import (
    FILE,
    MARCH,
    MARCH_END,
    MARCH_START,
    SECOND,
    Status,
    _Builder,
    _code,
    _decided,
    _exports,
    _shift,
    _withdrawn,
    keeper,  # noqa: F401  (фикстура для pytest)
)
from hospitality.modules.memos.tests.test_archive import _download as _month_download
from hospitality.platform.models import TenantMembership
from hospitality.platform.staff_auth import ERR_AUTH_FORBIDDEN, StaffContext
from hospitality.platform.staff_confirm import ProofStatus
from hospitality.platform.staff_passkeys import ERR_AUTH_CONFIRMATION_FAILED
from hospitality.platform.staff_team import deactivate_member
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.tenancy import tenant_context
from tests.test_staff_auth import PASSWORD

DAY = timedelta(days=1)


def _pick(**fields: object) -> memos_api.ArchiveSelection:
    """Отбор за 1–10 марта отеля, если даты не названы."""
    return memos_api.ArchiveSelection.model_validate(
        {"start": MARCH, "end": date(2026, 3, 10), **fields}
    )


async def _enable(hotel: Hotel) -> None:
    await configure(hotel.tenant_id, memo_archive_selection_enabled=True)


async def _answer(
    hotel: Hotel, staff: StaffContext, selection: memos_api.ArchiveSelection
) -> memos_api.PasswordAnswer:
    with tenant_context(hotel.tenant_id):
        request = await memos_api.begin_selection(staff, selection)
    return memos_api.PasswordAnswer(
        challenge_id=request.challenge_id, password=PASSWORD, client_ip=IP
    )


async def _download(
    hotel: Hotel, staff: StaffContext, selection: memos_api.ArchiveSelection
) -> memos_api.MonthArchive:
    builder = _Builder()
    answer = await _answer(hotel, staff, selection)
    with tenant_context(hotel.tenant_id):
        file = await memos_api.complete_selection(staff, selection, answer, builder)
    assert builder.archive is not None and builder.archive.selection == selection
    assert file.content == FILE and file.memo_count == len(builder.archive.memos)
    return builder.archive


def _ids(archive: memos_api.MonthArchive) -> list[uuid.UUID]:
    return [memo.id for memo in archive.memos]


async def _refusal(hotel: Hotel, staff: StaffContext, selection: memos_api.ArchiveSelection) -> str:
    with tenant_context(hotel.tenant_id), pytest.raises(AppError) as error:
        await memos_api.begin_selection(staff, selection)
    details = error.value.details or [{}]
    return f"{error.value.code}:{details[0].get('reason', '')}"


async def _set_services(hotel: Hotel, staff: StaffContext, keys: list[str]) -> None:
    async with platform_session_scope() as session:
        await session.execute(
            update(TenantMembership)
            .where(
                TenantMembership.user_id == staff.user_id,
                TenantMembership.tenant_id == hotel.tenant_id,
            )
            .values(service_keys=keys)
        )


async def _free_form(hotel: Hotel, memo_id: uuid.UUID) -> None:
    """Записка без шаблона: на подписанное содержимое отбор не смотрит."""
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(update(Memo).where(Memo.id == memo_id).values(template_key=None))


async def test_selection_takes_finished_memos_by_dates_and_filters(
    hotel: Hotel, keeper: StaffContext
) -> None:
    """Даты отеля включительно; служба автора на день выгрузки, вид и статус сужают набор."""
    await _enable(hotel)
    approved = await _decided(hotel, MARCH_START)
    rejected = await _decided(hotel, MARCH_START + 5 * DAY, Status.REJECTED)
    withdrawn = await _withdrawn(hotel, MARCH_START + 6 * DAY)
    free = await _decided(hotel, MARCH_START + 10 * DAY - SECOND)
    await _free_form(hotel, free)
    await _decided(hotel, MARCH_START - SECOND)  # февраль отеля
    await _decided(hotel, MARCH_START + 10 * DAY)  # 11 марта отеля
    await _decided(hotel, MARCH_END - SECOND)

    everything = await _download(hotel, keeper, _pick())
    assert _ids(everything) == [approved, rejected, withdrawn, free]
    assert everything.month == MARCH
    by_status = await _download(hotel, keeper, _pick(status=Status.REJECTED))
    assert _ids(by_status) == [rejected]
    no_template = await _download(hotel, keeper, _pick(template_key=memos_api.FREE_FORM_TEMPLATE))
    assert _ids(no_template) == [free]
    purchase = await _download(hotel, keeper, _pick(template_key="purchase"))
    assert _ids(purchase) == [approved, rejected, withdrawn]

    # Служба — службы автора в «Сотрудниках» на день выгрузки, у ушедшего — последние.
    kitchen = _pick(service_key="kitchen")
    assert await _refusal(hotel, keeper, kitchen) == f"{VALIDATION_ERROR_CODE}:empty"
    await _set_services(hotel, hotel.author, ["kitchen", "laundry"])
    assert _ids(await _download(hotel, keeper, kitchen)) == _ids(everything)
    await deactivate_member(hotel.author.user_id, hotel.tenant_id, actor_user_id=hotel.boss.user_id)
    assert _ids(await _download(hotel, keeper, kitchen)) == _ids(everything)


async def test_unfinished_numbers_are_those_sent_in_the_dates(
    hotel: Hotel, keeper: StaffContext
) -> None:
    await _enable(hotel)
    await _decided(hotel, MARCH_START + DAY)
    inside = await sent_memo(hotel, signers=(hotel.boss,))
    await _shift(hotel, inside, sent_at=MARCH_START + 2 * DAY)
    before = await sent_memo(hotel, signers=(hotel.boss,))
    await _shift(hotel, before, sent_at=MARCH_START - DAY)
    archive = await _download(hotel, keeper, _pick())
    with tenant_context(hotel.tenant_id):
        number = (await memos_api.get_memo(hotel.author, inside)).number
    assert [row.number for row in archive.unfinished] == [number]


async def test_selection_needs_the_flag_the_keeper_and_its_own_confirmation(
    hotel: Hotel, keeper: StaffContext
) -> None:
    await _decided(hotel, MARCH_START + DAY)
    chosen = _pick()
    assert await _refusal(hotel, keeper, chosen) == f"{VALIDATION_ERROR_CODE}:disabled"
    await _enable(hotel)
    for stranger in (hotel.author, hotel.boss):
        assert await _refusal(hotel, stranger, chosen) == f"{ERR_AUTH_FORBIDDEN}:"
    today = utc_now().date()
    future = _pick(start=today, end=today + 2 * DAY)
    assert await _refusal(hotel, keeper, future) == f"{VALIDATION_ERROR_CODE}:in_future"
    with pytest.raises(ValueError, match="end is before start"):
        _pick(start=date(2026, 3, 10), end=MARCH)
    with pytest.raises(ValueError, match="unfinished"):
        _pick(status=Status.SIGNING)
    with pytest.raises(ValueError, match="too early"):
        _pick(start=date(1, 1, 1))

    # Подтверждение одного отбора другой не открывает: даты и отбор — в подтверждаемом.
    answer = await _answer(hotel, keeper, chosen)
    other = _pick(status=Status.APPROVED)
    with tenant_context(hotel.tenant_id):
        refused = memos_api.complete_selection(keeper, other, answer, _Builder())
        assert await _code(refused) == ERR_AUTH_CONFIRMATION_FAILED
        # И подтверждение месяца не открывает выгрузку: первая часть «selection».
        month = await memos_api.begin_archive(keeper, MARCH)
        month_answer = memos_api.PasswordAnswer(
            challenge_id=month.challenge_id, password=PASSWORD, client_ip=IP
        )
        refused = memos_api.complete_selection(keeper, chosen, month_answer, _Builder())
        assert await _code(refused) == ERR_AUTH_CONFIRMATION_FAILED
    assert await _exports(hotel) == []


async def test_too_large_is_refused_before_confirmation(
    hotel: Hotel, keeper: StaffContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _enable(hotel)
    await _decided(hotel, MARCH_START + DAY)
    monkeypatch.setattr(selection_module, "MAX_SELECTION_ATTACHMENT_BYTES", -1)
    assert await _refusal(hotel, keeper, _pick()) == f"{VALIDATION_ERROR_CODE}:too_large"


async def test_export_is_journaled_and_seen_on_the_memos_it_holds(
    hotel: Hotel, keeper: StaffContext
) -> None:
    """Строка журнала — отбор и список записок; месяц её не показывает; карточка — только у
    вошедшей записки, а не у всех за эти даты."""
    await _enable(hotel)
    approved = await _decided(hotel, MARCH_START + DAY)
    rejected = await _decided(hotel, MARCH_START + 2 * DAY, Status.REJECTED)
    chosen = _pick(status=Status.APPROVED)
    await _download(hotel, keeper, chosen)

    [row] = await _exports(hotel)
    assert row.selection == chosen.model_dump(mode="json")
    assert row.memo_ids == [approved] and row.memo_count == 1 and row.month == MARCH
    assert (row.period_start, row.period_end) == (MARCH_START, MARCH_START + 10 * DAY)
    with tenant_context(hotel.tenant_id):
        [export] = await memos_api.list_selection_exports(keeper)
        months = await memos_api.list_archive_months(keeper)
        assert export.selection == chosen and export.proof_status is ProofStatus.PASSWORD_ONLY
        assert [month.exports for month in months if month.month == MARCH] == [[]]
        holds = await memos_api.get_memo(hotel.author, approved)
        skipped = await memos_api.get_memo(hotel.author, rejected)
        assert await _code(memos_api.list_selection_exports(hotel.author)) == ERR_AUTH_FORBIDDEN
    [seen] = holds.archive_exports
    assert seen.selection == chosen and seen.user_id == keeper.user_id
    assert skipped.archive_exports == []

    # Месяц после выгрузки — своей строкой: выгрузку карточка не путает с архивом месяца.
    await _month_download(hotel, keeper)
    with tenant_context(hotel.tenant_id):
        holds = await memos_api.get_memo(hotel.author, approved)
        skipped = await memos_api.get_memo(hotel.author, rejected)
    assert [export.selection is None for export in holds.archive_exports] == [False, True]
    assert [export.selection for export in skipped.archive_exports] == [None]
