"""Запуск сервиса речи: `python -m ops.speech` (CMD образа `ops/speech/Dockerfile`).

Отдельный файл, а не `__main__` внутри `service.py`: модуль, запущенный через `-m`,
грузится вторым экземпляром, и исключения движков не совпали бы с теми, что ловит сервис.
"""

from __future__ import annotations

import logging
import os

import uvicorn
from ops.speech.engines import load_engines
from ops.speech.service import Limits, create_app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    limits = Limits.from_env()
    engines = load_engines(os.environ.get("SPEECH_MODELS_DIR", "/models"), limits.transcriptions)
    # Журнал доступа uvicorn не нужен: строку на вызов пишет сервис, без тела запроса.
    uvicorn.run(
        create_app(engines, limits),
        host="0.0.0.0",  # noqa: S104 — порт виден только сети compose, наружу не открыт
        port=8000,
        access_log=False,
    )


if __name__ == "__main__":
    main()
