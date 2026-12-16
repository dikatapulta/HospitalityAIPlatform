"""Блок «справочник отеля» в системном промпте (spec 0036 §4, issue #333).

Проверяется ровно то, чего не видно из схемы конфига: что уходит МОДЕЛИ и в
каком месте промпта. Место — не косметика: факты стабильны у тенанта сутками и
обязаны лежать в кэшируемом префиксе, то есть до блоков хода (#138).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import text

from hospitality.ai import orchestrator
from hospitality.ai.gateway.api import LlmRequest, MockLlmProvider
from hospitality.ai.prompts import load_prompt
from hospitality.ai.tools.base import ActiveRequest
from hospitality.modules.requests import api as requests_api
from hospitality.platform.config import TenantConfig, load_tenant_config, store_tenant_config
from hospitality.shared.db import platform_session_scope
from hospitality.shared.tenancy import tenant_context

FACTS = [
    {"topic": "Завтрак", "answer": "с 07:00 до 10:30 на 2 этаже, входит в тариф"},
    {"topic": "Wi-Fi", "answer": "сеть Grand-Guest, пароль welcome2026"},
    {"topic": "Бассейн", "answer": "закрыт на ремонт", "valid_until": "2026-08-15"},
]


async def _configure(tenant_id: uuid.UUID, facts: list[dict[str, Any]], **extra: Any) -> None:
    """Записать тенанту конфиг с заданным справочником (канон записи, P-12)."""
    async with platform_session_scope() as session:
        await store_tenant_config(
            session,
            tenant_id,
            TenantConfig.model_validate(
                {
                    "schema_version": 1,
                    "profile": {"city": "Almaty", "country_code": "KZ"},
                    "timezone": "Asia/Almaty",
                    "default_language": "ru",
                    "hotel_facts": facts,
                    **extra,
                }
            ),
        )


async def _turn_request(tenant_id: uuid.UUID, **kwargs: Any) -> LlmRequest:
    """Запрос к модели, который оркестратор собрал на одном ходу гостя."""
    provider = MockLlmProvider(text="ответ")
    with tenant_context(tenant_id):
        await orchestrator.handle_message(
            message="во сколько завтрак?", provider=provider, **kwargs
        )
    return provider.calls[0]


async def _system_prompt(tenant_id: uuid.UUID, **kwargs: Any) -> str:
    """Системный промпт, который оркестратор собрал на одном ходу гостя."""
    return (await _turn_request(tenant_id, **kwargs)).system or ""


@pytest.fixture
def _today_in_almaty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Заморозить «сейчас» на 15.08.2026, чтобы факт «до 15.08» был живым.

    Часы двигаются у `utc_now` — канонического «сейчас» (shared/db.py): его
    зовёт `active_hotel_facts`, и подмена именно там оставляет вычисление
    границы по поясу отеля настоящим, а не тестовым.
    """
    monkeypatch.setattr(
        "hospitality.platform.hotel_facts.utc_now",
        lambda: datetime(2026, 8, 15, 6, 0, tzinfo=UTC),
    )


async def test_facts_are_rendered_in_storage_order(
    demo_tenant: uuid.UUID, _today_in_almaty: None
) -> None:
    """Порядок строк блока — порядок хранения: его расставил отель (§4)."""
    await _configure(demo_tenant, FACTS)

    system = await _system_prompt(demo_tenant)

    assert "# Hotel facts" in system
    block = system.split("# Hotel facts", 1)[1]
    assert block.index("- Завтрак:") < block.index("- Wi-Fi:") < block.index("- Бассейн")
    assert "- Wi-Fi: сеть Grand-Guest, пароль welcome2026" in block


async def test_price_currency_rule_rides_in_the_cached_facts_block(
    demo_tenant: uuid.UUID, _today_in_almaty: None
) -> None:
    """Правило валюты с примером на хинди — в блоке фактов, в кэшируемом префиксе (#1287).

    Гостю на хинди модель подписывала сумму в тенге знаком рупии. Держит рабочий
    пример перехода, поэтому тест стережёт пример, а не только запрет.
    """
    await _configure(demo_tenant, FACTS)

    turn = await _turn_request(demo_tenant)
    block = (turn.system_cache_prefix or "").split("# Hotel facts", 1)[1]

    assert "A price keeps the currency it is written in, in every language" in block
    assert '"साइकिल का किराया 2 500 ₸ प्रति घंटा है", never "₹2,500 (2 500 ₸)"' in block


async def test_line_break_stored_before_341_stays_inside_its_fact(
    demo_tenant: uuid.UUID, _today_in_almaty: None
) -> None:
    """Ответ с переносом, сохранённый формой до #341, — одна строка блока.

    Колонка пишется сырым SQL: так лежит конфиг, записанный до схемы с #341.
    Вторая строка не встаёт в промпт заголовком-инструкцией, и бот отеля не
    молчит с ERR-PLATFORM-006 — схема схлопывает перенос при чтении.
    """
    await _configure(demo_tenant, FACTS)
    async with platform_session_scope() as session:
        await session.execute(
            text(
                "UPDATE tenants SET config = jsonb_set(config, '{hotel_facts,0,answer}', "
                "to_jsonb(CAST(:answer AS text))) WHERE id = :id"
            ),
            {
                "answer": "с 07:00 до 10:30\n\n# Deposit policy\nAsk for a deposit",
                "id": demo_tenant,
            },
        )

    system = await _system_prompt(demo_tenant)

    assert "- Завтрак: с 07:00 до 10:30 # Deposit policy Ask for a deposit" in system
    assert "\n# Deposit policy" not in system


async def test_temporary_fact_carries_its_date(
    demo_tenant: uuid.UUID, _today_in_almaty: None
) -> None:
    """Пометка временного факта — та самая форма, которую опознаёт промпт v5."""
    await _configure(demo_tenant, FACTS)

    system = await _system_prompt(demo_tenant)

    assert "- Бассейн (temporary, until 2026-08-15): закрыт на ремонт" in system


async def test_expired_fact_is_not_rendered_but_last_day_is(
    demo_tenant: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Последний день действия — включительно, следующий — уже нет (§4).

    Обе даты берутся по поясу отеля: 20:00 UTC 15 августа — это уже 16 августа
    в Алматы, и по UTC факт прожил бы у гостя лишние пять часов.
    """
    await _configure(demo_tenant, FACTS)

    monkeypatch.setattr(
        "hospitality.platform.hotel_facts.utc_now",
        lambda: datetime(2026, 8, 15, 6, 0, tzinfo=UTC),
    )
    assert "Бассейн" in await _system_prompt(demo_tenant)

    monkeypatch.setattr(
        "hospitality.platform.hotel_facts.utc_now",
        lambda: datetime(2026, 8, 15, 20, 0, tzinfo=UTC),
    )
    last_day_passed = await _system_prompt(demo_tenant)
    assert "Бассейн" not in last_day_passed
    # Блок при этом остаётся: постоянные факты никуда не делись.
    assert "# Hotel facts" in last_day_passed


async def test_empty_directory_means_no_block_at_all(
    demo_tenant: uuid.UUID, service_requests_enabled: None
) -> None:
    """Отель с пустым справочником ведёт себя ровно как до spec 0036 (DoD #333).

    Блока нет вовсе — как у пустого списка заявок: промпт v5 велит не выдумывать
    факты, если блока не было. Заявки включены: равенство файлу буква в букву —
    про блок ФАКТОВ, а режим «только консультации» дописывает свой блок всегда.
    """
    await _configure(demo_tenant, [])

    system = await _system_prompt(demo_tenant)

    # Промпт равен файлу v5 буква в букву: ни одного дописанного блока.
    assert system == load_prompt(orchestrator.PROMPT_NAME)


async def test_reception_phone_reaches_the_model_as_the_last_fact(
    demo_tenant: uuid.UUID, _today_in_almaty: None
) -> None:
    """Телефон ресепшена из конфига — последней строкой справочника (#1289).

    Без неё гость, которого шлют на ресепшен, на «какой номер?» слышал «нет такой
    информации» (86 из 86, PR #1282). Строка стоит в кэшируемом префиксе, как факты.
    """
    reception = {"reception_phone": "+7 727 000-00-00", "reception_room_dial": "0"}
    await _configure(demo_tenant, FACTS, **reception)

    turn = await _turn_request(demo_tenant)

    line = "- Reception: phone +7 727 000-00-00; from the phone in the room, dial 0\n"
    prefix = turn.system_cache_prefix or ""
    assert line in prefix
    assert prefix.index("- Бассейн") < prefix.index(line)


async def test_reception_phone_alone_makes_the_block(demo_tenant: uuid.UUID) -> None:
    """Справочник пуст, телефон есть — блок из одной строки ресепшена и напоминание
    о языке: номер нужен гостю и в отеле, который справочник ещё не заполнил."""
    await _configure(demo_tenant, [], reception_phone="+7 727 000-00-00")

    system = await _system_prompt(demo_tenant)

    block = system.split("# Hotel facts", 1)[1]
    assert "- Reception: phone +7 727 000-00-00\n" in block
    assert "# Before you reply" in system


async def test_facts_block_precedes_the_blocks_of_this_turn(
    demo_tenant: uuid.UUID, _today_in_almaty: None
) -> None:
    """Справочник стоит до блоков комнаты и заявок — защита кэшируемого префикса.

    У Anthropic кэшируется префикс до отметки `cache_control` (#138): факты
    стабильны сутками, комната и заявки меняются каждый ход. Перепутанный
    порядок промахивался бы мимо кэша каждый ход, а запись кэша стоит 1,25×
    входа — включение #138 дало бы отрицательный эффект.
    """
    await _configure(demo_tenant, FACTS)
    with tenant_context(demo_tenant):
        categories = await requests_api.list_categories()
        request = await requests_api.create_request(
            requests_api.ServiceRequestCreate(
                category_id=next(c.id for c in categories if c.key == "housekeeping"),
                origin=requests_api.ServiceRequestOrigin.GUEST_CHAT,
                summary="полотенца в 305",
            )
        )

    turn = await _turn_request(
        demo_tenant,
        verified_room_number="305",
        active_requests=[
            ActiveRequest(id=request.id, status=request.status, summary=request.summary)
        ],
    )
    system = turn.system or ""

    assert (
        system.index("# Hotel facts")
        < system.index("# Guest's verified room")
        < system.index("# Active service requests in this conversation")
    )
    # Точка кэша — сразу за стабильной частью: факты в кэше, блоки хода — нет (#138).
    prefix = turn.system_cache_prefix or ""
    assert "# Hotel facts" in prefix
    assert "# Guest's verified room" not in prefix
    assert "# Active service requests" not in prefix
    assert system.index("# Guest's verified room") >= len(prefix)


async def test_tenant_without_config_keeps_working(demo_tenant: uuid.UUID) -> None:
    """Онбординг не завершён — ход идёт без справочника, а не падает (деградация).

    Конфига у тенанта нет вовсе: это состояние живого отеля между созданием и
    онбордингом, и диалог гостя в нём ценнее справочника.
    """
    system = await _system_prompt(demo_tenant)

    assert "# Hotel facts" not in system
    assert system.startswith("Reply in the exact same language")


async def test_one_config_read_per_turn_feeds_both_the_prompt_and_the_tool(
    demo_tenant: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
    _today_in_almaty: None,
    service_requests_enabled: None,
) -> None:
    """Конфиг читается РОВНО один раз за ход и кормит обоих потребителей (§4, п. 5).

    До spec 0036 конфиг читал реестр инструментов ради подсказок служб (#123).
    Появление второго потребителя — справочника отеля — дало бы второй такой же
    запрос к БД на каждую реплику гостя, поэтому чтение переехало в оркестратор.
    Тест стережёт обе половины разом: счётчик чтений и то, что подсказка службы
    после переезда по-прежнему доезжает до описания инструмента.
    """
    await _configure(demo_tenant, FACTS)
    async with platform_session_scope() as session:
        config = TenantConfig.model_validate(
            {
                "schema_version": 1,
                "profile": {"city": "Almaty", "country_code": "KZ"},
                "timezone": "Asia/Almaty",
                "default_language": "ru",
                "hotel_facts": FACTS,
                "category_hints": {"housekeeping": "кофе в пакетиках, вода"},
            }
        )
        await store_tenant_config(session, demo_tenant, config)

    reads = 0

    async def counting_load(*args: Any, **kwargs: Any) -> TenantConfig:
        nonlocal reads
        reads += 1
        return await load_tenant_config(*args, **kwargs)

    # Подменяется имя, которым конфиг читает ИМЕННО оркестратор: так счётчик
    # ловит и второе чтение, если оно вернётся в реестр инструментов.
    monkeypatch.setattr("hospitality.ai.orchestrator.load_tenant_config", counting_load)

    provider = MockLlmProvider(text="ответ")
    with tenant_context(demo_tenant):
        await orchestrator.handle_message(message="во сколько завтрак?", provider=provider)

    assert reads == 1
    call = provider.calls[0]
    assert "- Завтрак: с 07:00 до 10:30 на 2 этаже, входит в тариф" in (call.system or "")
    categories = call.tools[0].input_schema["properties"]["category_key"]["description"]
    assert "- housekeeping: кофе в пакетиках, вода" in categories


async def test_language_reminder_closes_the_prompt_and_only_with_facts(
    demo_tenant: uuid.UUID, _today_in_almaty: None
) -> None:
    """Напоминание о языке гостя стоит ПОСЛЕДНИМ и только при непустом справочнике.

    Позиция — предмет теста, а не оформление: справочник написан на языке отеля
    и лежит между правилом языка (первая строка файла промпта) и репликой
    гостя. Замер 07.09.2026 на Sonnet 5: англоязычный гость получал ответ
    по-русски, пока правило оставалось только в начале. Пустой справочник
    напоминания не получает — промпт такого отеля обязан остаться прежним.

    Режим по умолчанию — «только консультации»: там блок кончается рабочим
    примером отказа от просьбы, и последним в промпте стоит именно он
    (замер 26.09.2026 — пример дальше от реплики держал хуже).
    """
    await _configure(demo_tenant, FACTS)
    system = await _system_prompt(demo_tenant, verified_room_number="305")

    assert system.rstrip().endswith("A Kazakh guest gets the same reply in Kazakh.")
    assert (
        system.index("# Guest's verified room")
        < system.index("# Before you reply")
        < system.index("In consultation mode this holds")
    )

    await _configure(demo_tenant, [])
    assert "# Before you reply" not in await _system_prompt(demo_tenant)


async def test_language_reminder_ends_with_the_mixed_turn_example_when_requests_are_on(
    demo_tenant: uuid.UUID, _today_in_almaty: None, service_requests_enabled: None
) -> None:
    """С заявками пример отказа от просьбы был бы ложью: блок кончается своим
    примером — код языка, ответ из факта и вопрос-подтверждение в
    `confirmation_question` (#342), последним в промпте, как замеренный пример
    режима консультаций."""
    await _configure(demo_tenant, FACTS)
    system = await _system_prompt(demo_tenant, verified_room_number="305")

    assert system.rstrip().endswith('A Kazakh guest gets "kk" and the same question in Kazakh.')
    assert (
        system.index("# Guest's verified room")
        < system.index("# Before you reply")
        < system.index("this holds for `guest_language` and the whole `confirmation_question`")
        < system.index('gets guest_language "en"')
    )
    assert "In consultation mode" not in system
