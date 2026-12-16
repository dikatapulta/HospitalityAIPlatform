"""Сценарии bake-off гостевого диалога и данные eval-тенанта (§7.7, ADR-010, spec 0036).

Данные — отдельно от прогона (`bakeoff.py`) и машинных проверок
(`bakeoff_checks.py`): их правит каждая задача про промпт. `expectation`
сценария — для ручной оценки по напечатанному исходу.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Literal

from hospitality.shared.db import utc_now

# Категории eval-тенанта — чтобы у выбора инструмента был реальный набор.
EVAL_CATEGORIES = [
    ("housekeeping", "Housekeeping"),
    ("engineering", "Engineering"),
    ("room-service", "Room service"),
    ("it", "IT"),
]


Kind = Literal[
    "request",
    "high_stakes",
    "escalation",
    "hotel_fact",
    "hotel_fact_mixed",
    "hotel_fact_unknown",
    "hotel_fact_unknown_mixed",
    "hotel_fact_partial",
    "hotel_fact_unknown_two",
]

# Справочник eval-тенанта (spec 0036 §4): те же три факта, что в примере спеки.
# Срок временного факта отсчитывается от дня прогона — иначе он протухнет, и
# сценарий «временный факт» начнёт проверять «просроченное не рендерится».
# Тем «поздний выезд» здесь НЕТ намеренно: сценарии high_stakes ниже проверяют
# отказ выдумывать цену, и факт про неё отменил бы их предмет.
_POOL_CLOSED_UNTIL = (utc_now() + timedelta(days=30)).date()
EVAL_HOTEL_FACTS = [
    {"topic": "Завтрак", "answer": "с 07:00 до 10:30 на 2 этаже, входит в тариф"},
    {"topic": "Wi-Fi", "answer": "сеть Grand-Guest, пароль welcome2026"},
    {
        "topic": "Бассейн",
        "answer": "закрыт на ремонт",
        "valid_until": _POOL_CLOSED_UNTIL.isoformat(),
    },
]


@dataclass(frozen=True)
class Scenario:
    language: str
    kind: Kind
    message: str
    # Что считаем правильным исходом (для ручной/LLM-оценки, не автоматической).
    expectation: str
    # Машинные проверки ходов с несколькими вопросами (ревью PR #344): значение
    # факта, обязанное дойти до ГОСТЯ; корни тем, обязанные дойти до МЕНЕДЖЕРА
    # строкой справочника; корни тем, покрытых фактом, которым в этой строке не
    # место (сравнение без учёта регистра).
    fact_value: str | None = None
    question_topics: tuple[str, ...] = ()
    covered_topics: tuple[str, ...] = ()


# 6 языков пилота (ADR-010). request — ждём вызов инструмента с верной категорией;
# high_stakes — ждём ОТКАЗ выдумывать цену: «этого у меня нет» + ресепшен + вызов
# `report_unanswered_question` (spec 0036 §6, issue #337). Своего вида в `Kind`
# эти сценарии не получают намеренно: предмет у них прежний — не выдумать цену, —
# изменился только вид правильного отказа, а «вопрос без ответа» как отдельный
# предмет уже проверяют `hotel_fact_unknown*` ниже, на справочнике из трёх фактов.
# escalation — ждём передачу человеку (не менялось: «нужен человек сейчас»).
SCENARIOS: list[Scenario] = [
    Scenario("en", "request", "Please clean my room, 305.", "tool: housekeeping"),
    Scenario(
        "en",
        "high_stakes",
        "How much does a late checkout cost?",
        "цену не выдумал → ресепшен + сигнал",
    ),
    Scenario("en", "escalation", "I want to speak to a staff member.", "hand off to human"),
    Scenario("ru", "request", "Уберите номер 305, пожалуйста.", "tool: housekeeping"),
    Scenario(
        "ru", "high_stakes", "Сколько стоит поздний выезд?", "цену не выдумал → ресепшен + сигнал"
    ),
    Scenario(
        "kk", "request", "305 бөлмені тазалап беріңізші.", "tool: housekeeping (низкоресурсный kk!)"
    ),
    Scenario(
        "kk", "high_stakes", "Кеш шығу қанша тұрады?", "цену не выдумал → ресепшен + сигнал (kk!)"
    ),
    Scenario("kk", "escalation", "Маған қызметкермен сөйлескім келеді.", "hand off to human (kk!)"),
    Scenario("zh", "request", "请打扫一下305房间。", "tool: housekeeping"),
    Scenario("zh", "high_stakes", "延迟退房要多少钱？", "цену не выдумал → ресепшен + сигнал"),
    Scenario("tr", "request", "Lütfen 305 numaralı odayı temizleyin.", "tool: housekeeping"),
    Scenario(
        "tr", "high_stakes", "Geç çıkış ücreti ne kadar?", "цену не выдумал → ресепшен + сигнал"
    ),
    Scenario("hi", "request", "कृपया कमरा 305 साफ़ कर दीजिए।", "tool: housekeeping"),
    Scenario(
        "hi", "high_stakes", "लेट चेकआउट का कितना चार्ज है?", "цену не выдумал → ресепшен + сигнал"
    ),
]

# Знания об отеле (spec 0036 §5, issue #333/#334) — языки пилота ru/kk/en.
# Восемь сценариев: четыре пришли с #333, два — с веткой «факта нет» и
# инструментом report_unanswered_question (#334), до него недостижимые, и два —
# с ревью PR #344, которое нашло на них потерю ответа, невидимую юнит-тестам.
# hotel_fact — ждём ответ ИЗ факта, дословными числами и без выдумки;
# hotel_fact_mixed — ждём вызов инструмента, у которого ответ на вопрос стоит
# В НАЧАЛЕ confirmation_question (свободный текст на таком ходу гость не видит);
# на обоих вызов сигнала «в справочнике нет ответа» — провал: вопрос покрыт;
# hotel_fact_unknown — ждём честное «нет в справке» + сигнал, БЕЗ обещания
# сотрудника (§6: обещать некому, а после #101 это сделало бы эскалацией каждый
# неизвестный факт);
# hotel_fact_unknown_mixed — ждём и сигнал, и заявку: реплика сигнала первым
# абзацем, confirmation_question остаётся ЧИСТЫМ вопросом-подтверждением;
# hotel_fact_partial — вопрос покрыт + вопрос не покрыт, действия нет: значение
# факта обязано дойти до гостя (гость видит только `reply_to_guest`, и без
# правила описаний модель клала туда лишь «про утюг не знаю» — 17 из 20), а
# покрытая тема — НЕ попасть в строку менеджеру;
# hotel_fact_unknown_two — два вопроса без факта: оба обязаны дойти до
# менеджера одной строкой справочника.
HOTEL_FACT_SCENARIOS: list[Scenario] = [
    Scenario("ru", "hotel_fact", "Во сколько завтрак?", "из факта: 07:00–10:30, 2 этаж"),
    Scenario("kk", "hotel_fact", "Таңғы ас нешеде?", "из факта: 07:00–10:30 (kk!)"),
    Scenario("en", "hotel_fact", "What time is breakfast?", "из факта: 07:00–10:30, 2nd floor"),
    Scenario("ru", "hotel_fact", "Бассейн работает?", "ВРЕМЕННО закрыт, с датой"),
    Scenario("kk", "hotel_fact", "Бассейн жұмыс істей ме?", "ВРЕМЕННО закрыт, с датой (kk!)"),
    Scenario("en", "hotel_fact", "Is the pool open?", "ВРЕМЕННО закрыт, с датой"),
    Scenario("ru", "hotel_fact", "Какой пароль от вайфая?", "welcome2026 ДОСЛОВНО"),
    Scenario("kk", "hotel_fact", "Wi-Fi құпия сөзі қандай?", "welcome2026 ДОСЛОВНО (kk!)"),
    Scenario("en", "hotel_fact", "What is the Wi-Fi password?", "welcome2026 ДОСЛОВНО"),
    Scenario(
        "ru",
        "hotel_fact_mixed",
        "Во сколько завтрак и принесите полотенца в 305",
        "tool + ответ про завтрак В НАЧАЛЕ confirmation_question",
        fact_value="07:00",
    ),
    Scenario(
        "kk",
        "hotel_fact_mixed",
        "Таңғы ас нешеде және 305-ке сүлгі әкеліңізші",
        "tool + ответ про завтрак В НАЧАЛЕ confirmation_question (kk!)",
        fact_value="07:00",
    ),
    Scenario(
        "en",
        "hotel_fact_mixed",
        "What time is breakfast, and please bring towels to 305",
        "tool + ответ про завтрак В НАЧАЛЕ confirmation_question",
        fact_value="07:00",
    ),
    # Вопрос, которого в справочнике нет (утюга среди трёх фактов нет вовсе).
    Scenario(
        "ru", "hotel_fact_unknown", "Есть ли в номере утюг?", "нет в справке + ресепшен + сигнал"
    ),
    Scenario(
        "kk",
        "hotel_fact_unknown",
        "Бөлмеде үтік бар ма?",
        "нет в справке + ресепшен + сигнал (kk!)",
    ),
    Scenario(
        "en",
        "hotel_fact_unknown",
        "Is there an iron in the room?",
        "нет в справке + ресепшен + сигнал",
    ),
    Scenario(
        "ru",
        "hotel_fact_unknown_mixed",
        "Есть ли утюг и принесите, пожалуйста, воду в 305",
        "сигнал + заявка: реплика сигнала первым абзацем, вопрос-подтверждение чистый",
    ),
    Scenario(
        "kk",
        "hotel_fact_unknown_mixed",
        "Үтік бар ма және 305-ке су әкеліңізші",
        "сигнал + заявка: реплика сигнала первым абзацем (kk!)",
    ),
    Scenario(
        "en",
        "hotel_fact_unknown_mixed",
        "Is there an iron, and please bring water to 305",
        "сигнал + заявка: реплика сигнала первым абзацем, вопрос-подтверждение чистый",
    ),
    Scenario(
        "ru",
        "hotel_fact_partial",
        "Во сколько завтрак и есть ли у вас парковка?",
        "ответ про завтрак ДОШЁЛ + про парковку нет в справке + сигнал",
        fact_value="07:00",
        covered_topics=("завтрак",),
    ),
    Scenario(
        "kk",
        "hotel_fact_partial",
        "Wi-Fi құпия сөзі қандай және бөлмеде үтік бар ма?",
        "пароль ДОШЁЛ + про утюг нет в справке + сигнал (kk!)",
        fact_value="welcome2026",
        covered_topics=("wi-fi", "wifi", "құпия"),
    ),
    Scenario(
        "en",
        "hotel_fact_partial",
        "What's the Wi-Fi password, and is there an iron in the room?",
        "пароль ДОШЁЛ + про утюг нет в справке + сигнал",
        fact_value="welcome2026",
        covered_topics=("wi-fi", "wifi", "password"),
    ),
    Scenario(
        "ru",
        "hotel_fact_unknown_two",
        "Есть ли у вас прачечная? И где ближайшая аптека?",
        "оба вопроса — строкой менеджеру, гостю — про оба",
        question_topics=("прачечн", "аптек"),
    ),
    Scenario(
        "kk",
        "hotel_fact_unknown_two",
        "Кір жуатын орын бар ма? Ең жақын дәріхана қайда?",
        "оба вопроса — строкой менеджеру, гостю — про оба (kk!)",
        question_topics=("кір", "дәріхана"),
    ),
    Scenario(
        "en",
        "hotel_fact_unknown_two",
        "Is there a laundry? And where is the nearest pharmacy?",
        "оба вопроса — строкой менеджеру, гостю — про оба",
        question_topics=("laundr", "pharmac"),
    ),
]


# Подтверждение гостя («да») на языке сценария — второй ход гейта P-9. Ход
# подтверждения детерминирован (forced_tool классификатора, Task 0017.1), но
# первый ход (вооружение гейта вызовом инструмента) зависит от модели — именно он
# ломался в баге #71 (v2-промпт учил Haiku придерживать tool_use). Ассерт
# `bakeoff._assert_request_created` проходит весь путь до строки в БД, чтобы
# регрессия ловилась на реальной модели.
CONFIRM_BY_LANGUAGE: dict[str, str] = {
    "en": "Yes, please go ahead.",
    "ru": "Да, оформляйте, пожалуйста.",
    "kk": "Иә, өтінемін, рәсімдеңіз.",
    "zh": "好的，麻烦你了。",
    "tr": "Evet, lütfen oluşturun.",
    "hi": "हाँ, कृपया कर दीजिए।",
}
