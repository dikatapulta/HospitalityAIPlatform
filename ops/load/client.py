"""Клиент нагрузки стенда (#1753): сотни гостей и десятки сотрудников разом, по HTTP.

Запускает `ops/load/run.sh` в контейнере сети стенда: так адрес клиента — сосед по
docker-сети, и заголовок `CF-Connecting-IP` (адрес «телефона») приложение принимает,
как от туннеля. Сценарии — `scenarios.py`; здесь — запись каждого запроса (время
ответа, код — `recorder.py`) и итог в JSON для `report.py`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
from ops.load.recorder import Http, Recorder
from ops.load.scenarios import Plan, run_plan


async def main_async(args: argparse.Namespace) -> None:
    seed: dict[str, Any] = json.loads(Path(args.seed).read_text(encoding="utf-8"))
    recorder = Recorder()
    http = Http(args.base_url, recorder)
    try:
        plan = Plan(
            seed=seed,
            minutes=args.minutes,
            http=http,
            poll_factor=args.poll_factor,
            steady=args.steady,
        )
        created = await run_plan(plan)
    finally:
        await http.close()
    async with httpx.AsyncClient(timeout=30) as plain:
        telegram = (await plain.get(f"{args.telegram_url}/stats")).json()
    result = {
        "minutes": args.minutes,
        "summary": recorder.summary(),
        "per_minute": recorder.per_minute(),
        "failures": dict(recorder.failures.most_common(40)),
        "created": created,
        "telegram": telegram,
    }
    Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"client: запросов {sum(len(r) for r in recorder.rows.values())} → {args.out}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", required=True)
    parser.add_argument("--minutes", type=float, default=25)
    parser.add_argument("--out", required=True)
    parser.add_argument("--poll-factor", type=float, default=1.0)
    parser.add_argument("--steady", action="store_true", help="только опросы и фон чата")
    parser.add_argument("--base-url", default="http://app:8000")
    parser.add_argument("--telegram-url", default="http://telegram:8081")
    asyncio.run(main_async(parser.parse_args()))


if __name__ == "__main__":
    main()
