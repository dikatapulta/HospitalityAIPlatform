"""Логика AI Gateway (Task 0014, FOUNDATION §7.2).

Единственный путь поговорить с LLM: `complete()` внутри `tenant_context(...)`
(P-4). Порядок вызова: резерв бюджета → бюджет тенанта → до `LLM_MAX_ATTEMPTS`
попыток провайдера (ретрай по таймауту и временному отказу — `retry.py`, #409;
между попытками — пауза; с потолком вызывающего `Deadline` — не дольше него,
spec 0055) →
стоимость по прайс-листу → строка `LlmCallLog` + событие `llm_call` в логах →
снятие резерва. Каждый исход — успех, исчерпанные таймауты, ошибка провайдера,
отказ по бюджету, отмена задачи — оставляет строку в журнале (DoD Task 0014; отказ по
бюджету — с issue #374, по журналу алертер видит, что бот замолчал; отмена — `aborted`
со стоимостью резерва, если вызов дошёл до провайдера, #531; оплаченный ответ, который
адаптер не прочитал, — `error` со стоимостью, #426).

Резерв, стоимость и дневной бюджет — в `budget.py` (#272, R-3). Пауза между
попытками — issue #46, ADR-017: без неё все попытки сгорали за доли секунды по
лежащему провайдеру.

Маршрутизации моделей нет (Non-Goal): одна модель `LLM_MODEL`; она обязана
быть в прайс-листе (`price_list.py`), и это проверяется на старте процесса
(`providers.validate_configured_model`, issue #137) — неизвестный id роняет
деплой, а не диалог гостя. Провайдер выводится из модели (ADR-020).
Ожидаемые ошибки — `AppError` с кодами каталога (docs/runbooks/errors.md, R-8).
"""

from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from decimal import Decimal

import structlog

from hospitality.ai.gateway.budget import (
    _compute_cost,
    _ensure_tenant_budget,
    _release_budget_reservation,
    _request_payload,
    _reserve_budget,
    _reserve_usd,
    billed_error_cost,
)
from hospitality.ai.gateway.cancellation import finish_despite_cancel
from hospitality.ai.gateway.deadline import Deadline
from hospitality.ai.gateway.models import LlmCallLog, LlmCallStatus
from hospitality.ai.gateway.provider import (
    LlmProvider,
    LlmProviderError,
    LlmProviderResult,
    LlmProviderTimeoutError,
)
from hospitality.ai.gateway.providers import provider_for_model
from hospitality.ai.gateway.purposes import LlmPurpose, require_purpose
from hospitality.ai.gateway.retry import _retry_pause_seconds, _transient_pause_seconds
from hospitality.ai.gateway.schemas import LlmRequest, LlmResponse
from hospitality.shared.config import get_settings
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_llm_call
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

# Коды каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_AI_PROVIDER_TIMEOUT = "ERR-AI-001"
ERR_AI_PROVIDER_ERROR = "ERR-AI-003"


def compute_prompt_hash(request: LlmRequest) -> str:
    """sha256 канонической сериализации запроса — «версия промпта» (§7.2).

    Сериализация детерминирована (порядок полей модели фиксирован), сам текст
    промпта в журнал не пишется (PII, §7.6) — только хэш.
    """
    return hashlib.sha256(_request_payload(request).encode()).hexdigest()


async def complete(
    request: LlmRequest,
    *,
    provider: LlmProvider | None = None,
    deadline: Deadline | None = None,
) -> LlmResponse:
    """Выполнить вызов LLM от имени текущего тенанта (канонический путь, P-12).

    `provider` переопределяется только в тестах (MockLlmProvider) и композиции;
    бизнес-код зовёт без него — боевой провайдер модели назначения запроса
    (`LLM_MODEL` у гостя, ADR-020; своя модель у наставника, ADR-024).
    Назначение без модели на деплойменте — ERR-AI-006 до резерва и провайдера.
    `deadline` — потолок ожидания вызывающего (spec 0055): попытка обрывается
    в момент потолка, новая не начинается, исход — тот же ERR-AI-001.
    Резерв и журнал — по модели провайдера (`provider.model`, #268): у боевого
    это модель назначения, у подменённого (bake-off) — модель кандидата.
    """
    settings = get_settings()
    purpose = request.purpose
    config = require_purpose(purpose, settings)
    if provider is None:
        provider = provider_for_model(config.model)
    model = provider.model
    prompt_hash = compute_prompt_hash(request)
    tenant_id = current_tenant_id()
    reserve_usd = _reserve_usd(request, model)

    # Резерв — ДО проверки бюджета: иначе собственный вызов остаётся невидимым
    # для параллельных, и проверка снова считает только прошлое (ADR-017).
    reservation_id = await _reserve_budget(reserve_usd, settings, purpose)
    started_at = time.monotonic()
    outcome_logged = False
    provider_called = False
    try:
        try:
            await _ensure_tenant_budget(config.daily_budget_usd, purpose)
        except AppError:
            # Отказ по бюджету — тоже исход вызова (issue #374): без строки журнала
            # его не видел никто — ни алертер (ERR-OPS-010), ни счётчик
            # `llm_calls_total`, а гость тем временем получает заглушку.
            await _log_call(
                provider=provider.name,
                model=model,
                purpose=purpose,
                prompt_hash=prompt_hash,
                status=LlmCallStatus.BUDGET_EXCEEDED,
            )
            outcome_logged = True
            raise

        max_attempts = settings.llm_max_attempts
        result: LlmProviderResult | None = None
        for attempt in range(1, max_attempts + 1):
            provider_called = True
            try:
                result = await _call_provider(provider, request, deadline)
                break
            except LlmProviderTimeoutError:
                logger.warning(
                    "llm_call_timeout",
                    provider=provider.name,
                    attempt=attempt,
                    max_attempts=max_attempts,
                )
                pause = _retry_pause_seconds(attempt, settings)
                # Потолок (spec 0055): паузы и новой попытки гость уже не дождётся.
                out_of_time = deadline is not None and deadline.remaining_seconds() <= pause
                if out_of_time:
                    logger.warning(
                        "llm_call_deadline_reached", provider=provider.name, attempt=attempt
                    )
                if attempt == max_attempts or out_of_time:
                    await _log_call(
                        provider=provider.name,
                        model=model,
                        purpose=purpose,
                        prompt_hash=prompt_hash,
                        status=LlmCallStatus.TIMEOUT,
                        latency_ms=_elapsed_ms(started_at),
                    )
                    outcome_logged = True
                    raise AppError(
                        code=ERR_AI_PROVIDER_TIMEOUT,
                        message="LLM provider did not respond in time",
                        status_code=503,
                    ) from None
                # Пауза перед следующей попыткой (issue #46, ADR-017): без неё
                # все попытки сгорают за доли секунды по лежащему провайдеру.
                await asyncio.sleep(pause)
            except LlmProviderError as error:
                # Временный отказ (обрыв, 429 с `retry-after`, 5xx) — повтор той же
                # лестницей попыток (#409); постоянный — сразу ERR-AI-003.
                transient_pause = _transient_pause_seconds(error, attempt, settings, deadline)
                if transient_pause is not None:
                    logger.warning(
                        "llm_call_retry",
                        provider=provider.name,
                        error_kind=error.kind,
                        attempt=attempt,
                        max_attempts=max_attempts,
                    )
                    await asyncio.sleep(transient_pause)
                    continue
                input_tokens, output_tokens, cost_usd = billed_error_cost(error, model, reserve_usd)
                await _log_call(
                    provider=provider.name,
                    model=model,
                    purpose=purpose,
                    prompt_hash=prompt_hash,
                    status=LlmCallStatus.ERROR,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cost_usd=cost_usd,
                    latency_ms=_elapsed_ms(started_at),
                )
                outcome_logged = True
                logger.warning(
                    "llm_call_failed",
                    provider=provider.name,
                    purpose=purpose,
                    error_kind=error.kind,
                    attempt=attempt,
                    billed=error.billed,
                    cost_usd=str(cost_usd),
                    error=str(error),
                )
                raise AppError(
                    code=ERR_AI_PROVIDER_ERROR,
                    message="LLM provider request failed",
                    status_code=502,
                ) from error
        # Цикл либо присвоил result, либо поднял AppError. Витка хотя бы один:
        # `llm_max_attempts` не бывает меньше 1 — границу держит `Field(ge=1)`
        # в shared/config.py, и негодная настройка не даёт процессу подняться
        # (issue #273), а не доживает до 500 у гостя.
        assert result is not None

        latency_ms = _elapsed_ms(started_at)
        cost_usd = _compute_cost(result)
        call_id = await _log_call(
            provider=provider.name,
            model=result.model,
            purpose=purpose,
            prompt_hash=prompt_hash,
            status=LlmCallStatus.OK,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
            cache_creation_input_tokens=result.cache_creation_input_tokens,
            cache_read_input_tokens=result.cache_read_input_tokens,
        )
        outcome_logged = True
        logger.info(
            "llm_call",
            provider=provider.name,
            model=result.model,
            purpose=purpose,
            prompt_hash=prompt_hash,
            input_tokens=result.input_tokens,
            cache_creation_input_tokens=result.cache_creation_input_tokens,
            cache_read_input_tokens=result.cache_read_input_tokens,
            output_tokens=result.output_tokens,
            cost_usd=str(cost_usd),
            latency_ms=latency_ms,
            # Обрыв лимитом и отказ модели видны по логам у любого назначения (#236).
            stop_reason=result.stop_reason,
        )
        return LlmResponse(
            call_id=call_id,
            text=result.text,
            model=result.model,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
            prompt_hash=prompt_hash,
            cache_creation_input_tokens=result.cache_creation_input_tokens,
            cache_read_input_tokens=result.cache_read_input_tokens,
            tool_calls=result.tool_calls,
            stop_reason=result.stop_reason,
        )
    except asyncio.CancelledError:
        if not outcome_logged:
            await log_aborted_call(
                provider=provider.name,
                model=model,
                purpose=purpose,
                prompt_hash=prompt_hash,
                cost_usd=reserve_usd if provider_called else Decimal(0),
                started_at=started_at,
                tenant_id=tenant_id,
            )
        raise
    finally:
        # Резерв снимается ПОСЛЕ записи исхода в журнал (все пять исходов пишут
        # строку до выхода из try): между «резерва больше нет» и «расход виден»
        # не остаётся окна, в котором вызов невидим обеим проверкам. Под щитом:
        # отмена anyio повторилась бы на `await`, и резерв висел бы до конца аренды.
        await finish_despite_cancel(
            _release_budget_reservation(reservation_id), tenant_id=tenant_id
        )


async def log_aborted_call(
    *,
    provider: str,
    model: str,
    purpose: LlmPurpose,
    prompt_hash: str,
    cost_usd: Decimal,
    started_at: float,
    tenant_id: uuid.UUID,
) -> None:
    """Вызов оборвала отмена задачи (клиент ушёл, процесс останавливается): строка
    `aborted` под щитом от отмены (#531). Провайдер мог уже отвечать — вызывающий
    передаёт стоимость резерва, верхнюю границу; до провайдера не дошло — 0."""
    logger.warning("llm_call_aborted", provider=provider, purpose=purpose)
    await finish_despite_cancel(
        _log_call(
            provider=provider,
            model=model,
            purpose=purpose,
            prompt_hash=prompt_hash,
            status=LlmCallStatus.ABORTED,
            cost_usd=cost_usd,
            latency_ms=_elapsed_ms(started_at),
        ),
        tenant_id=tenant_id,
    )


async def _log_call(
    *,
    provider: str,
    model: str,
    purpose: LlmPurpose,
    prompt_hash: str,
    status: LlmCallStatus,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cost_usd: Decimal = Decimal(0),
    latency_ms: int = 0,
    cache_creation_input_tokens: int = 0,
    cache_read_input_tokens: int = 0,
) -> uuid.UUID:
    """Записать вызов в `LlmCallLog` — отдельной короткой транзакцией
    (сетевые вызовы провайдера не живут внутри транзакции БД)."""
    # Метрики §10.7 — та же единая точка всех исходов, что и журнал (Task 0018).
    record_llm_call(
        model=model,
        status=status.value,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=cost_usd,
    )
    correlation_id = structlog.contextvars.get_contextvars().get("correlation_id")
    call = LlmCallLog(
        correlation_id=correlation_id if isinstance(correlation_id, str) else None,
        purpose=purpose,
        provider=provider,
        model=model,
        prompt_hash=prompt_hash,
        status=status,
        input_tokens=input_tokens,
        cache_creation_input_tokens=cache_creation_input_tokens,
        cache_read_input_tokens=cache_read_input_tokens,
        output_tokens=output_tokens,
        cost_usd=cost_usd,
        latency_ms=latency_ms,
    )
    async with session_scope() as session:
        session.add(call)
        await session.flush()
    return call.id


async def _call_provider(
    provider: LlmProvider, request: LlmRequest, deadline: Deadline | None
) -> LlmProviderResult:
    """Одна попытка; с потолком (spec 0055) — не дольше остатка его времени.

    Обрыв по потолку — тот же таймаут попытки, дальше его разбирает цикл
    `complete()`. Обрывается только сетевой вызов: записи в БД шлюза и
    исполнение инструментов хода лежат вне этого окна.
    """
    if deadline is None:
        return await provider.complete(request)
    remaining = deadline.remaining_seconds()
    if remaining <= 0:
        raise LlmProviderTimeoutError("call deadline already passed")
    try:
        async with asyncio.timeout(remaining):
            return await provider.complete(request)
    except TimeoutError:
        raise LlmProviderTimeoutError("call deadline reached") from None


def _elapsed_ms(started_at: float) -> int:
    return round((time.monotonic() - started_at) * 1000)
