"""Чей `check` воркер слияния считает итогом (ops/pool-merge-check.sh) — #1230.

На один update-branch GitHub иногда запускает два прогона CI, один из них отменяется,
и его `check` всё равно пишет failure. Прогон в тестах — [id, итог прогона, итог check];
None — ещё не закончен. Стенд — из tests/test_pool_merge.py; jq в нём настоящий.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests import test_pool_merge as bench
from tests.test_pool_merge import (
    PR,
    REPO_ROOT,
    GitHub,
    Repo,
    Window,
    enqueue,
    queue_entries,
    run_worker,
)

# Фикстуры стенда — те же, что у tests/test_pool_merge.py.
env = bench.env
pool_dir = bench.pool_dir
repo = bench.repo
github = bench.github
window = bench.window

CANCELLED_OLD = [1, "CANCELLED", "FAILURE"]
CANCELLED_NEW = [2, "CANCELLED", "FAILURE"]


def queued(
    window: Callable[[], Window], pool_dir: Path, repo: Repo, github: GitHub, **fields: Any
) -> str:
    """Одобренный PR на свежем main стоит в очереди."""
    head = repo.edit_line(repo.main(), 3, "pr")
    repo.set_pr_head(head)
    github.pr(head=head, **fields)
    enqueue(window, pool_dir)
    return head


def assert_merged(
    github: GitHub, pool_dir: Path, result: subprocess.CompletedProcess[str], *rerun: str
) -> None:
    assert github.state()["state"] == "MERGED", result.stdout + result.stderr
    assert github.comments() == ""
    assert queue_entries(pool_dir) == []
    assert [c["args"][2] for c in github.calls("run", "rerun")] == list(rerun)


def test_cancelled_run_is_not_the_verdict_while_the_live_one_is_running(
    window: Callable[[], Window], pool_dir: Path, repo: Repo, github: GitHub
) -> None:
    """01.12, PR #1221 и #1226: отменён более старый прогон, `check` живого появился позже."""
    queued(
        window,
        pool_dir,
        repo,
        github,
        checks=[
            [CANCELLED_OLD, [2, None, None]],
            [CANCELLED_OLD, [2, None, None]],
            [CANCELLED_OLD, [2, None, "SUCCESS"]],
        ],
    )

    result = run_worker(window)

    assert_merged(github, pool_dir, result)


def test_cancelled_newest_run_that_blocks_merge_is_rerun(
    window: Callable[[], Window], pool_dir: Path, repo: Repo, github: GitHub
) -> None:
    """27.11, PR #1170: отменён более новый — живой зелёный, а GitHub отказывает в merge."""
    queued(
        window,
        pool_dir,
        repo,
        github,
        checks=[[[1, None, None], CANCELLED_NEW], [[1, "SUCCESS", "SUCCESS"], CANCELLED_NEW]],
        # Перезапуск отменил необязательные задачи прежнего живого — его `check` уже зелёный.
        after_rerun=[
            [[1, "CANCELLED", "SUCCESS"], [2, None, None]],
            [[1, "CANCELLED", "SUCCESS"], [2, "SUCCESS", "SUCCESS"]],
        ],
    )

    result = run_worker(window)

    assert_merged(github, pool_dir, result, "2")
    assert len(github.calls("pr", "merge")) == 2


def test_failure_of_a_run_being_cancelled_is_not_the_verdict(
    window: Callable[[], Window], pool_dir: Path, repo: Repo, github: GitHub
) -> None:
    """`check` уже failure, а прогон ещё не числится отменённым — и живого ещё не видно."""
    queued(
        window,
        pool_dir,
        repo,
        github,
        checks=[
            [[1, None, "FAILURE"]],
            [CANCELLED_OLD],
            [CANCELLED_OLD, [2, None, None]],
            [CANCELLED_OLD, [2, None, "SUCCESS"]],
        ],
    )

    result = run_worker(window)

    assert_merged(github, pool_dir, result)


def test_head_with_only_cancelled_runs_gets_a_rerun(
    window: Callable[[], Window], pool_dir: Path, repo: Repo, github: GitHub
) -> None:
    queued(
        window,
        pool_dir,
        repo,
        github,
        checks=[[CANCELLED_OLD]],
        after_rerun=[[[1, None, None]], [[1, "SUCCESS", "SUCCESS"]]],
    )

    result = run_worker(window)

    assert_merged(github, pool_dir, result, "1")


def test_run_cancelled_after_its_check_went_green_still_counts(
    window: Callable[[], Window], pool_dir: Path, repo: Repo, github: GitHub
) -> None:
    """Отменены необязательные задачи (образ, миграции) — required check уже зелёный."""
    queued(window, pool_dir, repo, github, checks=[[[1, "CANCELLED", "SUCCESS"]]])

    result = run_worker(window)

    assert_merged(github, pool_dir, result)


@pytest.mark.parametrize(
    "runs",
    [
        [CANCELLED_OLD, [2, "FAILURE", "FAILURE"]],
        [[1, "FAILURE", "FAILURE"], CANCELLED_NEW],
    ],
    ids=["cancelled-older", "cancelled-newer"],
)
def test_red_live_run_next_to_a_cancelled_one_is_red(
    window: Callable[[], Window], pool_dir: Path, repo: Repo, github: GitHub, runs: list[Any]
) -> None:
    queued(window, pool_dir, repo, github, checks=[runs])

    run_worker(window)

    assert "красный (failure)" in github.comments()
    assert github.calls("pr", "merge") == []
    assert github.calls("run", "rerun") == []
    assert queue_entries(pool_dir) == []


def test_cancelled_run_that_cannot_be_rerun_leaves_the_queue_unmerged(
    window: Callable[[], Window], pool_dir: Path, repo: Repo, github: GitHub
) -> None:
    queued(window, pool_dir, repo, github, checks=[[CANCELLED_OLD]])

    result = run_worker(window)

    assert "перезапуск не прошёл" in result.stdout
    assert f"enqueue {PR}" in github.comments()
    assert github.calls("pr", "merge") == []
    assert queue_entries(pool_dir) == []


def test_worker_looks_for_check_in_the_real_workflow() -> None:
    """Имя workflow и задачи в запросе — те же, что в ci.yml: иначе воркер ждал бы 40 минут."""
    script = (REPO_ROOT / "ops" / "pool-merge-check.sh").read_text()
    workflow = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text()

    name = re.search(r'workflow\.name == "([^"]+)"', script)
    check = re.search(r'checkName:"([^"]+)"', script)

    assert name and re.search(rf"^name: {name[1]}$", workflow, re.M)
    assert check and re.search(rf"^    name: {check[1]}$", workflow, re.M)
