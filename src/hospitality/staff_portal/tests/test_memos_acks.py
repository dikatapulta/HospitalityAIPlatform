"""«На ознакомление» в кабинете (spec 0077 §13, #1371, PR 3): блок черновика, выдача и пуш,
«Ознакомлен(а)» окном подтверждения без образца подписи, лист «N из M», «Напомнить», печать
и архив с листом ознакомления.

Входы: автор (`author`), получатель «На подпись» (`boss`), ознакомляемые — горничная со службой
`it-support` (`signer`; ключ с дефисом, later pr1380) и сотрудник без службы (`stranger`).
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from httpx import AsyncClient, Response

from hospitality.modules.memos import api as memos_api
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import HotelProfile, TenantConfig, store_tenant_config
from hospitality.platform.models import StaffRole
from hospitality.shared.db import platform_session_scope
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import memos_ack_texts as ack_texts
from hospitality.staff_portal import memos_archive_file, memos_archive_verify
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.tests.conftest import PortalHotel
from hospitality.staff_portal.tests.test_memos_archive import (
    MARCH,
    _download,
    _files,
    _keeper,
    _rows,
    _shift,
)
from hospitality.staff_portal.tests.test_memos_screens import (
    API,
    MEMOS,
    SAME_ORIGIN,
    TITLE,
    RecordingPush,
    _confirmed,
    _login,
    _member,
    _phone,
    _pushes,
    app,  # noqa: F401  (фикстура для pytest)
    fake_push,  # noqa: F401  (фикстура для pytest)
    shared_redis,  # noqa: F401  (фикстура для pytest)
    stages,
    stand,  # noqa: F401  (фикстура для pytest)
)
from tests.test_staff_auth import PASSWORD, create_staff_user, unique_login

SERVICE = "it-support"
ACK = {"kind": "acknowledge"}


async def _config(tenant_id: uuid.UUID, *, acks: bool) -> None:
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig(
                profile=HotelProfile(city="Almaty", country_code="KZ"),
                timezone="Asia/Almaty",
                default_language="ru",
                memos_enabled=True,
                memo_acknowledgements_enabled=acks,
            ),
        )


async def _hotel(tenant_id: uuid.UUID, *, acks: bool = True) -> None:
    """Записки включены, «На ознакомление» — по `acks`; служба IT с ключом через дефис."""
    await _config(tenant_id, acks=acks)
    with tenant_context(tenant_id):
        await requests_api.create_category(
            requests_api.RequestCategoryCreate(key=SERVICE, name="IT")
        )


async def _reader(client: AsyncClient, hotel: PortalHotel, name: str, *services: str) -> uuid.UUID:
    """Линейный сотрудник без этапа и без образца подписи — ему подписывать нечего."""
    staff_login = unique_login()
    user_id = await create_staff_user(
        staff_login,
        tenant_id=hotel.tenant_id,
        role=StaffRole.STAFF,
        display_name=name,
        service_keys=services,
    )
    await _login(client, staff_login, PASSWORD)
    return user_id


async def _people(
    stand: dict[str, AsyncClient], hotel: PortalHotel
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Автор, руководитель (получатель «На подпись») и два ознакомляемых."""
    await _hotel(hotel.tenant_id)
    await _member(stand["author"], hotel, "Айгуль Автор")
    boss_id = await _member(stand["boss"], hotel, "Ерлан Старший", StaffRole.SENIOR)
    maid_id = await _reader(stand["signer"], hotel, "Гульнара Горничная", SERVICE)
    clerk_id = await _reader(stand["stranger"], hotel, "Сауле Кладовщик")
    return boss_id, maid_id, clerk_id


async def _draft(client: AsyncClient, **choice: list[str]) -> Response:
    return await client.post(
        f"{API}/drafts",
        json={"title": TITLE, "body": "С понедельника форма выдаётся у кладовой.", **choice},
        headers=SAME_ORIGIN,
    )


async def _acknowledge(client: AsyncClient, memo_id: str) -> Response:
    begun = await client.post(
        f"{API}/{memo_id}/ack/begin", json={"intent": ACK}, headers=SAME_ORIGIN
    )
    assert begun.status_code == 200, begun.text
    return await client.post(
        f"{API}/{memo_id}/ack/complete",
        json={"intent": ACK, "challenge_id": begun.json()["challenge_id"], "password": PASSWORD},
        headers=SAME_ORIGIN,
    )


async def test_draft_block_only_with_the_flag(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel
) -> None:
    author = stand["author"]
    await _hotel(portal_hotel.tenant_id, acks=False)
    await _member(author, portal_hotel, "Айгуль Автор")
    maid_id = await _reader(stand["signer"], portal_hotel, "Гульнара Горничная", SERVICE)

    form = (await author.get(f"{MEMOS}/new")).text
    assert ack_texts.ACK_PICKER["label"] not in form and "data-ack-block" not in form
    assert texts.RECIPIENT_TEXTS["label"] in form
    refused = await _draft(author, ack_user_ids=[str(maid_id)])
    assert refused.status_code == 422
    assert refused.json()["error"]["details"][0]["reason"] == "disabled"

    await _config(portal_hotel.tenant_id, acks=True)
    form = (await author.get(f"{MEMOS}/new")).text
    for expected in (
        f'data-empty="{ack_texts.ACK_PICKER["add"]}"',
        ack_texts.ACK_PICKER["title"],
        ack_texts.ACK_PICKER["hint"],
        'data-person data-search="it"',
        "data-person-main>IT</span>",
        '<span class="memo-pick-size">1</span>',
        f'placeholder="{ack_texts.ACK_PICKER["search"]}"',
        f'data-label-ack="{ack_texts.SEND_TO_ACK}"',
        f'data-members="{maid_id}"',
        "<span data-person-main>Гульнара Горничная</span>",
    ):
        assert expected in form, expected
    # Служба — ключ категории с дефисом: черновик его принимает и форма правки помнит выбор.
    saved = await _draft(author, ack_service_keys=[SERVICE])
    assert saved.status_code == 200, saved.text
    edit = (await author.get(f"{saved.json()['href']}/edit")).text
    assert f'value="{SERVICE}" data-ack-service data-members="{maid_id}" checked' in edit


async def test_issued_at_once_marked_and_reminded(  # noqa: PLR0915 — один ход записки целиком
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, fake_push: RecordingPush
) -> None:
    author, maid, clerk = stand["author"], stand["signer"], stand["stranger"]
    _, maid_id, clerk_id = await _people(stand, portal_hotel)
    phones = {
        who: await _phone(portal_hotel.tenant_id, user_id)
        for who, user_id in (("maid", maid_id), ("clerk", clerk_id))
    }
    created = await _draft(author, ack_service_keys=[SERVICE], ack_user_ids=[str(clerk_id)])
    assert created.status_code == 200, created.text
    memo_id = created.json()["id"]
    assert (await maid.get(f"{MEMOS}/{memo_id}")).status_code == 404  # черновик — только автору

    assert await _confirmed(author, memo_id, {"kind": "send"}) == "issued"
    [push] = _pushes(fake_push, phones["maid"])
    assert push["body"].startswith("Вам на ознакомление: СЗ-") and TITLE not in push["body"]
    assert push["url"].endswith(f"/memos/{memo_id}")
    assert _pushes(fake_push, phones["clerk"]) == [push]

    # Ознакомляемый: «Ждут меня», текст и кнопка; печати, вопросов и чужих отметок нет.
    assert TITLE in (await maid.get(MEMOS)).text
    card = (await maid.get(f"{MEMOS}/{memo_id}")).text
    assert ack_texts.READER_HINT in card and "data-memo-ack" in card
    assert texts.STATUS[memos_api.MemoStatus.ISSUED] in card
    assert texts.PRINT_BUTTON not in card and "Сауле Кладовщик" not in card
    assert "Лист ознакомления" not in card and "Просмотры (" not in card
    assert (await maid.get(f"{MEMOS}/{memo_id}/print")).status_code == 404

    sheet = (await author.get(f"{MEMOS}/{memo_id}")).text
    assert ack_texts.SHEET_TITLE.format(done=0, total=2) in sheet
    assert ack_texts.OPENED in sheet and ack_texts.NOT_OPENED in sheet  # горничная открыла
    assert ack_texts.REMIND.format(count=2) in sheet

    # «Ознакомлен(а)» — паролем, без «Моей подписи»; повтор — ERR-MEMO-002.
    marked = await _acknowledge(maid, memo_id)
    assert marked.status_code == 200, marked.text
    assert marked.json()["status"] == "acknowledged"
    assert "Вы ознакомились" in (await maid.get(f"{MEMOS}/{memo_id}")).text
    again = await maid.post(f"{API}/{memo_id}/ack/begin", json={"intent": ACK}, headers=SAME_ORIGIN)
    assert again.status_code == 409 and again.json()["error"]["code"] == "ERR-MEMO-002"
    wrong = await author.post(
        f"{API}/{memo_id}/ack/begin", json={"intent": ACK}, headers=SAME_ORIGIN
    )
    assert wrong.status_code == 404 and wrong.json()["error"]["code"] == "ERR-MEMO-001"

    # «Напомнить» — только автор, только не отметившим, раз в час.
    not_author = await clerk.post(f"{API}/{memo_id}/ack/remind", json={}, headers=SAME_ORIGIN)
    assert not_author.status_code == 404 and not_author.json()["error"]["code"] == "ERR-MEMO-001"
    reminded = await author.post(f"{API}/{memo_id}/ack/remind", json={}, headers=SAME_ORIGIN)
    assert reminded.status_code == 200 and reminded.json() == {"reminded": 1}
    assert len(_pushes(fake_push, phones["clerk"])) == 2
    assert len(_pushes(fake_push, phones["maid"])) == 1
    early = await author.post(f"{API}/{memo_id}/ack/remind", json={}, headers=SAME_ORIGIN)
    assert early.status_code == 409 and early.json()["error"]["code"] == "ERR-MEMO-002"

    sheet = (await author.get(f"{MEMOS}/{memo_id}")).text
    assert ack_texts.SHEET_TITLE.format(done=1, total=2) in sheet
    assert "✓ " in sheet and texts.BY_PASSWORD in sheet
    assert "Напомнили в " in sheet and 'data-path="/ack/remind" disabled' in sheet

    printed = (await author.get(f"{MEMOS}/{memo_id}/print")).text
    for expected in (
        ack_texts.PRINT_TITLE,
        "Ознакомлен(а) ",
        ack_texts.PRINT_NOT_ACKED,
        "Статус: Направлена на ознакомление",
        "Гульнара Горничная",
        "Сауле Кладовщик",
    ):
        assert expected in printed, expected
    assert ack_texts.OPENED not in printed  # просмотров на бумаге нет
    # Без подписантов «Кому» пусто — поля нет ни на бумаге, ни на карточке.
    assert f"<dt>{texts.PRINT_TO}</dt>" not in printed and "Кому:" not in sheet


async def test_issued_after_the_last_signature(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, fake_push: RecordingPush
) -> None:
    author, boss, clerk = stand["author"], stand["boss"], stand["stranger"]
    boss_id, _, clerk_id = await _people(stand, portal_hotel)
    clerk_phone = await _phone(portal_hotel.tenant_id, clerk_id)
    await stages(boss_id, [])
    created = await _draft(author, recipient_ids=[str(boss_id)], ack_user_ids=[str(clerk_id)])
    assert created.status_code == 200, created.text
    memo_id = created.json()["id"]
    assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"

    # До подписи: подписант и автор видят, кому разойдётся; ознакомляемому — 404.
    before = ack_texts.BEFORE_ISSUE.format(total=1)
    assert before in (await author.get(f"{MEMOS}/{memo_id}")).text
    signer_card = (await boss.get(f"{MEMOS}/{memo_id}")).text
    assert before in signer_card and "Сауле Кладовщик" in signer_card
    assert (await clerk.get(f"{MEMOS}/{memo_id}")).status_code == 404
    early = await clerk.post(
        f"{API}/{memo_id}/ack/begin", json={"intent": ACK}, headers=SAME_ORIGIN
    )
    assert early.status_code == 404
    assert _pushes(fake_push, clerk_phone) == []

    assert await _confirmed(boss, memo_id, {"kind": "sign"}) == "approved"
    [push] = _pushes(fake_push, clerk_phone)
    assert push["body"].startswith("Вам на ознакомление: СЗ-")
    assert ack_texts.READER_HINT in (await clerk.get(f"{MEMOS}/{memo_id}")).text
    signer_card = (await boss.get(f"{MEMOS}/{memo_id}")).text
    assert ack_texts.SHEET_TITLE.format(done=0, total=1) in signer_card
    assert "ack/remind" not in signer_card  # «Напомнить» — только автору


async def test_archive_carries_the_sheet(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, tmp_path: Path
) -> None:
    """Лист ознакомления — в листе архива и колонкой реестра; проверка архива сходится."""
    author, maid = stand["author"], stand["signer"]
    boss_id, _, clerk_id = await _people(stand, portal_hotel)
    await _keeper(portal_hotel, boss_id)
    created = await _draft(author, ack_service_keys=[SERVICE], ack_user_ids=[str(clerk_id)])
    memo_id = created.json()["id"]
    assert await _confirmed(author, memo_id, {"kind": "send"}) == "issued"
    assert (await _acknowledge(maid, memo_id)).status_code == 200
    await _shift(portal_hotel, memo_id, sent=MARCH, done=MARCH + timedelta(hours=1))

    response = await _download(stand["boss"])
    files = _files(response)
    [sheet] = [name for name in files if name.startswith(f"{memos_archive_file.MEMOS_DIR}/")]
    page = files[sheet].decode()
    assert ack_texts.PRINT_TITLE in page and ack_texts.PRINT_NOT_ACKED in page
    assert "Статус: Направлена на ознакомление" in page
    header, row = _rows(files[memos_archive_file.REGISTER_CSV])
    assert row[header.index("Ознакомлены")] == ack_texts.ARCHIVE_CELL.format(done=1, total=2)
    # Проверка без программы (`проверка.py`): лист сходится с доказательствами, отметки — тоже.
    archive = tmp_path / "архив.zip"
    archive.write_bytes(response.content)
    assert memos_archive_verify.main([str(archive)]) == 0


async def test_two_last_signers_at_once_push_once(
    stand: dict[str, AsyncClient],
    portal_hotel: PortalHotel,
    fake_push: RecordingPush,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Два получателя последнего этапа подписали почти разом (#1700): первый перечитывал
    записку уже после commit второго, оба видели `approved`, и ознакомляемый с автором получали
    пуш дважды. Пуши выдачи и решения шлёт только действие, которое записку выдало."""
    author, boss, second = stand["author"], stand["boss"], stand["signer"]
    await _hotel(portal_hotel.tenant_id)
    author_id = await _member(author, portal_hotel, "Айгуль Автор")
    boss_id = await _member(boss, portal_hotel, "Ерлан Старший", StaffRole.SENIOR)
    second_id = await _member(second, portal_hotel, "Дана Подписант", StaffRole.SENIOR)
    clerk_id = await _reader(stand["stranger"], portal_hotel, "Сауле Кладовщик")
    for last in (second_id, boss_id):  # оба — на последнем этапе 2
        await stages(last, [])
    phones = {user: await _phone(portal_hotel.tenant_id, user) for user in (author_id, clerk_id)}
    created = await _draft(
        author, recipient_ids=[str(boss_id), str(second_id)], ack_user_ids=[str(clerk_id)]
    )
    assert created.status_code == 200, created.text
    memo_id = created.json()["id"]
    assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"

    complete = memos_api.complete_action

    async def second_signs_meanwhile(*args: object, **kwargs: object) -> memos_api.MemoStatus:
        status = await complete(*args, **kwargs)  # type: ignore[arg-type]
        if status is memos_api.MemoStatus.SIGNING:  # первый подписал, его пуши ещё не ушли
            assert await _confirmed(second, memo_id, {"kind": "sign"}) == "approved"
        return status

    monkeypatch.setattr(memos_api, "complete_action", second_signs_meanwhile)
    assert await _confirmed(boss, memo_id, {"kind": "sign"}) == "signing"
    [issued] = _pushes(fake_push, phones[clerk_id])
    assert issued["body"].startswith("Вам на ознакомление: СЗ-")
    [decided] = _pushes(fake_push, phones[author_id])
    assert decided["body"] == texts.PUSH_DECIDED
