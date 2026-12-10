"""Тема кабинета (issue #635, вид «небо и стекло» — #1322): шрифты Inter и Golos
Text своими файлами, палитра светлой и тёмной темы — одним местом, в
`static/theme.css`.

Тёмная тема записана там дважды: «как в системе» (`prefers-color-scheme`) и
выбор «Тёмная» в меню профиля (`data-theme`). Тесты держат два обещания:
блоки совпадают, и ни один другой файл стилей не знает про тему сам — иначе
его цвета не послушались бы переключателя.
"""

from __future__ import annotations

import re
from pathlib import Path

from httpx import AsyncClient

from hospitality.staff_portal.rendering import STATIC_ASSETS

_STATIC = Path(__file__).resolve().parents[1] / "static"
_DECLARATION = re.compile(r"(--[\w-]+)\s*:\s*([^;]+);")


def _block(css: str, opener: str) -> dict[str, str]:
    """Объявления переменных первого блока `{…}` после `opener` (без вложенных)."""
    start = css.index("{", css.index(opener)) + 1
    body = css[start : css.index("}", start)]
    return {name: value.strip() for name, value in _DECLARATION.findall(body)}


def test_dark_theme_is_the_same_for_system_and_choice() -> None:
    css = (_STATIC / "theme.css").read_text(encoding="utf-8")
    light = _block(css, ":root {")
    system_dark = _block(css, ':root:not([data-theme="light"])')
    chosen_dark = _block(css, ':root[data-theme="dark"]')
    assert system_dark == chosen_dark
    # У каждого цвета светлой темы есть тёмная пара — и наоборот.
    assert set(system_dark) == set(light)


def test_no_other_stylesheet_follows_the_system_theme_by_itself() -> None:
    for asset in sorted(_STATIC.glob("*.css")):
        if asset.name == "theme.css":
            continue
        css = asset.read_text(encoding="utf-8")
        assert "prefers-color-scheme" not in css, asset.name
        assert "data-theme" not in css, asset.name


async def test_font_is_served_as_binary_woff2(client: AsyncClient) -> None:
    css = (await client.get("/staff/static/theme.css")).text
    for family in ("inter", "golos-text"):
        for subset in ("latin", "latin-ext", "cyrillic", "cyrillic-ext"):
            response = await client.get(f"/staff/static/{family}-{subset}.woff2")
            assert response.status_code == 200
            assert response.headers["content-type"] == "font/woff2"
            assert response.content[:4] == b"wOF2"
            assert f'url("/staff/static/{family}-{subset}.woff2")' in css
        assert (_STATIC / f"{family}-OFL.txt").exists()  # лицензия OFL — рядом с файлами


def test_every_font_face_file_is_served() -> None:
    """Файл из @font-face, которого нет в списке статики, отдаётся 404 — и текст
    молча рисуется системным шрифтом."""
    css = (_STATIC / "theme.css").read_text(encoding="utf-8")
    for name in re.findall(r'url\("/staff/static/([^"]+)"\)', css):
        assert name in STATIC_ASSETS, name


def test_glass_is_taken_through_the_panel_switch() -> None:
    """#1322: «меньше прозрачности», «больше контраста» и «меньше движения»
    в настройках системы гасят небо и стекло одним местом — переменными
    --sky и --panel* в theme.css. Правило, взявшее --glass напрямую или
    размытие без --panel-blur, этой настройки не услышит."""
    theme = (_STATIC / "theme.css").read_text(encoding="utf-8")
    switch = theme[theme.index("prefers-reduced-transparency") :]
    for name in ("--sky", "--panel", "--panel-edge", "--panel-blur"):
        assert f"{name}:" in switch, name
    for asset in sorted(_STATIC.glob("*.css")):
        if asset.name == "theme.css":
            continue
        css = asset.read_text(encoding="utf-8")
        assert "var(--glass" not in css, asset.name
        for value in re.findall(r"backdrop-filter\s*:\s*([^;]+);", css):
            assert value.strip() == "var(--panel-blur)", asset.name


async def test_select_arrow_is_a_same_origin_file(client: AsyncClient) -> None:
    """CSP `default-src 'self'` не пускает картинки data: — стрелка списка файлом."""
    response = await client.get("/staff/static/select-chevron.svg")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/svg+xml")
    assert 'url("/staff/static/select-chevron.svg")' in str(STATIC_ASSETS["styles.css"].content)


def test_form_select_is_not_wider_than_its_form() -> None:
    """#1392: без обеих границ ширина списка — самая длинная опция («имя · службы»),
    и в сетке `.memo-block` она раздвигала колонку за карточку на телефоне.
    `max-width` без `min-width: 0` Chrome не послушал — замер на 360 и 390 px."""
    rules = _block_text((_STATIC / "styles.css").read_text(encoding="utf-8"), ".form select {")
    assert "min-width: 0" in rules
    assert "max-width: 100%" in rules


def _block_text(css: str, opener: str) -> str:
    start = css.index("{", css.index(opener)) + 1
    return css[start : css.index("}", start)]


def test_preloaded_fonts_are_the_font_face_files() -> None:
    """#757: шрифт грузится вместе с HTML, а не после разбора theme.css. Адрес
    preload — ровно адрес из @font-face: иначе браузер скачает файл дважды."""
    layout = (_STATIC.parent / "templates" / "layout.html").read_text(encoding="utf-8")
    preload = r'<link rel="preload" href="([^"]+)" as="font" type="font/woff2" crossorigin>'
    preloads = re.findall(preload, layout)
    assert preloads == [
        "/staff/static/inter-cyrillic.woff2",
        "/staff/static/inter-latin.woff2",
        "/staff/static/golos-text-cyrillic.woff2",
    ]
    css = (_STATIC / "theme.css").read_text(encoding="utf-8")
    for href in preloads:
        assert f'url("{href}")' in css, href
