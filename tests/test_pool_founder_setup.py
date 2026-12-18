"""Тесты разовой настройки основателя — ops/pool-founder-setup.sh, шаг 2 (слово 18.12.2026).

Шаг 1 (правило sudo) без пароля не проверить — его проверяет сам скрипт после установки.
Шаг 2 дописывает в настройки Claude Code основателя три правила классификатору: staging
окну с человеком — можно, копия отеля и секреты — только с его «да». Файл настроек — в tmp.
"""

from __future__ import annotations

import json
import plistlib
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ops" / "pool-founder-setup.sh"


def automode(settings: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), "automode", str(settings)],
        capture_output=True,
        text=True,
        check=False,
    )


def test_rules_are_added_next_to_defaults_and_other_settings_survive(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    before = {"model": "opus", "permissions": {"allow": ["Bash(ls *)"]}}
    settings.write_text(json.dumps(before), encoding="utf-8")

    done = automode(settings)

    assert done.returncode == 0, done.stderr
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert {k: data[k] for k in before} == before
    auto = data["autoMode"]
    for section in ("environment", "allow", "soft_deny"):
        # Без "$defaults" список заменил бы встроенные запреты классификатора целиком.
        assert auto[section][0] == "$defaults" and len(auto[section]) == 2, section
    assert "/opt/hospitality" in auto["allow"][1] and "not secrets" in auto["allow"][1]
    assert "not a headless pool window" in auto["allow"][1], "безголовым окнам — свой файл правил"
    assert "/home/deploy/hospitality-pilot" in auto["soft_deny"][1]
    assert "secret values" in auto["soft_deny"][1]
    backup = json.loads((tmp_path / "settings.json.bak-necturn").read_text(encoding="utf-8"))
    assert backup == before


def test_second_run_changes_nothing_and_own_rules_are_kept(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    own = {"autoMode": {"allow": ["$defaults", "своё правило основателя"]}}
    settings.write_text(json.dumps(own, ensure_ascii=False), encoding="utf-8")
    assert automode(settings).returncode == 0
    first = settings.read_text(encoding="utf-8")

    again = automode(settings)

    assert again.returncode == 0 and "уже записаны" in again.stdout
    assert settings.read_text(encoding="utf-8") == first
    allow = json.loads(first)["autoMode"]["allow"]
    assert allow[:2] == ["$defaults", "своё правило основателя"] and len(allow) == 3


def test_missing_settings_file_is_created(tmp_path: Path) -> None:
    settings = tmp_path / "нет-папки" / "settings.json"

    assert automode(settings).returncode == 0

    assert set(json.loads(settings.read_text(encoding="utf-8"))["autoMode"]) == {
        "environment",
        "allow",
        "soft_deny",
    }


def test_boot_service_returns_sleep_and_nothing_else() -> None:
    """Запрет сна переживает перезагрузку: служба загрузки снимает его при каждом включении."""
    printed = subprocess.run(["bash", str(SCRIPT), "plist"], capture_output=True, check=True)

    service = plistlib.loads(printed.stdout)

    assert service["ProgramArguments"] == ["/usr/bin/pmset", "-a", "disablesleep", "0"]
    assert service["RunAtLoad"] is True and set(service) == {
        "Label",
        "ProgramArguments",
        "RunAtLoad",
    }
