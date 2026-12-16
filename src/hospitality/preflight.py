"""Проверки конфигурации до запуска процесса (issue #267).

Список проверок, которые обязаны отработать ДО запуска ЛЮБОЙ команды образа, —
и единственное место, куда добавляется новая (P-12). Зовут его три точки:

- ENTRYPOINT образа (`ops/entrypoint.sh`) — ДО `exec` рабочей команды;
- `app.py` и `worker.py` — на сборке своего composition root'а.

«Любой команды» — это и есть граница списка, и одна проверка старта за ней
осталась намеренно: `alerting_configured()` (`shared/alerting.py`) тоже валит
старт на полузаполненной паре `TELEGRAM_ALERT_*`, но возвращает `bool`, по
которому воркер ветвится (строить отправитель или нет). Перенос сюда её не
перенёс бы, а расщепил, и заодно распространил бы на `app`, `alembic` и сид,
чего сегодня нет; дыры класса #267 у неё тоже нет — оба её вызывающих
(`worker.py`, `tools/alerter.py`) одноконтурны, без супервизора над рабочим
процессом. Не нашёл проверку здесь — значит она либо в этом исключении, либо
её и правда нет (ревью PR #282).

Почему мало одних composition root'ов. `SystemExit` роняет ПРОЦЕСС, в котором
исполняется, а `uvicorn --reload` (цель `dev`) и `uvicorn --workers N` (в CMD цели
`production` его нет с #53) держат над рабочим процессом собственного родителя-супервизора:
родитель `SystemExit` ребёнка не наследует. Замер на ветке issue #267 — 8
перезапусков детей за 25 с при живом родителе; контейнер числится живым, и
`docker compose up --wait` ждёт healthcheck до таймаута вместо мгновенного
падения. ENTRYPOINT исполняет проверки в том процессе, который и станет PID 1
контейнера, поэтому провал — это выход контейнера с кодом 1 при любой команде.

Зачем тогда вызовы в composition root'ах остались: вне контейнера (`uvicorn`
руками, `pytest`, разовый скрипт) ENTRYPOINT'а нет, а подняться с негодной
конфигурацией не вправе ни один процесс.
"""

from __future__ import annotations

from hospitality.ai.gateway.api import validate_configured_model
from hospitality.shared.config import (
    InvalidFileEncryptionKeyError,
    InvalidStaffPushConfigError,
    file_encryption_key_bytes,
    get_settings,
    staff_push_vapid_key_bytes,
)


def run_preflight() -> None:
    """Прогоняет проверки конфигурации; негодная настройка = отказ старта."""
    # Сборка Settings — сама по себе проверка: границы значений стоят на полях
    # (`llm_max_attempts` с `ge=1`, issue #273), и невозможная настройка падает
    # здесь ошибкой pydantic с именем поля и границей — а не глубже в коде на
    # `assert`, то есть 500-кой у гостя. Тот же канон, что у `log_level`
    # (`Literal` вместо `str`, shared/config.py).
    settings = get_settings()
    validate_configured_model()
    # Ключ шифрования файлов (spec 0047): негодный — отказ старта, а не первая
    # загрузка гостя. Сообщение без значения — это секрет.
    try:
        file_encryption_key_bytes(settings)
    except InvalidFileEncryptionKeyError as exc:
        raise SystemExit(f"Конфигурация негодна: {exc} (docs/runbooks/secrets.md)") from None
    # Ключ и контакт веб-пуша (spec 0050 §8): негодные — отказ старта, а не
    # тихо не доходящие до телефонов уведомления. Сообщение без значения ключа.
    try:
        staff_push_vapid_key_bytes(settings)
    except InvalidStaffPushConfigError as exc:
        raise SystemExit(f"Конфигурация негодна: {exc} (docs/runbooks/secrets.md)") from None


if __name__ == "__main__":  # pragma: no cover — точка входа процесса
    run_preflight()
