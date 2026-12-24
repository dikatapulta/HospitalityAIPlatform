"""Поддельный Telegram Bot API нагрузочного стенда (#1753).

Воркер стенда шлёт уведомления персоналу сюда (`TELEGRAM_API_BASE_URL`, настройка
«только для локального стенда» в `shared/config.py`): каждый вызов отвечает «ok»,
как Bot API, и запоминается со временем прихода. `GET /stats` отдаёт журнал —
по нему клиент нагрузки считает отставание воркера (заявка создана → карточка в
чате) и сверяет, что ни одна заявка не потерялась и не пришла дважды.
"""

from __future__ import annotations

import itertools
import time
from typing import Any

from fastapi import FastAPI, Request

app = FastAPI()
_ids = itertools.count(1)
_journal: list[dict[str, Any]] = []


@app.post("/bot{token}/{method}")
async def bot_method(token: str, method: str, request: Request) -> dict[str, Any]:
    body: dict[str, Any] = await request.json()
    message_id = next(_ids)
    _journal.append({"at": time.time(), "method": method, "text": str(body.get("text", ""))[:300]})
    chat = {"id": body.get("chat_id", 0), "type": "group"}
    return {
        "ok": True,
        "result": {"message_id": message_id, "chat": chat, "date": int(time.time())},
    }


@app.get("/stats")
async def stats() -> list[dict[str, Any]]:
    return _journal
