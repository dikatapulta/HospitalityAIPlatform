"""Печать записки вместе с приложениями, файл в окне на карточке (#1907; Word и Excel — #1911)
и скрепка в реестре (spec 0077 §5.2, §12; #1879).

Листы собирает сервер: порядок, отметка «Приложение 1 к записке … · лист 2 из 3», причина
вместо файла, который здесь не печатается. Как их печатает браузер — `tests/browser/
test_memo_print_files.py`, окно просмотра — `test_memo_file_sheets.py` и `test_memo_file_office.py`
там же; разбор PDF — `tests/test_file_pages.py`, Word и Excel — `tests/test_office_view.py`.
"""

# ruff: noqa: F811

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from PIL import Image
from sqlalchemy import event
from structlog.testing import capture_logs

from hospitality.modules.memos import api as memos_api
from hospitality.platform.file_content import DOCX_CONTENT_TYPE, XLSX_CONTENT_TYPE
from hospitality.platform.file_pages import MAX_PRINT_PAGES, PagesProblem
from hospitality.platform.file_sandbox import SandboxFailedError
from hospitality.platform.office_view import GapKind, OfficeDocument, OfficeGap, OfficeProblem
from hospitality.shared.db import get_engine
from hospitality.shared.ports.file_storage import FileStoragePort
from hospitality.staff_portal import memos_office_view, memos_print_files
from hospitality.staff_portal.tests.conftest import PortalHotel
from hospitality.staff_portal.tests.test_memos_attachments_screens import _stand, _upload
from hospitality.staff_portal.tests.test_memos_screens import (
    MEMOS,
    _confirmed,
    _draft,
    app,  # noqa: F401  (фикстура для pytest)
    shared_redis,  # noqa: F401  (фикстура для pytest)
    stand,  # noqa: F401  (фикстура для pytest)
)
from tests import office_files
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура для pytest)
from tests.test_file_content import make_docx, make_png, make_xlsx
from tests.test_file_pages import make_pdf, text_without_font

PDF_TYPE = "application/pdf"
File = tuple[bytes, str, str]


async def _sent(
    stand: dict[str, AsyncClient], hotel: PortalHotel, *files: File
) -> tuple[str, str, list[str]]:
    """Отправленная записка с файлами: id, номер и адреса листов со страницы печати."""
    signer, boss = await _stand(stand, hotel)
    author = stand["author"]
    memo_id = await _draft(author, boss, [signer])
    for data, name, content_type in files:
        await _upload(author, memo_id, data, name, content_type)
    assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"
    page = await author.get(f"{MEMOS}/{memo_id}/print")
    number = re.search(r"№ (СЗ-\d{4}/\d+)", page.text)
    assert number
    return memo_id, number[1], re.findall(r'data-sheets-href="([^"]+)"', page.text)


async def _sheets(client: AsyncClient, href: str) -> list[dict[str, Any]]:
    """Листы ответа; пустых полей в нём нет — здесь они None."""
    response = await client.get(href)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    empty = dict.fromkeys(("image", "image_type", "note", "office"))
    return [{**empty, **sheet} for sheet in response.json()["sheets"]]


def _image(sheet: dict[str, Any]) -> Image.Image:
    assert sheet["image"] and sheet["image_type"] == "image/webp" and sheet["note"] is None
    return Image.open(io.BytesIO(base64.b64decode(sheet["image"])))


async def test_every_sheet_carries_the_memo_number_and_its_place(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, fake_file_storage: FileStoragePort
) -> None:
    """Порядок — «Приложения»; PDF — все страницы, альбомная альбомной; Word и Excel — лист
    с номером и словами, что делать. Файлы и подписанное после печати те же."""
    memo_id, number, hrefs = await _sent(
        stand,
        portal_hotel,
        (make_pdf(3, landscape=(2,)), "Счёт №5.pdf", PDF_TYPE),
        (make_png((900, 600)), "поломка.jpg", "image/png"),
        (make_docx(), "Письмо.docx", DOCX_CONTENT_TYPE),
        (make_xlsx(), "Смета.xlsx", XLSX_CONTENT_TYPE),
    )
    author, signer = stand["author"], stand["signer"]
    before = (await author.get(f"{MEMOS}/{memo_id}/print")).text
    assert len(hrefs) == 4

    invoice = await _sheets(signer, hrefs[0])
    assert [sheet["mark"] for sheet in invoice] == [
        f"Приложение 1 к записке {number} · лист {page} из 3" for page in (1, 2, 3)
    ]
    assert {sheet["name"] for sheet in invoice} == {"Счёт №5.pdf"}
    shapes = [_image(sheet).size for sheet in invoice]
    assert [width > height for width, height in shapes] == [False, True, False]

    [photo] = await _sheets(signer, hrefs[1])
    assert photo["mark"] == f"Приложение 2 к записке {number} · лист 1 из 1"
    assert _image(photo).size == (900, 600)

    for place, href, name, kind in ((3, hrefs[2], "Письмо.docx", "Word"),
                                    (4, hrefs[3], "Смета.xlsx", "Excel")):  # fmt: skip
        assert await _sheets(signer, href) == [
            {
                "mark": f"Приложение {place} к записке {number}",
                "name": name,
                "image": None,
                "image_type": None,
                "note": f"Файл {kind} печатается отдельно: откройте его с карточки записки "
                "и положите за этим листом.",
                "office": None,
            }
        ]

    after = (await author.get(f"{MEMOS}/{memo_id}/print")).text
    sums = re.findall(r'memo-paper-sum">(\w{64})<', after)
    assert sums == re.findall(r'memo-paper-sum">(\w{64})<', before) and len(sums) == 4
    stored = await author.get(hrefs[0].removesuffix("/sheets"))
    assert hashlib.sha256(stored.content).hexdigest() == sums[0]
    assert "изменены" not in after  # подписи сходятся


async def test_pdf_that_cannot_be_printed_leaves_a_sheet_with_the_reason(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, fake_file_storage: FileStoragePort
) -> None:
    over = MAX_PRINT_PAGES + 1
    _, number, hrefs = await _sent(
        stand,
        portal_hotel,
        (make_pdf(password="1234"), "пароль.pdf", PDF_TYPE),
        (b"%PDF-1.4\n% broken\n", "битый.pdf", PDF_TYPE),
        (make_pdf(over), "договор.pdf", PDF_TYPE),
        (text_without_font("Счет на оплату"), "старый.pdf", PDF_TYPE),
    )
    reasons = ("закрыт паролем", "повреждён", f"{over} страница", "с пропусками")
    for place, (href, reason) in enumerate(zip(hrefs, reasons, strict=True), start=1):
        [sheet] = await _sheets(stand["author"], href)
        assert sheet["mark"] == f"Приложение {place} к записке {number}"
        assert sheet["image"] is None and sheet["note"] and reason in sheet["note"]


async def test_window_shows_the_same_sheets_and_its_own_reasons(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, fake_file_storage: FileStoragePort
) -> None:
    """`?view=1` (#1907): листы те же, что у печати, а причина — без «положите за этим листом»:
    в окне этого листа нет, есть «Скачать»."""
    over = MAX_PRINT_PAGES + 1
    _, _, hrefs = await _sent(
        stand,
        portal_hotel,
        (make_pdf(2, landscape=(2,)), "счёт.pdf", PDF_TYPE),
        (make_pdf(password="1234"), "пароль.pdf", PDF_TYPE),
        (b"%PDF-1.4\n% broken\n", "битый.pdf", PDF_TYPE),
        (make_pdf(over), "договор.pdf", PDF_TYPE),
        (make_docx(), "Письмо.docx", DOCX_CONTENT_TYPE),
    )
    signer = stand["signer"]
    assert await _sheets(signer, f"{hrefs[0]}?view=1") == await _sheets(signer, hrefs[0])
    reasons = ("закрыт паролем", "повреждён", f"{over} страница", "Файл Word не открылся")
    for href, reason in zip(hrefs[1:], reasons, strict=True):
        [shown] = await _sheets(signer, f"{href}?view=1")
        [printed] = await _sheets(signer, href)
        assert shown["image"] is None and shown["note"] and reason in shown["note"]
        assert "Скачайте" in shown["note"] and "лист" not in shown["note"]
        assert {**shown, "note": None} == {**printed, "note": None}


async def test_word_and_excel_open_in_the_window_as_a_simplified_view(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, fake_file_storage: FileStoragePort
) -> None:
    """#1911: один лист с пометкой, сверху — «Упрощённый вид» и чего в нём нет; «Печать
    с приложениями» по-прежнему даёт лист с причиной; чужому — отказ, в логах только id."""
    memo_id, number, hrefs = await _sent(
        stand,
        portal_hotel,
        (office_files.letter(), "Письмо.docx", DOCX_CONTENT_TYPE),
        (office_files.estimate(), "Смета.xlsx", XLSX_CONTENT_TYPE),
    )
    signer = stand["signer"]
    with capture_logs() as logs:
        [word] = await _sheets(signer, f"{hrefs[0]}?view=1")
        [excel] = await _sheets(signer, f"{hrefs[1]}?view=1")
    assert (word["mark"], word["name"]) == (f"Приложение 1 к записке {number}", "Письмо.docx")
    assert excel["mark"] == f"Приложение 2 к записке {number}"
    for sheet, kind in ((word, "Word"), (excel, "Excel")):
        assert sheet["image"] is None and f"напечатайте из {kind}" in sheet["note"]
        assert sheet["office"]["hint"] == "Упрощённый вид. Точный — в самом файле: «Скачать»."
        assert sheet["office"]["paper_mark"] == f"{sheet['mark']} · упрощённый вид"
    assert word["office"]["gaps"] == [
        "Не показано: примечания (1); скрытый текст; диаграммы (1).",
        "В файле есть непринятые правки: добавленное подчёркнуто, удалённое зачёркнуто.",
        "Надписи стоят рамками после своего абзаца, а не на своих местах.",
    ]
    assert excel["office"]["gaps"] == [
        "На листе «Смета» не показано: диаграммы (1); скрытые строки: 4; скрытые столбцы: D.",
        "На листе «Смета» у формул нет сохранённого результата: E6. На их месте — «не посчитано».",
        "Скрытые листы не показаны: «Расчёт».",
    ]
    [picture] = word["office"]["images"]
    assert base64.b64decode(picture).startswith(b"RIFF")
    text, table = (json.dumps(sheet["office"], ensure_ascii=False) for sheet in (word, excel))
    assert "120 000 ₸" in text and "секрет" not in text
    assert "1\u00a0250\u00a0000,50 ₸" in table and "Резерв" not in table and "900" not in table
    viewed = [line for line in logs if line["event"] == "staff.memo_attachment_viewed"]
    assert [(line["memo_id"], line["sheets"]) for line in viewed] == [(memo_id, 1)] * 2
    for private in ("Письмо", "Смета", "Покраска", "Предложение"):
        assert private not in str(logs)

    for href in hrefs:
        [printed] = await _sheets(signer, href)
        assert printed["office"] is None and "печатается отдельно" in printed["note"]
        for who in ("stranger", "boss"):
            refused = await stand[who].get(f"{href}?view=1")
            assert refused.status_code == 404
            assert refused.json()["error"]["code"] == "ERR-MEMO-001"


async def test_card_opens_every_file_in_the_window_and_the_draft_does_not(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, fake_file_storage: FileStoragePort
) -> None:
    """Адрес листов — у файлов отправленной записки; у черновика номера для пометки нет, и окно
    у него прежнее."""
    signer, boss = await _stand(stand, portal_hotel)
    author = stand["author"]
    memo_id = await _draft(author, boss, [signer])
    for data, name, content_type in (
        (make_pdf(), "счёт.pdf", PDF_TYPE),
        (make_png(), "фото.png", "image/png"),
        (make_docx(), "Письмо.docx", DOCX_CONTENT_TYPE),
    ):
        await _upload(author, memo_id, data, name, content_type)
    for path in (memo_id, f"{memo_id}/edit"):
        draft = await author.get(f"{MEMOS}/{path}")
        assert draft.status_code == 200 and "data-file-viewer" in draft.text
        for absent in ("data-sheets-href", "data-viewer-print", "data-viewer-download"):
            assert absent not in draft.text
        assert "blob:" not in draft.headers["content-security-policy"]

    assert await _confirmed(author, memo_id, {"kind": "send"}) == "signing"
    card = await stand["signer"].get(f"{MEMOS}/{memo_id}")
    links = re.findall(
        r'data-file-view="(\w+)"(?: data-sheets-href="([^"]+)")?>([^<]+)<', card.text
    )
    assert [(view, name) for view, _, name in links] == [
        ("file", "счёт.pdf"),
        ("photo", "фото.webp"),
        ("file", "Письмо.docx"),
    ]
    assert all(href.endswith("/sheets?view=1") for _, href, _ in links)
    for _, href, _ in links[:2]:
        assert (await _sheets(stand["signer"], href))[0]["image"]
    for shown in ("Печать</button>", "Скачать</a>", "Готовим страницы…"):
        assert shown in card.text
    assert "img-src 'self' blob: data:" in card.headers["content-security-policy"]


async def test_sheets_go_only_to_those_who_see_the_memo(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, fake_file_storage: FileStoragePort
) -> None:
    """Право — как у самого вложения: чужому и дошедшему не до своего этапа — 404; имени файла
    в логах нет."""
    memo_id, _, [href] = await _sent(
        stand, portal_hotel, (make_pdf(), "Секретный счёт.pdf", PDF_TYPE)
    )
    for who in ("stranger", "boss"):
        for address in (href, f"{href}?view=1"):
            refused = await stand[who].get(address)
            assert refused.status_code == 404
            assert refused.json()["error"]["code"] == "ERR-MEMO-001"
    other = href.replace(memo_id, str(uuid.uuid4()))
    assert (await stand["author"].get(other)).status_code == 404
    with capture_logs() as logs:
        await _sheets(stand["author"], href)
        await _sheets(stand["author"], f"{href}?view=1")
    for name in ("staff.memo_attachment_printed", "staff.memo_attachment_viewed"):
        [line] = [line for line in logs if line["event"] == name]
        assert (line["memo_id"], line["sheets"]) == (memo_id, 1)
    assert "Секретный" not in str(logs)


async def test_dead_sandbox_stops_the_print(
    stand: dict[str, AsyncClient],
    portal_hotel: PortalHotel,
    fake_file_storage: FileStoragePort,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сбой среды — не «файл повреждён»: отказ, и страница печать не начнёт."""
    _, _, [href, word] = await _sent(
        stand,
        portal_hotel,
        (make_pdf(), "счёт.pdf", PDF_TYPE),
        (make_docx(), "Письмо.docx", DOCX_CONTENT_TYPE),
    )

    async def dead(data: bytes) -> tuple[bytes, ...]:
        raise SandboxFailedError("no interpreter")

    monkeypatch.setattr(memos_print_files, "render_pages_isolated", dead)
    monkeypatch.setattr(memos_print_files, "read_office_isolated", dead)
    for address in (href, f"{href}?view=1", f"{word}?view=1"):
        response = await stand["author"].get(address)
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "ERR-FILES-006"


async def test_print_page_offers_both_prints_only_with_attachments(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, fake_file_storage: FileStoragePort
) -> None:
    memo_id, _, _ = await _sent(stand, portal_hotel, (make_png(), "фото.jpg", "image/png"))
    author = stand["author"]
    page = await author.get(f"{MEMOS}/{memo_id}/print")
    assert "Печать с приложениями" in page.text and "Только записка" in page.text
    assert "data-memo-print>" not in page.text
    assert "img-src 'self' blob:" in page.headers["content-security-policy"]

    signer, boss = await _stand(stand, portal_hotel)
    plain = await _draft(author, boss, [signer])
    assert await _confirmed(author, plain, {"kind": "send"}) == "signing"
    page = await author.get(f"{MEMOS}/{plain}/print")
    assert "Печать / сохранить в PDF" in page.text and "Печать с приложениями" not in page.text
    assert "memo_print_files" not in page.text
    assert "blob:" not in page.headers["content-security-policy"]


async def test_register_shows_the_clip_with_one_query_for_the_list(
    stand: dict[str, AsyncClient], portal_hotel: PortalHotel, fake_file_storage: FileStoragePort
) -> None:
    signer, boss = await _stand(stand, portal_hotel)
    author = stand["author"]
    memo_ids = [await _draft(author, boss, [signer]) for _ in range(3)]
    for memo_id, count in zip(memo_ids, (2, 1, 0), strict=True):
        for index in range(count):
            await _upload(author, memo_id, make_png(), f"фото{index}.jpg", "image/png")

    queries: list[str] = []

    def note(_conn: object, _cursor: object, statement: str, *_: object) -> None:
        if "FROM memo_attachments" in statement:
            queries.append(statement)

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", note)
    try:
        page = (await author.get(f"{MEMOS}/mine")).text
    finally:
        event.remove(engine, "before_cursor_execute", note)
    assert len(queries) == 1 and "count(" in queries[0]
    assert page.count('class="memo-line"') == 3
    assert page.count("memo-line-files") == 2
    assert "Вложений: 2</span>" in page and "Вложений: 1</span>" in page


def test_texts_name_the_files_that_are_not_printed() -> None:
    assert set(memos_print_files.PROBLEM_NOTES) == set(PagesProblem)
    assert set(memos_print_files.VIEW_NOTES) == set(PagesProblem)
    assert str(MAX_PRINT_PAGES) in memos_print_files.PROBLEM_NOTES[PagesProblem.TOO_MANY]
    assert set(memos_office_view.PROBLEM_NOTES) == set(OfficeProblem)
    assert memos_api.MAX_ATTACHMENTS == 5


def test_every_gap_of_word_and_excel_has_its_words() -> None:
    """Новый вид пропуска без слов уронил бы окно."""
    for sheet in ("", "Смета"):
        for kind in GapKind:
            gap = OfficeGap(kind=kind, count=3, sheet=sheet, detail="B5")
            [line] = memos_office_view.gap_lines(OfficeDocument(kind="excel", gaps=[gap]))
            assert line.endswith(".") and "{" not in line
