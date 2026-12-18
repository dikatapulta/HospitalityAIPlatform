"""Тесты облачных окон пула — ops/pool-cloud.sh (#1535, #1538; слово основателя 18.12).

Сторож без модели делает то, что раньше делали окно Mac и Терминал основателя: превращает
готовую облачную ветку в PR и запускает облачное окно меткой на issue. Пул и окна — из
tests/test_pool_spawn.py; GitHub — tests/pool_fake_gh_cloud.py (метки issue и PR с веткой);
репозиторий — настоящий git: «origin» и основная папка в tmp. Щит публичности — настоящий
ops/public_guard.py, без закрытого списка.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.test_pool_spawn import Pool, make_pr

FAKE_GH = Path(__file__).with_name("pool_fake_gh_cloud.py")
BRANCH = "pool/cloud-7-tasks"
REPORT = "Отчёт облачного окна\n- полный check — на CI."
GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.org",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.org",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


class Cloud:
    """Пул с «origin» и основной папкой: сторож смотрит облачные ветки настоящим git."""

    def __init__(self, tmp: Path) -> None:
        self.pool = Pool(tmp)
        self.pool.env.update(GIT_ENV, POOL_CLOUD_UNLAUNCH_DELAY_SEC="0", POOL_CLOUD_EVERY_SEC="0")
        for window in self.pool.windows:
            window.env.update(self.pool.env)
        gh = tmp / "bin" / "gh"
        gh.write_text(f'#!/usr/bin/env bash\nexec "{sys.executable}" "{FAKE_GH}" "$@"\n')
        self.fake = self.pool.fake
        self.origin = tmp / "origin.git"
        self.root = tmp / "root"
        self.git(tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.git(tmp, "clone", "-q", str(self.origin), str(self.root))
        (self.root / "README.md").write_text("проект\n", encoding="utf-8")
        # Запись чужого PR, оставшаяся в main с «pr0000»: её имя — не дело этой ветки.
        old_record = self.root / "docs" / "later" / "2026-12-17-pr0000-old.md"
        old_record.parent.mkdir(parents=True)
        old_record.write_text("старая запись\n", encoding="utf-8")
        self.commit("Начало")
        self.git(self.root, "push", "-q", "-u", "origin", "main")
        self.issues({7: ["облако"]})
        self.pool.prs()

    def git(self, cwd: Path, *args: str) -> str:
        env = {**os.environ, **GIT_ENV}
        return subprocess.run(
            ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(self, message: str) -> None:
        self.git(self.root, "add", "-A")
        self.git(self.root, "commit", "-q", "--allow-empty", "-m", message)

    def issues(self, labels: dict[int, list[str]]) -> None:
        issues = [
            {"number": n, "title": f"Задача {n}", "labels": [{"name": x} for x in names]}
            for n, names in labels.items()
        ]
        (self.fake / "issues.json").write_text(json.dumps(issues), encoding="utf-8")

    def labels_of(self, number: int) -> list[str]:
        issues = json.loads((self.fake / "issues.json").read_text(encoding="utf-8"))
        return [x["name"] for i in issues if i["number"] == number for x in i["labels"]]

    def branch(self, body: str, files: dict[str, str] | None = None) -> None:
        """Облачная ветка на origin с последним коммитом «Задача сделана» и телом body."""
        self.git(self.root, "checkout", "-q", "-B", BRANCH)
        for name, text in (files or {}).items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self.commit(f"Задача сделана (#7)\n\n{body}")
        self.git(self.root, "push", "-q", "-f", "origin", BRANCH)
        self.git(self.root, "checkout", "-q", "main")
        self.git(self.root, "branch", "-q", "-D", BRANCH)

    def tick(self, **extra: str) -> str:
        return self.pool.tick(POOL_SPAWN_ROOT=str(self.root), **extra)

    def created(self) -> list[dict[str, object]]:
        prs: list[dict[str, object]] = json.loads((self.fake / "prs.json").read_text("utf-8"))
        return [p for p in prs if p.get("headRefName") == BRANCH]

    def gh_calls(self, call: str) -> int:
        log = self.fake / "gh.log"
        return log.read_text(encoding="utf-8").splitlines().count(call) if log.exists() else 0

    def label_log(self) -> list[str]:
        log = self.fake / "labels.log"
        return log.read_text(encoding="utf-8").splitlines() if log.exists() else []

    def journal(self) -> str:
        return self.pool.journal.read_text(encoding="utf-8") if self.pool.journal.exists() else ""


@pytest.fixture
def cloud(tmp_path: Path) -> Iterator[Cloud]:
    c = Cloud(tmp_path)
    assert c.pool.dispatcher.run("pause").returncode == 0  # PR открываются и на паузе
    yield c
    c.pool.cleanup()


def test_ready_branch_becomes_pr_without_window(cloud: Cloud) -> None:
    body = (
        "Что сделано: всё.\n\nCloses #7\n\n"
        "Слово основателя 18.12: «делаем по умолчаниям» —\nсказано в облачной сессии.\n\n"
        f"{REPORT}\n\nCo-Authored-By: Claude <noreply@anthropic.com>"
    )
    cloud.branch(
        body,
        {
            "docs/founder-review/2026-12-18-pr0000-texts.md": "решение\n",
            "docs/later/2026-12-18-pr0000-edge.md": "потом\n",
            "docs/spec.md": "см. founder-review/2026-12-18-pr0000-texts.md\n",
        },
    )

    out = cloud.tick()

    [pr] = cloud.created()
    assert pr["title"] == "Задача сделана (#7)"
    text = str(pr["body"])
    assert "Closes #7" in text and REPORT in text
    assert "Co-Authored-By" not in text
    assert f"PR открыл сторож пула из ветки `{BRANCH}`" in text
    assert "открыт PR #901" in out
    # Записи pr0000 переименованы номером PR коммитом в ветку, ссылка на запись — тоже.
    files = cloud.git(cloud.root, "ls-tree", "-r", "--name-only", f"origin/{BRANCH}")
    assert "docs/founder-review/2026-12-18-pr901-texts.md" in files
    assert "docs/later/2026-12-18-pr901-edge.md" in files
    assert "2026-12-18-pr0000" not in files
    assert "docs/later/2026-12-17-pr0000-old.md" in files, "запись из main — чужого PR, не трогать"
    spec = cloud.git(cloud.root, "show", f"origin/{BRANCH}:docs/spec.md")
    assert spec == "см. founder-review/2026-12-18-pr901-texts.md"
    # Слово основателя из тела коммита — комментарием в issue; заявка-метка снята.
    comment = (cloud.fake / "comment-7.txt").read_text(encoding="utf-8")
    assert "Слово основателя 18.12: «делаем по умолчаниям»" in comment
    assert "сказано в облачной сессии." in comment and "Отчёт облачного окна" not in comment
    assert cloud.labels_of(7) == []
    assert "облачное окно #7 — PR #901 открыт, ждёт ревью" in cloud.journal()
    assert cloud.pool.calls() == [], "модель не запускалась"

    cloud.tick()  # голова ветки уже разобрана — второго PR и второй записи нет
    assert cloud.gh_calls("pr create") == 1
    assert cloud.journal().count("PR #901 открыт") == 1


def test_unfinished_branch_waits_for_report_line(cloud: Cloud) -> None:
    cloud.branch("Миграция 0118: номер занят, работа идёт.")

    cloud.tick()

    assert cloud.created() == []
    assert cloud.labels_of(7) == ["облако"], "окно ещё работает — заявка на месте"
    assert cloud.journal() == ""

    cloud.branch(f"Готово.\n\n{REPORT}")
    cloud.tick()

    assert len(cloud.created()) == 1


def test_title_without_issue_number_gets_it(cloud: Cloud) -> None:
    cloud.git(cloud.root, "checkout", "-q", "-B", BRANCH)
    cloud.commit(f"Задача сделана\n\n{REPORT}")
    cloud.git(cloud.root, "push", "-q", "-f", "origin", BRANCH)
    cloud.git(cloud.root, "checkout", "-q", "main")

    cloud.tick()

    [pr] = cloud.created()
    assert pr["title"] == "Задача сделана (#7)", "по номеру в заголовке пункт занят — правило 10"


@pytest.mark.parametrize("leak", ["session-trailer", "secret-in-file", "secret-in-body"])
def test_shield_refusal_opens_no_pr(cloud: Cloud, leak: str) -> None:
    secret = "AGE-SECRET-" + "KEY-1" + "Q" * 30  # по частям: щит публичности читает и этот файл
    if leak == "session-trailer":
        cloud.branch(f"Готово.\n\n{REPORT}\n\nClaude-Session: https://example.org/session/1")
    elif leak == "secret-in-file":
        cloud.branch(f"Готово.\n\n{REPORT}", {"notes.txt": f"ключ {secret}\n"})
    else:
        cloud.branch(f"Готово, ключ {secret}.\n\n{REPORT}")

    out = cloud.tick()
    cloud.tick()

    assert cloud.created() == []
    assert cloud.gh_calls("pr create") == 0
    assert "PR не открыт" in out
    assert cloud.journal().count("PR не открыт") == 1, "одна запись на голову ветки"
    assert cloud.labels_of(7) == ["облако"], "пункт остаётся занят — ветку смотрит человек"
    assert secret not in cloud.journal()


def test_branch_with_pr_only_drops_claim(cloud: Cloud) -> None:
    cloud.pool.prs(make_pr(950) | {"headRefName": BRANCH, "title": "Открыт руками (#7)"})
    cloud.branch(f"Готово.\n\n{REPORT}")

    cloud.tick()

    assert cloud.gh_calls("pr create") == 0
    assert cloud.labels_of(7) == []


def test_vulnerability_line_becomes_question_for_founder(cloud: Cloud) -> None:
    cloud.branch(f"Готово.\n\nНайдена уязвимость — подробности в сессии\n\n{REPORT}")

    cloud.tick()

    assert len(cloud.created()) == 1
    question = (cloud.pool.dir / "ask" / "cloud-7-vuln.md").read_text(encoding="utf-8")
    assert "блокирует: нет" in question and "claude.ai/code" in question
    assert "От тебя: открыть на claude.ai/code облачную сессию задачи #7" in cloud.journal()


def test_handoff_branch_does_not_close_the_issue(cloud: Cloud) -> None:
    """Ветка, остановленная «Передачей»: слияние сделанной части не должно закрыть issue."""
    cloud.branch(f"Передача\n\nСделано: половина. Упёрся в staging.\n\nCloses #7\n\n{REPORT}")

    cloud.tick()

    [pr] = cloud.created()
    text = str(pr["body"])
    assert "Refs #7" in text and "Closes #7" not in text
    comment = (cloud.fake / "comment-7.txt").read_text(encoding="utf-8")
    assert comment.startswith("Передача"), "по этому слову следующее окно находит продолжение"
    assert "Упёрся в staging." in comment and "Отчёт облачного окна" not in comment
    assert "PR #901 открыт, работа не доделана" in cloud.journal()


def test_github_failure_is_retried_next_tick(cloud: Cloud) -> None:
    cloud.branch(f"Готово.\n\n{REPORT}")
    (cloud.fake / "fail-pr-create").touch()

    out = cloud.tick()

    assert "PR не открылся" in out and cloud.created() == []
    (cloud.fake / "fail-pr-create").unlink()
    cloud.tick()
    assert len(cloud.created()) == 1


# --- запуск меткой ---------------------------------------------------------------

CLOUD_QUEUE = "\n".join(
    [
        "- **#5** [облако] — канон, деньги — **Opus 5.5 `xhigh`**, ревью A",
        "- **#6** [ждёт #99] [облако] — ждёт другого пункта — **Opus 5.5 `high`**",
        "- **#8** [облако] — обычная задача",
        "- **#9** [облако] — аудит одним прогоном —",
        "  **Fable 5 `xhigh`**",
    ]
)


@pytest.fixture
def launcher(tmp_path: Path) -> Iterator[Cloud]:
    c = Cloud(tmp_path)
    c.pool.queue(CLOUD_QUEUE)
    c.issues({5: [], 6: [], 8: [], 9: [], 99: []})
    yield c
    c.pool.cleanup()


def test_spawner_launches_cloud_items_by_label_up_to_cap(launcher: Cloud) -> None:
    assert launcher.pool.dispatcher.run("cloud", "1").returncode == 0

    out = launcher.tick()

    # Заявка, запуск, метка запуска снята — строго в этом порядке; effort — по метке пункта.
    assert launcher.label_log() == [
        "add 5 облако",
        "add 5 облако-пуск-xhigh",
        "remove 5 облако-пуск-xhigh",
    ], "предел один — одно окно, хотя свободных пунктов облака три"
    assert "облачное окно: #5 (xhigh) — запущено меткой" in out
    assert launcher.labels_of(5) == ["облако"]
    assert launcher.pool.calls() == [], "окно Mac пункты облака не берёт"

    launcher.tick()  # заявка #5 висит — второго окна при пределе один нет
    assert len(launcher.label_log()) == 3

    launcher.pool.dispatcher.run("cloud", "3")
    launcher.tick()
    assert launcher.label_log()[3:] == [
        "add 8 облако",
        "add 8 облако-пуск-high",
        "remove 8 облако-пуск-high",
    ], "окно Fable — не чаще раза в час, облачное тоже"
    (launcher.pool.workers / ".fable-last").write_text("0\n")
    launcher.tick()
    assert launcher.label_log()[6:] == [
        "add 9 облако",
        "add 9 облако-пуск-fable",
        "remove 9 облако-пуск-fable",
    ]
    assert launcher.labels_of(6) == [], "пункт [ждёт #99] ждёт открытый issue"


def test_cloud_zero_and_pause_stop_launches(launcher: Cloud) -> None:
    launcher.pool.dispatcher.run("cloud", "0")
    launcher.tick()
    assert launcher.label_log() == []

    launcher.pool.dispatcher.run("cloud", "6")
    launcher.pool.dispatcher.run("pause")
    launcher.tick()
    assert launcher.label_log() == [], "пауза — новых окон нет, облачных тоже"


def test_full_funnel_holds_cloud_launches(launcher: Cloud) -> None:
    launcher.pool.prs(*[make_pr(n) | {"title": f"PR {n}"} for n in range(700, 708)])

    launcher.tick()

    assert launcher.label_log() == [], "восемь PR ждут ревью — новое только растит очередь"


def test_silent_cloud_window_frees_its_place_but_not_the_item(launcher: Cloud) -> None:
    launcher.pool.dispatcher.run("cloud", "1")
    launcher.issues({5: ["облако"], 6: [], 8: [], 9: [], 99: []})

    launcher.tick(POOL_CLOUD_SILENT_SEC="0")

    assert launcher.label_log()[:1] == ["add 8 облако"], "молчащее окно #5 места не держит"
    assert launcher.labels_of(5) == ["облако"], "а пункт занят, пока метку не снимет диспетчер"


def test_stuck_launch_label_is_removed_on_next_tick(launcher: Cloud) -> None:
    launcher.pool.dispatcher.run("cloud", "1")
    (launcher.fake / "fail-remove-облако-пуск-xhigh").touch()

    launcher.tick()

    assert launcher.labels_of(5) == ["облако", "облако-пуск-xhigh"]
    (launcher.fake / "fail-remove-облако-пуск-xhigh").unlink()
    launcher.tick()
    assert launcher.labels_of(5) == ["облако"], (
        "оставленная метка запуска стартовала бы второе окно"
    )


@pytest.mark.parametrize("answer", ["label-set", "label-not-set", "unknown"])
def test_error_on_launch_label_never_starts_a_second_window(launcher: Cloud, answer: str) -> None:
    """Ошибка ответа GitHub на метку запуска не значит, что метка не встала.

    Метка на issue есть или узнать не вышло — окно могло стартовать: заявка остаётся, метка
    запуска снимается, второго запуска нет. Метки нет — запуска не было: следующий ход повторит.
    """
    launcher.pool.queue("- **#5** [облако] — один пункт облака — **Opus 5.5 `xhigh`**")
    flag = (
        "fail-add-облако-пуск-xhigh"
        if answer == "label-not-set"
        else "fail-late-add-облако-пуск-xhigh"
    )
    (launcher.fake / flag).touch()
    if answer == "unknown":
        (launcher.fake / "fail-issue-view").touch()

    launcher.tick()
    for name in (flag, "fail-issue-view"):
        (launcher.fake / name).unlink(missing_ok=True)
    launcher.tick()

    starts = [line for line in launcher.label_log() if line.startswith("add 5 облако-пуск-")]
    assert launcher.labels_of(5) == ["облако"], "заявка стоит, метка запуска снята"
    assert len(starts) == 1, "на пункт — одно облачное окно"


def test_window_with_human_launches_item_by_command(launcher: Cloud) -> None:
    window = launcher.pool.window()

    done = window.run("cloud-launch", "8", "fable")

    assert done.returncode == 0, done.stderr
    assert launcher.label_log() == [
        "add 8 облако",
        "add 8 облако-пуск-fable",
        "remove 8 облако-пуск-fable",
    ]
    again = window.run("cloud-launch", "8")
    assert again.returncode == 1 and "уже делает облачное окно" in again.stderr
    launcher.pool.dispatcher.run("cloud", "1")
    full = window.run("cloud-launch", "5")
    assert full.returncode == 1 and "предел" in full.stderr
    assert window.run("cloud-launch", "5", "max").returncode == 2
    assert (
        "облачные окна: разом не больше 1; в работе по записям сторожа: #8"
        in window.run("status").stdout
    )
