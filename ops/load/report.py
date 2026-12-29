"""Отчёт нагрузочного прогона (#1753): markdown из файлов `ops/load/run.sh`.

Только стандартная библиотека: запускается на хосте системным python3. Вход — каталог
прогона: client.json (клиент), samples.jsonl (замеры раз в 10 с), db.txt, tags.txt,
msg_keys.txt, orders.txt (сверка по базе).
"""

from __future__ import annotations

import json
import re
import statistics
import sys
from collections import Counter
from pathlib import Path
from typing import Any

_UNITS = {"B": 1 / 2**20, "KiB": 1 / 1024, "MiB": 1.0, "GiB": 1024.0}


def _mib(text: str) -> float:
    match = re.fullmatch(r"([\d.]+)([KMG]?i?B)", text)
    return float(match.group(1)) * _UNITS[match.group(2)] if match else 0.0


def _pct(values: list[float], share: float) -> float:
    ordered = sorted(values)
    return ordered[int(share * (len(ordered) - 1))] if ordered else 0.0


def _requests_table(summary: dict[str, Any]) -> list[str]:
    lines = [
        "| Сценарий | Запросов | Медиана, с | 95 %, с | Худшее, с "
        "| 2xx/3xx | 4xx | 429 | 5xx | сеть |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for name, row in summary.items():
        codes = Counter({int(k): v for k, v in row["statuses"].items()})
        ok = sum(v for k, v in codes.items() if 0 < k < 400)
        client = sum(v for k, v in codes.items() if 400 <= k < 500 and k != 429)
        server = sum(v for k, v in codes.items() if k >= 500)
        lines.append(
            f"| {name} | {row['count']} | {row['p50']} | {row['p95']} | {row['max']} "
            f"| {ok} | {client} | {codes[429]} | {server} | {codes[0]} |"
        )
    return lines


def _timeline(per_minute: dict[str, Any], names: tuple[str, ...]) -> list[str]:
    minutes = sorted({int(m) for name in names for m in per_minute.get(name, {})})
    lines = ["| Сценарий | " + " | ".join(str(m) for m in minutes) + " |"]
    lines.append("|---|" + "---|" * len(minutes))
    for name in names:
        row = per_minute.get(name, {})
        cells = [str(row.get(str(m), {}).get("p95", "")) for m in minutes]
        lines.append(f"| {name} p95 | " + " | ".join(cells) + " |")
    return lines


def _containers(samples: list[dict[str, Any]]) -> list[str]:
    lines = [
        "| Контейнер | Память в начале, МБ | Наибольшая, МБ | В конце, МБ "
        "| Процессор ср./макс., % |",
        "|---|---|---|---|---|",
    ]
    names = sorted({name for s in samples for name in s["containers"]})
    for name in names:
        rows = [s["containers"][name] for s in samples if name in s["containers"]]
        mem = [_mib(r["mem"]) for r in rows]
        cpu = [float(r["cpu"]) for r in rows]
        lines.append(
            f"| {name.removeprefix('necturn-load-')} | {mem[0]:.0f} | {max(mem):.0f} "
            f"| {mem[-1]:.0f} "
            f"| {statistics.mean(cpu):.0f} / {max(cpu):.0f} |"
        )
    return lines


def _lags(created: dict[str, Any], telegram: list[dict[str, Any]]) -> tuple[list[float], int, int]:
    """Отставание «заявка создана → карточка в чате персонала»; пропавшие и двойные карточки."""
    cards = [t for t in telegram if t["method"] == "sendMessage"]
    lags: list[float] = []
    missing = doubled = 0
    for tag, row in created["requests"].items():
        pattern = re.compile(re.escape(tag) + r"(?!\d)")
        hits = [t["at"] for t in cards if pattern.search(t["text"])]
        if not hits:
            missing += 1
            continue
        doubled += len(hits) > 1
        lags.append(min(hits) - row["at"])
    return lags, missing, doubled


def _ramp(out: Path, samples: list[dict[str, Any]]) -> list[str]:
    """Лестница: опросы в N раз чаще — где время ответа и ошибки начинают расти.

    Ступень — два файла `ramp-<N>-a.json` и `-b.json` (два клиента по половине нагрузки);
    время ответа — по худшему из двух клиентов, опросы и отказы — сумма.
    """
    lines = [
        "| Опросы | Как от чатов | Опросов в с | Медиана, с | 95 %, с | Худшее, с "
        "| 5xx и сеть | Процессор app ср., % | Соединений с базой, макс. |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    steps: dict[float, list[dict[str, Any]]] = {}
    for path in out.glob("ramp-*-*.json"):
        factor = float(path.stem.split("-")[1])
        steps.setdefault(factor, []).append(json.loads(path.read_text(encoding="utf-8")))
    for factor, runs in sorted(steps.items()):
        polls = [run["summary"]["guest_poll"] for run in runs if "guest_poll" in run["summary"]]
        if not polls:
            continue
        begin = min(run["created"]["window"][0] for run in runs)
        end = max(run["created"]["window"][1] for run in runs)
        window = [s for s in samples if begin <= s["at"] <= end]
        cpu = [
            float(v["cpu"])
            for s in window
            for k, v in s["containers"].items()
            if k.endswith("app-1")
        ]
        bad = sum(
            n
            for run in runs
            for row in run["summary"].values()
            for code, n in row["statuses"].items()
            if code == "0" or int(code) >= 500
        )
        rate = sum(p["count"] for p in polls) / (end - begin)
        lines.append(
            f"| ×{factor:g} | {300 * factor:.0f} | {rate:.0f} "
            f"| {max(p['p50'] for p in polls)} | {max(p['p95'] for p in polls)} "
            f"| {max(p['max'] for p in polls)} | {bad} "
            f"| {statistics.mean(cpu) if cpu else 0:.0f} "
            f"| {max((s['db_conns'] for s in window), default=0)} |"
        )
    return lines if steps else []


def main(out: Path) -> None:
    client = json.loads((out / "client.json").read_text(encoding="utf-8"))
    samples = [
        json.loads(line) for line in (out / "samples.jsonl").read_text().splitlines() if line
    ]
    db = dict(line.split(" ", 1) for line in (out / "db.txt").read_text().splitlines() if line)
    tags = Counter(line for line in (out / "tags.txt").read_text().splitlines() if line)
    keys = set((out / "msg_keys.txt").read_text().splitlines())
    orders = set((out / "orders.txt").read_text().splitlines())
    created = client["created"]

    print(f"# Нагрузочный прогон — {client['minutes']} мин\n")
    print("## Время ответа и ошибки\n")
    print("\n".join(_requests_table(client["summary"])))
    print("\n## 95 % по минутам (рост к концу — утечка или очередь)\n")
    print("\n".join(_timeline(client["per_minute"], ("guest_poll", "staff_signal", "chat_turn"))))
    print("\n## Контейнеры\n")
    print("\n".join(_containers(samples)))
    print("\n## База и воркер\n")
    print(f"- соединений с базой: наибольшее {max(s['db_conns'] for s in samples)}, "
          f"из них активных разом {max(s['db_active'] for s in samples)}, "
          f"«idle in transaction» {max(s['db_idle_tx'] for s in samples)}")  # fmt: skip
    print(f"- очередь событий воркера: наибольшая {max(s['outbox_pending'] for s in samples)}, "
          f"старейшее ждущее {max(s['outbox_oldest_s'] for s in samples)} с, "
          f"в dead-letter в конце {db.get('outbox_dead', '?')}")  # fmt: skip
    lags, missing, doubled = _lags(created, client["telegram"])
    if lags:
        print(f"- заявка → карточка в чате персонала: медиана {statistics.median(lags):.1f} с, "
              f"95 % {_pct(lags, 0.95):.1f} с, худшее {max(lags):.1f} с; "
              f"без карточки {missing}, карточка дважды {doubled}")  # fmt: skip
    print("\n## Сверка: потеряно и дубли\n")
    claimed = set(created["requests"])
    print(f"- заявки с меткой: клиент получил «создано» {len(claimed)}, в базе {len(tags)}; "
          f"потеряно {len(claimed - set(tags))}, дублей {sum(1 for n in tags.values() if n > 1)}, "
          f"в базе без «создано» у клиента {len(set(tags) - claimed)}")  # fmt: skip
    ok_messages = [m for m, status in created["messages"] if status == 200]
    print(f"- сообщения гостей: ответ 200 у {len(ok_messages)}, из них нет в базе "
          f"{sum(1 for m in ok_messages if m not in keys)}")  # fmt: skip
    print(f"- заказы в номер: принято {len(created['orders'])}, "
          f"нет в базе {len(set(created['orders']) - orders)}")  # fmt: skip
    print(
        f"- записок подписано до конца: клиент {created['memos']}, база {db.get('memos_approved')}"
    )
    print(f"- вызовов подставной модели в журнале: {db.get('llm_calls')}")
    ramp = _ramp(out, samples)
    if ramp:
        print("\n## Лестница: опросы чаще в N раз\n")
        print("\n".join(ramp))
    print("\n## Отказы (первые 40)\n")
    for failure, count in client["failures"].items():
        print(f"- {count} × {failure}")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
