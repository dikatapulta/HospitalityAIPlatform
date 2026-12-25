"""Сторож полноты оффбординга (spec 0113 §3, issue #1191 п. 3).

Перечень `platform/offboarding_inventory.py` сверяется с каталогом Postgres на `head` и с
`FilePurpose`, по образцу «профиля запуска» (`tests/test_launch_profile.py`): новая таблица или
назначение файла без строки в перечне — красный CI. Иначе через месяц команда будет «удалять»
не всё: сухой прогон не покажет новую таблицу, подтверждение её не назовёт, а без внешнего ключа
с каскадом её строки переживут удаление отеля.
"""

from __future__ import annotations

from collections import Counter

from sqlalchemy import text

from hospitality.platform.file_content import FilePurpose
from hospitality.platform.offboarding_inventory import (
    FILE_PURPOSES,
    HOTEL_TABLE_GROUPS,
    HOTEL_TABLES,
    PLATFORM_TABLES,
)
from hospitality.shared.db import platform_session_scope

_TABLES_SQL = """
SELECT c.relname,
       EXISTS (
           SELECT 1 FROM pg_attribute a
           WHERE a.attrelid = c.oid AND a.attname = 'tenant_id' AND NOT a.attisdropped
       ) AS has_tenant_id,
       EXISTS (
           SELECT 1 FROM pg_constraint k
           JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = ANY (k.conkey)
           WHERE k.conrelid = c.oid AND k.contype = 'f' AND k.confrelid = 'tenants'::regclass
             AND k.confdeltype = 'c' AND a.attname = 'tenant_id' AND cardinality(k.conkey) = 1
       ) AS cascades
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = current_schema() AND c.relkind IN ('r', 'p')
"""


async def _catalog() -> dict[str, tuple[bool, bool]]:
    async with platform_session_scope() as session:
        rows = (await session.execute(text(_TABLES_SQL))).all()
    return {name: (has_tenant_id, cascades) for name, has_tenant_id, cascades in rows}


async def test_every_table_of_the_schema_is_named_in_offboarding(
    canonical_database: None,
) -> None:
    catalog = await _catalog()
    tenant_tables = {name for name, (has_tenant_id, _) in catalog.items() if has_tenant_id}
    platform_tables = set(catalog) - tenant_tables
    assert "tenant_isolation_canary" in tenant_tables  # каталог прочитан, а не пуст
    problems = [
        f"{name}: таблица с tenant_id не названа в HOTEL_TABLE_GROUPS"
        for name in sorted(tenant_tables - set(HOTEL_TABLES))
    ]
    problems += [
        f"{name}: в HOTEL_TABLE_GROUPS, но в базе нет таблицы с tenant_id — убрать или перенести"
        for name in sorted(set(HOTEL_TABLES) - tenant_tables)
    ]
    problems += [
        f"{name}: таблица без tenant_id не названа в PLATFORM_TABLES — что с ней при уходе отеля?"
        for name in sorted(platform_tables - set(PLATFORM_TABLES))
    ]
    problems += [
        f"{name}: в PLATFORM_TABLES, но в базе её нет или у неё есть tenant_id"
        for name in sorted(set(PLATFORM_TABLES) - platform_tables)
    ]
    assert problems == []


async def test_every_hotel_table_is_reached_by_the_cascade_from_tenants(
    canonical_database: None,
) -> None:
    """Удаление строки `tenants` уносит таблицу, только если её `tenant_id` — внешний ключ на
    `tenants` с `ON DELETE CASCADE`; без него строки отеля пережили бы оффбординг."""
    catalog = await _catalog()
    assert [name for name in sorted(HOTEL_TABLES) if not catalog.get(name, (True, False))[1]] == []


def test_a_table_stands_in_one_group_only() -> None:
    counts = Counter(table for _, tables in HOTEL_TABLE_GROUPS for table in tables)
    assert [table for table, count in counts.items() if count > 1] == []


def test_every_file_purpose_is_named_in_offboarding() -> None:
    assert set(FILE_PURPOSES) == set(FilePurpose)
