"""Изменения редакции против предыдущей (spec 0095 §6): добавленное подчёркнуто, удалённое
зачёркнуто — на карточке и печатном листе.

Абзац — непустая строка текста, как на листе (`memos_print.sheet_context`): абзацы новой
редакции идут по порядку, удалённый целиком — отдельной строкой `gone`. Внутри абзаца — по
словам (`difflib`, стандартная библиотека). Удалённое на листе стоит в `<del>`: проверка архива
(`memos_archive_verify._SheetParser`) его не читает и сверяет с доказательствами только текст
последней редакции.
"""

from __future__ import annotations

import difflib
import re
from typing import Final, Literal

Kind = Literal["same", "ins", "del"]
Part = tuple[Kind, str]

_TOKENS: Final = re.compile(r"\s+|\S+")
# Абзацы похожи на столько и больше — это правка абзаца, а не удалённый и новый.
_SIMILAR: Final = 0.5


def lines(text: str) -> list[str]:
    """Абзацы текста — непустые строки без пробелов по краям, как на листе."""
    return [line.strip() for line in text.splitlines() if line.strip()]


def _merge(parts: list[Part]) -> list[Part]:
    merged: list[Part] = []
    for kind, text in parts:
        if not text:
            continue
        if merged and merged[-1][0] == kind:
            merged[-1] = (kind, merged[-1][1] + text)
        else:
            merged.append((kind, text))
    return merged


def words(old: str, new: str) -> list[Part]:
    """Один абзац по словам: пробелы — свои слова, чтобы текст без удалённого сходился."""
    before, after = _TOKENS.findall(old), _TOKENS.findall(new)
    parts: list[Part] = []
    matcher = difflib.SequenceMatcher(None, before, after, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            parts.append(("same", "".join(after[j1:j2])))
            continue
        parts.append(("del", "".join(before[i1:i2])))
        parts.append(("ins", "".join(after[j1:j2])))
    return _merge(parts)


def _similar(old: str, new: str) -> float:
    if old == new:
        return 1.0
    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    if matcher.real_quick_ratio() < _SIMILAR or matcher.quick_ratio() < _SIMILAR:
        return 0.0
    return matcher.ratio()


def _aligned(before: list[str], after: list[str]) -> list[tuple[int | None, int | None]]:
    """Пары абзацев в изменённом куске: похожие (`_SIMILAR`) — правка одного абзаца, остальные
    удалены или добавлены. Порядок сохраняется; наибольшая сумма сходства — динамикой."""
    rows, cols = len(before), len(after)
    sim = [[_similar(old, new) for new in after] for old in before]
    best = [[0.0] * (cols + 1) for _ in range(rows + 1)]
    for i in range(rows - 1, -1, -1):
        for j in range(cols - 1, -1, -1):
            paired = sim[i][j] + best[i + 1][j + 1] if sim[i][j] >= _SIMILAR else 0.0
            best[i][j] = max(best[i + 1][j], best[i][j + 1], paired)
    pairs: list[tuple[int | None, int | None]] = []
    i = j = 0
    while i < rows and j < cols:
        if sim[i][j] >= _SIMILAR and best[i][j] == sim[i][j] + best[i + 1][j + 1]:
            pairs.append((i, j))
            i, j = i + 1, j + 1
        elif best[i][j] == best[i + 1][j]:
            pairs.append((i, None))
            i += 1
        else:
            pairs.append((None, j))
            j += 1
    pairs += [(k, None) for k in range(i, rows)]
    pairs += [(None, k) for k in range(j, cols)]
    return pairs


def paragraphs(old: str, new: str) -> list[dict[str, object]]:
    """Абзацы новой редакции с выделенными изменениями и удалённые целиком (`gone`)."""
    before, after = lines(old), lines(new)
    result: list[dict[str, object]] = []
    matcher = difflib.SequenceMatcher(None, before, after, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            result += [{"gone": False, "parts": [("same", line)]} for line in after[j1:j2]]
            continue
        for i, j in _aligned(before[i1:i2], after[j1:j2]):
            if j is None:
                assert i is not None  # пара без нового абзаца — удалённый старый
                result.append({"gone": True, "parts": [("del", before[i1 + i])]})
            elif i is None:
                result.append({"gone": False, "parts": [("ins", after[j1 + j])]})
            else:
                result.append({"gone": False, "parts": words(before[i1 + i], after[j1 + j])})
    return result
