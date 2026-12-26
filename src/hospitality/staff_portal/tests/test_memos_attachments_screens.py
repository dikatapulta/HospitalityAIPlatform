"""Вложения записки на экранах (spec 0077 §5.2, §12; #1369, PR 9в): «Прикрепить файл»
и «Убрать» в черновике, «Вложения (n)» на карточке, выдача файла участнику.

Права и место проверяет модуль (`test_attachments.py` модуля); здесь — HTTP: CSRF-щит
загрузки, тексты отказа узла файлов в ответе, строки черновика и карточки текстами записи
founder-review PR #1377, выдача — `file_response` (документ — скачиванием, `no-store`).
"""

# ruff: noqa: F811

from __future__ import annotations

import uuid

from httpx import AsyncClient

from hospitality.modules.memos import api as memos_api
from hospitality.platform.config import mutate_tenant_config
from hospitality.shared.db import platform_session_scope
from hospitality.shared.errors import VALIDATION_ERROR_CODE
from hospitality.shared.ports.file_storage import FileStoragePort
from hospitality.staff_portal import memos_attachments as files_texts
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.tests.conftest import PortalHotel
from hospitality.staff_portal.tests.test_memos_attachments_paper import PDF, _swap_stored_file
from hospitality.staff_portal.tests.test_memos_screens import (
    API,
    MEMOS,
    SAME_ORIGIN,
    _confirmed,
    _draft,
    _hotel,
    _member,
    app,  # noqa: F401  (фикстура для pytest)
    shared_redis,  # noqa: F401  (фикстура для pytest)
    stand,  # noqa: F401  (фикстура для pytest)
)
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура для pytest)
from tests.test_file_content import make_png

OFFER = "КП_мебель.pdf"


async def _accepting(hotel: PortalHotel, *, on: bool = True) -> None:
    async with platform_session_scope() as session:
        await mutate_tenant_config(
            session,
            hotel.tenant_id,
            lambda config: config.model_copy(update={"memo_attachments_enabled": on}),
        )


async def _upload(
    client: AsyncClient, memo_id: str, data: bytes, name: str, content_type: str
) -> dict[str, str]:
    response = await client.post(
        f"{API}/{memo_id}/attachments",
        files={"file": (name, data, content_type)},
        headers=SAME_ORIGIN,
    )
    assert response.status_code == 200, response.text
    row: dict[str, str] = response.json()
    return row


async def _stand(stand: dict[str, AsyncClient], hotel: PortalHotel) -> tuple[uuid.UUID, uuid.UUID]:
    """Автор, подписант этапа 1, руководитель этапа 2 и посторонний вошли; флаг приёма — да."""
    await _hotel(hotel.tenant_id)
    await _accepting(hotel)
    await _member(stand["author"], hotel, "Айгуль Автор")
    signer = await _member(stand["signer"], hotel, "Бекжан Подписант")
    boss = await _member(stand["boss"], hotel, "Динара Руководитель")
    await _member(stand["stranger"], hotel, "Посторонний")
    return signer, boss


async def test_draft_attach_remove_and_card(
    stand: dict[str, AsyncClient],
    portal_hotel: PortalHotel,
    fake_file_storage: FileStoragePort,
) -> None:
    author, signer_client, stranger = stand["author"], stand["signer"], stand["stranger"]
    signer, boss = await _stand(stand, portal_hotel)
    new_page = (await author.get(f"{MEMOS}/new")).text
    assert files_texts.ATTACH_BUTTON in new_page
    assert files_texts.ATTACH_HINT.format(count=memos_api.MAX_ATTACHMENTS) in new_page
    assert "memo_attachments.js" in new_page
    # Загрузка (#1743): строка файла и отказ отправки — текстами записи founder-review PR #1749.
    for text in (files_texts.FILE_WAITING, files_texts.SEND_WAIT, files_texts.SEND_FAILED):
        assert text in new_page
    assert "data-file-pending" in new_page and files_texts.RETRY in new_page

    memo_id = await _draft(author, boss, [signer])
    no_origin = await author.post(
        f"{API}/{memo_id}/attachments", files={"file": (OFFER, PDF, "application/pdf")}
    )
    assert no_origin.status_code == 403
    offer = await _upload(author, memo_id, PDF, OFFER, "application/pdf")
    assert offer["name"] == OFFER
    assert offer["meta"] == "PDF, 1 КБ"
    assert offer["href"] == f"{MEMOS}/{memo_id}/attachments/{offer['id']}"
    photo = await _upload(author, memo_id, make_png(), "поломка.jpg", "image/jpeg")
    assert (photo["name"], photo["meta"].split(",")[0]) == ("поломка.webp", "Фото")
    assert (offer["view"], photo["view"]) == ("file", "photo")

    wrong = await author.post(
        f"{API}/{memo_id}/attachments",
        files={"file": ("заметка.txt", b"just text", "text/plain")},
        headers=SAME_ORIGIN,
    )
    assert wrong.status_code == 415
    assert wrong.json()["error"]["message"].startswith("Такой файл не подходит. Подойдёт PDF")

    edit = (await author.get(f"{MEMOS}/{memo_id}/edit")).text
    assert OFFER in edit and "поломка.webp" in edit and "PDF, 1 КБ" in edit
    assert files_texts.REMOVE in edit
    assert 'data-file-view="photo"' in edit and "data-file-viewer" in edit

    opened = await author.get(offer["href"])
    assert opened.status_code == 200 and opened.content == PDF
    assert opened.headers["content-disposition"].startswith("attachment")
    assert opened.headers["cache-control"] == "no-store"
    # Черновик видит только автор.
    assert (await signer_client.get(offer["href"])).status_code == 404

    removed = await author.post(
        f"{API}/{memo_id}/attachments/{photo['id']}/remove", json={}, headers=SAME_ORIGIN
    )
    assert removed.status_code == 200, removed.text
    assert "поломка.webp" not in (await author.get(f"{MEMOS}/{memo_id}/edit")).text

    assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"
    late = await author.post(
        f"{API}/{memo_id}/attachments",
        files={"file": ("ещё.pdf", PDF, "application/pdf")},
        headers=SAME_ORIGIN,
    )
    assert late.status_code == 409
    assert late.json()["error"]["code"] == memos_api.ERR_MEMO_WRONG_STATE

    card = (await signer_client.get(f"{MEMOS}/{memo_id}")).text
    assert files_texts.CARD_TITLE.format(count=1) in card
    assert OFFER in card and files_texts.SIGN_HINT in card
    assert 'data-file-view="file"' in card and "data-file-viewer" in card
    assert files_texts.REMOVE not in card
    assert (await signer_client.get(offer["href"])).content == PDF
    author_card = (await author.get(f"{MEMOS}/{memo_id}")).text
    assert files_texts.CARD_TITLE.format(count=1) in author_card
    assert files_texts.SIGN_HINT not in author_card
    stranger_file = await stranger.get(offer["href"])
    assert stranger_file.status_code == 404
    assert stranger_file.json()["error"]["code"] == memos_api.ERR_MEMO_NOT_FOUND

    await _swap_stored_file(portal_hotel, memo_id, PDF + b"%changed")
    assert texts.CONTENT_CHANGED_WITH_FILES in (await author.get(f"{MEMOS}/{memo_id}")).text


async def test_flag_off_keeps_attached_files_and_stops_new_ones(
    stand: dict[str, AsyncClient],
    portal_hotel: PortalHotel,
    fake_file_storage: FileStoragePort,
) -> None:
    author = stand["author"]
    signer, boss = await _stand(stand, portal_hotel)
    memo_id = await _draft(author, boss, [signer])
    offer = await _upload(author, memo_id, PDF, OFFER, "application/pdf")
    await _accepting(portal_hotel, on=False)

    new_page = (await author.get(f"{MEMOS}/new")).text
    assert files_texts.ATTACH_BUTTON not in new_page
    assert files_texts.MONEY_LABEL not in new_page  # без приёма основание не требуется (#1593)
    edit = (await author.get(f"{MEMOS}/{memo_id}/edit")).text
    assert OFFER in edit and files_texts.REMOVE in edit
    assert files_texts.ATTACH_BUTTON not in edit
    refused = await author.post(
        f"{API}/{memo_id}/attachments",
        files={"file": ("ещё.pdf", PDF, "application/pdf")},
        headers=SAME_ORIGIN,
    )
    assert refused.status_code == 404
    assert refused.json()["error"]["code"] == memos_api.ERR_MEMO_NOT_FOUND
    assert (await author.get(offer["href"])).content == PDF


async def test_sixth_file_and_body_ceiling_refused_with_screen_text(
    stand: dict[str, AsyncClient],
    portal_hotel: PortalHotel,
    fake_file_storage: FileStoragePort,
) -> None:
    author = stand["author"]
    signer, boss = await _stand(stand, portal_hotel)
    memo_id = await _draft(author, boss, [signer])
    for number in range(memos_api.MAX_ATTACHMENTS):
        await _upload(author, memo_id, PDF + bytes([number]), f"{number}.pdf", "application/pdf")
    sixth = await author.post(
        f"{API}/{memo_id}/attachments",
        files={"file": ("6.pdf", PDF, "application/pdf")},
        headers=SAME_ORIGIN,
    )
    assert sixth.status_code == 422
    error = sixth.json()["error"]
    assert error["code"] == VALIDATION_ERROR_CODE
    assert error["details"][0]["reason"] == "too_many_attachments"
    assert error["message"] == "К записке можно прикрепить не больше 5 файлов."
    edit = (await author.get(f"{MEMOS}/{memo_id}/edit")).text
    assert files_texts.ATTACH_FULL.format(count=memos_api.MAX_ATTACHMENTS) in edit

    # Место и право — до чтения тела (sec#62): полному черновику и тело сверх потолка — 422.
    big = {"file": ("big.pdf", b"%PDF-1.4\n" + b"0" * (11 * 1024 * 1024), "application/pdf")}
    full = await author.post(f"{API}/{memo_id}/attachments", files=big, headers=SAME_ORIGIN)
    assert full.json()["error"]["details"][0]["reason"] == "too_many_attachments"
    roomy = await _draft(author, boss, [signer])
    huge = await author.post(f"{API}/{roomy}/attachments", files=big, headers=SAME_ORIGIN)
    assert huge.status_code == 413
    assert huge.json()["error"]["message"].startswith("Файл больше 10 МБ.")
    await _accepting(portal_hotel, on=False)
    closed = await author.post(f"{API}/{roomy}/attachments", files=big, headers=SAME_ORIGIN)
    assert closed.status_code == 404
    assert closed.json()["error"]["code"] == memos_api.ERR_MEMO_NOT_FOUND


async def test_monetary_mark_needs_a_basis_file(
    stand: dict[str, AsyncClient],
    portal_hotel: PortalHotel,
    fake_file_storage: FileStoragePort,
) -> None:
    """«Денежная записка» (#1593): отметка и подсказка в черновике, отметка сохраняется,
    отправка без файла — `basis_required` с текстом экрана, с файлом — уходит."""
    author = stand["author"]
    signer, boss = await _stand(stand, portal_hotel)
    new_page = (await author.get(f"{MEMOS}/new")).text
    assert files_texts.MONEY_LABEL in new_page and files_texts.MONEY_HINT in new_page
    assert texts.MESSAGES["basis_required"] in new_page

    memo_id = await _draft(author, boss, [signer])
    marked = await author.post(
        f"{API}/{memo_id}/draft",
        json={
            "title": "Оплата комиссионных",
            "body": "Банкет проведён и оплачен.",
            "recipient_ids": [str(signer), str(boss)],
            "monetary": True,
        },
        headers=SAME_ORIGIN,
    )
    assert marked.status_code == 200, marked.text
    assert "data-memo-monetary checked" in (await author.get(f"{MEMOS}/{memo_id}/edit")).text
    begun = await author.post(
        f"{API}/{memo_id}/begin", json={"intent": {"kind": "send"}}, headers=SAME_ORIGIN
    )
    assert begun.status_code == 422
    assert begun.json()["error"]["details"][0]["reason"] == "basis_required"
    await _upload(author, memo_id, PDF, "акт_сверки.pdf", "application/pdf")
    assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"
