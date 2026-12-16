"""Деньги вызова LLM: стоимость, резерв и дневной бюджет назначения (ADR-017).

Вынесено из `service.py` по R-3 (#272): там — порядок вызова `complete()`,
здесь — всё, что считает деньги вызова. Общее для `complete()`, потока
(`streaming.py`) и эмбеддингов (`embeddings.py`).

Резерв — issue #46, ADR-017: без него бюджет видел только уже записанные
вызовы, и параллельные ходы гостей проходили проверку все разом (TOCTOU).
Каноническая сериализация запроса живёт здесь же, а не в `service.py`: по ней
считаются и резерв, и хэш промпта (`service.compute_prompt_hash`), а
`service.py` импортирует этот файл, не наоборот.

Тот же дневной расход, по которому работает отказ, публикуется наружу
метриками (`refresh_budget_metrics`): исчерпание бюджета обязано быть видно
до того, как оно случится (issue #103, алерт ERR-OPS-006).
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta
from decimal import ROUND_UP, Decimal

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.ai.gateway.models import LlmBudgetReservation, LlmCallLog
from hospitality.ai.gateway.price_list import (
    MODEL_CACHE_PRICING_USD_PER_MTOK,
    MODEL_PRICING_USD_PER_MTOK,
    long_prompt_pricing,
)
from hospitality.ai.gateway.provider import LlmProviderError, LlmProviderResult
from hospitality.ai.gateway.purposes import LlmPurpose, purpose_settings
from hospitality.ai.gateway.schemas import LlmRequest
from hospitality.platform.models import Tenant
from hospitality.shared.config import Settings, get_settings
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import set_llm_daily_budget
from hospitality.shared.tenancy import tenant_context

logger = get_logger(module=__name__)

# Код каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_AI_BUDGET_EXCEEDED = "ERR-AI-002"

_TOKENS_PER_MTOK = Decimal(1_000_000)
_CENT_FRACTION = Decimal("0.000001")  # шаг NUMERIC(12,6) — точность денег в БД

# Резерв бюджета (issue #46, ADR-017). Токенов входа заранее никто не знает,
# поэтому оценка идёт по длине сериализованного запроса: 2 символа на токен —
# пессимистично для латиницы (~4 символа на токен), близко к правде для
# кириллицы и, вероятно, занижает казахский, где токенов на тот же текст
# выходит больше. Занижение входа не делает резерв заниженным: его размер
# определяет ВЫХОД, который резервируется целиком по `max_tokens` (1024 токена
# у типового хода против ~300 фактических), и этот запас перекрывает
# недооценку входа с лихвой. Число «символов на токен» — инженерная оценка без
# документа-владельца: эта константа и есть его единственное место истины,
# ADR-017 объясняет почему (ADR-010 — про языки golden-set, плотности
# токенизации он не касается). Расходится с фактом — считать токенизатором
# («Пересмотреть» ADR-017).
_RESERVE_CHARS_PER_TOKEN = Decimal(2)
# Картинка во входе (spec 0049 Р-13) — верх документации Anthropic: больше
# 4 784 визуальных токенов картинка не стоит ни на одной модели, крупную модель
# уменьшает сама (platform.claude.com/docs/en/build-with-claude/vision, сверено
# 29.10.2026). Фото реквизитов хранится со стороной ≤ 1600 px — ~3 400 токенов.
_RESERVE_TOKENS_PER_IMAGE = Decimal(4784)
# Запас аренды поверх худшего вызова (все попытки + все паузы): резерв держится
# чуть дольше самого вызова, чтобы гонку не открыла собственная арифметика.
_RESERVATION_LEASE_MARGIN_SECONDS = 30.0


def _request_payload(request: LlmRequest) -> str:
    """Каноническая сериализация запроса — одна на хэш промпта и оценку резерва.

    Картинки входят отпечатками sha256 и только когда они есть: хэш запроса без
    картинок прежний, а мегабайты base64 не раздувают оценку резерва — у картинок
    своя (`_image_count`).
    """
    payload = request.model_dump_json(include={"system", "messages", "tools", "forced_tool"})
    digests = [image.sha256 for message in request.messages for image in message.images]
    return payload + json.dumps({"images": digests}) if digests else payload


def _image_count(request: LlmRequest) -> int:
    return sum(len(message.images) for message in request.messages)


def _compute_cost(result: LlmProviderResult) -> Decimal:
    pricing = MODEL_PRICING_USD_PER_MTOK.get(result.model)
    if pricing is None:
        # Страховка на случай провайдера, собранного мимо прайс-листа (адаптер,
        # созданный конструктором напрямую): `build_provider` модель вне
        # прайс-листа не собирает, а у боевого пути эту ветку закрывает ещё и
        # `validate_configured_model` на старте. Ошибка конфигурации/программиста,
        # не бизнес-ошибка: наружу — 500.
        raise ValueError(
            f"model {result.model!r} is missing from MODEL_PRICING_USD_PER_MTOK: "
            "стоимость каждого вызова обязана считаться (FOUNDATION 7.2)"
        )
    # Длинный запрос (Haiku 5.5 выше 100 тыс. токенов) платит по своей строке — весь.
    long_prompt = long_prompt_pricing(result.model, result.input_tokens)
    input_price, output_price = long_prompt.price if long_prompt is not None else pricing
    cached = result.cache_creation_input_tokens + result.cache_read_input_tokens
    total = (
        Decimal(result.input_tokens - cached) * input_price
        + Decimal(result.output_tokens) * output_price
    )
    if cached:
        # Доли входа по цене кэша (issue #138): запись — 1,25×, чтение — 0,1× у
        # моделей прайс-листа. Цены нет — та же ошибка конфигурации, что выше:
        # тест прайс-листа держит строку кэша у каждой модели Anthropic.
        cache_pricing = (
            long_prompt.cache_price
            if long_prompt is not None
            else MODEL_CACHE_PRICING_USD_PER_MTOK.get(result.model)
        )
        if cache_pricing is None:
            raise ValueError(
                f"model {result.model!r} returned cache tokens but is missing from "
                "MODEL_CACHE_PRICING_USD_PER_MTOK"
            )
        write_price, read_price = cache_pricing
        total += (
            Decimal(result.cache_creation_input_tokens) * write_price
            + Decimal(result.cache_read_input_tokens) * read_price
        )
    return total / _TOKENS_PER_MTOK


def billed_error_cost(
    error: LlmProviderError, model: str, reserve_usd: Decimal
) -> tuple[int, int, Decimal]:
    """Токены и стоимость строки `error` (#426 §1): вызов не оплачен — нули; оплачен
    и провайдер прислал `usage` — по прайс-листу; оплачен без `usage` — резерв."""
    if not error.billed:
        return 0, 0, Decimal(0)
    if error.input_tokens is None or error.output_tokens is None:
        return 0, 0, reserve_usd
    paid = LlmProviderResult(
        text="", model=model, input_tokens=error.input_tokens, output_tokens=error.output_tokens
    )
    return error.input_tokens, error.output_tokens, _compute_cost(paid)


def _reserve_usd(request: LlmRequest, model: str) -> Decimal:
    """Во сколько худшем случае обойдётся ОДИН вызов этого запроса моделью `model` (ADR-017).

    Выход берётся целиком по `max_tokens` (больше модель вернуть не может),
    вход — оценкой по длине сериализованного запроса.

    Цена — из прайс-листа для модели, которой вызов будет исполнен (ADR-024: у
    наставника `gpt-6-luna` в ~20 раз дешевле Sonnet 5 по выходу, и резерв по
    гостевой цене завышал бы и его, и стоимость строки `aborted`). `complete()`
    передаёт модель провайдера (`LlmProvider.model`, #268): кандидат bake-off'а
    дороже `LLM_MODEL` резервируется по своей цене, а не занижается. Поток
    передаёт модель назначения — у его порта модели нет, а подменяют его
    провайдера только Fake-адаптеры тестов.
    """
    chars = len(_request_payload(request))
    images = _image_count(request)
    input_price, output_price = _reserve_pricing(model, _reserve_input_tokens(chars, images))
    return _reserve_amount(
        chars=chars,
        input_price=input_price,
        output_tokens=request.max_tokens,
        output_price=output_price,
        images=images,
    )


def _reserve_amount(
    *, chars: int, input_price: Decimal, output_tokens: int, output_price: Decimal, images: int = 0
) -> Decimal:
    """Резерв по длине входа (символов / 2, ADR-017), картинкам и всему выходу — общая
    арифметика чата, потока и эмбеддингов (у эмбеддингов выхода нет)."""
    input_tokens = _reserve_input_tokens(chars, images)
    total = (input_tokens * input_price + Decimal(output_tokens) * output_price) / (
        _TOKENS_PER_MTOK
    )
    # Округление вверх: резерв в ноль не схлопывается даже у самого короткого запроса.
    return total.quantize(_CENT_FRACTION, rounding=ROUND_UP)


def _reserve_input_tokens(chars: int, images: int) -> Decimal:
    return Decimal(chars) / _RESERVE_CHARS_PER_TOKEN + images * _RESERVE_TOKENS_PER_IMAGE


def _reserve_pricing(model: str, input_tokens: Decimal) -> tuple[Decimal, Decimal]:
    """Цена для резерва: строка прайс-листа под модель вызова, а у модели с ценой
    по длине запроса (`LONG_PROMPT_PRICING`) — по оценке входа: оценка выше порога
    резервирует по дорогой строке.

    Ветка `max(...)` — не про bake-off, а про то, что функция обязана вернуть
    число: `_compute_cost` с его `ValueError` здесь неуместен (исход вызова ещё
    неизвестен, ронять ход гостя не на чем). В боевом процессе она недостижима —
    `validate_configured_model()` (#137) не даёт подняться с моделью вне
    прайс-листа; сработать она может только там, где composition root'а нет
    (тесты, разовые скрипты), и тогда берёт самую дорогую строку, чтобы
    неизвестность не оборачивалась заниженным резервом.
    """
    long_prompt = long_prompt_pricing(model, input_tokens)
    if long_prompt is not None:
        return long_prompt.price
    pricing = MODEL_PRICING_USD_PER_MTOK.get(model)
    if pricing is not None:
        return pricing
    return (
        max(price for price, _ in MODEL_PRICING_USD_PER_MTOK.values()),
        max(price for _, price in MODEL_PRICING_USD_PER_MTOK.values()),
    )


def _reservation_lease_seconds(settings: Settings) -> float:
    """Срок аренды резерва — худший вызов целиком: все попытки, все паузы, запас.

    Пауза — не дольше одной попытки (`LLM_TIMEOUT_SECONDS`): и расчётная, и по
    `retry-after` провайдера (`retry.py`, #409). Расчётная бывает короче, но
    `retry-after` её удлиняет, поэтому в аренду каждая пауза входит потолком.
    """
    attempts = settings.llm_max_attempts
    pauses = attempts - 1
    return settings.llm_timeout_seconds * (attempts + pauses) + _RESERVATION_LEASE_MARGIN_SECONDS


async def _reserve_budget(
    amount_usd: Decimal, settings: Settings, purpose: LlmPurpose
) -> uuid.UUID:
    """Занять место в дневном бюджете назначения на время вызова (issue #46, ADR-017)."""
    now = utc_now()
    reservation = LlmBudgetReservation(
        amount_usd=amount_usd,
        purpose=purpose,
        reserved_until=now + timedelta(seconds=_reservation_lease_seconds(settings)),
    )
    async with session_scope() as session:
        # Гигиена на своём же пути, без отдельной фоновой задачи (NG-8):
        # истёкшие резервы бюджет уже не держат, и место занимать им незачем.
        await session.execute(
            delete(LlmBudgetReservation).where(LlmBudgetReservation.reserved_until <= now)
        )
        session.add(reservation)
        await session.flush()
    return reservation.id


async def _release_budget_reservation(reservation_id: uuid.UUID) -> None:
    """Снять резерв: расход этого вызова уже записан в журнал (или его не было).

    Сбой снятия не имеет права подменить собой исход вызова — гость получил бы
    ошибку БД вместо ответа модели. Поэтому здесь только предупреждение:
    незакрытый резерв всё равно перестанет держать бюджет по истечении аренды.
    """
    try:
        async with session_scope() as session:
            await session.execute(
                delete(LlmBudgetReservation).where(LlmBudgetReservation.id == reservation_id)
            )
    except Exception:
        logger.warning("llm_budget_reservation_release_failed", exc_info=True)


def _utc_day_start() -> datetime:
    """Начало текущих UTC-суток — окно, в котором считается дневной бюджет."""
    return utc_now().replace(hour=0, minute=0, second=0, microsecond=0)


async def _daily_spent_usd(session: AsyncSession, purpose: LlmPurpose) -> Decimal:
    """Сумма затрат ТЕКУЩЕГО тенанта за текущие UTC-сутки — в пределах назначения.

    Тенантная сессия — чужие затраты не видны и не считаются (RLS, P-4);
    поэтому же снимок по всем тенантам собирается циклом, а не одним
    группирующим запросом (``refresh_budget_metrics``). Сессия приходит
    аргументом: проверка бюджета читает расход и живые резервы одной
    транзакцией, а снимок метрик — только расход. У каждого назначения свой
    бюджет (ADR-024 §1): расход наставника гостевой бюджет не трогает.
    """
    spent = await session.scalar(
        select(func.coalesce(func.sum(LlmCallLog.cost_usd), 0)).where(
            LlmCallLog.created_at >= _utc_day_start(),
            LlmCallLog.purpose == purpose,
        )
    )
    return Decimal(spent if spent is not None else 0)


async def _live_reserved_usd(session: AsyncSession, now: datetime, purpose: LlmPurpose) -> Decimal:
    """Сумма НЕИСТЁКШИХ резервов текущего тенанта и назначения — вызовы, идущие сейчас.

    Истёкшая аренда в сумму не входит: процесс, умерший между резервом и
    записью исхода, не имеет права держать бюджет отеля до полуночи (ADR-016,
    тот же приём, что `locked_until` у outbox).
    """
    reserved = await session.scalar(
        select(func.coalesce(func.sum(LlmBudgetReservation.amount_usd), 0)).where(
            LlmBudgetReservation.reserved_until > now,
            LlmBudgetReservation.purpose == purpose,
        )
    )
    return Decimal(reserved if reserved is not None else 0)


async def _ensure_tenant_budget(daily_budget_usd: Decimal, purpose: LlmPurpose) -> None:
    """Дневной бюджет тенанта и назначения: записанный расход ПЛЮС вызовы, идущие сейчас.

    Резервы в сумме — та самая половина, которой не было до issue #46: без них
    проверка видела только прошлое, и параллельные вызовы все читали «лимит не
    исчерпан» (TOCTOU, ADR-017). Свой резерв в сумму уже входит — он сделан до
    этой проверки, поэтому лимит не может быть перейдён и самим этим вызовом.
    """
    day_start = _utc_day_start()
    now = utc_now()
    async with session_scope() as session:
        spent_usd = await _daily_spent_usd(session, purpose)
        reserved_usd = await _live_reserved_usd(session, now, purpose)
    if spent_usd + reserved_usd > daily_budget_usd:
        logger.warning(
            "llm_budget_exceeded",
            purpose=purpose,
            spent_usd=str(spent_usd),
            reserved_usd=str(reserved_usd),
            daily_budget_usd=str(daily_budget_usd),
        )
        raise AppError(
            code=ERR_AI_BUDGET_EXCEEDED,
            message="Tenant daily LLM budget is exhausted",
            status_code=429,
            # Бюджет дневной — раньше начала следующих UTC-суток повторять нет смысла.
            headers={
                "Retry-After": str(int((day_start + timedelta(days=1) - utc_now()).total_seconds()))
            },
        )


async def refresh_budget_metrics() -> None:
    """Опубликовать в ``/metrics`` расход и лимит каждого тенанта за сутки (#103).

    Зовётся на каждый scrape ``/metrics`` (подключение — ``app.py``), а не по
    ходу вызовов LLM: значение обязано стареть вместе с сутками. Иначе после
    полуночи отель, который сегодня ещё не писал боту, показывал бы вчерашний
    расход, и алерт «бюджет на исходе» не гас бы до первого сообщения гостя.

    Запрос на тенанта, а не один с ``GROUP BY``: расход лежит в тенантной
    таблице под RLS, и платформенная сессия не видит там ни строки (ADR-003).
    Обойти это политикой уровня ``outbox_events`` нельзя — исключение
    диспетчера в бизнес-таблицы не копируется (``platform_session_scope``).
    Тенантов на инсталляции единицы, запрос индексный, scrape — раз в минуту;
    когда тенантов станут сотни, лечится счётчиком-агрегатом, а не изоляцией.

    Только назначение `guest` (ADR-024 §7): по этим метрикам алертер будит
    основателя словами «гостевой бот вот-вот замолчит» (ERR-OPS-006), и расход
    наставника в них — ложная тревога.
    """
    budget_usd = purpose_settings("guest", get_settings()).daily_budget_usd
    try:
        async with platform_session_scope() as session:
            tenant_ids = list(await session.scalars(select(Tenant.id)))
        snapshot = {}
        for tenant_id in tenant_ids:
            with tenant_context(tenant_id):
                async with session_scope() as session:
                    spent_usd = await _daily_spent_usd(session, "guest")
            snapshot[str(tenant_id)] = (spent_usd, budget_usd)
    except Exception:  # диагностический путь: /metrics обязан отдаваться и без БД
        logger.warning("llm_daily_spend_unavailable", exc_info=True)
        set_llm_daily_budget({})
        return
    set_llm_daily_budget(snapshot)
