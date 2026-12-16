"""У каждой job каждого workflow — предел времени (#1056 п. 5).

Без `timeout-minutes` GitHub ждёт зависшую job 6 часов: зависший деплой держит группу
deploy-staging, а очередь слияния сдаётся через 40 минут и снимает PR с «check не
дождался» вместо ответа. Числа и откуда они — комментарий в шапке `ci.yml`.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[1]
_WORKFLOWS = _ROOT / ".github" / "workflows"
_FILES = sorted(_WORKFLOWS.glob("*.yml"))
_MERGE_CHECK = _ROOT / "ops" / "pool-merge-check.sh"


def test_workflows_found() -> None:
    assert {"ci.yml", "smoke.yml"} <= {path.name for path in _FILES}


@pytest.mark.parametrize("path", _FILES, ids=lambda path: path.name)
def test_every_job_has_timeout(path: Path) -> None:
    jobs = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]
    for name, job in jobs.items():
        limit = job.get("timeout-minutes")
        assert isinstance(limit, int), f"{path.name}: job {name} без timeout-minutes"
        assert 1 <= limit < 360, f"{path.name}: job {name} — {limit} мин"


def test_merge_gate_jobs_end_before_merge_queue_gives_up() -> None:
    """Зависшая job, которую ждёт check, краснеет раньше, чем очередь слияния бросит ждать:
    PR уходит на доработку с причиной, а не со «check не дождался»."""
    jobs = yaml.safe_load((_WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))["jobs"]
    found = re.search(r'CHECK_MAX_SEC="\$\{POOL_CHECK_MAX_SEC:-(\d+)\}"', _MERGE_CHECK.read_text())
    assert found, "срок ожидания check не найден в ops/pool-merge-check.sh"
    queue_wait_minutes = int(found.group(1)) // 60
    for name in jobs["check"]["needs"]:
        assert jobs[name]["timeout-minutes"] < queue_wait_minutes, name
