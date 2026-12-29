"""HTML страницы «Заказать в номер» — один статический документ (spec 0038, P-1).

Канон страницы чата (`channels/web/page.py`): без сборки и зависимостей. Стили
и скрипт лежат файлами в `assets/` и вклеиваются один раз при импорте (скрипт —
`menu.js` с фрагментами `nav.js`, `dishes.js` и `sheet.js` на месте меток),
надписи трёх языков — JSON'ом (`texts.py`). Данных гостя в HTML нет: каталоги, комнату
и заказы скрипт берёт JSON'ом из `…/menu/data` за сессией.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Final

from hospitality.channels.web.menu.texts import page_texts_json
from hospitality.channels.web.styles import THEME_COLOR_META, TOKENS_CSS

_ASSETS: Final = Path(__file__).resolve().parent / "assets"
# Токены — общие для всех гостевых страниц (#746), свои стили — поверх.
CSS: Final = TOKENS_CSS + (_ASSETS / "menu.css").read_text(encoding="utf-8")
# Экраны с историей браузера, экран меню и листы снизу — свои файлы, вклеиваются в скрипт
# меню и пользуются его переменными (#755; так же `unread.js` в скрипте чата).
JS: Final = (
    (_ASSETS / "menu.js")
    .read_text(encoding="utf-8")
    .replace("__NAV_JS__", (_ASSETS / "nav.js").read_text(encoding="utf-8"))
    .replace("__DISHES_JS__", (_ASSETS / "dishes.js").read_text(encoding="utf-8"))
    .replace("__SHEET_JS__", (_ASSETS / "sheet.js").read_text(encoding="utf-8"))
)

_SHELL: Final = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="noindex">
__THEME__
<title>Room service</title>
<style>
__CSS__
</style>
</head>
<body>
<div class="app" id="app"></div>
<div class="bottom-bar" id="bar" hidden><div class="bottom-bar-inner" id="bar-inner"></div></div>
<div class="scrim" id="scrim" hidden></div>
<div class="sheet" id="sheet" role="dialog" aria-modal="true"
     aria-labelledby="sheet-title" hidden></div>
<div class="toast" id="toast" role="status" aria-live="polite"></div>
<script id="menu-texts" type="application/json">__TEXTS__</script>
<script>
__JS__
</script>
</body>
</html>
"""

# `<` в JSON экранируется: данные живут внутри `<script>`.
_TEXTS: Final = json.dumps(page_texts_json(), ensure_ascii=False).replace("<", "\\u003c")
_PAGE: Final = (
    _SHELL.replace("__THEME__", THEME_COLOR_META)
    .replace("__CSS__", CSS)
    .replace("__JS__", JS)
    .replace("__TEXTS__", _TEXTS)
)


def render() -> str:
    """HTML страницы; одинаков для всех гостей — данные приходят JSON'ом."""
    return _PAGE
