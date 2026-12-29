"""Иконки приложения из знака отеля (spec 0115 §3): рисует ребёнок песочницы.

Чистые функции без БД и хранилища. `render_icons` исполняется в дочернем процессе
(`file_sandbox.render_icons_isolated`): знак прислал человек, и вторая его декодировка —
в той же изоляции, что первая (FOUNDATION §11). `split_icons` зовёт родитель: ответ
ребёнка на веру не берётся.

Поле вокруг знака — 10 % с каждой стороны (слово основателя 24.12, #1802). У maskable
по диагонали: Android вырезает из неё круг, и знак целиком обязан лежать в круге диаметром
80 % картинки (w3.org/TR/appmanifest, «Icon masks and safe zone»): в круг вписана диагональ
рамки знака, так высокий узкий знак не мельчит. Фон непрозрачный: на прозрачном iPhone
рисует чёрный.
"""

from __future__ import annotations

import io
import math
import struct
import warnings
from dataclasses import dataclass
from typing import Final

from PIL import Image, ImageColor


@dataclass(frozen=True)
class IconSpec:
    """Имя поля `CabinetIcons`, сторона картинки и доля стороны под знак.

    `diagonal` — долю занимает диагональ рамки знака, иначе её длинная сторона.
    """

    name: str
    side: int
    share: float
    diagonal: bool = False


ICON_SPECS: Final = (
    IconSpec("apple", 180, 0.80),
    IconSpec("small", 192, 0.80),
    IconSpec("large", 512, 0.80),
    # 79, а не 80: пиксель запаса на округление, и рамка знака не задевает круг 80 %.
    IconSpec("maskable", 512, 0.79, diagonal=True),
)
ICON_CONTENT_TYPE: Final = "image/png"
_PNG_SIGNATURE: Final = b"\x89PNG\r\n\x1a\n"
# Непрозрачный PNG 512×512 без сжатия — 0,8 МБ; больше ребёнок ответить не может.
_ICON_MAX_BYTES: Final = 1024 * 1024
# Почти прозрачный край (сглаживание, тень) знаком не считается.
_ALPHA_FLOOR: Final = 8


class IconsError(Exception):
    """Ответ песочницы — не набор иконок `ICON_SPECS`."""


def render_icons(sign: bytes, background: str) -> list[bytes]:
    """PNG по `ICON_SPECS`: знак без прозрачных полей по центру сплошного фона."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(sign), formats=("WEBP",)) as source:
            image = source.convert("RGBA")
    visible = image.getchannel("A").point(lambda alpha: 255 if alpha > _ALPHA_FLOOR else 0)
    image = image.crop(visible.getbbox() or (0, 0, *image.size))
    color = ImageColor.getrgb(background)
    return [_icon(image, spec, color) for spec in ICON_SPECS]


def _icon(sign: Image.Image, spec: IconSpec, color: tuple[int, ...]) -> bytes:
    extent = math.hypot(*sign.size) if spec.diagonal else max(sign.size)
    scale = spec.side * spec.share / extent
    size = (max(1, round(sign.width * scale)), max(1, round(sign.height * scale)))
    resized = sign.resize(size, Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (spec.side, spec.side), color[:3])
    canvas.paste(
        resized, ((spec.side - size[0]) // 2, (spec.side - size[1]) // 2), resized.getchannel("A")
    )
    out = io.BytesIO()
    canvas.save(out, format="PNG", optimize=True)
    return out.getvalue()


def split_icons(sizes: object, body: bytes) -> dict[str, bytes]:
    """Ответ ребёнка (длины и склеенные PNG) → иконки по именам; не то — `IconsError`."""
    if not isinstance(sizes, list) or len(sizes) != len(ICON_SPECS):
        raise IconsError("wrong number of icons")
    icons: dict[str, bytes] = {}
    offset = 0
    for spec, size in zip(ICON_SPECS, sizes, strict=True):
        if not isinstance(size, int) or not 0 < size <= _ICON_MAX_BYTES:
            raise IconsError(f"bad size of {spec.name}")
        icon = body[offset : offset + size]
        offset += size
        if not icon.startswith(_PNG_SIGNATURE) or icon[16:24] != struct.pack(
            ">II", spec.side, spec.side
        ):
            raise IconsError(f"{spec.name} is not a {spec.side}px PNG")
        icons[spec.name] = icon
    if offset != len(body):
        raise IconsError("extra bytes after icons")
    return icons
