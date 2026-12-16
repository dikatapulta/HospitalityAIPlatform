"""Справочник отеля — факты «тема → ответ гостю» (spec 0036 §3, §4, GLOSSARY).

Поле `TenantConfig.hotel_facts`; отдельный файл, а не ещё один класс в схеме
конфига: та за границей R-3 (#340). Снаружи всё это берут из `config.py` — он
реэкспортирует.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date, datetime
from typing import Final
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator

from hospitality.shared.db import utc_now

# Пределы справочника отеля (spec 0036 §3). Живут в СХЕМЕ, а не на странице
# кабинета: конфиг правит и `psql`, и онбординг, а предел, живущий в форме,
# защищает только форму. Числа — не вкус, а бюджет промпта (§4): справочник
# уходит в системный промпт КАЖДОГО хода, и 3000 знаков ≈ 1500 токенов ≈
# $0,0045 за ход, то есть почти удвоение цены хода до включения кэша (#138).
MAX_HOTEL_FACTS: Final = 30
MAX_HOTEL_FACT_TOPIC_LENGTH: Final = 40
MAX_HOTEL_FACT_ANSWER_LENGTH: Final = 300
MAX_HOTEL_FACTS_TOTAL_CHARS: Final = 3000

# Разрыв строки в теме или ответе факта (#341) — всё, чем режет текст
# `str.splitlines`: модель видит перенос не только в `\n` и `\r`, но и в U+2028.
# Одно определение на схему (схлопывает) и страницу кабинета (отказывает, §8.1).
HOTEL_FACT_LINE_BREAK: Final = re.compile(r"[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]+")


class HotelFact(BaseModel):
    """Факт об отеле — одна строка справочника (spec 0036 §3, GLOSSARY).

    НЕ `KnowledgeBase`: то — версионируемые документы для RAG, это — одна
    строка ответа, написанная самим отелем и уходящая в промпт как есть (§4).
    Идентичность факта — его `topic` (уникальность — `ensure_valid_hotel_facts`
    ниже); отдельного `id` нет намеренно: конфиг обязан читаться глазами того,
    кто открыл строку в `psql`.

    `valid_until` — только у временных фактов («бассейн закрыт до 15.08»).
    Дата в ПРОШЛОМ здесь не отвергается, и это не упущение: просроченный факт
    остаётся в конфиге (молча стирать написанное отелем нельзя), а схема,
    отвергающая прошлое, перестала бы пропускать такой конфиг — бот отеля
    замолчал бы с ERR-PLATFORM-006 на следующий день после срока. Опечатку в
    годе ловит страница кабинета в момент сохранения (§7, §8.1).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    topic: str = Field(min_length=1, max_length=MAX_HOTEL_FACT_TOPIC_LENGTH)
    answer: str = Field(min_length=1, max_length=MAX_HOTEL_FACT_ANSWER_LENGTH)
    valid_until: date | None = None

    @field_validator("topic", "answer")
    @classmethod
    def _one_line(cls, value: str) -> str:
        # Факт — ровно одна строка блока «Hotel facts» (§4, #341): вторая строка
        # ответа встала бы в промпт самостоятельным текстом — `- …` модель читает
        # как ещё один факт, `# …` как заголовок системного промпта. Схлопывается,
        # а не отвергается, по той же причине, что и дата в прошлом выше: форма
        # кабинета до #341 переносы принимала, и отказ схемы сделал бы такой конфиг
        # нечитаемым (ERR-PLATFORM-006) — бот отеля замолчал бы целиком. Менеджеру
        # перенос отказывает страница своей надписью (§8.1). Пробел не удлиняет
        # текст: пределы знаков, уже пройденные фактом, замена не нарушит.
        return HOTEL_FACT_LINE_BREAK.sub(" ", value)

    @field_validator("topic")
    @classmethod
    def _topic_must_be_a_heading(cls, value: str) -> str:
        # Пробельная тема прошла бы `min_length`, но идентичностью факта быть не
        # может: два таких факта неразличимы ни в справочнике, ни в промпте.
        if not value.strip():
            raise ValueError("empty hotel fact topic")
        # «/» — не про URL (тема едет телом запроса, §7), а про жанр: тема —
        # заголовок в одно-два слова, «Обмен валюты / банкомат» пишется как
        # «Обмен валюты и банкомат».
        if "/" in value:
            raise ValueError(f"hotel fact topic must not contain '/': {value!r}")
        return value

    @field_validator("answer")
    @classmethod
    def _answer_must_not_be_blank(cls, value: str) -> str:
        # «Ответа у темы нет» выражают отсутствием факта, а не пустой строкой:
        # иначе в промпте появится тема с пустым ответом, и модель прочтёт её
        # как «про это в отеле ничего нет» (канон полей конфига, см. чаты служб).
        if not value.strip():
            raise ValueError("empty hotel fact answer")
        return value


def hotel_facts_total_chars(facts: Sequence[HotelFact]) -> int:
    """Занятый бюджет справочника в знаках (spec 0036 §3, §8.1).

    Единственное место арифметики (P-12): тем же числом меряет предел схема
    ниже и показывает счётчик на странице кабинета («Занято 1 240 из 3 000
    знаков»). Считаются тема и ответ — ровно то, что уходит в промпт строкой.
    """
    return sum(len(fact.topic) + len(fact.answer) for fact in facts)


def ensure_valid_hotel_facts(facts: list[HotelFact]) -> list[HotelFact]:
    """Пределы справочника целиком: число фактов, сумма знаков, дубль темы.

    Последняя линия обороны для путей мимо страницы кабинета (`psql`,
    онбординг): страница проверяет то же раньше и своими надписями (§8.1).
    """
    if len(facts) > MAX_HOTEL_FACTS:
        raise ValueError(f"hotel facts limit is {MAX_HOTEL_FACTS}, got {len(facts)}")
    seen: set[str] = set()
    for fact in facts:
        # Идентичность факта — тема без учёта регистра и крайних пробелов
        # (§3): «Wi-Fi» и «wi-fi » — одна тема, и второй такой факт молча
        # спорил бы с первым в промпте.
        key = fact.topic.strip().casefold()
        if key in seen:
            raise ValueError(f"duplicate hotel fact topic: {fact.topic!r}")
        seen.add(key)
    total_chars = hotel_facts_total_chars(facts)
    if total_chars > MAX_HOTEL_FACTS_TOTAL_CHARS:
        raise ValueError(
            f"hotel facts budget is {MAX_HOTEL_FACTS_TOTAL_CHARS} characters, got {total_chars}"
        )
    return facts


def active_hotel_facts(
    facts: Sequence[HotelFact], tzinfo: ZoneInfo, *, now: datetime | None = None
) -> tuple[HotelFact, ...]:
    """Факты, которые сегодня видит гость (spec 0036 §4) — в порядке хранения.

    Единственное место правила «просрочен» (P-12); снаружи его зовут методом
    `TenantConfig.active_hotel_facts`: по нему AI-слой собирает блок промпта, а
    страница кабинета отделяет живые факты от помеченных «срок истёк — гости
    этого не видят».

    Просрочен = `valid_until` строго раньше сегодняшней даты ПО ПОЯСУ ОТЕЛЯ
    (§9 FOUNDATION), то есть последний день включительно: факт «до 15.08»
    работает весь день 15 августа. Пояс не косметика: в Алматы день
    наступает на пять часов раньше UTC, и по UTC факт умирал бы посреди
    дня. `now` подставляют тесты; бизнес-код зовёт без него.
    """
    today = (now or utc_now()).astimezone(tzinfo).date()
    return tuple(fact for fact in facts if fact.valid_until is None or fact.valid_until >= today)
