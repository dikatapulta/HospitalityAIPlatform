"""ops/queue.sh и облачные окна (#1535, #1538): метка «облако» на issue — заявка, пометка
«[облако]» в строке пункта — «годится облачному окну». Обвязка — tests/test_queue_script.py;
запуск меткой и PR из облачной ветки — tests/test_pool_cloud.py.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tests.test_queue_script import OPEN_ISSUES, QUEUE_FIXTURE, _run_queue

GH_WITH_LABEL_AGE = """#!/usr/bin/env bash
case "$*" in
*"pr list"*) cat "$GH_FIXTURES/prs.json" ;;
*"issue list"*) cat "$GH_FIXTURES/issues.json" ;;
*"issues/172/events"*) echo 9 ;;
*"issues/133/events"*) echo 2 ;;
*) exit 1 ;;
esac
"""


def _labeled(*numbers: int) -> list[dict[str, Any]]:
    return [
        {**issue, "labels": [{"name": "облако"}] if issue["number"] in numbers else []}
        for issue in OPEN_ISSUES
    ]


def test_cloud_label_claims_the_item(tmp_path: Path) -> None:
    """Метка «облако» — заявка облачного окна: пункт занят и сторожу не отдаётся.

    До #1535 занятость облачных пунктов диспетчер вписывал в очередь словами «не брать» —
    16.12 три PR очереди за полчаса.
    """
    (tmp_path / "shown").mkdir()
    (tmp_path / "free").mkdir()
    issues = _labeled(172, 133)

    shown = _run_queue(tmp_path / "shown", issues=issues, gh_script=GH_WITH_LABEL_AGE)
    free = _run_queue(tmp_path / "free", issues=issues, args=("--free",))

    assert "← занято: облачное окно (метка «облако» на issue #172)" in shown.stdout
    assert free.returncode == 0, free.stderr
    assert free.stdout.splitlines() == ["item 125 opus"]
    # Метка висит дольше срока, а PR нет — окно молчит: строка диспетчеру.
    assert "! #172 — облако молчит: метка висит 9 ч, а PR нет" in shown.stdout
    assert "#133 — облачное окно работает 2 ч" in shown.stdout


def test_cloud_label_age_unknown_is_said(tmp_path: Path) -> None:
    shown = _run_queue(tmp_path, issues=_labeled(172))

    assert "#172 — облачное окно; сколько работает, не узнал (GitHub не ответил)" in shown.stdout


def test_cloud_mark_goes_to_the_spawner_with_effort(tmp_path: Path) -> None:
    """Пометка «[облако]»: `--free` отдаёт вид облачного окна третьим словом, окно Mac не берёт.

    Effort — по метке пункта (правило 7): `xhigh` только там, где он назван; пункт Fable — окно
    Fable; многоагентный пункт облаку не идёт; пометка в прозе пунктом облака не делает.
    """
    queue_md = (
        QUEUE_FIXTURE.replace("- **#172** —", "- **#172** [облако] —")
        .replace(
            "- **#133** — outbox: dead-letter + алерт — **Opus 5 `xhigh`**",
            "- **#133** [ждёт #55] [облако] — outbox, см. [облако] — **Opus 5 `high`**",
        )
        .replace("- **#125 + #103** —", "- **#125 + #103** [облако] [ждёт основателя] —")
        .replace("- **#49** — гейт продакшена.", "- **#49** — гейт [облако] продакшена.")
    )
    fable = queue_md.replace("**Opus 5 `xhigh`**", "**Fable 5 `xhigh`**")
    ultra = queue_md.replace("**Opus 5 `xhigh`**", "**Opus 5 `ultracode`**")
    released = [i for i in OPEN_ISSUES if i["number"] != 55]
    for name in ("shown", "free", "released", "fable", "ultra"):
        (tmp_path / name).mkdir()

    shown = _run_queue(tmp_path / "shown", queue_md=queue_md)
    free = _run_queue(tmp_path / "free", queue_md=queue_md, args=("--free",))
    after = _run_queue(tmp_path / "released", queue_md=queue_md, issues=released, args=("--free",))

    assert "← облако (xhigh) — запускает сторож, окна Mac не берут" in shown.stdout
    assert "Outbox: dead-letter + алерт ← ждёт #55 — окна пропускают" in shown.stdout
    assert free.stdout.splitlines() == ["item 172 opus cloud-xhigh"]
    assert after.stdout.splitlines() == ["item 172 opus cloud-xhigh", "item 133 opus cloud-high"]
    assert _run_queue(tmp_path / "fable", queue_md=fable, args=("--free",)).stdout.splitlines() == [
        "item 172 fable cloud-fable"
    ]
    assert _run_queue(tmp_path / "ultra", queue_md=ultra, args=("--free",)).stdout.splitlines() == [
        "item 172 opus ultracode"
    ]
