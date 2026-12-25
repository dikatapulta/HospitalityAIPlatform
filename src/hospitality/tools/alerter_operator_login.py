"""Вход оператора платформы — линия алертера ERR-OPS-027 (issue #1194, spec 0097 §2).

Уведомление основателю о входе суперадмина идёт через outbox отеля в той же
транзакции, что вход. У входа оператора отеля нет, а outbox тенантный, поэтому вход
оператора приложение считает счётчиком ``operator_logins_total{outcome}``, а эта
линия превращает его прирост в сообщение: ``ok`` — оператор вошёл в панель,
``bad_code`` — пароль оператора верный, а код из приложения нет: пароль знает кто-то
без телефона. Вход ничего в отелях не меняет, поэтому задержка до опроса допустима.

Линия поштучная: каждый прирост — сообщение, без cooldown и без ✅ — входы редки,
и каждый должен быть виден. Первый опрос — только базовая линия; счётчик меньше
прежнего — приложение перезапустилось, прирост считается с нуля. ``/metrics`` не
ответил — None: линия молчит и базовую линию не трогает. Серия появляется после
первого входа, поэтому её отсутствие при ответившем ``/metrics`` — ноль.
"""

from __future__ import annotations

from dataclasses import dataclass

from hospitality.shared.alerting import format_alert

# Код каталога (docs/runbooks/errors.md, R-8).
ERR_OPERATOR_LOGIN = "ERR-OPS-027"

_SERIES_PREFIX = "operator_logins_total{"
_OUTCOMES = ("ok", "bad_code", "rejected")


def read_operator_logins(metrics_text: str) -> dict[str, float]:
    """Счётчики входа оператора по исходу из выдачи ``/metrics``; нет серии — 0."""
    totals = dict.fromkeys(_OUTCOMES, 0.0)
    for line in metrics_text.splitlines():
        if not line.startswith(_SERIES_PREFIX):
            continue
        for outcome in _OUTCOMES:
            if f'outcome="{outcome}"' in line:
                totals[outcome] += float(line.rsplit(" ", 1)[-1])
    return totals


@dataclass
class OperatorLoginLine:
    """Состояние линии — счётчики прошлого опроса."""

    last_totals: dict[str, float] | None = None

    def evaluate(
        self, totals: dict[str, float] | None, *, environment: str, runbook_url: str
    ) -> list[str]:
        """Сообщения о входах и о верном пароле с неверным кодом с прошлого опроса."""
        if totals is None:
            return []
        previous = self.last_totals
        self.last_totals = dict(totals)
        if previous is None:
            return []  # первый опрос — только базовая линия
        messages: list[str] = []
        logins = _growth(totals, previous, "ok")
        if logins > 0:
            messages.append(
                format_alert(
                    error_code=ERR_OPERATOR_LOGIN,
                    title="вход в панель оператора",
                    detail=(
                        f"входов с прошлой проверки: {logins:g}. Если это не вы — "
                        "сменить пароль и код оператора, шаги по ссылке ниже"
                    ),
                    environment=environment,
                    runbook_url=runbook_url,
                    emoji="🔐",
                )
            )
        bad_codes = _growth(totals, previous, "bad_code")
        if bad_codes > 0:
            messages.append(
                format_alert(
                    error_code=ERR_OPERATOR_LOGIN,
                    title="пароль оператора верный, код из приложения — нет",
                    detail=(
                        f"таких попыток с прошлой проверки: {bad_codes:g}. Пароль оператора "
                        "знает кто-то без телефона — сменить пароль, шаги по ссылке ниже"
                    ),
                    environment=environment,
                    runbook_url=runbook_url,
                    emoji="⚠️",
                )
            )
        return messages


def _growth(totals: dict[str, float], previous: dict[str, float], outcome: str) -> float:
    total = totals.get(outcome, 0.0)
    delta = total - previous.get(outcome, 0.0)
    return total if delta < 0 else delta
