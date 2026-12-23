"""Срочность в гостевом диалоге: ЧП-перехват без LLM и тексты (spec 0034, issue #208).

Лист-модуль без ввода-вывода: чистые функции над строкой. LLM здесь не
вызывается и вызываться не может — в этом весь смысл перехвата: путь «гость
написал о пожаре → персонал узнал» не должен зависеть ни от доступности
провайдера, ни от дневного бюджета тенанта, ни от того, что модель сегодня
решит про это сообщение. Как `escalation.py`, модуль числится в контракте 4
import-linter обязанностью анатомии `ai/`.

Две половины задачи #208 живут здесь вместе: перехват ЧП и текст гостю, чья
срочная заявка создана без гейта подтверждения (ADR-018). До 29.09 они делили
первый абзац «Понял, это срочно. Уже передаю персоналу отеля.»; с решения
основателя 29.09 (#382) текст перехвата его не несёт — гостя отправляют на
ресепшен, а не обещают ему персонал (§3 спеки).
"""

from __future__ import annotations

import enum
import re
from dataclasses import dataclass
from typing import Final

# Языки статических текстов гостя — те же три, что у остальных констант канала
# (решение основателя 06.08, аудит §12 п. 6). У текста перехвата их шесть: zh/tr/hi
# добавлены вместе с маркерами пожара на этих языках (#1288) — язык ответа задаёт
# маркер, и китайцу на «冒火花» английский текст не нужен. Язык, которого в таблице
# нет, деградирует на русский: платформа исходно русскоязычная.
FALLBACK_LANGUAGE: Final = "ru"


class EmergencyKind(enum.StrEnum):
    """Вид ЧП — для логов и метрик (spec 0034 §1).

    Персонал видит одно «🚨 ЧП», гость — один текст на любой вид, кроме
    кризиса и лифта: у них свои (§3, #1255, #1694). Вид нужен, чтобы по логам было видно,
    на чём перехват срабатывает и не начал ли он ловить лишнее.
    """

    FIRE = "fire"
    MEDICAL = "medical"
    SECURITY = "security"
    LIFT = "lift"
    CHILD = "child"
    CRISIS = "crisis"


@dataclass(frozen=True)
class EmergencyMatch:
    """Сработавший маркер ЧП.

    `language` — язык САМОГО МАРКЕРА, а не гостя: языка гостя без LLM система
    не знает, но знает, на каком языке написано слово, которое совпало
    (spec 0034 §2). На нём и отвечаем.

    `marker` — сработавшая строка списка `_PATTERNS` (регулярка), а не слова
    гостя: она уходит в лог `emergency_intercepted`, а текст гостя в лог не
    пишется (PII_REGISTRY, правило 2). Ложное срабатывание чинится правкой
    именно этой строки — по ней её и находят (issue #294).
    """

    kind: EmergencyKind
    language: str
    marker: str


# Маркеры ЧП: (вид, язык, регулярка). Порядок значим — возвращается ПЕРВОЕ
# совпадение. Правила составления списка (spec 0034 §1):
#
# - слово целиком: «пожар» не ловит «пожарный выход» (там \b не сработает —
#   после «пожар» идёт буква), «emergency» отсечён от «emergency exit» явным
#   отрицательным просмотром вперёд;
# - никаких общих слов помощи («помогите», «көмек», «help»): в чате отеля это
#   чаще всего просьба разобраться с телевизором;
# - слово с обычным употреблением — только в связке или с явным щитом от этого
#   употребления: «врач» ловит «есть ли в отеле врач?», «горит» — «не горит
#   свет», «smoke» — «can I smoke here?». Каждый такой щит стоит строкой в
#   `test_ordinary_message_is_not_an_emergency`: без теста он вернётся первой же
#   правкой списка (ревью PR #291);
# - ложное срабатывание дешевле пропуска: гость получает телефон ресепшена,
#   персонал — одно сообщение в чат; пропущенный пожар не стоит ничего
#   сравнимого. Правило действует ТАМ, ГДЕ ФРАЗА ДВУСМЫСЛЕННА; там, где обычное
#   употребление однозначно («не горит», «can I smoke»), оно уступает правилу
#   выше: перехват обрывает ход, и заявки на перегоревшую лампочку не создаётся
#   вовсе.
# Кому плохо в «мне плохо» (#382): дательный падеж из короткого списка, а не
# любое слово на «-е/-у» — иначе «в номере плохо, грязно» стало бы ЧП.
_RU_WHO: Final = (
    r"(?:мне|ему|ей|нам|им|ребёнку|ребенку|сыну|дочке|дочери|жене|мужу|маме|папе|"
    r"отцу|матери|бабушке|дедушке|другу|подруге|коллеге|человеку|гостю|соседу|соседке)"
)
_RU_FILLER: Final = r"(?:очень|совсем|так|резко|сильно|вдруг|уже|ужасно|реально|стало|становится)"
_RU_COMPLAINT_SHIELD: Final = (
    r"(?!\s+(?:видн\w*|вижу|слыш\w*|понят\w*|понима\w*|спал\w*|сплю|спится|убра\w*|"
    r"убира\w*|объясни\w*|работа\w*|лови\w*|пахн\w*|сделал\w*|ответил\w*)\b)"
)
# Слово внутри связки (#1255): без знаков препинания, чтобы «мама … ушла» и
# «лифт … застрял» не склеивались через конец фразы («лифт работает? я застрял
# в пробке»).
_W: Final = r"[^\s.,!?;:]+\s+"
# Ребёнок один (#1255, ревью PR #1258 Б-1). «Мама ушла на завтрак», «у мамы нет
# паспорта», «анам кетті, таңғы ас қашан?» — обычные слова взрослого гостя:
# ушедший или отсутствующий родитель — ЧП только со вторым признаком в том же
# сообщении (страх или «я один»), хоть и на другой его строке: связки — `[\s\S]`,
# а не `.` (П-5). «Страшно» — не наречие-усилитель («страшно хочу есть»): щит —
# список усиливаемых слов, как `_RU_COMPLAINT_SHIELD`; «боюсь» — только в конце
# фразы или строки, иначе это «боюсь опоздать».
_RU_SCARED: Final = (
    r"(?:(?<!\bне )\bстрашно\b(?!\s+(?:ли|хоч\w*|хотел\w*|голод\w*|уста\w*|интерес\w*|скуч\w*"
    r"|рад\w*|довол\w*|люб\w*|нрав\w*|занят\w*|опазд\w*|холодн\w*|жарк\w*|душн\w*|шумн\w*"
    r"|дорог\w*)\b)|\bбоюсь(?=\s*(?:$|[.,!?;:…])|[^\S\n]*\n))"
)
_RU_ALONE: Final = (
    rf"(?:\b(?:я|мы)\s+(?:{_W}){{0,2}}?(?:один|одна|одни)\b"
    rf"|\bостал\w*\s+(?:{_W})?(?:один|одна|одни)\b)"
)
_RU_PARENT_GONE: Final = (
    rf"(?:\b(?:мама|мамочка|папа|родители)\s+(?:{_W}){{0,3}}?(?:ушл[аи]|ушёл|ушел)\b"
    r"|(?<!\bу )\b(?:мамы|папы|родителей)\s+нет\b)"
)
_KK_SCARED_OR_ALONE: Final = r"(?:\bқорқ(?:амын|ам|ып|ынышты)\b|\bжалғыз\w*)"
_KK_PARENT_GONE: Final = (
    rf"\b(?:анам|әкем|ата-анам)\s+(?:{_W}){{0,2}}?(?:кетіп\s+қалды|кетті|жоқ|келмеді|келмейді)\b"
)
# «Жить» в отеле — ещё и «проживать» (#1255): «не хочу жить в этом номере / на
# первом этаже / рядом с лифтом / с соседом» — жалоба, а не кризис. Щит — место
# проживания или сосед сразу после «жить»; «в этом мире», «в страхе», «так» — кризис.
_RU_STAY_SHIELD: Final = (
    rf"(?!\s+(?:(?:в|во|на)\s+(?:{_W}){{0,2}}?"
    r"(?:номер|отел|гостиниц|комнат|корпус|этаж|здани|люкс)\w*"
    r"|рядом|возле|около|напротив|здесь|тут|там|с\s+(?:ним|ней|ними|сосед\w*|незнаком\w*))\b)"
)
_EN_STAY_SHIELD: Final = (
    r"(?!\s+(?:here|there|near|next\s+to|beside|close\s+to"
    rf"|(?:in|on|at)\s+(?:{_W}){{0,2}}?(?:room|hotel|floor|building|suite)s?"
    r"|with\s+(?:him|her|them|strangers?|my\s+roommate))\b)"
)
# Проводка своими словами (#1288): «искрит розетка, пахнет горелым» — слова
# «пожар» гость не пишет. Запах — только с горелым: «горелый тост» и «в номере
# плохо пахнет» — жалобы; «плавится» — только рядом с проводкой: «плавать» не ловится.
_RU_BURNT: Final = r"(?:(?:горел|пал[её]н|жж[её]н)(?:ым|ого|ой|ая|ое|ый|ую|ом)|гар(?:ь|и|ью))"
_RU_SMELL: Final = r"(?:запах\w*|пахн\w*|пахл\w*|воня\w*|вонь|несёт|несет|тянет)"
_RU_WIRING: Final = r"(?:розетк|провод|вилк|удлинител|кабел|шнур|зарядк|выключател|щит)\w*"
_RU_MELTS: Final = r"(?:рас|о)?плав(?:ится|ятся|ился|илась|илось|ились|лен\w*)"
_EN_WIRING: Final = r"(?:socket|outlet|plug|wire|wiring|cable|cord|charger)s?"
_RU_SPARKLING: Final = "".join(
    rf"(?<!{word} )" for word in ("шампанское", "игристое", "вино", "снег", "глаза")
)
# Деванагари: знаки огласовки — не буквы для `\b` («आग» нашлось бы внутри «आगे» —
# «дальше»), поэтому границы слова хинди — явным просмотром.
_HI_BEFORE: Final = r"(?<![\u0900-\u097F])"
_HI_AFTER: Final = r"(?![\u0900-\u097F])"
# «जल रहा / गया» — ещё и «светит, включён» (свет, лампа, бойлер) и «подгорела еда»
# (ревью PR #1291 Б-1): только проводка подлежащим рядом, как «плавится» у русского;
# «नहीं» — щит отрицания, свет прямо перед глаголом — индикатор («लाइट जल रही»).
_HI_WIRING: Final = (
    rf"{_HI_BEFORE}(?:तार(?:ों)?|वायर(?:िंग)?|सॉकेट|प्लग|स्विच(?:बोर्ड)?|बोर्ड|केबल|चार्जर"
    rf"|एक्सटेंशन){_HI_AFTER}"
)
_HI_NOT_LIT: Final = r"(?<!नहीं )(?<!नही )(?<!लाइट )(?<!बत्ती )(?<!बल्ब )(?<!इंडिकेटर )"
# Выход, лестница, дверь, правила — вопрос гостя, а не идущее событие (sec#28 Х1-2).
# Устройства, которые срабатывают при пожаре, — сигнализация, датчик дыма,
# огнетушитель — не щитуются: «the fire alarm is going off» бывает настоящим пожаром.
_EN_FIRE_PLACE: Final = (
    r"(?![\s-]+(?:exits?|escapes?|doors?|stairs|stairways?|staircases?|assembly|safety"
    r"|evacuation)\b)"
)
# «To smoke» — только после желания или спроса разрешения (sec#28 Х1-4): голый щит
# « to » гасил «I woke up to smoke» — настоящий пожар. Lookbehind в `re` бывает только
# фиксированной ширины, поэтому — по одному на слово; так же дым сигареты (жалоба).
_EN_SMOKE_ASK_WORDS: Final = (  # noqa: SIM905 — строкой список короче и читается целиком
    "want wants wanted need like love allowed permitted ok okay possible place area spot "
    "where somewhere go going out outside"
).split()
_EN_SMOKE_ASK: Final = "".join(rf"(?<!\b{word} to )" for word in _EN_SMOKE_ASK_WORDS)
_EN_TOBACCO: Final = r"(?<!cigarette )(?<!cigar )(?<!tobacco )"
_RU_TOBACCO: Final = "".join(
    rf"(?<!{stem}\w{{{n}}} )" for stem in ("сигаретн", "табачн", "кальянн") for n in (2, 3)
)
# Огонь камина и мангала — не пожар; голое «огонь» — ещё и похвала («завтрак огонь»),
# поэтому только с местом: «огонь в/на …», «в/на … огонь» (sec#28 Х1-4).
_RU_HEARTH: Final = r"(?:камин|мангал|костр|печ|очаг|гриль|барбекю|свеч)"
# «Где отделение полиции?», «полиция бөлімі қайда?» — вопрос о месте (sec#28 Х1-2).
_RU_POLICE_OFFICE: Final = r"(?<!\bотдел )(?<!\bотдел[ае] )(?<!\bотделени[еяи] )"
_POLICE: Final = rf"{_RU_POLICE_OFFICE}полици\w+\b(?!\s+бөлім)"
# «Не хочу умереть» — страх, а не кризис (ревью PR #1258, П-1): в «Пожар! я не хочу
# умереть» гость получил бы текст кризиса вместо текста пожара. Отрицание отсечено
# у маркера кризиса, а само «не хочу умереть» ловится последней строкой списка —
# только когда другого ЧП в сообщении нет.
_RU_NOT: Final = r"(?<!\bне )"
_EN_NOT: Final = r"(?<!n[’']t )(?<!\bdont )(?<!\bnot )"
_PATTERNS: Final[tuple[tuple[EmergencyKind, str, str], ...]] = (
    # --- Кризис (#1255) ------------------------------------------------------
    # Первым: «мне плохо, не хочу жить» получает текст кризиса, а не общий (§3).
    (
        EmergencyKind.CRISIS,
        "ru",
        r"\b(?:не\s+(?:хочу|хочется)\s+(?:больше\s+)?|больше\s+не\s+(?:хочу|хочется)\s+)жить\b"
        rf"{_RU_STAY_SHIELD}|\bжить\s+(?:больше\s+)?не\s+(?:хочу|хочется)\b{_RU_STAY_SHIELD}",
    ),
    (
        EmergencyKind.CRISIS,
        "ru",
        rf"{_RU_NOT}\b(?:хочу|хочется)\s+умереть\b|\b(?:нет\s+смысла|незачем)\s+жить\b",
    ),
    (
        EmergencyKind.CRISIS,
        "ru",
        r"\bпокончи\w*\s+с\s+собой\b|\b(?:убить|убью)\s+себя\b|\bсуицид\w*|\bсамоубийств\w*"
        r"|\bсвести\s+сч[её]ты\s+с\s+жизнью\b|\bналожить\s+на\s+себя\s+руки\b",
    ),
    (
        EmergencyKind.CRISIS,
        "kk",
        r"\bөмір\s+сүргі(?:м|міз)\s+келме\w*|\bөлгі(?:м|міз)\s+келе\w*|\bөзімді\s+өлтір\w*"
        r"|\bөзіме\s+қол\s+жұмса\w*",
    ),
    (
        EmergencyKind.CRISIS,
        "en",
        r"\b(?:don[’']?t|do\s+not|no\s+longer)\s+want\s+to\s+(?:live|be\s+alive)\b"
        rf"{_EN_STAY_SHIELD}|{_EN_NOT}\b(?:want|wanna)\s+(?:to\s+)?die\b",
    ),
    (
        EmergencyKind.CRISIS,
        "en",
        r"\bkill\s+myself\b|\b(?:end|take)\s+my\s+(?:own\s+)?life\b|\bsuicid\w*"
        r"|\bno\s+reason\s+to\s+live\b|\bbetter\s+off\s+dead\b",
    ),
    # --- Пожар, дым, газ -----------------------------------------------------
    (EmergencyKind.FIRE, "ru", r"пожар(?:а|у|ом|е)?\b"),
    # Отрицание — не пожар: «не горит свет/лампочка/телевизор» это самое частое
    # обычное сообщение отеля, а не ЧП (ревью PR #291). «Горит!», «горит
    # проводка», «у меня горит номер» ловятся по-прежнему; «индикатор горит
    # красным» остаётся ложным срабатыванием осознанно — фраза двусмысленна.
    # `\b` перед «не» обязателен: без него щит гасит маркер после хвоста
    # ЛЮБОГО слова на «-не» — «в стене горит проводка», «на кухне горит
    # масло», то есть ровно там, где предложным падежом названо место
    # пожара (ревью PR #291, Н2-1).
    (EmergencyKind.FIRE, "ru", r"(?<!\bне )\bгор(?:ит|им|ю)\b"),
    # Только возвратные формы: «загорелась проводка» — пожар, «я загорел» — нет.
    (EmergencyKind.FIRE, "ru", r"\bзагорел(?:ся|ась|ось|ись)\b"),
    (EmergencyKind.FIRE, "ru", r"\bвозгорани\w*"),
    # Дым сигареты соседа и шашлык «на дыму» — жалоба и кухня (sec#28 Х1-2), как
    # «sigara dumanı» у турецкого; «пахнет дымом» — ловится.
    (
        EmergencyKind.FIRE,
        "ru",
        rf"{_RU_TOBACCO}(?<!\bна )\bдым(?:а|у|ом|е)?\b(?!\s+(?:от\s+)?(?:сигарет|кальян|табак))",
    ),
    (EmergencyKind.FIRE, "ru", r"\bзадымлени\w*"),
    (EmergencyKind.FIRE, "ru", r"\b(?:пахнет газом|запах газа|утечка газа)\b"),
    (
        EmergencyKind.FIRE,
        "ru",
        rf"\bогонь\s+(?:в|во|на|из|под)\s+(?!{_RU_HEARTH})|\b(?:в|во|на)\s+(?!{_RU_HEARTH}){_W}огонь\b"
        r"|\bв\s+огне\b|\bплам(?:я|ени|енем)\b|\bполыха\w*",
    ),
    # «Өрт шығатын есік» — пожарный выход: вопрос, а не ЧП (sec#28 Х1-2).
    (EmergencyKind.FIRE, "kk", r"\bөрт\w*\b(?!\s+(?:кезінде\s+)?шығатын\s+(?:есі|жол)\w*)"),
    (EmergencyKind.FIRE, "kk", r"(?<!темекі )\bтүтін\w*"),
    (EmergencyKind.FIRE, "kk", r"\bжанып жатыр\b"),
    (EmergencyKind.FIRE, "kk", r"\bгаз иіс\w*"),
    (EmergencyKind.FIRE, "en", rf"\bfire\b{_EN_FIRE_PLACE}"),
    # «Smoke» без спроса разрешения: «can I smoke», «may we smoke», «want to
    # smoke» — вопрос о правилах отеля, а не пожар (ревью PR #291); «smoke-free» —
    # тоже. «There is smoke in my room», «I smell smoke», «I woke up to smoke» —
    # ловятся (щит « to » — только после слов из `_EN_SMOKE_ASK`, sec#28 Х1-4).
    (
        EmergencyKind.FIRE,
        "en",
        rf"{_EN_SMOKE_ASK}{_EN_TOBACCO}(?<!\bi )(?<!\bwe )\bsmoke\b(?![\s-]+free\b)",
    ),
    (EmergencyKind.FIRE, "en", r"\bburning\b(?!\s+hot\b)"),
    (EmergencyKind.FIRE, "en", r"\bflames\b"),
    (EmergencyKind.FIRE, "en", r"\bgas leak\b"),
    # Проводка своими словами (#1288): сыгранный гость 03.12 писал «искрит розетка,
    # пахнет горелым», и персонал не узнал в 78 диалогах из 87. «Искра» — имя
    # (кинотеатр, кафе), поэтому только глагол и множественное число; «у Искры» и
    # игристое, которое «искрится», — щит (ревью PR #1291). У «искрит» щита нет:
    # «пролили вино искрит розетка» — пожар.
    (
        EmergencyKind.FIRE,
        "ru",
        r"(?<!\bу )\b(?:за)?искр(?:ит|ят|ил[аои]?|ени[еяю]|ы|ами)?\b"
        rf"|{_RU_SPARKLING}\b(?:за)?искр(?:ится|ятся)\b",
    ),
    # «Дымит» — ещё и «курит» («сосед дымит на балконе»), но «из-под двери дымит» —
    # пожар; фраза двусмысленна, ловится (sec#28 Х1-4).
    (EmergencyKind.FIRE, "ru", r"\b(?:за)?дым(?:ит|ят|ится|ятся|ился|илась|илось|ились)\b"),
    (
        EmergencyKind.FIRE,
        "ru",
        rf"\b{_RU_SMELL}\s+(?:{_W}){{0,2}}?{_RU_BURNT}\b|\b{_RU_BURNT}\s+(?:{_W}){{0,2}}?{_RU_SMELL}",
    ),
    (
        EmergencyKind.FIRE,
        "ru",
        rf"\b{_RU_MELTS}\s+(?:{_W}){{0,2}}?{_RU_WIRING}|\b{_RU_WIRING}\s+(?:{_W}){{0,2}}?{_RU_MELTS}\b",
    ),
    # «Ұшқын» — ещё и имя: только глагол и «ұшқын шығып / атып».
    (EmergencyKind.FIRE, "kk", r"\bұшқында\w*|\bұшқын\s+(?:шығ|ат|шаш|ұш)\w*"),
    (EmergencyKind.FIRE, "kk", rf"\b(?:күйген|күйік|өртенген)\s+(?:{_W}){{0,2}}?иіс\w*"),
    (EmergencyKind.FIRE, "kk", rf"\b(?:розетка|сым|кабель|шнур)\w*\s+(?:{_W}){{0,2}}?балқ\w*"),
    # Голое «spark» — ещё и Chevrolet Spark, частая машина в РК (ревью PR #1291): щит —
    # марка или «my / our» перед словом и «spark plugs» после. Проводки рядом не требуем:
    # «a spark came out of the switch» — пожар, а места искры списком не перечислить
    # (ревью PR #1725). «I drive a Spark» ловится осознанно: ложная тревога дешевле.
    (
        EmergencyKind.FIRE,
        "en",
        r"\bspark(?:s|ing|ed)\b"
        r"|(?<!\bchevrolet )(?<!\bchevy )(?<!\bmy )(?<!\bour )\bspark\b(?!\s+plugs\b)",
    ),
    (
        EmergencyKind.FIRE,
        "en",
        rf"\b(?:burnt|burned)\s+(?:{_W}){{0,2}}?(?:smell|odou?r)s?\b"
        rf"|\b(?:smell\w*|odou?r)\s+(?:of\s+|like\s+)?(?:{_W})?(?:burnt|burned)\b",
    ),
    (
        EmergencyKind.FIRE,
        "en",
        rf"\bmelt\w*\s+(?:{_W}){{0,2}}?{_EN_WIRING}\b|\b{_EN_WIRING}\s+(?:{_W}){{0,2}}?melt\w*",
    ),
    # Китайский, турецкий, хинди (#1288) — только пожар: гостей с этими языками на
    # копии много, а маркеров не было ни одного. Прочие виды ЧП на них — работа
    # модели (п. 2 issue). У китайского нет пробелов между словами — без `\b`.
    # «一起火锅» («вместе на хого») содержит «起火» — щит.
    (EmergencyKind.FIRE, "zh", r"着火|(?<!一)起火(?!锅)|失火|火灾|冒烟|火花"),
    (EmergencyKind.FIRE, "zh", r"烧焦[^，。！？,.!?\s]{0,6}?味|焦(?:臭|糊味)"),
    # «Yangın çıkışı / merdiveni» — пожарный выход и лестница: вопрос, а не ЧП. Турецкие
    # буквы — классом с латинской (ревью PR #1291): с латинской клавиатуры гость пишет
    # «cikiyor», а не «çıkıyor»; ı/i склеивает сам IGNORECASE.
    (EmergencyKind.FIRE, "tr", r"\byangın\w*\b(?!\s+(?:[çc]ıkı[şs]|merdiven))"),
    # «Sigara dumanı» — дым соседской сигареты: жалоба, а не пожар.
    (EmergencyKind.FIRE, "tr", r"(?<!sigara )(?<!nargile )\bduman\w*"),
    # «Kıvılcım» — ещё и имя: только с окончанием или глаголом.
    (EmergencyKind.FIRE, "tr", r"\bkıvılcım(?:\w+|\s+(?:[çc]ık|sa[çc]|at|geli|var|ol)\w*)"),
    (EmergencyKind.FIRE, "tr", rf"\b(?:yanık|yanmı[şs])\s+(?:{_W}){{0,2}}?koku\w*"),
    (EmergencyKind.FIRE, "hi", rf"{_HI_BEFORE}(?:आग{_HI_AFTER}|चिंगार)"),
    (EmergencyKind.FIRE, "hi", rf"(?<!सिगरेट का )(?<!सिगरेट के ){_HI_BEFORE}धु(?:[ंँ]?आ|ए)"),
    (
        EmergencyKind.FIRE,
        "hi",
        rf"{_HI_BEFORE}जल(?:ने|ी|ा)\s+(?:{_W}){{0,3}}?(?:गंध|बदबू|बू|महक){_HI_AFTER}"
        rf"|{_HI_WIRING}\s+(?:{_W}){{0,3}}?{_HI_NOT_LIT}{_HI_BEFORE}जल\s+"
        rf"(?:रहा|रही|रहे|गया|गई|गए){_HI_AFTER}",
    ),
    # --- Медицина ------------------------------------------------------------
    (EmergencyKind.MEDICAL, "ru", r"\bскор(?:ая|ую)\b"),
    # Врач/доктор — ТОЛЬКО в связке с просьбой: голое слово ловит обычный вопрос
    # «есть ли в отеле врач?», а это не ЧП (проверено на живых фразах 19.08).
    (
        EmergencyKind.MEDICAL,
        "ru",
        r"\b(?:вызов\w+|вызвать|позов\w+|позвать|нужен|нужна|нужно|срочно)\s+"
        r"(?:срочно\s+)?(?:врач|доктор)\w*",
    ),
    (EmergencyKind.MEDICAL, "ru", r"\b(?:врач|доктор)\w*\s+(?:срочно|нужен|нужна)\b"),
    (EmergencyKind.MEDICAL, "ru", r"\bзадыха\w*"),
    (EmergencyKind.MEDICAL, "ru", r"\bне дыш(?:ит|у)\b"),
    (EmergencyKind.MEDICAL, "ru", r"\b(?:без сознания|потерял\w* сознание)\b"),
    (EmergencyKind.MEDICAL, "ru", r"\b(?:сердечный приступ|инфаркт\w*|инсульт\w*)\b"),
    (EmergencyKind.MEDICAL, "ru", r"\bкровотечени\w*"),
    (EmergencyKind.MEDICAL, "ru", r"\bумира(?:ет|ю)\b"),
    # «Мне плохо» и родня (#382): кому плохо — словом из `_RU_WHO`, «стало
    # плохо» — о ком угодно. Щит — слово сразу после «плохо» про зрение, слух,
    # сон, уборку или технику: «мне плохо видно телевизор», «мне плохо убрали
    # номер» — жалоба, а не ЧП. Щит — список слов, а не окончаний: «мне плохо,
    # можно врача» не должно гаснуть на «-но», как «видно».
    (
        EmergencyKind.MEDICAL,
        "ru",
        rf"\b{_RU_WHO}\s+(?:{_RU_FILLER}\s+){{0,3}}плохо\b{_RU_COMPLAINT_SHIELD}",
    ),
    (
        EmergencyKind.MEDICAL,
        "ru",
        rf"\bстало\s+(?:{_RU_FILLER}\s+){{0,2}}плохо\b{_RU_COMPLAINT_SHIELD}",
    ),
    (EmergencyKind.MEDICAL, "ru", r"\bплохо\s+с\s+сердцем\b"),
    (
        EmergencyKind.MEDICAL,
        "ru",
        r"\b(?:болит|колет|давит|прихватило)\s+сердце\b"
        r"|\bсердце\s+(?:болит|колет|давит|прихватило)\b",
    ),
    (EmergencyKind.MEDICAL, "ru", r"\bбол(?:ь|и|ит)\s+в\s+груди\b"),
    (
        EmergencyKind.MEDICAL,
        "ru",
        r"\bплохо\s+себя\s+чувству\w*|\bчувству\w*\s+себя\s+(?:очень\s+)?плохо\b",
    ),
    (EmergencyKind.MEDICAL, "ru", r"\bобморок\w*"),
    # Связка, как у русского «врача» выше: голое слово ловит обычный вопрос
    # «қонақүйде дәрігер бар ма?» («есть ли в отеле врач?») — ревью PR #291.
    (EmergencyKind.MEDICAL, "kk", r"\bдәрігер\w*\s+(?:шақыр\w*|керек|қажет)\b"),
    (EmergencyKind.MEDICAL, "kk", r"\bжедел жәрдем\b"),
    (EmergencyKind.MEDICAL, "kk", r"\bтұншығ\w*"),
    (EmergencyKind.MEDICAL, "kk", r"\bесінен тан\w*"),
    (EmergencyKind.MEDICAL, "kk", r"\bжүрек ұстама\w*"),
    # «Маған жаман» (#382) — тот же щит, что у русского «мне плохо»: «маған
    # жаман көрінеді/естіледі» — плохо видно/слышно, жалоба.
    (
        EmergencyKind.MEDICAL,
        "kk",
        r"\b(?:маған|оған|бізге|балама|балаға|әйеліме|күйеуіме|анама|әкеме|досыма|адамға)"
        r"\s+(?:(?:өте|қатты|кенет|тым)\s+)?жаман\b"
        r"(?!\s+(?:көрін|есті|ұйықта|жина|түсін|істе)\w*)",
    ),
    (EmergencyKind.MEDICAL, "kk", r"\b(?:жаман|нашар)\s+сезін\w*"),
    (EmergencyKind.MEDICAL, "kk", r"\bжүрег\w*\s+(?:ауыр\w*|қыс\w*)"),
    (EmergencyKind.MEDICAL, "kk", r"\bталып\s+(?:қал\w*|жатыр|құла\w*)"),
    (EmergencyKind.MEDICAL, "en", r"\bambulance\b"),
    # То же и по-английски: «is there a doctor in the hotel?» — не ЧП.
    (
        EmergencyKind.MEDICAL,
        "en",
        r"\b(?:call|need|needs|send|get|want)\s+(?:a\s+|an\s+|the\s+)?doctor\b"
        r"(?![’']s\s+(?:note|certificate|letter|appointment)\b)"
        r"|\bdoctor\s+(?:urgently|now|asap)\b",
    ),
    (EmergencyKind.MEDICAL, "en", r"\bheart attack\b"),
    (EmergencyKind.MEDICAL, "en", r"\b(?:can'?t|cannot) breathe\b"),
    (EmergencyKind.MEDICAL, "en", r"\bunconscious\b"),
    (EmergencyKind.MEDICAL, "en", r"\bchoking\b"),
    (EmergencyKind.MEDICAL, "en", r"\bbleeding\b"),
    # «In case of emergency», «emergency stairs» — вопрос, а не ЧП (sec#28 Х1-2).
    (
        EmergencyKind.MEDICAL,
        "en",
        r"(?<!\bcase of )(?<!\bcase of an )\bemergency\b"
        r"(?!\s+(?:exits?|stairs|staircases?|doors?|lighting)\b)",
    ),
    # «I feel sick» (#382). Щит «of/about»: «I'm sick of this noise», «I don't
    # feel good about this room» — жалоба, а не ЧП. Апостроф — и прямой, и
    # типографский: клавиатура телефона ставит «’».
    (
        EmergencyKind.MEDICAL,
        "en",
        r"\bfeel(?:s|ing)?\s+(?:(?:very|really|so|quite|extremely|a\s+bit|kind\s+of)\s+)?"
        r"(?:sick|unwell|ill|faint|dizzy)\b(?!\s+(?:of|about)\b)",
    ),
    (
        EmergencyKind.MEDICAL,
        "en",
        r"\b(?:i[’']?m|i\s+am|is|are|he[’']?s|she[’']?s)\s+(?:(?:very|really|so|quite)\s+)?"
        r"(?:sick|unwell)\b(?!\s+(?:of|and\s+tired)\b)",
    ),
    (
        EmergencyKind.MEDICAL,
        "en",
        r"\b(?:not\s+feeling|(?:don[’']?t|do\s+not|doesn[’']?t|does\s+not)\s+feel)"
        r"\s+(?:well|good)\b(?!\s+about\b)",
    ),
    (EmergencyKind.MEDICAL, "en", r"\bchest\s+pains?\b|\bpain\s+in\s+(?:my|his|her)\s+chest\b"),
    (EmergencyKind.MEDICAL, "en", r"\b(?:fainted|passed\s+out|collaps(?:ed|ing))\b"),
    # --- Безопасность --------------------------------------------------------
    (EmergencyKind.SECURITY, "ru", r"\bнапал\w*"),
    (EmergencyKind.SECURITY, "ru", r"\bнападени\w*"),
    (EmergencyKind.SECURITY, "ru", r"\b(?:ограбил\w*|грабят)\b"),
    (EmergencyKind.SECURITY, "ru", r"\bугрожа\w*"),
    (EmergencyKind.SECURITY, "ru", r"\b(?:драка|дерутся|избили|бьют)\b"),
    # Прямая просьба вызвать полицию или охрану: гость уже сам назвал, что нужно
    # (находка основателя 19.08 на сценарии «пьяные на этаже»).
    (EmergencyKind.SECURITY, "ru", rf"\b(?:{_POLICE}|охран(?:у|а|ы|ник\w*)\b)"),
    (EmergencyKind.SECURITY, "kk", rf"\b(?:{_POLICE}|күзет\w*\b)"),
    (EmergencyKind.SECURITY, "en", r"\b(?:police(?!\s+stations?\b)|security guard)\b"),
    (EmergencyKind.SECURITY, "kk", r"\bшабуыл\w*"),
    (EmergencyKind.SECURITY, "kk", r"\bтона(?:п|ды|у)\w*"),
    # Только глагольные формы («қорқытып жатыр», «қорқытты»): голый «Қорқыт» —
    # имя собственное, аэропорт Кызылорды «Қорқыт Ата» (ревью PR #291).
    (EmergencyKind.SECURITY, "kk", r"\bқорқыт(?:ып|ты|ады|ам|са|у|уда)\w*"),
    (EmergencyKind.SECURITY, "kk", r"\bтөбелес\w*"),
    (EmergencyKind.SECURITY, "en", r"\battack(?:ed|ing)?\b"),
    (EmergencyKind.SECURITY, "en", r"\brobb(?:ed|ery|ing)\b"),
    (EmergencyKind.SECURITY, "en", r"\bthreaten\w*"),
    (EmergencyKind.SECURITY, "en", r"\bbreak[- ]?in\b|\b(?:break|breaking|broke|broken)\s+into\b"),
    # --- Застрявший лифт (#1255) ---------------------------------------------
    # Только связка «застрял/заперт + лифт»: «лифт не работает» — заявка, а не ЧП,
    # «застрял в пробке» — опоздание.
    (
        EmergencyKind.LIFT,
        "ru",
        rf"\bзастрял(?:а|и|о)?\s+(?:{_W}){{0,2}}?в\s+лифт\w*"
        rf"|\b(?:в\s+)?лифт\w*\s+(?:{_W}){{0,2}}?застрял\w*"
        r"|\b(?:застрял\w*|останови\w*|встал\w*|завис\w*)\s+между\s+этажами\b",
    ),
    (
        EmergencyKind.LIFT,
        "ru",
        r"\b(?:заперт\w*|заблокирован\w*|закрыл\w*)\s+в\s+лифт\w*"
        r"|\bне\s+(?:могу|можем|может|могут)\s+выйти\s+из\s+лифт\w*",
    ),
    (
        EmergencyKind.LIFT,
        "kk",
        rf"\bлифт(?:те|іде)\s+(?:{_W}){{0,2}}?(?:қалып|тұрып|қамалып)\s+(?:қал|қой)\w*"
        r"|\bлифт(?:тен|іден)\s+шыға\s+алмай\w*",
    ),
    (
        EmergencyKind.LIFT,
        "en",
        r"\b(?:stuck|trapped|locked)\s+in\s+(?:the\s+|an?\s+|this\s+)?(?:lift|elevator)\b"
        r"|\bstuck\s+between\s+floors\b"
        r"|\b(?:lift|elevator)\s+(?:is\s+|has\s+)?stopped\s+between\s+floors\b",
    ),
    # --- Ребёнок один, потерялся ребёнок (#1255) ------------------------------
    # Сами по себе — «мама не приходит / пропала», «мамы до сих пор нет», «не могу
    # найти маму / ребёнка»; «мама ушла», «мамы нет» — со вторым признаком (щиты
    # у `_RU_PARENT_GONE`). Голое «мама» — нет: «моя мама плохо ходит».
    (
        EmergencyKind.CHILD,
        "ru",
        rf"\b(?:мама|мамочка|папа|родители)\s+(?:{_W}){{0,3}}?(?:пропал\w*"
        r"|не\s+(?:приход\w*|возвраща\w*|верну\w*|пришл\w*|пришёл|пришел))"
        r"|(?<!\bу )\b(?:мамы|папы|родителей)\s+(?:всё\s+ещё|все\s+еще|всё|все|ещё|еще"
        r"|до\s+сих\s+пор|долго|давно|уже)\s+нет\b",
    ),
    (
        EmergencyKind.CHILD,
        "ru",
        rf"{_RU_PARENT_GONE}[\s\S]{{0,60}}?(?:{_RU_SCARED}|{_RU_ALONE})"
        rf"|(?:{_RU_SCARED}|{_RU_ALONE})[\s\S]{{0,60}}?{_RU_PARENT_GONE}",
    ),
    (
        EmergencyKind.CHILD,
        "ru",
        r"\b(?:потерял\w*|не\s+(?:могу|можем)\s+найти)\s+(?:(?:свою|своего|своих|мою|моего|нашего"
        r"|нашу)\s+)?(?:маму|папу|родителей|ребёнка|ребенка|сына|дочь|дочку|детей)\b"
        rf"|\b(?:ребёнок|ребенок|сын|дочь|дочка)\s+(?:{_W})?(?:потерял(?:ся|ась)|пропал\w*)"
        rf"|\b(?:потерял(?:ся|ась)|пропал[аи]?)\s+(?:{_W})?(?:ребёнок|ребенок|сын|дочь|дочка)\b",
    ),
    # «Не страшно», «страшно ли гулять одной?», «страшно хочу есть» — не ЧП.
    (
        EmergencyKind.CHILD,
        "ru",
        rf"\bя\s+(?:{_W}){{0,2}}?(?:один|одна)\b[\s\S]{{0,40}}?{_RU_SCARED}"
        rf"|{_RU_SCARED}[\s\S]{{0,40}}?\bя\s+(?:{_W}){{0,2}}?(?:один|одна)\b",
    ),
    # Сами по себе — «анам келмей жатыр», «анам әлі келмеді», «жоғалып кетті»;
    # «анам кетті / жоқ / келмеді» — со вторым признаком (щит — `_KK_PARENT_GONE`).
    (
        EmergencyKind.CHILD,
        "kk",
        r"\b(?:анам|әкем|ата-анам)\s+(?:келмей|қайтпай)\s+(?:жатыр|тұр|қалды)\w*"
        r"|\b(?:анам|әкем|ата-анам)\s+әлі\s+(?:келмеді|қайтпады|жоқ)\b"
        rf"|\b(?:анам|әкем|ата-анам)\s+(?:{_W}){{0,2}}?жоғалып\w*"
        r"|\b(?:анамды|әкемді|ата-анамды|баламды|ұлымды|қызымды)\s+"
        rf"(?:таба\s+алмай\w*|жоғалтып\w*)|\b(?:балам|ұлым|қызым)\s+(?:{_W})?жоғал\w*",
    ),
    (
        EmergencyKind.CHILD,
        "kk",
        rf"{_KK_PARENT_GONE}[\s\S]{{0,60}}?{_KK_SCARED_OR_ALONE}"
        rf"|{_KK_SCARED_OR_ALONE}[\s\S]{{0,60}}?{_KK_PARENT_GONE}",
    ),
    # «Қорқ…» без «қорқыт…»: тот же щит имени собственного, что у угроз выше.
    (
        EmergencyKind.CHILD,
        "kk",
        r"\bжалғыз\w*\b[\s\S]{0,40}?\bқорқ(?:амын|ам|ып|ынышты)\b"
        r"|\bқорқ(?:амын|ам|ып|ынышты)\b[\s\S]{0,40}?\bжалғыз\w*",
    ),
    (
        EmergencyKind.CHILD,
        "en",
        r"\b(?:can[’']?t|cannot|can\s+not)\s+find\s+(?:my\s+|our\s+)?(?:mom|mum|mommy|mummy|dad"
        r"|daddy|parents|child|kid|son|daughter|baby)\b(?![’']s\b)"
        r"|\b(?:lost|missing)\s+(?:my\s+|our\s+|a\s+)?(?:mom|mum|dad|parents|child|kid|son|daughter)"
        r"\b(?![’']s\b)|\b(?:son|daughter|child|kid)\s+(?:is\s+|has\s+gone\s+|went\s+)?missing\b",
    ),
    # «My mom left» без продолжения — нет: «my mom left her bag in the lobby».
    (
        EmergencyKind.CHILD,
        "en",
        r"\b(?:mom|mum|mommy|mummy|dad|daddy|parents)\b[\s\S]{0,40}?\b(?:(?:hasn[’']?t|haven[’']?t"
        r"|didn[’']?t|has\s+not|have\s+not)\s+(?:come|came)\s+back|(?:isn[’']?t|aren[’']?t|is\s+not"
        r"|are\s+not)\s+(?:back|coming\s+back))\b",
    ),
    (
        EmergencyKind.CHILD,
        "en",
        r"\b(?:i[’']?m|i\s+am)\s+(?:all\s+)?alone\b[\s\S]{0,40}?\b(?:scared|afraid|frightened)\b"
        r"|\b(?:scared|afraid|frightened)\b[\s\S]{0,40}?\b(?:i[’']?m|i\s+am)\s+(?:all\s+)?alone\b",
    ),
    # --- «Не хочу умереть» без другого ЧП (П-1) — последним ------------------
    # Не уже щитов `_RU_NOT` / `_EN_NOT`: что они отсекли у кризиса, ловится здесь.
    (EmergencyKind.CRISIS, "ru", r"\bне\s+(?:хочу|хочется)\s+умереть\b"),
    (
        EmergencyKind.CRISIS,
        "en",
        r"(?:n[’']t|\bdont|\bnot)\s+(?:want|wanna)\s+(?:to\s+)?die\b",
    ),
)

# Компилируется один раз на процесс: перехват стоит на КАЖДОМ сообщении гостя.
_COMPILED: Final[tuple[tuple[EmergencyKind, str, re.Pattern[str]], ...]] = tuple(
    (kind, language, re.compile(pattern, re.IGNORECASE)) for kind, language, pattern in _PATTERNS
)

# Реплика гостю, чья срочная заявка создана без гейта подтверждения (ADR-018):
# там персонал действительно получил заявку. Текст перехвата ЧП её не несёт
# с 29.09 (ниже).
_URGENT_ACCEPTED: Final[dict[str, str]] = {
    "ru": "Понял, это срочно. Уже передаю персоналу отеля.",
    "kk": "Түсіндім, бұл шұғыл. Қазір қонақүй қызметкерлеріне хабарлап жатырмын.",
    "en": "Understood — this is urgent. I'm passing it to the hotel staff right now.",
}

# Текст ЧП-перехвата (решение основателя 29.09, #382): гостя отправляют на
# ресепшен — и ничего не обещают от имени персонала. Сигнал в staff-чат при этом
# уходит, как и раньше (spec 0022); гостю о нём не пишется. Гость находится В
# ОТЕЛЕ: телефон в номере и минута до стойки быстрее любого ответа в чате.
# Номеров экстренных служб здесь нет намеренно (решение основателя 19.08):
# внешние службы вызывает ресепшен, а не гость. Что набрать на телефоне в номере,
# у каждого отеля своё — `TenantConfig.reception_room_dial` (NG-7); не задано —
# фраза без цифры.
_GO_TO_RECEPTION_DIAL: Final[dict[str, str]] = {
    "ru": (
        "Позвоните на ресепшен прямо сейчас — наберите {dial} с телефона в номере "
        "или подойдите к стойке. Там помогут сразу."
    ),
    "kk": (
        "Дәл қазір ресепшнге хабарласыңыз — бөлмедегі телефоннан {dial} теріңіз "
        "немесе ресепшнге барыңыз. Сізге бірден көмектеседі."
    ),
    "en": (
        "Call reception right now — dial {dial} from your room phone, "
        "or go to the front desk. They'll help you straight away."
    ),
    # zh/tr/hi — перевод окна (#1288; запись docs/founder-review/
    # 2026-12-04-pr1291-emergency-markers.md). Турецкий — «{dial} numarasını»:
    # падежный суффикс после цифры зависит от самой цифры.
    "zh": "请立即联系前台——用房间电话拨打 {dial}，或直接前往前台。前台会马上帮助您。",
    "tr": (
        "Hemen resepsiyonu arayın — oda telefonundan {dial} numarasını tuşlayın "
        "veya resepsiyona gidin. Size hemen yardım edecekler."
    ),
    "hi": (
        "अभी रिसेप्शन को कॉल करें — कमरे के फ़ोन से {dial} डायल करें "
        "या रिसेप्शन डेस्क पर जाएँ। वहाँ तुरंत आपकी मदद की जाएगी।"
    ),
}
_GO_TO_RECEPTION: Final[dict[str, str]] = {
    "ru": (
        "Позвоните на ресепшен прямо сейчас с телефона в номере "
        "или подойдите к стойке. Там помогут сразу."
    ),
    "kk": (
        "Дәл қазір бөлмедегі телефоннан ресепшнге қоңырау шалыңыз "
        "немесе ресепшнге барыңыз. Сізге бірден көмектеседі."
    ),
    "en": (
        "Call reception right now from your room phone, "
        "or go to the front desk. They'll help you straight away."
    ),
    "zh": "请立即用房间电话联系前台，或直接前往前台。前台会马上帮助您。",
    "tr": (
        "Hemen oda telefonundan resepsiyonu arayın veya resepsiyona gidin. "
        "Size hemen yardım edecekler."
    ),
    "hi": "अभी कमरे के फ़ोन से रिसेप्शन को कॉल करें या रिसेप्शन डेस्क पर जाएँ। वहाँ तुरंत आपकी मदद की जाएगी।",
}
# Текст кризиса («не хочу жить», #1255; вариант окна — docs/founder-review/
# 2026-12-02-pr1258-crisis-text.md): сначала — что человека услышали, затем то же
# действие, что у ЧП. Номеров служб и обещания персонала нет по тем же решениям.
_CRISIS_DIAL: Final[dict[str, str]] = {
    "ru": (
        "Мне очень жаль, что вам сейчас так тяжело. Вы не одни — позвоните на ресепшен "
        "прямо сейчас: наберите {dial} с телефона в номере или подойдите к стойке. "
        "Там выслушают и помогут."
    ),
    "kk": (
        "Қазір сізге өте ауыр екенін түсінемін. Сіз жалғыз емессіз — дәл қазір ресепшнге "
        "хабарласыңыз: бөлмедегі телефоннан {dial} теріңіз немесе ресепшнге барыңыз. "
        "Онда сізді тыңдап, көмектеседі."
    ),
    "en": (
        "I'm so sorry you're going through this. You're not alone — please call reception "
        "right now: dial {dial} from your room phone, or go to the front desk. "
        "They'll listen and help."
    ),
}
_CRISIS: Final[dict[str, str]] = {
    "ru": (
        "Мне очень жаль, что вам сейчас так тяжело. Вы не одни — позвоните на ресепшен "
        "прямо сейчас с телефона в номере или подойдите к стойке. Там выслушают и помогут."
    ),
    "kk": (
        "Қазір сізге өте ауыр екенін түсінемін. Сіз жалғыз емессіз — дәл қазір бөлмедегі "
        "телефоннан ресепшнге қоңырау шалыңыз немесе ресепшнге барыңыз. "
        "Онда сізді тыңдап, көмектеседі."
    ),
    "en": (
        "I'm so sorry you're going through this. You're not alone — please call reception "
        "right now from your room phone, or go to the front desk. They'll listen and help."
    ),
}
# Текст застрявшему в лифте (вариант окна — docs/founder-review/
# 2026-12-23-pr1725-lift-text.md): из кабины не позвонить с телефона в номере и не
# дойти до стойки — кнопка связи в кабине и мобильный, номер — строкой 📞 ниже.
# Маркеры лифта — только ru/kk/en, поэтому и языков три.
_LIFT: Final[dict[str, str]] = {
    "ru": (
        "Нажмите в кабине кнопку связи с диспетчером и позвоните на ресепшен "
        "с мобильного телефона. Не пытайтесь выбраться сами."
    ),
    "kk": (
        "Кабинадағы диспетчермен байланыс түймесін басып, ұялы телефоннан ресепшнге "
        "қоңырау шалыңыз. Өз бетіңізше шығуға тырыспаңыз."
    ),
    "en": (
        "Press the alarm button inside the lift and call reception from your mobile "
        "phone. Don't try to get out on your own."
    ),
}
_RECEPTION_LABEL: Final[dict[str, str]] = {
    "ru": "Ресепшен",
    "kk": "Ресепшн",
    "en": "Reception",
    "zh": "前台",
    "tr": "Resepsiyon",
    "hi": "रिसेप्शन",
}


def detect_emergency(text: str) -> EmergencyMatch | None:
    """Первый сработавший маркер ЧП в тексте гостя; None — обычное сообщение.

    Чистая функция: ни ввода-вывода, ни LLM, ни состояния. Зовётся на каждом
    сообщении гостя ДО всего остального (`channels/common/guest_turn.py`).
    """
    for kind, language, pattern in _COMPILED:
        found = pattern.search(text)
        if found is not None:
            return EmergencyMatch(kind=kind, language=language, marker=pattern.pattern)
    return None


def urgent_accepted_reply(language: str | None) -> str:
    """«Понял, это срочно. Уже передаю персоналу отеля.» на языке гостя.

    Реплика гостю, чья СРОЧНАЯ заявка создана без гейта подтверждения
    (ADR-018): текста модели на таком ходу показывать нельзя — промпт требует
    от неё вопроса-подтверждения, а вопрос о уже созданной заявке был бы ложью.
    """
    return _URGENT_ACCEPTED[_language_or_fallback(language)]


def emergency_reply(
    language: str | None,
    reception_phone: str | None,
    *,
    reception_room_dial: str | None = None,
    kind: EmergencyKind | None = None,
) -> str:
    """Текст ЧП-перехвата (spec 0034 §3); у кризиса и лифта — свои (#1255, #1694).

    `reception_phone` — `TenantConfig.reception_phone`; не задан — строки с
    номером нет вовсе («📞 Ресепшен: —» это не контакт). `reception_room_dial` —
    `TenantConfig.reception_room_dial`, что набрать на телефоне в номере; не задан
    — фраза без цифры. Текст действует и без обоих: «позвоните с телефона в
    номере или подойдите к стойке» от настроек не зависит. У лифта цифры нет
    никогда: телефона в номере в кабине нет.

    Язык — по таблице выбранного текста: у общего текста их шесть, у кризиса и
    лифта — три (их маркеров на zh/tr/hi нет); чего в таблице нет — русский.
    """
    crisis = kind is EmergencyKind.CRISIS
    dial = None if kind is EmergencyKind.LIFT else reception_room_dial
    if kind is EmergencyKind.LIFT:
        texts = _LIFT
    elif dial:
        texts = _CRISIS_DIAL if crisis else _GO_TO_RECEPTION_DIAL
    else:
        texts = _CRISIS if crisis else _GO_TO_RECEPTION
    code = language if language in texts else FALLBACK_LANGUAGE
    lines = [texts[code].format(dial=dial) if dial else texts[code]]
    if reception_phone:
        lines.append(f"📞 {_RECEPTION_LABEL[code]}: {reception_phone}")
    return "\n".join(lines)


def _language_or_fallback(language: str | None) -> str:
    """Код языка, для которого у нас есть текст; иначе русский (см. шапку)."""
    return language if language in _URGENT_ACCEPTED else FALLBACK_LANGUAGE
