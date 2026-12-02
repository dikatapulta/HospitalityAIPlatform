"""Лимит одной модели у сторожа пула (#1109): стоят только окна этой модели.

12.11 окно Fable упёрлось в «You've reached your Fable limit», сторож этих слов не узнал,
трижды счёл окно оборвавшимся и остановил на час весь пул — и окна Opus, у которых лимит
не кончился. Теперь лимит модели держит только её окна (`.hold-<kind>`), общий лимит
подписки — по-прежнему весь пул (tests/test_pool_spawn.py). Пул и фейки — там же.

02.12 сторож не узнал пятичасовой лимит плана Max — в «5-hour» цифра и дефис, — трижды
возобновил три окна и снял их, бросив черновики их заявок (#1265).
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.test_pool_spawn import QUEUE_ITEMS, Pool, wait_for


@pytest.fixture
def pool(tmp_path: Path) -> Iterator[Pool]:
    p = Pool(tmp_path)
    p.queue(f"{QUEUE_ITEMS}\n- **#4** — аудит — **Fable 5 `xhigh`**")
    p.issues(1, 4)
    yield p
    p.cleanup()


@pytest.mark.parametrize(("kind", "other"), [("fable", "opus"), ("opus", "fable")])
def test_model_limit_holds_only_windows_of_that_model(pool: Pool, kind: str, other: str) -> None:
    if kind == "fable":  # иначе первым пойдёт окно Opus: Fable — не чаще раза в час
        (pool.workers / ".fable-last").unlink()
    pool.mode(f"limit:{kind.capitalize()}")
    pool.tick()
    (limited,) = pool.ids()
    assert pool.field(limited, "kind") == kind
    pool.wait_exit(limited)
    pool.mode("sleep")
    (pool.workers / ".fable-last").unlink(missing_ok=True)

    out = pool.tick()

    assert f"лимит модели — окна {kind} стоят до" in out
    assert "запущено" in out, "окна другой модели идут"
    assert sorted(pool.field(w, "kind") for w in pool.ids()) == sorted([kind, other])
    assert pool.field(limited, "want") == f"лимит модели {kind}"
    status = pool.dispatcher.run("status").stdout
    assert f"окна {kind} стоят до" in status
    assert "сторож: стоит до" not in status
    pool.tick()
    assert not any("--resume" in args for args in pool.wait_calls(2)), "окно лимита ждёт"

    assert pool.dispatcher.run("resume").returncode == 0
    pool.tick()
    wait_for(lambda: any("--resume" in a for a in pool.calls()), dump=pool.dump)
    resumed = [a for a in pool.calls() if "--resume" in a]
    assert [a[a.index("--resume") + 1] for a in resumed] == [pool.field(limited, "session")]
    assert pool.field(limited, "tries") == "0", "лимит — не обрыв: попытка не тратится"


def test_opus_limit_keeps_new_opus_windows_waiting(pool: Pool) -> None:
    pool.mode("limit:Opus")
    pool.tick()
    (limited,) = pool.ids()
    pool.wait_exit(limited)

    out = pool.tick()

    assert "окна opus стоят до" in out
    assert pool.ids() == [limited], "Fable не настал, а новое окно Opus ждёт"
    assert len(pool.calls()) == 1


# Дословно из лога безголового окна 02.12: пятичасовой лимит плана Max (#1265).
FIVE_HOUR = "You've hit your 5-hour limit · resets 6:40pm (Asia/Almaty)"


@pytest.mark.parametrize(
    ("line", "verdict"),
    [
        (FIVE_HOUR, "лимит подписки — сторож стоит до"),
        ("You've hit your session limit · resets 3:45pm", "лимит подписки — сторож стоит до"),
        ("Claude AI usage limit reached|1764680400", "лимит подписки — сторож стоит до"),
        ("You've reached your Opus limit. Switch to another model", "лимит модели — окна opus"),
        ("API Error: Connection error.", "оборвалось (код 1) — возобновлю"),
    ],
)
def test_limit_words_of_the_cli_are_told_from_a_break(pool: Pool, line: str, verdict: str) -> None:
    pool.mode(f"say:{line}")
    pool.tick()
    (worker,) = pool.ids()
    pool.wait_exit(worker)
    pool.mode("sleep")

    out = pool.tick()

    assert verdict in out
    if "лимит" in verdict:
        assert pool.field(worker, "tries") == "0", "лимит — не обрыв: попытка не тратится"


def test_five_hour_limit_keeps_the_window_until_reset_and_never_drops_it(pool: Pool) -> None:
    pool.mode(f"say:{FIVE_HOUR}")
    pool.tick()
    (worker,) = pool.ids()
    session = pool.field(worker, "session")
    # Час сторожа короче пяти часов лимита: окно упирается снова. Попыток — больше, чем
    # обрывов до снятия (3), и окно всё равно ждёт.
    for n in range(1, 5):
        pool.wait_exit(worker)
        assert "лимит подписки — сторож стоит до" in pool.tick()
        assert pool.field(worker, "want") == "лимит подписки"
        assert pool.field(worker, "tries") == "0"
        if n == 4:
            pool.mode("sleep")  # лимит сброшен
        (pool.workers / ".hold").write_text("0\n")  # час сторожа истёк
        pool.tick()
        args = pool.wait_calls(n + 1)[-1]
        assert args[args.index("--resume") + 1] == session

    pool.wait_pid(worker)
    assert pool.ids() == [worker]
    assert not pool.journal.exists() or "снято" not in pool.journal.read_text()
