"""Печать записки вместе с приложениями (spec 0077 §5.2, #1879) против `live`: что выходит на
бумагу. Порядок листов, «печать — когда загрузилось всё» и разбивку по страницам делают только
скрипт и стили страницы — тест сервера их не видит. Бумага — «Сохранить как PDF» самого Chrome.
"""

from __future__ import annotations

import base64
import io
import uuid
from collections.abc import Iterator

import pytest
from pypdf import PageObject, PdfReader

from hospitality.integrations.file_storage import LocalDiskFileStorageAdapter
from hospitality.modules.memos import api as memos_api
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.ports.file_storage import FileStoragePort, set_file_storage
from tests.browser.chrome import Tab
from tests.browser.live import Live
from tests.browser.test_staff_paths import staff_login
from tests.conftest import FakeRateLimitRedis
from tests.test_file_content import make_docx, make_png
from tests.test_file_pages import make_pdf

pytestmark = pytest.mark.browser

WITH_FILES = "[data-print-files]"
MEMO_ONLY = "[data-print-memo-only]"
STATUS = 'document.querySelector("[data-print-status]").textContent'
# Окно печати Chrome остановило бы тест: вместо него — сколько листов приложений было видно
# в этот миг.
NO_DIALOG = """
  window.__prints = [];
  window.print = () => window.__prints.push(
    [...document.querySelectorAll(".memo-file-sheet")].filter((s) => s.offsetHeight).length);
"""
File = tuple[str, bytes]
INVOICE: File = ("Счёт на мебель.pdf", make_pdf(3, landscape=(2,)))
PHOTO: File = ("Поломка.png", make_png((900, 600)))
LETTER: File = ("Письмо.docx", make_docx())


async def _sent_memo(live: Live, files: tuple[File, ...]) -> uuid.UUID:
    """Записка менеджера сида с файлами, отправленная сотруднику сида.

    Функциями модуля, а не со страницы: подтверждению подписи нужен Redis, а у `live` его нет.
    """
    author, signer = (uuid.UUID(person["user_id"]) for person in live.staff[:2])
    staff = StaffContext(
        session_id=uuid.uuid4(),
        user_id=author,
        display_name="Менеджер",
        is_platform_admin=False,
        tenant_id=live.tenant_id,
        tenant_slug=live.slug,
        tenant_name=live.slug,
        role_key=StaffRole.MANAGER,
        login=live.staff[0]["login"],
    )
    strokes = memos_api.SignatureStrokes(strokes=(((10, 20), (300, 200), (600, 120)),))
    await memos_api.set_signature_sample(staff, strokes)
    memo_id = await memos_api.create_draft(
        staff,
        memos_api.MemoDraftInput(
            title="Закупка мебели для лобби",
            body="Прошу согласовать закупку мебели по приложенному счёту.\nК пятнице.",
            recipient_ids=(signer,),
        ),
    )
    for name, data in files:
        await memos_api.attach_file(staff, memo_id, data, name)
    intent = memos_api.SendIntent()
    request = await memos_api.begin_action(staff, memo_id, intent)
    answer = memos_api.PasswordAnswer(
        challenge_id=request.challenge_id, password=live.staff[0]["password"], client_ip="test"
    )
    await memos_api.complete_action(staff, memo_id, intent, answer)
    return memo_id


@pytest.fixture
def desk(
    live: Live, fake_file_storage: FileStoragePort, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Live]:
    """`live`, в чьё хранилище файлы кладёт и процесс теста; подтверждению — поддельный Redis."""
    redis = FakeRateLimitRedis()
    monkeypatch.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: redis)
    set_file_storage(LocalDiskFileStorageAdapter(live.files))
    yield live
    set_file_storage(fake_file_storage)


def _open_print(tab: Tab, live: Live, *files: File) -> None:
    """Страница печати отправленной записки с файлами."""
    memo_id = live.check(lambda: _sent_memo(live, files))
    tab.init_script(NO_DIALOG)
    staff_login(tab, live)
    tab.goto(f"{live.base}/staff/{live.slug}/memos/{memo_id}/print")


def _paper(tab: Tab) -> list[PageObject]:
    printed = tab.send("Page.printToPDF", {"preferCSSPageSize": True})
    return list(PdfReader(io.BytesIO(base64.b64decode(printed["data"]))).pages)


def _text(page: PageObject) -> str:
    return " ".join(page.extract_text().split())


def _landscape(page: PageObject) -> bool:
    return page.mediabox.width > page.mediabox.height


def test_paper_carries_the_memo_and_then_every_sheet(tab: Tab, desk: Live) -> None:
    """Записка, три страницы счёта (вторая — альбомная), фото и лист вместо Word — по странице
    на лист, на каждом отметка и номер записки; пустых страниц нет."""
    _open_print(tab, desk, INVOICE, PHOTO, LETTER)
    assert len(_paper(tab)) == 1

    tab.tap(WITH_FILES)
    assert tab.wait("window.__prints.length") == 1
    assert tab.eval("window.__prints[0]") == 5

    memo, *sheets = _paper(tab)
    assert "СЛУЖЕБНАЯ ЗАПИСКА" in _text(memo) and "Приложение 1 к" not in _text(memo)
    marks = [
        "Приложение 1 к записке {} · лист 1 из 3",
        "Приложение 1 к записке {} · лист 2 из 3",
        "Приложение 1 к записке {} · лист 3 из 3",
        "Приложение 2 к записке {} · лист 1 из 1",
        "Приложение 3 к записке {}",
    ]
    number = tab.eval('document.title.split(" ")[0]')
    assert len(sheets) == len(marks)
    for place, (sheet, mark) in enumerate(zip(sheets, marks, strict=True), start=2):
        text = _text(sheet)
        assert mark.format(number) in text
        assert f"Служебная записка № {number}" in text and f"Стр. {place} из 6" in text
        assert len(sheet.images) == (0 if place == 6 else 1)
    assert "Файл Word печатается отдельно" in _text(sheets[-1])
    # Счёт: книжная, альбомная, книжная; фото 900×600 — альбомной страницей.
    assert [_landscape(sheet) for sheet in sheets] == [False, True, False, True, False]


def test_memo_only_leaves_the_sheets_out(tab: Tab, desk: Live) -> None:
    _open_print(tab, desk, PHOTO)
    tab.tap(WITH_FILES)
    tab.wait("window.__prints.length === 1")
    tab.tap(MEMO_ONLY)
    assert tab.wait("window.__prints.length === 2") and tab.eval("window.__prints[1]") == 0
    assert len(_paper(tab)) == 1
    # Загруженное второй раз не запрашивается.
    tab.eval('window.fetch = () => { throw new Error("again"); }; 1')
    tab.tap(WITH_FILES)
    assert tab.wait("window.__prints.length === 3") and tab.eval("window.__prints[2]") == 1


def test_print_waits_for_every_file(tab: Tab, desk: Live) -> None:
    """Второй файл не пришёл — печати нет, на экране причина; связь вернулась — допечатывает
    всё. Пока листы готовятся, это видно, а «Только записка» загрузку прерывает."""
    _open_print(tab, desk, PHOTO, INVOICE)
    tab.eval(
        "window.__real = window.fetch; window.__calls = 0;"
        "window.fetch = (...args) => { window.__calls += 1; return window.__calls === 2"
        ' ? Promise.resolve(new Response("<html>", {status: 200})) : window.__real(...args); }; 1'
    )
    tab.tap(WITH_FILES)
    tab.wait(f'{STATUS}.startsWith("Не все приложения загрузились")')
    assert tab.eval("window.__prints.length") == 0
    assert len(_paper(tab)) == 1

    tab.tap(WITH_FILES)
    tab.wait("window.__prints.length === 1")
    assert tab.eval("[window.__prints[0], window.__calls].join()") == "4,3"

    tab.eval("location.reload(); 1")
    tab.wait('document.readyState === "complete" && window.__prints.length === 0')
    tab.eval(
        "window.fetch = (url, {signal}) => new Promise((_, no) =>"
        ' signal.addEventListener("abort", () => no(signal.reason))); 1'
    )
    tab.tap(WITH_FILES)
    tab.wait(f'{STATUS} === "Готовим приложения к печати: 1 из 2…"')
    assert tab.eval(f"document.querySelector('{WITH_FILES}').disabled")
    tab.tap(MEMO_ONLY)
    tab.wait("window.__prints.length === 1")
    tab.wait(f"!document.querySelector('{WITH_FILES}').disabled")
    assert tab.eval(f'window.__prints.join() + "|" + {STATUS}') == "0|"
