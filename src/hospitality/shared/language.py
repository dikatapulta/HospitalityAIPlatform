"""Язык текста — определитель fastText (#1284, spec 0089 §2).

Алфавит (`shared/alphabet.py`) не отличает испанский ответ от английского: оба — латиница.
Здесь язык: модель `lid.176.ftz` (176 языков, Facebook AI Research, CC BY-SA 3.0 —
`language_model/LICENSE.txt`) через `fasttext-predict` — fastText только с предсказанием,
без зависимостей. Файл модели лежит в пакете, сети не нужно; грузится один раз, при первом
вызове: ≈ 0,02 с и +3 МБ памяти процесса, предсказание — сотые доли миллисекунды.

`py3langid` на офлайн-замере 04.12 ловил на один ответ больше, но держал +120 МБ на процесс:
на сервере с двумя стеками по два воркера — около 0,5 ГБ из 4 (spec 0089 §2, «Отвергнуто»).
"""

from __future__ import annotations

from functools import cache
from pathlib import Path
from typing import Final, Protocol

import fasttext

MODEL_PATH: Final = Path(__file__).with_name("language_model") / "lid.176.ftz"
_LABEL_PREFIX: Final = "__label__"


class _Model(Protocol):
    def predict(
        self, text: str, k: int = ..., threshold: float = ...
    ) -> tuple[tuple[str, ...], tuple[float, ...]]: ...


@cache
def _model() -> _Model:
    model: _Model = fasttext.load_model(str(MODEL_PATH))
    return model


def language_probabilities(text: str) -> dict[str, float]:
    """Вероятности языков текста: код ISO 639 → доля, в сумме ≈ 1.

    В словаре — языки с ненулевой вероятностью (из 176); нет языка — его вероятность 0.
    Текст без букв модель тоже оценит — разбросом с невысокой вершиной; решать, верить ли
    ей, — вызывающему (порог уверенности). fastText читает одну строку, поэтому переводы
    строк заменяются пробелами.
    """
    line = " ".join(text.splitlines())
    labels, probabilities = _model().predict(line, k=-1, threshold=0.0)
    return {
        label.removeprefix(_LABEL_PREFIX): float(probability)
        for label, probability in zip(labels, probabilities, strict=True)
    }
