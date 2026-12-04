"""Строка ресепшена в справочнике хода (spec 0036 §4, issue #1289).

Телефон ресепшена и номер, который набирают с телефона в номере, лежат в конфиге
тенанта (`reception_phone`, `reception_room_dial`): их показывают текст ЧП-перехвата
(spec 0034 §3) и ответ веб-чата гостю без входа (spec 0027 §3.1). Консьерж их не
получал, и гость, которого в режиме консультаций шлют на ресепшен, на «какой номер?»
слышал «у меня нет такой информации» — 86 из 86 диалогов сыгранного гостя
03.12.2026 (PR #1282). С этими данными строкой справочника телефон был в ответе
в 28 из 30.

Строка того же вида, что факт отеля, и идёт тем же путём — блоком «Hotel facts»
в кэшируемом префиксе: данные стабильны сутками. В конфиг она не пишется: её
источник — поля онбординга, а не текст менеджера, поэтому на странице «Справочник
отеля» её нет и в бюджет знаков справочника она не входит. Строка английская:
справочник у отелей на разных языках, а значения модель переносит дословно.
"""

from __future__ import annotations

from hospitality.platform.config import HotelFact, TenantConfig

RECEPTION_TOPIC = "Reception"


def reception_fact(config: TenantConfig) -> HotelFact | None:
    """Строка «Reception: …» из конфига; ни телефона, ни номера — None."""
    parts: list[str] = []
    if config.reception_phone:
        parts.append(f"phone {config.reception_phone}")
    if config.reception_room_dial:
        parts.append(f"from the phone in the room, dial {config.reception_room_dial}")
    if not parts:
        return None
    return HotelFact(topic=RECEPTION_TOPIC, answer="; ".join(parts))


def hotel_facts_for_turn(config: TenantConfig | None) -> tuple[HotelFact, ...]:
    """Строки справочника хода: живые факты отеля в его порядке, ресепшен — последней.

    Нет конфига (онбординг не завершён) — пусто, ход идёт без справочника.
    """
    if config is None:
        return ()
    reception = reception_fact(config)
    facts = config.active_hotel_facts()
    return facts if reception is None else (*facts, reception)
