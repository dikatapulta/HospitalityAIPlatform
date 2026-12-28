"""Снимок подписи (spec 0077 §4.1): сервер собирает рисунок заново — цвет, метаданные и поля
присланного не остаются, пустое и сплошное не проходит; ответ песочницы сверяется."""

from __future__ import annotations

import io
import math
from typing import Any

import pytest
from PIL import Image, ImageDraw
from PIL.PngImagePlugin import PngInfo

from hospitality.platform import file_sandbox
from hospitality.platform.file_sandbox import SandboxFailedError, rebuild_signature_isolated
from hospitality.platform.file_signature import (
    INK_COLOR,
    SIGNATURE_BOX,
    SIGNATURE_MAX_BYTES,
    SignatureProblem,
    SignatureRejectedError,
    read_rebuilt,
    rebuild_signature,
)


def png_bytes(image: Image.Image, **options: Any) -> bytes:
    out = io.BytesIO()
    image.save(out, format="PNG", **options)
    return out.getvalue()


def make_signature(
    size: tuple[int, int] = (900, 360),
    *,
    color: tuple[int, int, int] = (200, 30, 30),
    line: int = 9,
) -> Image.Image:
    """Выдуманный росчерк на прозрачном поле — как его шлёт браузер."""
    image = Image.new("RGBA", size, (0, 0, 0, 0))
    width, height = size
    points = [
        (width * (0.1 + 0.8 * t / 200), height * (0.5 + 0.3 * math.sin(t / 9))) for t in range(201)
    ]
    ImageDraw.Draw(image).line(points, fill=(*color, 255), width=line, joint="curve")
    return image


def _problem(data: bytes) -> SignatureProblem:
    with pytest.raises(SignatureRejectedError) as refused:
        rebuild_signature(data)
    return refused.value.problem


def test_only_ink_survives() -> None:
    """Своего цвета, метаданных и пустых полей у присланной картинки не остаётся."""
    info = PngInfo()
    info.add_text("Comment", "GPS 43.238949 76.889709")
    exif = Image.Exif()
    exif[0x010E] = "GPS 43.238949 76.889709"
    sent = png_bytes(make_signature(), pnginfo=info, exif=exif, icc_profile=b"\0" * 128)
    assert b"GPS 43.238949" in sent

    rebuilt = rebuild_signature(sent)
    assert b"GPS" not in rebuilt and b"iCCP" not in rebuilt and b"eXIf" not in rebuilt
    with Image.open(io.BytesIO(rebuilt)) as image:
        assert not image.getexif() and "Comment" not in image.info
        picture = image.convert("RGBA")
    alpha = picture.getchannel("A")
    visible = {pixel[:3] for pixel in picture.get_flattened_data() if pixel[3]}  # type: ignore[index]
    assert visible == {INK_COLOR}
    assert alpha.getextrema() == (0, 255)  # фон прозрачный, чернила плотные
    # Обрезано по чернилам: росчерк занимал 80 % ширины и 60 % высоты поля.
    assert picture.width == pytest.approx(900 * 0.8, abs=12)
    assert picture.height == pytest.approx(360 * 0.6, abs=12)
    assert len(rebuilt) < 12_000


def test_big_picture_is_brought_to_the_stored_size() -> None:
    rebuilt = read_rebuilt(rebuild_signature(png_bytes(make_signature((2000, 1900)))))
    assert rebuilt.width <= SIGNATURE_BOX[0]
    assert SIGNATURE_BOX[1] * 0.9 < rebuilt.height <= SIGNATURE_BOX[1]


def test_blank_and_solid_are_refused() -> None:
    assert _problem(png_bytes(Image.new("RGBA", (900, 360), (0, 0, 0, 0)))) == "blank"
    speck = Image.new("RGBA", (900, 360), (0, 0, 0, 0))
    ImageDraw.Draw(speck).ellipse((400, 200, 420, 220), fill=(0, 0, 0, 255))
    assert _problem(png_bytes(speck)) == "blank"
    faint = make_signature()
    faint.putalpha(faint.getchannel("A").point(lambda level: level // 8))
    assert _problem(png_bytes(faint)) == "blank"
    # Фото как есть: прозрачности нет — «чернила» везде.
    assert _problem(png_bytes(Image.new("RGB", (900, 360), "white"))) == "solid"
    blot = Image.new("RGBA", (900, 360), (0, 0, 0, 0))
    ImageDraw.Draw(blot).ellipse((100, 50, 700, 300), fill=(0, 0, 0, 255))
    assert _problem(png_bytes(blot)) == "solid"


def test_what_is_not_a_small_png_is_refused() -> None:
    jpeg = io.BytesIO()
    Image.new("RGB", (900, 360), "white").save(jpeg, format="JPEG")
    for data in (b"", b"<svg/>", jpeg.getvalue(), png_bytes(make_signature())[:300]):
        assert _problem(data) == "not_image"
    assert _problem(png_bytes(make_signature((2001, 300)))) == "too_large"
    # «Бомба»: килобайты, которые разворачиваются в сотни мегабайт.
    assert _problem(png_bytes(Image.new("1", (20_000, 20_000)))) == "too_large"


async def test_sandbox_rebuilds_and_refuses() -> None:
    rebuilt = await rebuild_signature_isolated(png_bytes(make_signature()))
    with Image.open(io.BytesIO(rebuilt.png)) as image:
        assert image.size == (rebuilt.width, rebuilt.height)
    for data, problem in (
        (b"not a picture", "not_image"),
        (png_bytes(Image.new("RGBA", (300, 100), (0, 0, 0, 0))), "blank"),
        (b"\x89PNG\r\n\x1a\n" + b"\0" * SIGNATURE_MAX_BYTES, "too_large"),
    ):
        with pytest.raises(SignatureRejectedError) as refused:
            await rebuild_signature_isolated(data)
        assert refused.value.problem == problem


async def test_child_death_is_a_verdict_only_when_the_sandbox_is_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken(operation: str, data: bytes) -> tuple[dict[str, Any], bytes]:
        if data:
            raise SandboxFailedError("exit -9")
        return {}, b""

    monkeypatch.setattr(file_sandbox, "_run_child", broken)
    with pytest.raises(SignatureRejectedError):
        await rebuild_signature_isolated(b"x")

    async def dead(operation: str, data: bytes) -> tuple[dict[str, Any], bytes]:
        raise SandboxFailedError("child did not start")

    monkeypatch.setattr(file_sandbox, "_run_child", dead)
    with pytest.raises(SandboxFailedError):
        await rebuild_signature_isolated(b"x")


def test_child_answer_is_checked() -> None:
    wide = png_bytes(Image.new("RGBA", (SIGNATURE_BOX[0] + 1, 10)))
    for body in (b"", b"<svg/>", b"\x89PNG\r\n\x1a\n", wide, wide + b"\0" * SIGNATURE_MAX_BYTES):
        with pytest.raises(ValueError):
            read_rebuilt(body)
