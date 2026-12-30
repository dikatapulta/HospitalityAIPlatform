"""Блоки системного промпта консьержа (spec 0025, spec 0027 §3.2, spec 0036 §4–§5).

Что дописывается к файлу промпта `orchestrator.PROMPT_NAME` и при каком
условии: справочник отеля, режим «только консультации», подтверждённая
комната, открытые заявки диалога и правило языка последней строкой. Функции
принимают готовые данные хода и отдают текст; пустая строка — блока нет.

ПОРЯДОК склейки живёт не здесь, а в `orchestrator._handle_new_request`: он
измерен (spec 0036 §8.2) и держит границу кэша (#138), а стерегут его тесты
`test_facts_block_precedes_the_blocks_of_this_turn` и
`test_language_reminder_closes_the_prompt_and_only_with_facts`. LLM не зовёт.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from hospitality.ai.prompts import load_prompt
from hospitality.ai.tools.base import ActiveRequest
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import HotelFact
from hospitality.shared.config import get_settings

# Раздел «Complaints» системного промпта; версия — в имени файла (§7.5).
COMPLAINTS_PROMPT_NAME: Final = "concierge_complaints_v1"


def hotel_facts_block(facts: Sequence[HotelFact]) -> str:
    """Блок «справочник отеля» к системному промпту (spec 0036 §4).

    Динамический контекст по канону `active_requests_block`, но, в отличие от
    него, стабильный: место блока — до блоков хода (сборка запроса —
    `orchestrator._handle_new_request`).
    Как и канон, принимает уже готовые данные: правило «просрочен» живёт в
    `active_hotel_facts` (владелец правила и границы по поясу), и зовётся оно
    РОВНО ОДИН раз за ход — там же, в `_handle_new_request`, где считается
    лог; два вызова были бы двумя разными ответами на границе суток.
    Порядок строк — порядок хранения (его расставил отель). Фактов нет или все
    просрочены — блока нет вовсе, как у пустого списка заявок: промпт v5 велит
    не выдумывать факты, если блока не было.

    Хвост про язык — сверх текста спеки §4, и вот почему. Справочник написан на
    языке отеля, и он перетягивает язык ОТВЕТА: правило «отвечай на языке
    гостя» стоит первой строкой файла промпта с v2, но три килобайта чужого
    языка после него перевешивают. Замер 07.09.2026 (Sonnet 5, четыре
    англоязычных сценария evals): без оговорок гость-англичанин получал ответ
    по-русски в 3 случаях из 4; с абстрактным хвостом («translate the wording
    into the guest's language») — 2–3 из 4, то есть правило не удерживало.
    Держит РАБОЧИЙ ПРИМЕР: с ним 10.09.2026 три простых сценария из трёх ушли
    гостю по-английски на трёх прогонах подряд. Пример показывает переход
    «факт → ответ», а не повторяет запрет, и его языки зашиты жёстко — учить
    надо переходу, и справочник отеля тут ни при чём.

    Ход с вызовом инструмента этим не лечился: там текст гостю живёт в
    `confirmation_question`, а описание самого аргумента было написано
    по-русски — утечка воспроизводилась и при полностью отключённом блоке
    фактов; с issue #342 описания по-английски. Второй рубеж — блок
    `guest_language_reminder` ниже.
    """
    if not facts:
        return ""
    lines = [
        "",
        "",
        "# Hotel facts",
        "",
        "Written by this hotel's own staff. This is your only source of truth about",
        "the hotel itself.",
        "",
    ]
    for fact in facts:
        # Пометка временного факта — по-английски и машинно однообразно: её
        # читает модель, и правило промпта v5 опознаёт ровно эту форму.
        temporary = "" if fact.valid_until is None else f" (temporary, until {fact.valid_until})"
        lines.append(f"- {fact.topic}{temporary}: {fact.answer}")
    lines += [
        "",
        "The lines above are written in the hotel's own language. That language says",
        "nothing about the guest, and answering in it because a fact is written in it",
        "is a mistake. Work out the language of the guest's last message, then write",
        "the whole answer in that language, keeping the values (numbers, times,",
        "prices, codes, passwords, network and place names) exactly as written above.",
        "",
        # Рабочий пример, а не ещё одна формулировка правила: абстрактный запрет
        # («translate the wording») модель на этом ходу измеримо не удерживал,
        # показанное преобразование — удержало. Языки примера жёстко зашиты и
        # не зависят от языка справочника: он учит ПЕРЕХОДУ, а не языку.
        'Example: from "Завтрак: с 07:00 до 10:30 на 2 этаже" an English guest must be',
        'told "Breakfast is from 07:00 to 10:30 on the 2nd floor", a Kazakh guest',
        '"Таңғы ас 2-қабатта 07:00–10:30", a Russian guest the Russian sentence.',
        "",
        # Валюта — тем же приёмом, правило плюс пример (#1287): гостю на хинди
        # Sonnet 5 подписывал сумму в тенге знаком рупии — «₹3,000 (3 000 ₸)»,
        # 3 из 24 ценовых ответов (проба полного справочника 03.12, PR #1282);
        # на пяти других языках 0 из 120. Рупия в разы дороже тенге: первой гость
        # видит завышенную цену. Факт примера — не из справочника той пробы.
        "A price keeps the currency it is written in, in every language: ₸ (tenge)",
        "stays ₸. Never convert a price, and never put another currency's sign (₹, $, €)",
        "on its number, not even with the original amount in brackets after it.",
        'Example: from "Прокат велосипеда: 2 500 ₸ в час" a Hindi guest must be told',
        '"साइकिल का किराया 2 500 ₸ प्रति घंटा है", never "₹2,500 (2 500 ₸)".',
    ]
    return "\n".join(lines)


def complaints_block(offered: bool) -> str:
    """Правила жалоб (spec 0119 §5) — только вместе с инструментом `register_complaint`.

    Отдельным файлом промпта, а не версией консьержа: у отеля без жалоб промпт остаётся байт в
    байт прежним, и модель не зовёт инструмент, которого ей не выдали. Стабилен у тенанта —
    место до блоков хода, в кэшируемом начале (`orchestrator._handle_new_request`).
    """
    return f"\n\n{load_prompt(COMPLAINTS_PROMPT_NAME)}" if offered else ""


def guest_language_reminder(facts_block: str) -> str:
    """Правило языка ПОСЛЕДНЕЙ строкой системного промпта (spec 0036 §5).

    Второй рубеж той же утечки, что описана в `hotel_facts_block`, и держат
    его позиция И формулировка — измерены обе. Позиция: оговорка внутри блока
    фактов измеримо вернула на язык гостя простые ответы, но не ход, где
    реплика гостю живёт в аргументе инструмента (`confirmation_question` модель
    пишет в конце, дальше всего от правила), поэтому напоминание стоит после
    блоков хода — ближе к реплике гостя, чем что-либо ещё в промпте.
    Формулировка решает, удержит ли правило вообще, — замер ниже.

    ЗАМЕРЕН 10.09.2026, и первая редакция блока замера не выдержала: с ней
    гость-англичанин получал ответ по-русски в 2–3 сценариях из 4 (три прогона
    по четыре сценария на Sonnet 5). Нынешняя редакция называет ошибку прямо
    («самая частая ошибка этого хода») и требует определить язык ДО первого
    слова — с ней остаётся 0–1 из 4, и оставшийся провал всегда один и тот же:
    смешанный ход, где текст гостю живёт в аргументе инструмента (issue #342,
    дефект старше этого PR — воспроизведён без блока фактов вовсе).

    Появляется ТОЛЬКО вместе с блоком фактов: у отеля с пустым справочником
    системный промпт обязан остаться байт в байт прежним (DoD issue #333), да и
    утекать там нечему. Цена — ≈170 токенов за ход (`messages.count_tokens`,
    Sonnet 5), и они за отметкой `cache_control` (#138): блок статический, но
    стоит после блоков хода, поэтому кэш их не удешевит никогда. Хвост правила
    языка в блоке фактов — ещё ≈220, уже в кэшируемом префиксе; всё правило
    языка — ≈390 за ход (числа и разбор — spec 0036 §8.2).

    Блок кончается рабочим примером смешанного хода своего режима: с заявками —
    ответ из факта плюс вопрос-подтверждение в `confirmation_question` (#342),
    в режиме «только консультации» — отказом от просьбы. Во втором режиме
    сигнал `report_unanswered_question` остаётся единственным инструментом
    хода, и ход «во сколько завтрак и принесите
    полотенца» уходил англичанину по-русски 6 из 6 — и с сигналом, и с
    инструментом-пустышкой на его месте, а без инструментов 1 из 6 (замер
    26.09.2026, Sonnet 5): дело в самом одиноком инструменте, а не в его тексте.
    Пример того же устройства в конце промпта дал 0 из 6, та же мысль
    абстрактной фразой — 5 из 6, пример внутри `consultation_only_block`
    (дальше от реплики) — 1 из 6. В том замере пример повторял сценарий evals
    слово в слово, поэтому содержание здесь другое и со сценариями не
    пересекается: иначе замер проверял бы пример на самом себе.
    """
    if not facts_block:
        return ""
    reminder = (
        "\n\n# Before you reply\n\n"
        "The guest's LAST message is the only thing that sets the language of your "
        "answer. Before writing a single word, decide what language it is in, and "
        "write every word the guest will read in that language — your reply and "
        "every tool argument (`confirmation_question` above all). The hotel facts "
        "above are reference data, not an example of how to speak: answering in "
        "their language when the guest wrote in another is the single most common "
        "mistake on this turn. Copy values from a fact exactly as written (numbers, "
        "times, prices, codes, passwords, network and place names); translate "
        "everything around them."
    )
    if get_settings().enable_service_requests:
        # Тот же приём для режима заявок (#342): описания инструмента по-английски
        # и связка с `guest_language` смешанный ход не удержали — «во сколько
        # завтрак и принесите полотенца» ушёл англичанину целиком по-русски 3 из 3
        # (прогон PR #1001, 11.11.2026; на main 1 из 3). Пример — того же
        # устройства, что замеренный ниже, и тоже не сценарий evals. Без кода
        # языка в примере он не удержал: все русские вопросы англичанину шли
        # с `guest_language='ru'` (второй прогон 11.11), поэтому пример
        # называет и код — первое поле схемы инструмента.
        return reminder + (
            "\n\nOn a turn where a fact answers the guest's question and you also "
            "draft a request, this holds for `guest_language` and the whole "
            '`confirmation_question`: an English guest who writes "When is checkout, '
            'and could you bring an extra pillow to 214?" gets guest_language "en" and '
            "the question entirely in English — what the facts say about checkout, "
            'then "Shall I ask housekeeping to bring an extra pillow to room 214?" A '
            'Kazakh guest gets "kk" and the same question in Kazakh.'
        )
    return reminder + (
        "\n\nIn consultation mode this holds on a turn where you turn a request down, "
        'too: an English guest who writes "When is checkout, and could you bring me '
        'an extra pillow?" gets the whole reply in English — what the facts say about '
        "checkout, then \"I can't place that request myself, but the reception desk "
        'will arrange it." A Kazakh guest gets the same reply in Kazakh.'
    )


def consultation_only_block() -> str:
    """Блок «заявки выключены» к системному промпту (`ENABLE_SERVICE_REQUESTS`).

    Парный к гейту в `tools.registry.build_tool_specs`: там инструмент
    `create_service_request` не попадает в запрос к провайдеру, здесь снимается
    раздел `# Service requests` файла промпта. Одного гейта мало — файл промпта
    велит модели ОБЯЗАТЕЛЬНО звать инструмент на просьбу гостя, и без этого
    блока модель на том же ходу пообещала бы заявку словами («оформить заявку
    на уборку?»), не вызвав ничего: ровно то обещание действия, которого
    система не совершит.

    Флаг — свойство инсталляции, поэтому блок статический и стоит в
    кэшируемом префиксе, до блоков хода (#138).

    Отмену блок не трогает: `cancel_service_request` флагом не выключен, и
    заявку, созданную до выключения, гость по-прежнему вправе отменить.

    Второй абзац — пара тому же флагу у `escalate_to_staff` (spec 0040): без
    инструмента позвать сотрудника нечем, а промпт v6 местами велит предложить
    человека. Предложение, на которое гость ответит «да», — снова обещание без
    эффекта (#101), поэтому в этом режиме гостя ведут на ресепшен.
    """
    if get_settings().enable_service_requests:
        return ""
    return (
        "\n\n# Service requests are switched off\n\n"
        "This hotel currently runs you in consultation mode: you answer questions "
        "and nothing else. You have NO tool for creating service requests, and the "
        "`# Service requests` section above does not apply — ignore it entirely.\n\n"
        "Never offer, propose or promise to create, draft or submit a request, and "
        "never say that you are passing something to a department. When the guest "
        "asks for something to be done for them or in their room (cleaning, towels, "
        "a breakage, room service), say plainly and briefly, in their language, that "
        "you cannot place the request yourself and that the reception desk will "
        "arrange it — then answer whatever else they asked.\n\n"
        "You have NO way to call a staff member either: the `# Calling a staff "
        "member` section above does not apply. Never say that a staff member, a "
        "colleague or the reception will come, call, check or get back to the guest. "
        "Wherever the instructions above say to offer or bring in a staff member, "
        "point the guest to the reception desk instead."
    )


def verified_room_block(verified_room_number: str | None) -> str:
    """Блок «подтверждённая комната гостя» к системному промпту (spec 0027 §3.2).

    Динамический контекст, как снапшот заявок (spec 0025), — не новая версия
    файла промпта. Комната пришла из привязки канала (Stay), а не со слов
    гостя: модель не переспрашивает номер, а названную в тексте другую комнату
    всё равно перезапишет инструмент (`ToolTurnContext.verified_room_number`).

    Спор о комнате (#1285) — абзац только в режиме заявок: гость, настаивающий на
    другой комнате, на «оформить в N?» не ответит чистым «да», и классификатор гейта
    вправе не принять «да, оформляй 412» за согласие на N — прогон 03.12 давал
    четыре одинаковых вопроса подряд и ни одной заявки. Там же (#1325) — гостю
    называется только эта комната: гость, назвавший в первой реплике другую,
    читал в ответе свою, а заявка уходила в комнату кода. В режиме консультаций
    оформлять нечего, и блок там прежний, байт в байт.
    """
    if verified_room_number is None:
        return ""
    block = (
        "\n\n# Guest's verified room\n\n"
        f"The guest is verified to be staying in room {verified_room_number} "
        "(confirmed by their check-in access code, not by what they typed). "
        "Do not ask the guest for their room number. Service requests are "
        "always created for this room, even if the guest names another one."
    )
    if not get_settings().enable_service_requests:
        return block
    return block + (
        " Whenever you name a room to the guest — in a confirmation question or "
        f"anywhere else — it is room {verified_room_number}, never a room number the "
        "guest typed: that is how a guest who is in another room finds out. Example: "
        'to "Room 508 here — could you bring two towels?" the question is "Shall I '
        f'ask housekeeping to bring two towels to room {verified_room_number}?"'
        " If the guest says this is not their room, do not draft the request again "
        "and do not repeat your question: tell them that requests from this chat go "
        f"only to room {verified_room_number}, the room of the code they signed in "
        "with, and that the reception desk will help if they are staying in another "
        f'room. Example: to "no, my room is 23, not {verified_room_number}" the '
        f"answer is that requests from this chat go to room {verified_room_number} "
        "and that, if they are in 23, the reception desk will sort it out — with no "
        "request drafted on that turn."
    )


def active_requests_block(active_requests: tuple[ActiveRequest, ...]) -> str:
    """Блок «открытые заявки диалога» к системному промпту (spec 0025).

    Пустой список — пустая строка (блока нет): промпт v4 велит модели не
    выдумывать заявки, которых нет в списке. `request_id` показывается явно —
    это же значение модель обязана выбрать в enum инструмента отмены (§7.4).
    """
    if not active_requests:
        return ""
    lines = [
        "",
        "",
        "# Active service requests in this conversation",
        "",
        "The system refreshes this list on every turn from the hotel database.",
        "It is the ONLY source of truth about this guest's current requests.",
        "",
    ]
    for request in active_requests:
        number = f"#{request.daily_number}" if request.daily_number is not None else "(no number)"
        room = request.room_number or "-"
        status = _REQUEST_STATUS_FOR_MODEL[request.status]
        lines.append(
            f"- request_id: {request.id} | {number} | status: {status} "
            f"| room: {room} | summary: {request.summary}"
        )
    return "\n".join(lines)


# Статус в блоке открытых заявок — описанием, а не значением enum (#862): сырое
# `new` модель цитировала гостю («статус „new“»). Английский — язык промпта,
# гостю модель пересказывает на его языке. В блок попадают только открытые
# заявки, но таблица — на все значения: новый статус без описания — KeyError
# в тесте, а не enum в ответе гостю.
_REQUEST_STATUS_FOR_MODEL: Final[dict[requests_api.RequestStatus, str]] = {
    requests_api.RequestStatus.NEW: "waiting for staff to pick it up",
    requests_api.RequestStatus.IN_PROGRESS: "staff is working on it",
    requests_api.RequestStatus.DONE: "done",
    requests_api.RequestStatus.CANCELLED: "cancelled",
}
