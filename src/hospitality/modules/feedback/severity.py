"""Тяжесть жалобы решает код (spec 0119 §4): причина и слова, а не модель.

`serious` — причина из `SERIOUS_CAUSES` или слово о травме, отравлении, ожоге, краже,
пропаже вещей, насилии, полиции или суде на ru, kk, en. Слова ищутся по границам слова и
формам, как маркеры `ai/urgency.py`: «суд» сидит внутри «посуда», а «судно» и «судя по
всему» — не о суде.
Модель может только повысить тяжесть (`raised`), понизить — только человек.

Ошибка в сторону `serious` стоит одного лишнего звонка менеджеру, в обратную — пропущенной
кражи; поэтому список держит только слова с одним смыслом: у «burnt» и «court» есть
подгоревший тост и теннисный корт — они требуют соседнего слова. «Пропал» и «ударил» — тоже:
пропадают и интернет, и вода, а бьёт в нос и запах. Причину здесь никто не называл: форма без
кода и комментарий к пальцу вниз модель не зовут (#1940).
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

# Вещи гостя: «пропал» серьёзно только рядом с ними.
_RU_THINGS: Final = (
    r"(?:кошел[её]к|бумажник|портмоне|деньги|наличные|телефон|айфон|паспорт|документы|ноутбук"
    r"|планшет|наушники|сумк[аи]|рюкзак|чемодан\w?|вещ[ьи]|украшени[ея]|кольц[оа]|серьги|серёжки"
    r"|цепочка|браслет|часы|куртка|банковская\s+карта)"
)
_RU_GONE: Final = r"(?:пропал[аои]?|исчез(?:л[аои])?)"
_KK_THINGS: Final = (
    r"(?:әмиян|ақша|телефон|паспорт|құжат|ноутбук|планшет|сөмке|рюкзак|чемодан|зат|сақина|сырға"
    r"|білезік|алқа|құлаққап)(?!\w*(?:[нд][ае]н|т[ае]н|[дт][ае])\b)\w*|сағат(?:ым|ымыз)"
)
_EN_THINGS: Final = (
    r"(?:wallet|purse|money|cash|(?:i|mobile\s)?phone|passport|laptop|ipad|tablet|bags?|backpack"
    r"|suitcase|luggage|belongings|things|jewel(?:le)?ry|ring|necklace|bracelet|earrings|watch"
    r"|headphones|airpods|jacket)"
)
_EN_GONE: Final = r"(?:missing|gone|disappeared|vanished)"
# Кого тронули: «ударил» без человека — ещё и запах, и ценник.
_RU_WHOM: Final = (
    r"(?:меня|нас|мо(?:ю|его|их)|мужа|жену|сына|доч(?:ь|ку)|реб[её]нка|детей|маму|папу|подругу"
    r"|друга)"
)
_RU_HIT: Final = r"(?:ударил|побил|толкнул|пнул|схватил|душил|лапал|облапал|щупал)[аи]?"
_EN_WHOM: Final = (
    r"(?:me|us|him|her|my\s+(?:wife|husband|son|daughter|child|kid|mother|father|friend))"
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
            # Пропажа вещей. Между словами — до трёх других, но не «телефон не работает, пропал…».
            rf"\b{_RU_GONE}\s+(?:[\w-]+\s+){{0,3}}{_RU_THINGS}\b",
            rf"\b{_RU_THINGS}\s+(?:(?!(?:не|но|и|а)\b)[\w-]+\s+){{0,3}}{_RU_GONE}\b",
            rf"\b(?:{_KK_THINGS})\s+(?:\w+\s+){{0,3}}жоғал\w*",
            rf"\b(?:my|our)\s+(?:\w+\s+){{0,2}}{_EN_THINGS}\s+"
            rf"(?:(?!(?:but|and|not)\b)\w+\s+){{0,4}}{_EN_GONE}\b",
            rf"\b(?:money|cash)\s+(?:is|was|has|went)\s+(?:\w+\s+)?{_EN_GONE}\b",
            # Насилие, домогательство, угрозы.
            rf"\b{_RU_HIT}\s+(?:\w+\s+){{0,2}}{_RU_WHOM}\b",
            rf"\b{_RU_WHOM}\s+(?:\w+\s+){{0,3}}{_RU_HIT}\b(?!\s+(?:\w+\s+)?(?:запах|в\s+нос))",
            r"\bизбил[аи]?\b|\bизбит[аы]?\b|\bнапал[аи]?\s+на\b|\bугрожа\w+|\bдомога\w+",
            r"\bпристава(?:л[аи]?|ет|ют|ть|ни\w+)\b",
            r"\bұр(?:ды|ып)\b|\bсаба(?:ды|п)\b|\bқол\s+жұмса\w*|\bқорқыт\w*|\bжыныстық\b",
            r"\bтиісіп\b|\bтиісе\s+бер\w*",
            rf"\b(?:hit|punched|slapped|kicked|grabbed|groped|pushed|attacked|touched)\s+{_EN_WHOM}\b",
            r"\bassault\w*|\bharass\w*|\bmolest\w*|\bthreaten\w*",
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
