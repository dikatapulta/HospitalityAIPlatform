"""Приложение нагрузочного стенда (#1753): боевое `create_app()` с подставной моделью.

`LOAD_TRACEMALLOC=1` — ещё и счёт памяти по строкам кода (`tracemalloc`): `GET
/__load/memory?reset=1` запоминает точку отсчёта, `GET /__load/memory` — 25 строк, чья
память выросла больше всего с неё (`?group=traceback` — с цепочкой вызовов). Только стенд:
в боевом приложении этого адреса нет.
"""

from __future__ import annotations

import os
import tracemalloc

from fastapi.responses import PlainTextResponse
from ops.load.fake_model import install

from hospitality.app import create_app

install()
app = create_app()
_baseline: list[tracemalloc.Snapshot] = []

if os.environ.get("LOAD_TRACEMALLOC") == "1":
    tracemalloc.start(8)

    @app.get("/__load/memory", include_in_schema=False)
    async def memory(reset: bool = False, group: str = "lineno") -> PlainTextResponse:
        snapshot = tracemalloc.take_snapshot().filter_traces(
            [tracemalloc.Filter(False, tracemalloc.__file__)]
        )
        if reset or not _baseline:
            _baseline[:] = [snapshot]
            return PlainTextResponse("baseline\n")
        if group != "traceback":
            top = snapshot.compare_to(_baseline[0], "lineno")[:25]
            return PlainTextResponse("\n".join(str(stat) for stat in top) + "\n")
        stats = snapshot.compare_to(_baseline[0], "traceback")[:5]
        blocks = [f"{stat}\n" + "\n".join(stat.traceback.format()) for stat in stats]
        return PlainTextResponse("\n\n".join(blocks) + "\n")
