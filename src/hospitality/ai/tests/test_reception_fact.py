"""Строка ресепшена в справочнике хода (spec 0036 §4, issue #1289) — без БД."""

from __future__ import annotations

from typing import Any

from hospitality.ai.reception_fact import hotel_facts_for_turn, reception_fact
from hospitality.platform.config import HotelFact, TenantConfig


def _config(**extra: Any) -> TenantConfig:
    return TenantConfig.model_validate(
        {
            "schema_version": 1,
            "profile": {"city": "Almaty", "country_code": "KZ"},
            "timezone": "Asia/Almaty",
            "default_language": "ru",
            **extra,
        }
    )


def test_phone_and_room_dial_make_one_line() -> None:
    fact = reception_fact(_config(reception_phone="+7 727 000-00-00", reception_room_dial="0"))

    assert fact == HotelFact(
        topic="Reception", answer="phone +7 727 000-00-00; from the phone in the room, dial 0"
    )


def test_room_dial_alone_is_still_a_way_to_reach_reception() -> None:
    fact = reception_fact(_config(reception_room_dial="100"))

    assert fact is not None
    assert fact.answer == "from the phone in the room, dial 100"


def test_no_phone_and_no_dial_means_no_line() -> None:
    assert reception_fact(_config()) is None
    assert hotel_facts_for_turn(_config()) == ()


def test_reception_goes_after_the_hotel_facts_and_expired_ones_stay_out() -> None:
    config = _config(
        reception_phone="+7 727 000-00-00",
        hotel_facts=[
            {"topic": "Завтрак", "answer": "с 07:00 до 10:30"},
            {"topic": "Бассейн", "answer": "закрыт", "valid_until": "2000-01-01"},
        ],
    )

    assert [fact.topic for fact in hotel_facts_for_turn(config)] == ["Завтрак", "Reception"]


def test_no_config_means_no_facts() -> None:
    assert hotel_facts_for_turn(None) == ()
