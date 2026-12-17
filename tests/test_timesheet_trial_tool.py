"""Команда пробного месяца табеля (spec 0096 §8, #1481): показать, выйти, вернуть; остальные
правила табеля не трогаются, незнакомый отель — понятный отказ."""

from __future__ import annotations

import pytest
from structlog.testing import capture_logs

from hospitality.modules.timesheet.tests.conftest import make_hotel
from hospitality.platform.config import HotelProfile, TenantConfig, load_tenant_config
from hospitality.shared.db import platform_session_scope
from hospitality.tools import timesheet_trial
from hospitality.tools.timesheet_trial import TrialInputError, apply_trial, describe

_SLUG = "timesheet-trial"


@pytest.mark.usefixtures("canonical_database")
async def test_command_shows_ends_and_restarts_trial() -> None:
    hotel = await make_hotel(_SLUG)

    shown = await apply_trial(_SLUG, None)
    assert shown.timesheet.trial is True
    assert describe(shown) == timesheet_trial.TRIAL_ON

    with capture_logs() as logs:
        ended = await apply_trial(_SLUG, False)
    assert ended.timesheet.trial is False
    assert ended.timesheet.model_dump(exclude={"trial"}) == shown.timesheet.model_dump(
        exclude={"trial"}
    )
    assert [entry["trial"] for entry in logs if entry["event"] == "timesheet.trial_set"] == [False]
    async with platform_session_scope() as session:
        assert (await load_tenant_config(session, hotel.tenant_id)).timesheet.trial is False

    assert (await apply_trial(_SLUG, True)).timesheet.trial is True


@pytest.mark.usefixtures("canonical_database")
async def test_command_names_unknown_hotel_and_disabled_section() -> None:
    with pytest.raises(TrialInputError, match="no-such-hotel"):
        await apply_trial("no-such-hotel", None)

    await make_hotel(_SLUG, enabled=False)
    assert timesheet_trial.DISABLED in describe(await apply_trial(_SLUG, False))


def test_flags_map_to_trial(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asked: list[bool | None] = []

    async def fake_apply(slug: str, trial: bool | None) -> TenantConfig:
        asked.append(trial)
        return TenantConfig(
            profile=HotelProfile(city="Almaty", country_code="KZ"),
            timezone="Asia/Almaty",
            default_language="ru",
            timesheet_enabled=True,
        )

    monkeypatch.setattr(timesheet_trial, "apply_trial", fake_apply)
    for flags in ([], ["--end"], ["--start"]):
        assert timesheet_trial.main(["--tenant-slug", _SLUG, *flags]) == 0
    assert asked == [None, False, True]
    assert capsys.readouterr().out.splitlines() == [timesheet_trial.TRIAL_ON] * 3
    with pytest.raises(SystemExit):
        timesheet_trial.main(["--tenant-slug", _SLUG, "--end", "--start"])
