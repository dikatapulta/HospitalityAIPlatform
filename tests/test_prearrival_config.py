"""Конфиг самозаселения (spec 0101 §7): умолчания, этапы стоят на предыдущих, онбординг не
стирает настроенное (класс #177)."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from hospitality.platform.config import HotelProfile, TenantConfig
from hospitality.platform.prearrival_config import PrearrivalConfig
from hospitality.tools.onboard_tenant import TenantProfile, build_config


def _config(**fields: Any) -> TenantConfig:
    return TenantConfig.model_validate(
        {
            "profile": HotelProfile(city="Almaty", country_code="KZ"),
            "timezone": "Asia/Almaty",
            "default_language": "ru",
            **fields,
        }
    )


def test_defaults_are_the_list_of_section_7() -> None:
    prearrival = _config().prearrival

    assert (prearrival.links_enabled, prearrival.messages) == (False, "off")
    assert (prearrival.form_enabled, prearrival.document_fields) == (False, False)
    assert (prearrival.days_ahead, prearrival.send_hour, prearrival.quiet_hours) == (1, 12, (21, 9))
    assert (prearrival.daily_cap, prearrival.room_attempts) == (200, 5)
    assert prearrival.arrivals_interval_minutes == 60


def test_links_need_opera() -> None:
    with pytest.raises(ValidationError, match="links_enabled requires pms_source"):
        _config(prearrival={"links_enabled": True})
    assert _config(pms_source="opera_report", prearrival={"links_enabled": True}).prearrival


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"messages": "dry_run"}, "messages requires prearrival.links_enabled"),
        ({"links_enabled": True, "messages": "auto"}, "auto requires prearrival.mailbox"),
        ({"mailbox": "reception"}, "name@domain"),
        ({"links_enabled": True, "form_enabled": True}, "form_enabled requires"),
        (
            {"links_enabled": True, "messages": "dry_run", "form_enabled": True},
            "form_enabled requires",
        ),
        (
            {
                "links_enabled": True,
                "messages": "auto",
                "mailbox": "a@hotel.example",
                "document_fields": True,
            },
            "document_fields requires",
        ),
        ({"quiet_hours": (9, 9)}, "quiet_hours"),
        ({"quiet_hours": (21, 24)}, "quiet_hours"),
        ({"days_ahead": 4}, "days_ahead"),
        ({"arrivals_interval_minutes": 15}, "arrivals_interval_minutes"),
        ({"arrivals_interval_minutes": 61}, "arrivals_interval_minutes"),
    ],
)
def test_stage_stands_on_the_previous_one(fields: dict[str, Any], reason: str) -> None:
    with pytest.raises(ValidationError, match=reason):
        PrearrivalConfig.model_validate(fields)


def test_whole_ladder_is_accepted() -> None:
    ladder = PrearrivalConfig(
        links_enabled=True,
        messages="auto",
        mailbox=" Reception@Hotel.example ",
        form_enabled=True,
        document_fields=True,
    )
    assert ladder.mailbox == "reception@hotel.example"
    assert _config(pms_source="opera_report", prearrival=ladder).prearrival == ladder


def test_onboarding_keeps_prearrival_of_existing_tenant() -> None:
    profile = TenantProfile.model_validate(
        {
            "city": "Almaty",
            "country_code": "KZ",
            "timezone": "Asia/Almaty",
            "default_language": "ru",
            "request_reminder_after_minutes": 30,
            "categories": [{"key": "housekeeping", "name": "Уборка"}],
            "pms_source": "opera_report",
        }
    )
    fresh = build_config(profile, reception_phone=None, previous=None)
    configured = fresh.model_copy(
        update={"prearrival": PrearrivalConfig(links_enabled=True, days_ahead=2)}
    )

    kept = build_config(profile, reception_phone=None, previous=configured)

    assert fresh.prearrival == PrearrivalConfig()
    assert kept.prearrival == configured.prearrival
