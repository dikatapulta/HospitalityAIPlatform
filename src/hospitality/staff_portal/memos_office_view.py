"""Word и Excel в окне просмотра карточки записки (spec 0077 §5.2, #1911): упрощённый вид и слова
о том, чего в нём нет.

Содержимое разбирает песочница (`file_sandbox.read_office_isolated`), страница собирает его из
готовых кусков текста (`static/memo_file_office.js`) — разметки из файла в ответе нет. Сверху
всегда стоит `HINT`: подписывающий видит, что это не точная копия. Тексты — записи
founder-review PR задач #1911 и #1926.
"""

from __future__ import annotations

from typing import Final

from pydantic import BaseModel

from hospitality.platform.office_view import (
    GapKind,
    OfficeDocument,
    OfficeGap,
    OfficeProblem,
)

HINT: Final = "Упрощённый вид. Точный — в самом файле: «Скачать»."
PAPER_MARK: Final = "{mark} · упрощённый вид"
EMPTY: Final = {"word": "В документе нет текста.", "excel": "На листе нет значений."}
SHEETS_LABEL: Final = "Листы книги"
# Вместо содержимого на бумаге, если окно этот файл не печатает.
PAPER_NOTE: Final = (
    "Файл {kind} отсюда не печатается: скачайте его с карточки записки и напечатайте из {kind}."
)
PROBLEM_NOTES: Final = {
    OfficeProblem.PASSWORD: (
        "Файл {kind} закрыт паролем, поэтому показать его здесь нельзя. Скачайте его и откройте "
        "в {kind} — он спросит пароль."
    ),
    OfficeProblem.BROKEN: (
        "Файл {kind} не открылся — возможно, он повреждён. Скачайте его и попробуйте открыть "
        "в {kind}."
    ),
    OfficeProblem.OLD_FORMAT: (
        "Файл сохранён в старом формате {kind}, здесь такой не показывается. Скачайте его, "
        "чтобы открыть."
    ),
    OfficeProblem.TOO_BIG: (
        "Файл {kind} слишком большой, чтобы показать его здесь. Скачайте его, чтобы прочитать "
        "целиком."
    ),
}
# Чего нет вовсе — одной строкой.
_MISSING: Final = {
    GapKind.CHART: "диаграммы ({count})",
    GapKind.DIAGRAM: "схемы ({count})",
    GapKind.PICTURE: "картинки ({count})",
    GapKind.TEXT_BOX: "надписи ({count})",
    GapKind.SHAPE: "фигуры и линии ({count})",
    GapKind.OBJECT: "вложенные объекты ({count})",
    GapKind.FORM: "списки выбора ({count})",
    GapKind.COMMENT: "примечания ({count})",
    GapKind.HIDDEN_TEXT: "скрытый текст",
    GapKind.HIDDEN_ROWS: "скрытые строки: {detail}",
    GapKind.HIDDEN_COLUMNS: "скрытые столбцы: {detail}",
    GapKind.HIDDEN_VALUE: "значения, скрытые в самой таблице ({count})",
    GapKind.HEADER_FOOTER: "колонтитулы",
}
# Показано, но не так, как в файле.
_CHANGED: Final = {
    GapKind.CHANGES: (
        "В файле есть непринятые правки: добавленное подчёркнуто, удалённое зачёркнуто."
    ),
    GapKind.TEXT_BOX: "Надписи стоят рамками после своего абзаца, а не на своих местах.",
    GapKind.EQUATION: "Формулы записаны обычной строкой: дроби и степени в них не видны.",
    GapKind.SYMBOL: "Знак ▯ стоит вместо значка, которого здесь нет.",
    GapKind.HIDDEN_SHEET: "Скрытые листы не показаны: {detail}.",
    GapKind.CHART_SHEET: "Лист «{sheet}» — диаграмма, здесь её нет.",
    GapKind.NO_RESULT: (
        "На листе «{sheet}» у формул нет сохранённого результата: {detail}. На их месте — "
        "«не посчитано»."
    ),
    GapKind.NUMBER_FORMAT: "На листе «{sheet}» числа показаны без своего формата: {detail}.",
    GapKind.SHEET_PICTURES: (
        "На листе «{sheet}» картинки ({count}) стоят под таблицей, а не на своих местах; у каждой "
        "подписана ячейка, где она в файле."
    ),
}
# Подпись картинки листа Excel под таблицей.
PICTURE_PLACE: Final = "У ячейки {place}"


class OfficeView(BaseModel):
    """Упрощённый вид для окна: слова сверху и содержимое файла."""

    hint: str
    paper_mark: str  # пометка вверху каждой напечатанной страницы Word
    gaps: list[str]
    sheets_label: str
    empty: str
    picture_place: str  # подпись картинки листа Excel: «У ячейки {place}»
    document: OfficeDocument
    images: list[str]  # WebP, base64


def gap_lines(document: OfficeDocument) -> list[str]:
    """Чего в упрощённом виде нет: у документа — строкой, у книги — строкой на лист."""
    missing: dict[str, list[str]] = {}
    changed: list[str] = []
    for gap in document.gaps:
        # Надпись документа показана рамкой, надпись листа Excel — нет.
        if gap.kind in _CHANGED and not (gap.kind is GapKind.TEXT_BOX and gap.sheet):
            changed.append(_fill(_CHANGED[gap.kind], gap))
        else:
            missing.setdefault(gap.sheet, []).append(_fill(_MISSING[gap.kind], gap))
    lines = [
        (f"На листе «{sheet}» не показано: " if sheet else "Не показано: ") + "; ".join(names) + "."
        for sheet, names in missing.items()
    ]
    return lines + changed


def _fill(text: str, gap: OfficeGap) -> str:
    return text.format(count=gap.count, detail=gap.detail, sheet=gap.sheet)
