"""Каждая экосистема `.github/dependabot.yml` ждёт 7 дней после выхода версии (#1208).

Новый блок без `cooldown` выглядит в файле как рабочий, и GitHub его примет: робот
просто начнёт приносить версии в день выхода — ровно те, что снимают из реестра
за 1–3 дня. Поэтому срок сверяет тест, а не глаз ревьюера. Обновлений безопасности
задержка не касается (довод и ссылка — шапка `dependabot.yml`).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

_DEPENDABOT = Path(__file__).resolve().parent.parent / ".github" / "dependabot.yml"
_MIN_DAYS = 7


def _updates() -> list[dict[str, Any]]:
    config = yaml.safe_load(_DEPENDABOT.read_text(encoding="utf-8"))
    updates: list[dict[str, Any]] = config["updates"]
    return updates


def test_every_ecosystem_is_listed() -> None:
    ecosystems = {block["package-ecosystem"] for block in _updates()}
    assert ecosystems >= {"uv", "github-actions", "docker"}


@pytest.mark.parametrize("block", _updates(), ids=lambda b: str(b["package-ecosystem"]))
def test_ecosystem_waits_a_week_for_new_versions(block: dict[str, Any]) -> None:
    cooldown = block.get("cooldown") or {}
    assert cooldown.get("default-days", 0) >= _MIN_DAYS, (
        f"{block['package-ecosystem']}: нужен cooldown.default-days >= {_MIN_DAYS} (#1208)"
    )
    # `exclude` выводит пакеты из-под задержки целиком — молча, мимо ревью этого теста.
    assert not cooldown.get("exclude"), f"{block['package-ecosystem']}: exclude в cooldown (#1208)"
