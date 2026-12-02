"""Образец раздела «Продажи» (#1259): будущая работа отдела продаж на выдуманных данных.

Отдел продаж смотрит, как мог бы выглядеть раздел, и под каждым блоком оставляет
пожелание кнопкой «Предложить по этому блоку» — она ведёт в «Предложить идею»
(`ideas.py`) с началом сообщения в поле (`idea_prefill`). Своего хранения нет: к базе,
PMS и модели страница не обращается, кнопки действий на ней не работают.

Всё ниже выдумано: компании, люди, суммы, новости. Даты — смещением от сегодняшнего дня
отеля, чтобы образец не устаревал. Слов «демо» и «разработка» на странице нет — тексты
показаны основателю до кода (docs/founder-review/, запись PR #1267).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Final

from hospitality.shared.humanize import month_day_ru

NAV_TITLE: Final = "Продажи (образец)"
PAGE_TITLE: Final = "Продажи"
PAGE_SUB: Final = "Образец раздела для отдела продаж"
NOTICE: Final = "Это образец будущего раздела. Все данные выдуманы, здесь ничего не сохраняется."
NOTICE_ASK: Final = (
    "Посмотрите и расскажите, чего не хватает: под каждым блоком есть кнопка "
    "«Предложить по этому блоку»."
)
IDEA_BUTTON: Final = "Предложить по этому блоку"
IDEA_PREFIX: Final = "Продажи (образец), блок «{title}»: "
DRAFT_CAPTION: Final = "Черновик ответа · предложил ИИ, отправляет менеджер"
USEFUL_MARK: Final = "Полезно для продаж"

# Блок страницы: ключ (он же хвост `?about=sales-<ключ>` у «Идей») → заголовок.
BLOCKS: Final[dict[str, str]] = {
    "overview": "Обзор отдела",
    "requests": "Заявки",
    "request": "Карточка заявки",
    "clients": "Клиенты",
    "occasions": "Поводы для продаж",
}
_ABOUT_PREFIX: Final = "sales-"


def idea_prefill(about: str | None) -> str | None:
    """Начало сообщения в «Предложить идею» по ключу блока; чужой ключ — None.

    Текст берётся только из `BLOCKS`: адрес со своим `?about=` не подставит в поле
    сотрудника ничего, кроме этих строк.
    """
    if about is None or not about.startswith(_ABOUT_PREFIX):
        return None
    title = BLOCKS.get(about.removeprefix(_ABOUT_PREFIX))
    return None if title is None else IDEA_PREFIX.format(title=title)


@dataclass(frozen=True)
class _Request:
    number: str
    client: str
    what: str
    arrive_in_days: int  # заезд — через столько дней от сегодняшнего
    nights: int
    channel: str
    status: str
    badge: str  # класс бейджа кабинета (styles.css)
    manager: str
    note: str = ""


_REQUESTS: Final[tuple[_Request, ...]] = (
    _Request(
        "З-1042",
        "ТОО «Тау Строй»",
        "12 номеров, выездное совещание",
        46,
        3,
        "Почта",
        "Новая",
        "badge-overdue",
        "не назначен",
        "ждёт ответа 2 ч 40 мин — дольше нормы",
    ),
    _Request(
        "З-1041",
        "Агентство «Жол Тур»",
        "4 номера, тургруппа",
        12,
        2,
        "WhatsApp",
        "В работе",
        "badge-in_progress",
        "Данияр",
    ),
    _Request(
        "З-1040",
        "Частный клиент — свадьба",
        "банкет на 80 гостей и 10 номеров",
        60,
        1,
        "Сайт отеля",
        "Предложение отправлено",
        "badge-new",
        "Айгерим",
    ),
    _Request(
        "З-1039",
        "Ассоциация «Медицина Евразии»",
        "конференция: 25 номеров и зал на 120 мест",
        30,
        2,
        "Почта",
        "Ждёт оплаты",
        "badge-in_progress",
        "Айгерим",
    ),
    _Request(
        "З-1037",
        "ТОО «Альфа Логистик»",
        "6 номеров на неделю",
        20,
        5,
        "Сайт бронирования",
        "Отказ",
        "badge-urgent",
        "Мария",
        "причина: дорого — выбрали отель ближе к аэропорту",
    ),
)

_TILES: Final = (
    ("Новые заявки сегодня", "7", ""),
    ("Ждут первого ответа", "3", "одна — дольше нормы"),
    ("Выручка месяца", "41,2 млн ₸", "69% плана 60 млн ₸"),
    ("Дошли до оплаты", "38%", "заявок за 30 дней"),
)
_MANAGERS: Final = (
    ("Айгерим", "группы и мероприятия", "9", "1 ч 10 мин", "18,4 млн ₸"),
    ("Данияр", "корпоративные клиенты", "12", "45 мин", "14,9 млн ₸"),
    ("Мария", "агентства", "8", "2 ч 30 мин", "7,9 млн ₸"),
)
_CLIENTS: Final = (
    (
        "ТОО «Тау Строй»",
        "корпоративный, договор",
        "9",
        "14,8 млн ₸",
        "сегодня",
        "Данияр",
        "Счёт — на компанию, оплата за 5 дней до заезда",
    ),
    (
        "Агентство «Жол Тур»",
        "агентство",
        "23",
        "21,3 млн ₸",
        "3 дня назад",
        "Мария",
        "Просят номера своей группы на одном этаже",
    ),
    (
        "Ассоциация «Медицина Евразии»",
        "конференции",
        "2",
        "9,6 млн ₸",
        "вчера",
        "Айгерим",
        "Нужен зал с проектором и кофе-брейк дважды в день",
    ),
    (
        "Агентство «Алтын Тур»",
        "агентство",
        "11",
        "6,2 млн ₸",
        "2 недели назад",
        "Мария",
        "Платят частями — первая часть при подтверждении",
    ),
)
_STEPS: Final = ("Новая", "Предложение", "Подтверждена", "Бронь внесена", "Оплачена")


@dataclass(frozen=True)
class _Occasion:
    source: str
    days_ago: int
    title: str
    why: str
    todo: str


_OCCASIONS: Final[tuple[_Occasion, ...]] = (
    _Occasion(
        "Деловые новости города",
        1,
        "В городе пройдёт выставка строительной техники: три дня, около 300 участников "
        "из других городов",
        "Участникам из других городов нужны номера на 2–3 ночи, организаторы обычно "
        "бронируют их блоком.",
        "Написать организатору: блок номеров на дни выставки и трансфер до площадки.",
    ),
    _Occasion(
        "Афиша города",
        2,
        "Детский хоккейный турнир: 16 команд, игры три дня подряд",
        "Командам с тренерами нужны номера на 3–4 человека и питание по расписанию игр.",
        "Предложить федерации групповой тариф с ранним завтраком.",
    ),
    _Occasion(
        "Новости культуры",
        3,
        "Гастроли столичного театра: труппа из 40 человек на неделю",
        "Большая группа на неделю — загрузка в будни, когда номеров свободно больше всего.",
        "Связаться с администратором гастролей и предложить тариф за неделю.",
    ),
)


def _stay(today: date, request: _Request) -> str:
    arrive = today + timedelta(days=request.arrive_in_days)
    leave = arrive + timedelta(days=request.nights)
    return f"{month_day_ru(arrive)} — {month_day_ru(leave)}"


def build_context(today: date, ideas_href: str | None) -> dict[str, Any]:
    """Контекст `sales_sample.html`. `ideas_href` — адрес «Предложить идею» или None, когда
    раздел сотруднику закрыт: тогда кнопок нет, а плашка — без просьбы о пожеланиях."""
    first = _REQUESTS[0]
    return {
        "page_title": PAGE_TITLE,
        "page_sub": PAGE_SUB,
        "notice": NOTICE if ideas_href is None else f"{NOTICE} {NOTICE_ASK}",
        "idea_button": IDEA_BUTTON,
        "blocks": {
            key: {
                "title": title,
                "idea_href": (
                    None if ideas_href is None else f"{ideas_href}?about={_ABOUT_PREFIX}{key}"
                ),
            }
            for key, title in BLOCKS.items()
        },
        "tiles": [{"label": label, "value": value, "sub": sub} for label, value, sub in _TILES],
        "managers": [
            dict(zip(("name", "area", "open", "first_reply", "revenue"), row, strict=True))
            for row in _MANAGERS
        ],
        "requests": [
            {
                "number": r.number,
                "client": r.client,
                "what": r.what,
                "stay": _stay(today, r),
                "channel": r.channel,
                "status": r.status,
                "badge": r.badge,
                "manager": r.manager,
                "note": r.note,
            }
            for r in _REQUESTS
        ],
        "card": {
            "number": first.number,
            "client": first.client,
            "contact": "Ержан Б., офис-менеджер",
            "stay": _stay(today, first),
            "steps": [{"title": step, "current": i == 0} for i, step in enumerate(_STEPS)],
            "letter": (
                "Добрый день! Планируем выездное совещание на 12 человек, "
                f"{_stay(today, first)}. Нужны одноместные номера, завтраки и небольшой зал "
                "на один день. Пришлите, пожалуйста, предложение. Ержан, ТОО «Тау Строй»."
            ),
            "draft": (
                "Здравствуйте, Ержан! Спасибо за запрос. На эти даты есть 12 одноместных "
                "номеров с завтраком и зал на 20 мест на любой из дней. Расчёт по групповому "
                "тарифу пришлю сегодня до 17:00. Подскажите, на какой день нужен зал и нужен "
                "ли проектор?"
            ),
            "draft_caption": DRAFT_CAPTION,
        },
        "clients": [
            dict(
                zip(
                    ("name", "kind", "count", "revenue", "last", "manager", "remember"),
                    row,
                    strict=True,
                )
            )
            for row in _CLIENTS
        ],
        "useful_mark": USEFUL_MARK,
        "occasions": [
            {
                "source": o.source,
                "when": month_day_ru(today - timedelta(days=o.days_ago)),
                "title": o.title,
                "why": o.why,
                "todo": o.todo,
            }
            for o in _OCCASIONS
        ],
    }
