"""Фейковый `gh` для tests/test_pool_merge.py — запускается как программа, не тест.

Состояние PR — $FAKE_GH_DIR/pr-<N>.json, каждый вызов — строкой в calls.jsonl вместе
с GH_CONFIG_DIR (чьим аккаунтом вызван). Отвечает ровно на запросы ops/pool-merge.sh:
поля `--json` выбирают ответ, `--jq` не исполняется — ответ уже в его формате. Исключение —
GraphQL о прогонах CI (ops/pool-merge-check.sh): там `--jq` исполняет настоящий jq.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

STATE_DIR = Path(os.environ["FAKE_GH_DIR"])


def opt(args: list[str], name: str) -> str | None:
    return args[args.index(name) + 1] if name in args else None


def load(number: str) -> dict[str, Any]:
    state: dict[str, Any] = json.loads((STATE_DIR / f"pr-{number}.json").read_text())
    return state


def save(number: str, state: dict[str, Any]) -> None:
    (STATE_DIR / f"pr-{number}.json").write_text(json.dumps(state))


def pr_view(number: str, fields: str | None) -> None:
    """«Вердикт» — последний review не-комментарий, «одобренная» — commit живого approve."""
    s = load(number)
    if fields == "state,isDraft,reviewDecision,reviews,headRefOid":
        draft = str(s["draft"]).lower()
        print(s["state"], draft, s["decision"], s["verdict"], s["approved"], s["head"])
    elif fields == "author,isCrossRepository":  # свои авторы — ops/pool-trust.sh
        print(s.get("author", "dikatapulta"), str(s.get("cross", False)).lower())
    else:
        sys.exit(f"fake gh: нет ответа на поля {fields}")


def ci_runs(checks: str | list[Any]) -> list[list[Any]]:
    """Прогоны CI головы: [id, итог прогона, итог check], None — не закончен. Строка — один прогон,
    чьи необязательные задачи ещё идут."""
    if isinstance(checks, str):
        return [[1, None, None if checks == "pending" else checks.upper()]]
    return checks


def check_suites(number: str, jq_program: str) -> None:
    """GraphQL `pr_check`: ответ в форме GitHub, `--jq` исполняет настоящий jq."""
    s = load(number)
    runs = ci_runs(s["checks"].pop(0) if len(s["checks"]) > 1 else s["checks"][0])
    if any(check for _, _, check in runs):  # пока воркер ждал check, человек что-то поменял в PR
        s.update(s.pop("after_check", {}))
    s["served"] = runs
    save(number, s)
    nodes = [
        {
            "conclusion": conclusion,
            "workflowRun": {"databaseId": run, "workflow": {"name": "CI"}},
            "checkRuns": {"nodes": [{"conclusion": check}] if check else []},
        }
        for run, conclusion, check in runs
    ]
    # Чужие проверки головы: приложение без прогона и другой workflow — итогом не считаются.
    nodes += [
        {"conclusion": None, "workflowRun": None, "checkRuns": {"nodes": []}},
        {
            "conclusion": "FAILURE",
            "workflowRun": {"databaseId": 99, "workflow": {"name": "Smoke"}},
            "checkRuns": {"nodes": [{"conclusion": "FAILURE"}]},
        },
    ]
    answer = {"pullRequest": {"headRefOid": s["head"]}, "object": {"checkSuites": {"nodes": nodes}}}
    subprocess.run(
        ["jq", "-r", jq_program],
        input=json.dumps({"data": {"repository": answer}}),
        text=True,
        check=True,
    )


def update_branch(number: str) -> None:
    """Как GitHub: голова PR — заранее приготовленный тестом merge-коммит, approve снят."""
    s = load(number)
    if not s.get("update_to"):
        sys.exit("fake gh: update-branch failed")
    origin = (STATE_DIR / "origin").read_text()
    ref = f"refs/pull/{number}/head"
    subprocess.run(["git", "--git-dir", origin, "update-ref", ref, s["update_to"]], check=True)
    s.update(head=s["update_to"], update_to=None, decision="REVIEW_REQUIRED", approved="NONE")
    if s["verdict"] == "APPROVED":
        s["verdict"] = "DISMISSED"
    save(number, s)


def review(number: str, args: list[str]) -> None:
    """POST .../reviews аккаунтом ревьюера: последний review становится вердиктом."""
    if (STATE_DIR / "api_fails").exists():
        sys.exit("fake gh: HTTP 401")
    s = load(number)
    fields = dict(a.split("=", 1) for a in args if "=" in a)
    if fields["event"] == "APPROVE":
        s.update(decision="APPROVED", verdict="APPROVED", approved=fields["commit_id"])
    else:
        s.update(decision="CHANGES_REQUESTED", verdict="CHANGES_REQUESTED")
    save(number, s)


def merge(number: str, match_head: str | None) -> None:
    s = load(number)
    if match_head != s["head"]:
        sys.exit("fake gh: head mismatch")
    if s["draft"] or s["decision"] != "APPROVED":
        sys.exit("fake gh: merge blocked")
    # Как GitHub (27.11, #1170): решает check самого нового прогона, отменённого тоже.
    newest = [check for _, _, check in sorted(s["served"], key=lambda r: r[0]) if check][-1]
    if newest != "SUCCESS":
        sys.exit("fake gh: the base branch policy prohibits the merge")
    s["state"] = "MERGED"
    save(number, s)


def rerun(run: str) -> None:
    """Перезапуск прогона: дальше pr_check отвечает приготовленными тестом checks."""
    [path] = STATE_DIR.glob("pr-*.json")
    number = path.stem.removeprefix("pr-")
    s = load(number)
    if "after_rerun" not in s:
        sys.exit(f"fake gh: run {run} cannot be rerun")
    s["checks"] = s.pop("after_rerun")
    save(number, s)


def main(args: list[str]) -> None:
    with (STATE_DIR / "calls.jsonl").open("a") as log:
        call = {"args": args, "config": os.environ.get("GH_CONFIG_DIR", "")}
        log.write(json.dumps(call) + "\n")
    if args[:2] == ["repo", "view"]:
        print("owner/repo")
    elif args[:2] == ["pr", "view"]:
        pr_view(args[2], opt(args, "--json"))
    elif args[:2] == ["pr", "update-branch"]:
        update_branch(args[2])
    elif args[:2] == ["pr", "merge"]:
        merge(args[2], opt(args, "--match-head-commit"))
    elif args[:2] == ["pr", "comment"]:
        pass
    elif args[:2] == ["run", "rerun"]:
        rerun(args[2])
    elif args[:2] == ["api", "graphql"]:
        fields = dict(a.split("=", 1) for a in args if "=" in a)
        check_suites(fields["pr"], opt(args, "--jq") or ".")
    elif args[:1] == ["api"]:
        [path] = [a for a in args if a.startswith("repos/")]  # repos/<o>/<r>/pulls/<N>/reviews
        review(path.split("/")[-2], args)
    else:
        sys.exit(f"fake gh: неизвестный вызов {args}")


if __name__ == "__main__":
    main(sys.argv[1:])
