"""Тяжесть жалобы решает код (spec 0119 §4): причина и слова, а не модель.

`serious` — причина из `SERIOUS_CAUSES` или слово о травме, отравлении, ожоге, краже,
полиции или суде на ru, kk, en. Слова ищутся по границам слова и формам, как маркеры
`ai/urgency.py`: «суд» сидит внутри «посуда», а «судно» и «судя по всему» — не о суде.
Модель может только повысить тяжесть (`raised`), понизить — только человек.

Ошибка в сторону `serious` стоит одного лишнего звонка менеджеру, в обратную — пропущенной
кражи; поэтому список держит только слова с одним смыслом: у «burnt» и «court» есть
подгоревший тост и теннисный корт — они требуют соседнего слова.
ЧП-слова ловит раньше `ai/urgency.py`; домен слой `ai/` не видит (R-5).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Final

from hospitality.modules.feedback.models import ComplaintCause, ComplaintSeverity

SERIOUS_CAUSES: Final = frozenset(
    {ComplaintCause.SAFETY, ComplaintCause.HEALTH, ComplaintCause.LOSS}
)

_SERIOUS_WORDS: Final = re.compile(
    "|".join(
        (
            # Травма.
            r"\bтравм\w*",
            r"\bжарақат\w*",
            r"\binjur(?:y|ies|ed|ing)\b",
            # Отравление.
            r"\bотрав(?:а|ил|ле|лю|ля|ит|ят)\w*",
            r"\bулан(?:у\b|уы|ды|ып|ған)\w*",
            r"\bpoison(?:ed|ing)\b",
            # Ожог.
            r"\bожог\w*|\bобж[её]г\w*|\bобожг\w*",
            r"\bкүйік\w*|\bкүйіп\s+қал\w*",
            r"\bscald(?:ed|ing)?\b|\bgot\s+burn(?:ed|t)\b|\ba\s+burn\b"
            r"|\bburn(?:ed|t|s)?\s+(?:my|me|his|her|our|myself|himself|herself)\b",
            # Кража.
            r"\bкраж\w*|\b(?:у|обо)?крал[аи]?\b|\bукраден\w*|\bукрасть\b|\bкрадут\b",
            r"\bвор(?:ы|а|ов|ом|у)?\b|\bворовств\w*|\bсворовал\w*|\bпохи(?:ти|щ)\w*",
            r"\bұрла\w*|\bұрлық\w*|\bұры(?:лар\w*)?\b",
            r"\btheft\b|\bthie(?:f|ves)\b|\bst(?:ole|olen|eal|eals|ealing)\b|\brobb(?:ed|ery)\b",
            # Полиция.
            r"\bполици\w+|\bpolice\b",
            # Суд. «Суда» без предлога — ещё и «сюда» с опечаткой.
            r"\bсуд(?:ом|у|е|ы|ами|ебн\w+|иться|ья|ьи|ье)?\b",
            r"\b(?:до|из|через|решени[ея]|здани[ея])\s+суда\b|\bзасу(?:жу|дим|дить|дят)\b",
            r"\bсотқа\b|\bсотта(?:с|м)\w*",
            r"\b(?:to|in)\s+court\b|\b(?:will|to|gonna|[’']ll)\s+sue\b|\bsuing\b|\blawsuits?\b",
        )
    ),
    re.IGNORECASE,
)


def has_serious_words(text: str) -> bool:
    return _SERIOUS_WORDS.search(text) is not None


def severity_of(
    cause: ComplaintCause, texts: Iterable[str | None], *, raised: bool = False
) -> ComplaintSeverity:
    """Тяжесть по причине и словам; `raised` — модель или форма считает серьёзной."""
    if (
        raised
        or cause in SERIOUS_CAUSES
        or any(text is not None and has_serious_words(text) for text in texts)
    ):
        return ComplaintSeverity.SERIOUS
    return ComplaintSeverity.NORMAL
