"""Ответы анкеты до заезда пережили свой срок — линия алертера (spec 0104 §4, §6).

Политика гостя обещает: ответы анкеты, в том числе данные документа, стираются, когда они
больше не нужны стойке, — самое позднее в конце дня после даты заезда. Держит обещание шаг
ретеншна воркера; линия смотрит не на прогон, а на результат — канон ERR-OPS-017
(``tools/alerter_retention.py``): насколько самая старая нестёртая анкета отеля пережила срок,
``prearrival_form_overdue_seconds`` из ``/metrics`` (считает ``modules/prearrival``). Больше
суток — алерт: шаг идёт раз в час, и сутки — это уже не короткий простой воркера.

Алерт состояния, по тенанту: одно сообщение на вход и ✅ на выход; отель без просроченных
анкет публикуется нулём. ``/metrics`` не ответил или снимок стёрт — «не знаю», линия молчит.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Final

from hospitality.shared.alerting import format_alert
from hospitality.tools.alerter_retention import read_tenant_series

# Код каталога (docs/runbooks/errors.md, R-8).
ERR_PREARRIVAL_FORM_OVERDUE = "ERR-PREARRIVAL-013"

_SERIES: Final = "prearrival_form_overdue_seconds"
# Запас после срока (spec 0104 §6): шаг ретеншна идёт раз в час.
GRACE_SECONDS: Final = 24 * 3600.0


def read_form_overdue(metrics_text: str) -> dict[str, float]:
    """Просрочка анкет по тенантам из выдачи ``/metrics``."""
    return read_tenant_series(metrics_text, _SERIES)


@dataclass
class PrearrivalFormLine:
    """Машина линии ERR-PREARRIVAL-013 — чистая логика, без I/O."""

    # Тенанты, о которых уже сказано; размер ограничен числом тенантов.
    alerted: set[str] = field(default_factory=set)

    def evaluate(
        self, overdue: dict[str, float] | None, *, environment: str, runbook_url: str
    ) -> list[str]:
        """Сообщения о тенантах, перешедших порог в любую сторону с прошлого опроса."""
        messages = []
        for tenant_id, seconds in sorted((overdue or {}).items()):
            late = seconds > GRACE_SECONDS
            if late == (tenant_id in self.alerted):
                continue
            if late:
                self.alerted.add(tenant_id)
                title = "ответы анкеты до заезда не стёрты в срок"
                detail = (
                    f"самая старая пережила срок на {seconds / 3600:.0f} ч — в ней могут быть "
                    "данные документа гостя, и обещание политики конфиденциальности нарушается. "
                    "Причина — guest_text_retention_failed (step prearrival_forms) в логе worker"
                )
            else:
                self.alerted.discard(tenant_id)
                title = "ответы анкет до заезда снова стираются в срок"
                detail = "просроченных больше суток нет"
            messages.append(
                format_alert(
                    error_code=ERR_PREARRIVAL_FORM_OVERDUE,
                    title=title,
                    detail=detail,
                    environment=environment,
                    runbook_url=runbook_url,
                    tenant=tenant_id,
                    emoji="🔴" if late else "✅",
                )
            )
        return messages
