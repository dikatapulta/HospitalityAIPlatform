"""Печать записки вместе с приложениями (spec 0077 §5.2, #1879) против `live`: что выходит на
бумагу. Порядок листов, «печать — когда загрузилось всё» и разбивку по страницам делают только
скрипт и стили страницы — тест сервера их не видит. Бумага — «Сохранить как PDF» самого Chrome.
"""

from __future__ import annotations

import base64
import io
import json

import pytest
from pypdf import PageObject, PdfReader

from hospitality.platform.file_content import DOCX_CONTENT_TYPE
from tests.browser.chrome import Tab
from tests.browser.live import Live
from tests.browser.test_staff_paths import staff_login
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
# Черновик, файлы и отправка — действиями кабинета из страницы, как их шлёт она сама.
SEND = """(async ({slug, password, recipient, files}) => {
  const api = `/staff/${slug}/api/memos`;
  const post = async (path, body) => {
    const form = body instanceof FormData;
    const answer = await fetch(api + path, {method: "POST", body: form ? body : JSON.stringify(body),
      headers: form ? {} : {"Content-Type": "application/json"}});
    if (!answer.ok) throw new Error(path + " " + await answer.text());
    return answer.json();
  };
  await post("/signature/sample", {strokes: [[[10, 20], [300, 200], [600, 120]]]});
  const {id} = await post("/drafts", {title: "Закупка мебели", recipient_ids: [recipient],
    body: "Прошу согласовать закупку мебели для лобби по приложенному счёту.\\nК пятнице."});
  for (const [name, type, data] of files) {
    const form = new FormData();
    const bytes = Uint8Array.from(atob(data), (c) => c.charCodeAt(0));
    form.append("file", new File([bytes], name, {type}));
    await post(`/${id}/attachments`, form);
  }
  const intent = {kind: "send"};
  const {challenge_id} = await post(`/${id}/begin`, {intent});
  await post(`/${id}/complete`, {intent, challenge_id, password});
  return id;
})"""
File = tuple[str, str, bytes]
INVOICE: File = ("Счёт на мебель.pdf", "application/pdf", make_pdf(3, landscape=(2,)))
PHOTO: File = ("Поломка.png", "image/png", make_png((900, 600)))
LETTER: File = ("Письмо.docx", DOCX_CONTENT_TYPE, make_docx())


def _open_print(tab: Tab, live: Live, *files: File) -> None:
    """Страница печати отправленной записки с файлами."""
    tab.init_script(NO_DIALOG)
    staff_login(tab, live)
    order = {
        "slug": live.slug,
        "password": live.staff[0]["password"],
        "recipient": live.staff[1]["user_id"],
        "files": [(name, kind, base64.b64encode(data).decode()) for name, kind, data in files],
    }
    memo_id = tab.eval(f"{SEND}({json.dumps(order)})")
    tab.goto(f"{live.base}/staff/{live.slug}/memos/{memo_id}/print")


def _paper(tab: Tab) -> list[PageObject]:
    printed = tab.send("Page.printToPDF", {"preferCSSPageSize": True})
    return list(PdfReader(io.BytesIO(base64.b64decode(printed["data"]))).pages)


def _text(page: PageObject) -> str:
    return " ".join(page.extract_text().split())


def _landscape(page: PageObject) -> bool:
    return page.mediabox.width > page.mediabox.height


def test_paper_carries_the_memo_and_then_every_sheet(tab: Tab, live: Live) -> None:
    """Записка, три страницы счёта (вторая — альбомная), фото и лист вместо Word — по странице
    на лист, на каждом отметка и номер записки; пустых страниц нет."""
    _open_print(tab, live, INVOICE, PHOTO, LETTER)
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


def test_memo_only_leaves_the_sheets_out(tab: Tab, live: Live) -> None:
    _open_print(tab, live, PHOTO)
    tab.tap(WITH_FILES)
    tab.wait("window.__prints.length === 1")
    tab.tap(MEMO_ONLY)
    assert tab.wait("window.__prints.length === 2") and tab.eval("window.__prints[1]") == 0
    assert len(_paper(tab)) == 1
    # Загруженное второй раз не запрашивается.
    tab.eval('window.fetch = () => { throw new Error("again"); }; 1')
    tab.tap(WITH_FILES)
    assert tab.wait("window.__prints.length === 3") and tab.eval("window.__prints[2]") == 1


def test_print_waits_for_every_file(tab: Tab, live: Live) -> None:
    """Второй файл не пришёл — печати нет, на экране причина; связь вернулась — допечатывает
    всё. Пока листы готовятся, это видно, а «Только записка» загрузку прерывает."""
    _open_print(tab, live, PHOTO, INVOICE)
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
