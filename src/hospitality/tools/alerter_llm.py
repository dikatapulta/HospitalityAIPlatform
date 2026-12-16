"""Модель гостя: бюджет и отказы — линии алертера (issues #103, #374; ERR-OPS-006/009/010).

Три линии по тенанту на снимках ``tools/alerter_metrics.py`` (шаги 5 и 5а в шапке
``tools/alerter.py``): расход дошёл до доли дневного лимита (ERR-OPS-006, прогноз),
провайдер модели отказывает серией (ERR-OPS-009) и бюджет уже исчерпан — бот молчит
(ERR-OPS-010). Близнец ``tools/alerter_mentor.py``: та же логика у «Наставника», свои
тексты.

Все три — алерты состояния по тенанту: одно сообщение на вход и ✅ на выход. У
каждого отеля свой бюджет и свои сутки, поэтому и состояние своё. Тенанта нет в
снимке — «не знаю»: состояние не меняется. Каждая линия — отдельный шаг опроса
(``AlertMonitor._lines``): недоставленное сообщение одной не откатывает другие.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from hospitality.shared.alerting import format_alert
from hospitality.tools.alerter_metrics import TenantBudgetUsage, TenantCallOutcomes

# Коды каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_LLM_BUDGET_NEAR_LIMIT = "ERR-OPS-006"
ERR_LLM_PROVIDER_FAILING = "ERR-OPS-009"
ERR_LLM_BUDGET_EXHAUSTED = "ERR-OPS-010"


@dataclass
class GuestModelLine:
    """Машина линий ERR-OPS-006/009/010 — чистая логика, без I/O."""

    budget_ratio: float
    failure_streak_threshold: int
    # Тенанты, о чьём бюджете уже сказано (issue #103). Множество не растёт без
    # предела — его размер ограничен числом тенантов инсталляции.
    budget_alerted: set[str] = field(default_factory=set)
    # Отказы модели (issue #374). У бюджета хранится последняя увиденная серия:
    # ✅ приходит, когда она уже ноль, а сказать «сколько гостей получили заглушку»
    # нужно именно в нём.
    provider_alerted: set[str] = field(default_factory=set)
    budget_exhausted: dict[str, int] = field(default_factory=dict)

    def evaluate_budget(
        self, usages: list[TenantBudgetUsage], *, environment: str, runbook_url: str
    ) -> list[str]:
        """Расход тенанта дошёл до доли лимита — ERR-OPS-006 (issue #103).

        Одно сообщение на переход через порог и ✅ на возврат ниже (смена
        UTC-суток или поднятый лимит).
        """
        if not 0.0 < self.budget_ratio < 1.0:
            return []  # линия выключена страховочным люком
        messages = []
        for usage in usages:
            if usage.budget_usd <= 0:
                continue  # лимит не задан — сравнивать не с чем
            share = usage.spent_usd / usage.budget_usd
            spent = f"${usage.spent_usd:.2f} из ${usage.budget_usd:.2f}"
            if share < self.budget_ratio:
                if usage.tenant_id not in self.budget_alerted:
                    continue
                self.budget_alerted.discard(usage.tenant_id)
                messages.append(
                    format_alert(
                        error_code=ERR_LLM_BUDGET_NEAR_LIMIT,
                        title="расход LLM снова ниже порога",
                        detail=(
                            f"{spent} ({share:.0%}). Начались новые UTC-сутки или лимит подняли"
                        ),
                        environment=environment,
                        runbook_url=runbook_url,
                        emoji="✅",
                        tenant=usage.tenant_id,
                    )
                )
                continue
            if usage.tenant_id in self.budget_alerted:
                continue
            self.budget_alerted.add(usage.tenant_id)
            messages.append(
                format_alert(
                    error_code=ERR_LLM_BUDGET_NEAR_LIMIT,
                    title=f"дневной бюджет LLM израсходован на {share:.0%}",
                    detail=(
                        f"{spent} за текущие UTC-сутки "
                        f"(порог {self.budget_ratio:.0%}). На 100% бот "
                        "перестаёт отвечать гостям: каждое сообщение уходит "
                        "в эскалацию к персоналу"
                    ),
                    environment=environment,
                    runbook_url=runbook_url,
                    tenant=usage.tenant_id,
                )
            )
        return messages

    def evaluate_provider(
        self, call_outcomes: list[TenantCallOutcomes], *, environment: str, runbook_url: str
    ) -> list[str]:
        """Провайдер LLM отказывает серией — ERR-OPS-009 (issue #374).

        Вход — серия неуспешных вызовов достигла порога, выход (✅) — серия
        обнулилась, то есть после неё прошёл успешный вызов.
        """
        if self.failure_streak_threshold <= 0:
            return []  # линия выключена страховочным люком
        messages = []
        for outcomes in call_outcomes:
            failed = outcomes.provider_errors + outcomes.provider_timeouts
            alerted = outcomes.tenant_id in self.provider_alerted
            if failed == 0 and alerted:
                self.provider_alerted.discard(outcomes.tenant_id)
                messages.append(
                    format_alert(
                        error_code=ERR_LLM_PROVIDER_FAILING,
                        title="модель снова отвечает",
                        detail="последний вызов модели успешен",
                        environment=environment,
                        runbook_url=runbook_url,
                        emoji="✅",
                        tenant=outcomes.tenant_id,
                    )
                )
                continue
            if alerted or failed < self.failure_streak_threshold:
                continue
            self.provider_alerted.add(outcomes.tenant_id)
            messages.append(
                format_alert(
                    error_code=ERR_LLM_PROVIDER_FAILING,
                    title=f"модель не отвечает: {failed} вызова(ов) подряд неуспешны",
                    detail=(
                        f"ошибок провайдера: {outcomes.provider_errors}, таймаутов: "
                        f"{outcomes.provider_timeouts}. Бот не отвечает гостям — каждое "
                        f"сообщение уходит в эскалацию персоналу. {_provider_cause(outcomes)}"
                    ),
                    environment=environment,
                    runbook_url=runbook_url,
                    tenant=outcomes.tenant_id,
                )
            )
        return messages

    def evaluate_exhausted(
        self,
        call_outcomes: list[TenantCallOutcomes],
        usages: list[TenantBudgetUsage],
        *,
        environment: str,
        runbook_url: str,
    ) -> list[str]:
        """Дневной бюджет исчерпан, бот молчит — ERR-OPS-010 (issue #374).

        Продолжение ERR-OPS-006: тот предупреждает на доле лимита, этот говорит,
        что отказы уже идут. Порога нет — первый же отказ значит гостя без
        ответа. Выход (✅) — серия обнулилась: начались новые UTC-сутки или
        после поднятого лимита вызов прошёл.
        """
        spend = {usage.tenant_id: usage for usage in usages}
        messages = []
        for outcomes in call_outcomes:
            tenant_id = outcomes.tenant_id
            rejected = outcomes.budget_rejections
            if rejected > 0:
                alerted = tenant_id in self.budget_exhausted
                self.budget_exhausted[tenant_id] = rejected
                if alerted:
                    continue
                usage = spend.get(tenant_id)
                spent = (
                    f" Расход ${usage.spent_usd:.2f} из ${usage.budget_usd:.2f}."
                    if usage is not None
                    else ""
                )
                messages.append(
                    format_alert(
                        error_code=ERR_LLM_BUDGET_EXHAUSTED,
                        title="дневной бюджет LLM исчерпан, бот молчит",
                        detail=(
                            f"шлюз отверг вызовов подряд: {rejected} — каждое такое "
                            "сообщение гостя ушло в эскалацию персоналу без ответа ИИ."
                            f"{spent} Бюджет обнулится в 00:00 UTC; чтобы бот ответил "
                            "раньше — поднять LLM_TENANT_DAILY_BUDGET_USD"
                        ),
                        environment=environment,
                        runbook_url=runbook_url,
                        tenant=tenant_id,
                    )
                )
                continue
            last_seen = self.budget_exhausted.pop(tenant_id, None)
            if last_seen is None:
                continue
            messages.append(
                format_alert(
                    error_code=ERR_LLM_BUDGET_EXHAUSTED,
                    title="бюджет LLM снова пропускает вызовы",
                    detail=(
                        "начались новые UTC-сутки или лимит подняли; за время отказа "
                        f"шлюз отверг вызовов: не меньше {last_seen}"
                    ),
                    environment=environment,
                    runbook_url=runbook_url,
                    emoji="✅",
                    tenant=tenant_id,
                )
            )
        return messages


def _provider_cause(outcomes: TenantCallOutcomes) -> str:
    """Что проверить человеку: ошибки — баланс и ключ, только таймауты — статус провайдера.

    Алертер модели не знает (#267): провайдер гостя — по ``LLM_MODEL`` в .env
    сервера, поэтому текст называет обоих (#426 §2).
    """
    if outcomes.provider_errors:
        return (
            "Чаще всего кончился баланс или отозван ключ у провайдера модели "
            "гостя (LLM_MODEL в .env: claude-… — Anthropic, gpt-… — OpenAI): "
            "Billing и API keys в Console Anthropic или в OpenAI Platform. "
            "Волна перегрузки провайдера выглядит так же и гаснет сама"
        )
    return (
        "Провайдер не успевает ответить — сбой у провайдера модели гостя "
        "или сети сервера: status.claude.com (Anthropic), "
        "status.openai.com (OpenAI)"
    )
