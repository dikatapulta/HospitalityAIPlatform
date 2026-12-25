"""Иконки приложения из знака отеля (spec 0115 §3): поля, непрозрачный фон, круг maskable,
сверка ответа песочницы."""

from __future__ import annotations

import io
import math

import pytest
from PIL import Image

from hospitality.platform.file_content import FilePurpose, prepare_upload
from hospitality.platform.file_icons import (
    ICON_SPECS,
    IconsError,
    render_icons,
    split_icons,
)
from hospitality.platform.file_sandbox import render_icons_isolated

GOLD = (195, 156, 34, 255)
NAVY = (12, 22, 37)


def make_sign(size: tuple[int, int], canvas: tuple[int, int] = (400, 400)) -> bytes:
    """Знак отеля: золотой прямоугольник на прозрачном поле."""
    image = Image.new("RGBA", canvas, (0, 0, 0, 0))
    left, top = (canvas[0] - size[0]) // 2, (canvas[1] - size[1]) // 2
    image.paste(GOLD, (left, top, left + size[0], top + size[1]))
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


def _stored(png: bytes) -> bytes:
    """Как знак лежит в узле файлов — WebP."""
    return prepare_upload(FilePurpose.CABINET_MARK, png).data


def _open(icon: bytes) -> Image.Image:
    image = Image.open(io.BytesIO(icon))
    assert (image.format, image.mode) == ("PNG", "RGB")  # без прозрачности: на iPhone — чёрное
    return image


def _sign_box(image: Image.Image, background: tuple[int, int, int]) -> tuple[int, int, int, int]:
    """Рамка знака: всё, что заметно отличается от фона."""
    pixels = image.load()
    assert pixels is not None
    points = [
        (x, y)
        for x in range(image.width)
        for y in range(image.height)
        if max(abs(a - b) for a, b in zip(pixels[x, y], background, strict=True)) > 40  # type: ignore[arg-type]
    ]
    xs, ys = [x for x, _ in points], [y for _, y in points]
    return min(xs), min(ys), max(xs) + 1, max(ys) + 1


def test_icons_have_their_sides_and_background() -> None:
    icons = render_icons(_stored(make_sign((200, 200))), "#0c1625")
    assert [_open(icon).size for icon in icons] == [(180, 180), (192, 192), (512, 512), (512, 512)]
    for icon in icons:
        assert _open(icon).getpixel((0, 0)) == NAVY


@pytest.mark.parametrize("size", [(120, 120), (300, 60), (40, 200)])
def test_sign_is_centred_and_its_own_margins_do_not_count(size: tuple[int, int]) -> None:
    """Прозрачные поля файла не уменьшают знак: он занимает 80 % стороны при любом исходнике."""
    large = _open(render_icons(_stored(make_sign(size)), "#0c1625")[2])
    left, top, right, bottom = _sign_box(large, NAVY)
    assert max(right - left, bottom - top) == pytest.approx(512 * 0.80, abs=4)
    assert left == pytest.approx(512 - right, abs=2) and top == pytest.approx(512 - bottom, abs=2)


def test_tall_sign_takes_80_percent_of_iphone_icon_height() -> None:
    apple = _open(render_icons(_stored(make_sign((40, 200))), "#0c1625")[0])
    left, top, right, bottom = _sign_box(apple, NAVY)
    assert bottom - top == pytest.approx(180 * 0.80, abs=2)


@pytest.mark.parametrize("size", [(200, 200), (40, 200), (300, 60)])
def test_maskable_sign_fills_the_circle_but_stays_inside(size: tuple[int, int]) -> None:
    """Android вырезает из maskable круг 80 %: углы рамки знака — у самой его границы."""
    maskable = _open(render_icons(_stored(make_sign(size)), "#0c1625")[3])
    box = _sign_box(maskable, NAVY)
    farthest = max(math.dist((256, 256), (x, y)) for x in box[::2] for y in box[1::2])
    assert 512 * 0.39 <= farthest <= 512 * 0.4


def test_empty_transparent_sign_still_gives_icons() -> None:
    icons = render_icons(_stored(make_sign((0, 0))), "#ffffff")
    assert _open(icons[0]).getpixel((90, 90)) == (255, 255, 255)


async def test_sandbox_renders_named_icons() -> None:
    icons = await render_icons_isolated(_stored(make_sign((200, 200))), "#ffffff")
    assert list(icons) == ["apple", "small", "large", "maskable"]
    assert _open(icons["apple"]).size == (180, 180)


def test_child_answer_is_checked() -> None:
    icons = render_icons(_stored(make_sign((200, 200))), "#ffffff")
    sizes = [len(icon) for icon in icons]
    assert list(split_icons(sizes, b"".join(icons))) == [spec.name for spec in ICON_SPECS]
    swapped = [icons[1], icons[0], icons[2], icons[3]]
    for bad_sizes, body in (
        (None, b""),
        (sizes[:3], b"".join(icons[:3])),
        ([len(icon) for icon in swapped], b"".join(swapped)),
        ([*sizes[:3], 0], b"".join(icons[:3])),
        ([10**9, *sizes[1:]], b"".join(icons)),
        (sizes, b"".join(icons) + b"tail"),
        (sizes, b"<svg/>" + b"".join(icons)[6:]),
    ):
        with pytest.raises(IconsError):
            split_icons(bad_sizes, body)
