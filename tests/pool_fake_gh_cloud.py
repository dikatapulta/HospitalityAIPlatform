"""Фейковый `gh` для tests/test_pool_cloud.py — запускается как программа, не тест.

Состояние — файлы в $FAKE: issues.json (issue с метками) и prs.json (PR с веткой). Отвечает на
вызовы ops/pool-cloud.sh, снимка сторожа и ops/queue.sh; `--jq` исполняет настоящий jq. Каждый
вызов — строкой «слово слово» в gh.log (как фейк tests/test_pool_spawn.py), правка метки —
строкой «add|remove <issue> <метка>» в labels.log: по ней тест сверяет порядок меток.
Файл-флаг `fail-<действие>` в $FAKE — отказ GitHub на это действие, `fail-late-add-<метка>` —
метка встала, но ответ — ошибка.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

STATE = Path(os.environ["FAKE"])


def opt(args: list[str], name: str) -> str | None:
    return args[args.index(name) + 1] if name in args else None


def load(name: str) -> list[dict[str, Any]]:
    data: list[dict[str, Any]] = json.loads((STATE / name).read_text(encoding="utf-8"))
    return data


def save(name: str, data: list[dict[str, Any]]) -> None:
    (STATE / name).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def out(args: list[str], data: Any) -> None:
    program = opt(args, "--jq")
    if program is None:
        print(json.dumps(data, ensure_ascii=False))
    else:
        subprocess.run(["jq", "-r", program], input=json.dumps(data), text=True, check=True)


def fails(action: str) -> bool:
    return (STATE / f"fail-{action}").exists()


def issue_list(args: list[str]) -> None:
    issues = load("issues.json")
    label = opt(args, "--label")
    if label is not None:
        issues = [i for i in issues if label in [x["name"] for x in i.get("labels", [])]]
    out(args, issues)


def pr_list(args: list[str]) -> None:
    prs = load("prs.json")
    head = opt(args, "--head")
    if head is not None:
        prs = [p for p in prs if p.get("headRefName") == head]
    out(args, prs)


def pr_create(args: list[str]) -> None:
    if fails("pr-create"):
        sys.exit("fake gh: pull request create failed")
    prs = load("prs.json")
    number = max([p["number"] for p in prs] + [900]) + 1
    body = Path(opt(args, "--body-file") or "").read_text(encoding="utf-8")
    prs.append(
        {
            "number": number,
            "title": opt(args, "--title"),
            "body": body,
            "headRefName": opt(args, "--head"),
            "isDraft": False,
            "reviewDecision": None,
            "headRefOid": f"head{number}",
            "createdAt": "2026-12-18T00:00:00Z",
            "closingIssuesReferences": [],
            "reviews": [],
            "author": {"login": "dikatapulta"},
            "isCrossRepository": False,
        }
    )
    save("prs.json", prs)
    print(f"https://github.com/owner/repo/pull/{number}")


def issue_edit(args: list[str]) -> None:
    number = int(args[2])
    add, remove = opt(args, "--add-label"), opt(args, "--remove-label")
    label = add or remove or ""
    if fails(f"{'add' if add else 'remove'}-{label}"):
        sys.exit("fake gh: label edit failed")
    issues = load("issues.json")
    [issue] = [i for i in issues if i["number"] == number]
    names = [x["name"] for x in issue.get("labels", []) if x["name"] != label]
    if add:
        names.append(label)
    issue["labels"] = [{"name": n} for n in names]
    save("issues.json", issues)
    with (STATE / "labels.log").open("a", encoding="utf-8") as log:
        log.write(f"{'add' if add else 'remove'} {number} {label}\n")
    if add and fails(f"late-add-{label}"):  # метка встала, а ответ до скрипта не дошёл
        sys.exit("fake gh: connection reset")


def main(args: list[str]) -> None:
    with (STATE / "gh.log").open("a", encoding="utf-8") as log:
        log.write(" ".join(args[:2]) + "\n")
    if (STATE / "gh-down").exists():
        sys.exit(1)
    call = args[:2]
    if call == ["issue", "list"]:
        issue_list(args)
    elif call == ["pr", "list"]:
        pr_list(args)
    elif call == ["pr", "create"]:
        pr_create(args)
    elif call == ["issue", "edit"]:
        issue_edit(args)
    elif call == ["issue", "comment"]:
        body = Path(opt(args, "--body-file") or "").read_text(encoding="utf-8")
        (STATE / f"comment-{args[2]}.txt").write_text(body, encoding="utf-8")
    elif call == ["issue", "view"]:
        found = [i for i in load("issues.json") if i["number"] == int(args[2])]
        if not found or fails("issue-view"):
            sys.exit("fake gh: no such issue")
        if opt(args, "--json") == "labels":
            out(args, found[0])
        else:
            print("OPEN")
    elif call == ["label", "create"]:
        pass
    else:
        sys.exit(f"fake gh: неизвестный вызов {args}")


if __name__ == "__main__":
    main(sys.argv[1:])
