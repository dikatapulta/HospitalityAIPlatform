"""Тема кабинета (issue #635, вид Liquid Glass — #1682): шрифт Onest и узор
фона своими файлами, палитра светлой и тёмной темы — одним местом, в
`static/theme.css`.

Тёмная тема записана там дважды: «как в системе» (`prefers-color-scheme`) и
выбор «Тёмная» в меню профиля (`data-theme`). Тесты держат два обещания:
блоки совпадают, и ни один другой файл стилей не знает про тему сам — иначе
его цвета не послушались бы переключателя.
"""

from __future__ import annotations

import io
import re
from pathlib import Path

import pytest
from httpx import AsyncClient
from PIL import Image

from hospitality.staff_portal.rendering import STATIC_ASSETS

_STATIC = Path(__file__).resolve().parents[1] / "static"
_DECLARATION = re.compile(r"(--[\w-]+)\s*:\s*([^;]+);")


def _block(css: str, opener: str) -> dict[str, str]:
    """Объявления переменных первого блока `{…}` после `opener` (без вложенных)."""
    start = css.index("{", css.index(opener)) + 1
    body = css[start : css.index("}", start)]
    return {name: " ".join(value.split()) for name, value in _DECLARATION.findall(body)}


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
    for subset in ("latin", "latin-ext", "cyrillic", "cyrillic-ext"):
        response = await client.get(f"/staff/static/onest-{subset}.woff2")
        assert response.status_code == 200
        assert response.headers["content-type"] == "font/woff2"
        assert response.content[:4] == b"wOF2"
        version = STATIC_ASSETS[f"onest-{subset}.woff2"].version
        assert f'url("/staff/static/onest-{subset}.woff2?v={version}")' in css
    assert (_STATIC / "onest-OFL.txt").exists()  # лицензия OFL — рядом с файлами


async def test_sky_pattern_is_served_for_day_and_night(client: AsyncClient) -> None:
    """#1682: узор фона — картинкой своего адреса: `data:` не пускает CSP."""
    css = (await client.get("/staff/static/theme.css")).text
    for part in ("day", "night"):
        response = await client.get(f"/staff/static/pattern-{part}.svg")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("image/svg+xml")
        version = STATIC_ASSETS[f"pattern-{part}.svg"].version
        assert f'--pattern: url("/staff/static/pattern-{part}.svg?v={version}");' in css


async def test_almaty_lines_are_served_light_for_day_and_night(client: AsyncClient) -> None:
    """#1793 (spec 0115 §8): линии — свои файлы не тяжелее 150 КБ, с прозрачностью."""
    css = (await client.get("/staff/static/theme.css")).text
    for part in ("day", "night"):
        response = await client.get(f"/staff/static/almaty-{part}.webp")
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/webp"
        assert len(response.content) <= 150_000
        assert Image.open(io.BytesIO(response.content)).mode == "RGBA"
        version = STATIC_ASSETS[f"almaty-{part}.webp"].version
        assert f'--almaty: url("/staff/static/almaty-{part}.webp?v={version}");' in css


_Color = tuple[float, float, float]
_TEXT_TOKENS = ("--text", "--text-2", "--muted", "--faint", "--accent-text", "--info", "--danger",
                "--warn", "--ok")  # fmt: skip


def _rgb(value: str) -> _Color:
    red, green, blue = (int(value[i : i + 2], 16) for i in (1, 3, 5))
    return (red, green, blue)


def _contrast(first: _Color, second: _Color) -> float:
    """Контраст WCAG 2.1 двух цветов sRGB."""

    def luminance(color: _Color) -> float:
        linear = [
            v / 255 / 12.92 if v / 255 <= 0.04045 else ((v / 255 + 0.055) / 1.055) ** 2.4
            for v in color
        ]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    dark, light = sorted((luminance(first), luminance(second)))
    return (light + 0.05) / (dark + 0.05)


@pytest.mark.parametrize(
    ("theme", "opener"), [("day", ":root {"), ("night", ':root[data-theme="dark"] {')]
)
def test_text_is_readable_on_an_almaty_line(theme: str, opener: str) -> None:
    """Внутри кабинета текст вне карточек держит 4,5:1 и там, где линия рисунка прошла
    прямо под буквой: на любом цвете неба, линия — в полную силу слоя. Не держит —
    слабее линии (`--almaty-inside`), а не жирнее текст (#1793)."""
    css = re.sub(r"/\*.*?\*/", "", (_STATIC / "theme.css").read_text(encoding="utf-8"), flags=re.S)
    tokens = _block(css, opener)
    strength = float(tokens["--almaty-inside"])
    pixels = Image.open(_STATIC / f"almaty-{theme}.webp").convert("RGBA").tobytes()
    solid = pixels[3::4].index(255) * 4  # самая плотная точка линии: дальше решает сила слоя
    line = pixels[solid : solid + 3]
    for sky in ("--bg", "--sky-a", "--sky-b", "--sun", "--sun-2"):
        red, green, blue = (
            under * (1 - strength) + over * strength
            for under, over in zip(_rgb(tokens[sky]), line, strict=True)
        )
        for text in _TEXT_TOKENS:
            ratio = _contrast(_rgb(tokens[text]), (red, green, blue))
            assert ratio >= 4.5, f"{text} на линии поверх {sky}: {ratio:.2f}"


def test_every_file_of_the_theme_is_served() -> None:
    """Файл из theme.css, которого нет в списке статики, отдаётся 404 — и текст
    молча рисуется системным шрифтом, а небо остаётся без узора."""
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
    names = ("--sky", "--panel", "--panel-float", "--panel-over", "--panel-window")
    for name in (*names, "--panel-edge", "--panel-blur", "--shadow", "--shadow-pop"):
        assert f"{name}:" in switch, name
    # Рисунок «Алматы» и место под него (spec 0115 §8) гаснут там же.
    assert "--wallpaper: none; --wallpaper-room: 0px;" in switch
    for asset in sorted(_STATIC.glob("*.css")):
        if asset.name == "theme.css":
            continue
        css = asset.read_text(encoding="utf-8")
        assert "var(--glass" not in css, asset.name
        for value in re.findall(r"backdrop-filter\s*:\s*([^;]+);", css):
            assert value.strip() == "var(--panel-blur)", asset.name


def test_every_table_sits_in_the_glass_wrapper() -> None:
    """#1682: стекло у таблицы — на обёртке `.table-wrap`. На самой таблице
    скругление не режет углы ячеек, а широкая таблица раздвигает страницу
    телефона вместо прокрутки внутри рамки."""
    checked = 0
    for page in sorted((_STATIC.parent / "templates").rglob("*.html")):
        html = page.read_text(encoding="utf-8")
        for table in re.finditer(r'<table\b[^>]*\bclass="[^"]*\bdata-table\b', html):
            opener = html[: table.start()].rstrip().rsplit("<", 1)[-1]
            assert opener.startswith("div class=") and "table-wrap" in opener, page.name
            checked += 1
    assert checked > 10


async def test_select_arrow_is_a_same_origin_file(client: AsyncClient) -> None:
    """CSP `default-src 'self'` не пускает картинки data: — стрелка списка файлом."""
    response = await client.get("/staff/static/select-chevron.svg")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/svg+xml")
    version = STATIC_ASSETS["select-chevron.svg"].version
    css = str(STATIC_ASSETS["styles.css"].content)
    assert f'url("/staff/static/select-chevron.svg?v={version}")' in css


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
        "/staff/static/onest-cyrillic.woff2?v={{ onest_cyrillic_version }}",
        "/staff/static/onest-latin.woff2?v={{ onest_latin_version }}",
    ]
    css = str(STATIC_ASSETS["theme.css"].content)
    for subset in ("cyrillic", "latin"):
        href = (
            f"/staff/static/onest-{subset}.woff2?v={STATIC_ASSETS[f'onest-{subset}.woff2'].version}"
        )
        assert f'url("{href}")' in css, href
