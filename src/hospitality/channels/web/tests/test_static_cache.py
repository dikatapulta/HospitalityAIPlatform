"""Кэш статики гостевого чата (#1709): на год — только адресу с версией файла.

Обои, иконки «Домой», скрипты оценки и фото: чужая версия в адресе или её отсутствие —
тот же файл с `no-store`, а не `immutable`, как у статики кабинета.
"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from hospitality.app import create_app
from hospitality.channels.web import homescreen, wallpaper
from hospitality.channels.web.feedback import widget as feedback_widget
from hospitality.channels.web.photos import widget as photo_widget

_ICON = "chat-icon-192.png"
_URLS = (
    wallpaper.URL,
    homescreen.icon_url(_ICON),
    feedback_widget.URL,
    photo_widget.URL,
)


@pytest.mark.parametrize("url", _URLS)
async def test_guest_static_versions_decide_the_cache(url: str) -> None:
    path, _, query = url.partition("?")
    assert query.startswith("v=")
    async with AsyncClient(
        transport=ASGITransport(app=create_app()), base_url="https://test"
    ) as http:
        exact = await http.get(url)
        foreign = await http.get(f"{path}?v=000000000000")
        bare = await http.get(path)

    assert exact.headers["cache-control"] == "public, max-age=31536000, immutable"
    for response in (foreign, bare):
        assert response.status_code == 200
        assert response.content == exact.content
        assert response.headers["cache-control"] == "no-store"
