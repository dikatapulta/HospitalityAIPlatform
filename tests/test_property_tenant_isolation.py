"""Тесты на свойства: изоляция тенантов (P-4, ADR-003, #1207).

`test_tenant_isolation.py` проверяет изоляцию на паре строк канарейки, а по каталогу
Postgres — что у каждой тенантной таблицы есть политика. Здесь Hypothesis сам
перебирает раскладки данных нескольких отелей и ищет ту, на которой отель видит или
трогает чужое:

- домен — заявки и гостевой диалог через их сервисы, тем путём, которым ходит код;
  естественные ключи отелей нарочно совпадают: служба, комната, чат гостя, ключ
  доставки вебхука;
- каталог — каждая таблица под RLS: строки разных отелей кладутся мимо RLS, затем
  отель читает и удаляет их из своего контекста.

Падение печатает раскладку-контрпример и блоб `@reproduce_failure`. Раскладку
переносят обычным тест-примером в файл темы: ошибка остаётся проверенной навсегда,
а не до следующего случайного прогона.
"""

from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from collections.abc import AsyncIterator
from datetime import date
from typing import NamedTuple

import asyncpg
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import text

from hospitality.channels.base import MessageKind, NormalizedMessage
from hospitality.channels.common.store import (
    ensure_conversation,
    insert_inbound_message,
    load_conversation_request_ids,
    load_dialog_history,
    record_request_origin,
)
from hospitality.modules.requests import api as requests_api
from hospitality.platform.models import Tenant
from hospitality.shared.db import platform_session_scope, session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context
from tests.conftest import database_dsn

CHANNELS = ("telegram", "web")
CHATS = ("100", "200")
DELIVERY_KEYS = ("update:1", "update:2", "update:3")
CATEGORY_KEYS = ("housekeeping", "maintenance")
ROOMS = ("101", "202", None)


class GuestTurn(NamedTuple):
    """Реплика гостя: в каком отеле, каким каналом, с каким ключом доставки пришла."""

    hotel: int
    channel: str
    chat: str
    delivery: str
    request_category: str | None  # None — реплика без заявки
    room: str | None


guest_turns = st.lists(
    st.builds(
        GuestTurn,
        hotel=st.integers(0, 1),
        channel=st.sampled_from(CHANNELS),
        chat=st.sampled_from(CHATS),
        delivery=st.sampled_from(DELIVERY_KEYS),
        request_category=st.none() | st.sampled_from(CATEGORY_KEYS),
        room=st.sampled_from(ROOMS),
    ),
    min_size=1,
    max_size=12,
)


async def _new_hotels(count: int) -> list[uuid.UUID]:
    """Свежие тенанты на пример: база у примеров теста общая (профиль в conftest)."""
    async with platform_session_scope() as session:
        hotels = [Tenant(slug=f"prop-{uuid.uuid4().hex[:12]}", name="Hotel") for _ in range(count)]
        session.add_all(hotels)
        await session.flush()
        return [hotel.id for hotel in hotels]


class _Seeded:
    """Что каждый отель записал: ожидание, с которым сверяется чтение."""

    def __init__(self) -> None:
        self.conversations: dict[tuple[int, str, str], uuid.UUID] = {}
        self.delivered: set[tuple[int, str]] = set()
        self.inbound: Counter[uuid.UUID] = Counter()
        self.origins: defaultdict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
        self.requests: defaultdict[int, set[uuid.UUID]] = defaultdict(set)


async def _play(
    turn: GuestTurn, hotel_id: uuid.UUID, category_id: uuid.UUID | None, seeded: _Seeded
) -> None:
    """Реплика гостя путём канала: диалог, входящее, заявка и её привязка к диалогу."""
    with tenant_context(hotel_id):
        conversation_id = await ensure_conversation(turn.channel, turn.chat)
        # Тот же чат в своём отеле — тот же диалог; в чужом — свой, не чужой.
        key = (turn.hotel, turn.channel, turn.chat)
        assert seeded.conversations.setdefault(key, conversation_id) == conversation_id
        delivery_key = f"{turn.channel}:{turn.delivery}"
        message_id = await insert_inbound_message(
            conversation_id,
            NormalizedMessage(
                channel=turn.channel,
                chat_id=turn.chat,
                external_message_id=turn.delivery,
                idempotency_key=delivery_key,
                kind=MessageKind.TEXT,
                text=turn.delivery,
            ),
            correlation_id="property",
        )
        # Дубль доставки гасится только своим ключом: такой же ключ другого отеля — не дубль.
        first_delivery = (turn.hotel, delivery_key) not in seeded.delivered
        assert (message_id is not None) == first_delivery
        if message_id is None:
            return
        seeded.delivered.add((turn.hotel, delivery_key))
        seeded.inbound[conversation_id] += 1
        if category_id is None:
            return
        request = await requests_api.create_request(
            requests_api.ServiceRequestCreate(
                category_id=category_id,
                origin=requests_api.ServiceRequestOrigin.GUEST_CHAT,
                summary=turn.delivery,
                room_number=turn.room,
            )
        )
        await record_request_origin(request.id, conversation_id)
        seeded.requests[turn.hotel].add(request.id)
        seeded.origins[conversation_id].add(request.id)


async def _assert_sees_only_own(index: int, seeded: _Seeded) -> None:
    """В контексте отеля `index`: заявки и диалоги — ровно свои, чужие — как несуществующие."""
    own = seeded.requests[index]
    foreign = set().union(*(ids for hotel, ids in seeded.requests.items() if hotel != index))
    page = await requests_api.list_requests(limit=100, offset=0)
    assert {item.id for item in page.items} == own
    assert page.total == len(own)
    # Дневной номер `#N` — счёт своего отеля: чужие заявки мест в нём не занимают.
    numbers_by_day: defaultdict[date | None, list[int]] = defaultdict(list)
    for item in page.items:
        assert item.daily_number is not None
        numbers_by_day[item.service_day].append(item.daily_number)
    for numbers in numbers_by_day.values():
        assert sorted(numbers) == list(range(1, len(numbers) + 1))
    listed = await requests_api.list_requests_by_ids([*own, *foreign])
    assert {item.id for item in listed} == own
    for request_id in foreign:
        with pytest.raises(AppError) as refused:
            await requests_api.get_request(request_id)
        assert refused.value.code == requests_api.ERR_REQUESTS_REQUEST_NOT_FOUND
    for (owner, _channel, _chat), conversation_id in seeded.conversations.items():
        linked = set(await load_conversation_request_ids(conversation_id))
        history = await load_dialog_history(conversation_id, exclude_message_id=uuid.uuid4())
        if owner == index:
            assert linked == seeded.origins[conversation_id]
            assert len(history) == seeded.inbound[conversation_id]
        else:
            assert linked == set()
            assert history == []


@settings(max_examples=50)
@given(turns=guest_turns)
async def test_requests_and_dialogs_stay_inside_their_hotel(
    canonical_database: None, turns: list[GuestTurn]
) -> None:
    hotels = await _new_hotels(2)
    categories: dict[tuple[int, str], uuid.UUID] = {}
    for index, hotel_id in enumerate(hotels):
        with tenant_context(hotel_id):
            for key in CATEGORY_KEYS:
                category = await requests_api.create_category(
                    requests_api.RequestCategoryCreate(key=key, name=key)
                )
                categories[index, key] = category.id

    seeded = _Seeded()
    for turn in turns:
        category_id = (
            None if turn.request_category is None else categories[turn.hotel, turn.request_category]
        )
        await _play(turn, hotels[turn.hotel], category_id, seeded)

    # Ни одного общего диалога у двух отелей — даже у одного и того же номера чата.
    assert len(set(seeded.conversations.values())) == len(seeded.conversations)
    for index, hotel_id in enumerate(hotels):
        with tenant_context(hotel_id):
            await _assert_sees_only_own(index, seeded)


# ---------------------------------------------------------------------------
# Каталог: каждая таблица под RLS
# ---------------------------------------------------------------------------

_RLS_TABLES_SQL = """
SELECT c.relname FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = current_schema() AND c.relkind IN ('r', 'p') AND c.relrowsecurity
ORDER BY c.relname
"""
_CONSTRAINTS_SQL = """
SELECT c.relname, con.conname FROM pg_constraint con
JOIN pg_class c ON c.oid = con.conrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = current_schema() AND c.relrowsecurity AND con.contype IN ('c', 'f', 'p', 'u', 'x')
"""
_UNIQUE_INDEXES_SQL = """
SELECT i.relname FROM pg_index x
JOIN pg_class c ON c.oid = x.indrelid
JOIN pg_class i ON i.oid = x.indexrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = current_schema() AND c.relrowsecurity AND x.indisunique
"""
_NOT_NULL_SQL = """
SELECT c.relname, a.attname FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = current_schema() AND c.relrowsecurity AND a.attnum > 0
  AND NOT a.attisdropped AND a.attnotnull AND a.attname <> 'tenant_id'
  AND a.attidentity = '' AND a.attgenerated = ''
"""
HOTELS_IN_CATALOG_EXAMPLE = 3


@pytest.fixture
async def bare_rls_tables(
    canonical_database: None, migrated_database_name: str
) -> AsyncIterator[tuple[list[str], asyncpg.Connection]]:
    """Таблицы под RLS, у которых во временной базе остались только `tenant_id` и политики.

    Строку любой таблицы тогда можно положить одним `tenant_id`, без знания её
    колонок, — и новая таблица попадает в проход без правки теста. Ключи, связи,
    проверки и NOT NULL изоляцию не держат (её держит политика), поэтому снимаются;
    по той же причине выключены триггеры — запреты вида «только вставка» у подписей
    смены (0147) проверяют тесты своего модуля.
    Политики и права роли приложения остаются как на `head`. Соединение — роль
    владельца схемы (суперпользователь в докерном Postgres): ей правка схемы и
    закладка строк мимо RLS — так данные разных отелей лежат рядом, как в бою.
    """
    owner = await asyncpg.connect(database_dsn(migrated_database_name))
    try:
        tables = [row["relname"] for row in await owner.fetch(_RLS_TABLES_SQL)]
        for table, constraint in await owner.fetch(_CONSTRAINTS_SQL):
            await owner.execute(
                f'ALTER TABLE "{table}" DROP CONSTRAINT IF EXISTS "{constraint}" CASCADE'
            )
        for (index,) in await owner.fetch(_UNIQUE_INDEXES_SQL):
            await owner.execute(f'DROP INDEX IF EXISTS "{index}"')
        for table, column in await owner.fetch(_NOT_NULL_SQL):
            await owner.execute(f'ALTER TABLE "{table}" ALTER COLUMN "{column}" DROP NOT NULL')
        for table in tables:
            await owner.execute(f'ALTER TABLE "{table}" DISABLE TRIGGER USER')
        yield tables, owner
    finally:
        await owner.close()


async def _counts_by_hotel(owner: asyncpg.Connection, table: str) -> Counter[uuid.UUID]:
    rows = await owner.fetch(f'SELECT tenant_id, count(*) AS n FROM "{table}" GROUP BY tenant_id')
    return Counter({row["tenant_id"]: row["n"] for row in rows})


@settings(max_examples=10)
@given(data=st.data())
async def test_every_rls_table_shows_and_deletes_only_own_rows(
    bare_rls_tables: tuple[list[str], asyncpg.Connection], data: st.DataObject
) -> None:
    tables, owner = bare_rls_tables
    # Каталог прочитан по-настоящему: канон и таблицы заявок и диалога на месте.
    assert {"tenant_isolation_canary", "service_requests", "messages"} <= set(tables)
    hotels = [uuid.uuid4() for _ in range(HOTELS_IN_CATALOG_EXAMPLE)]
    await owner.execute("TRUNCATE " + ", ".join(f'"{table}"' for table in tables))

    planted: dict[str, Counter[uuid.UUID]] = {}
    for table in tables:
        owners = data.draw(
            st.lists(st.sampled_from(range(HOTELS_IN_CATALOG_EXAMPLE)), max_size=3), label=table
        )
        planted[table] = Counter(hotels[index] for index in owners)
        await owner.execute(
            f'INSERT INTO "{table}" (tenant_id) SELECT unnest($1::uuid[])',
            [hotels[index] for index in owners],
        )

    for hotel_id in hotels:
        with tenant_context(hotel_id):
            async with session_scope() as session:
                for table in tables:
                    # Нарочно без WHERE: отбирает только политика.
                    seen = Counter(
                        (await session.execute(text(f'SELECT tenant_id FROM "{table}"')))
                        .scalars()
                        .all()
                    )
                    assert seen == Counter({hotel_id: planted[table][hotel_id]}), table

    deleting = hotels[
        data.draw(st.sampled_from(range(HOTELS_IN_CATALOG_EXAMPLE)), label="deleting")
    ]
    with tenant_context(deleting):
        async with session_scope() as session:
            for table in tables:
                result = await session.execute(text(f'DELETE FROM "{table}" RETURNING tenant_id'))
                assert set(result.scalars().all()) <= {deleting}, table
    for table in tables:
        expected = planted[table].copy()
        del expected[deleting]
        assert await _counts_by_hotel(owner, table) == expected, table
