"""Кэш статики кабинета (#1709): на год — только адресу с версией этого файла.

Адрес с чужой версией (страница новее выложенного файла) или без неё получает нынешний
файл, но `no-store`: иначе Cloudflare и браузер год держали бы под новым адресом старый.
"""

from __future__ import annotations

import re

import pytest
from httpx import AsyncClient

from hospitality.staff_portal.rendering import STATIC_ASSETS


@pytest.mark.parametrize("filename", ["styles.css", "queue.js", "checkin.js", "team.js"])
async def test_static_asset_with_its_version_is_cached_forever(
    client: AsyncClient, filename: str
) -> None:
    version = STATIC_ASSETS[filename].version
    response = await client.get(f"/staff/static/{filename}?v={version}")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "public, max-age=31536000, immutable"


@pytest.mark.parametrize("query", ["", "?v=00000000"])
async def test_static_asset_without_its_version_is_not_stored(
    client: AsyncClient, query: str
) -> None:
    response = await client.get(f"/staff/static/styles.css{query}")
    assert response.status_code == 200
    assert response.text == STATIC_ASSETS["styles.css"].content
    assert response.headers["cache-control"] == "no-store"


def test_references_between_static_files_carry_versions() -> None:
    """Шрифт, узор и иконки, на которые ссылается другой файл статики, — тоже с `?v=`:
    без версии их кэш больше не вечный, и каждая страница качала бы их заново."""
    bare = re.compile(r"/staff/static/[\w.-]+(?=[\"')])")
    for filename, asset in STATIC_ASSETS.items():
        if isinstance(asset.content, str):
            assert not bare.findall(asset.content), filename
