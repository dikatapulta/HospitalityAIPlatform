"""Снимок подписи на бумаге: чернила на прозрачном фоне (spec 0077 §4.1).

Обрезает и чистит фото браузер (`staff_portal/static/memo_signature_ink.js`); сюда приходит
уже маленький PNG, и верить ему нельзя. `rebuild_signature` исполняется в дочернем процессе
(`file_sandbox.rebuild_signature_isolated`, FOUNDATION §11) и берёт из картинки одно — где
чернила и насколько плотные (канал прозрачности). Цвет, метаданные и всё остальное остаются
в исходнике: рисунок собирается заново одним цветом. `read_rebuilt` зовёт родитель: ответ
ребёнка на веру не берётся.

Чистые функции без БД и хранилища.
"""

from __future__ import annotations

import enum
import io
import struct
import warnings
from dataclasses import dataclass
from typing import Final

from PIL import Image, UnidentifiedImageError

# Браузер шлёт рисунок до 1000×400 — это десятки килобайт; больше — не он.
SIGNATURE_MAX_BYTES: Final = 512 * 1024
SOURCE_MAX_SIDE: Final = 2000
# Хранится до 1000×400: на бумаге подпись занимает 34 мм — запас на 600 точек на дюйм.
SIGNATURE_BOX: Final = (1000, 400)
# Тёмно-синие чернила — тот же цвет, что у нарисованной подписи на печатном листе
# (`staff_portal/static/memo_print.css`).
INK_COLOR: Final = (22, 48, 110)
# Плотности чернил в файле — 16 ступеней: глаз разницы не видит, а файл втрое меньше.
_LEVELS: Final = 16
_LEVEL_STEP: Final = 255 // (_LEVELS - 1)
# Чернилами считается то, что видно: край сглаживания в счёт не идёт.
_VISIBLE: Final = 64
_MIN_INK_PIXELS: Final = 150
_MIN_LONG_SIDE: Final = 40
# Подпись — линии: даже толстым маркером они закрывают меньше половины своей рамки.
_MAX_INK_SHARE: Final = 0.5
_PNG_SIGNATURE: Final = b"\x89PNG\r\n\x1a\n"


class SignatureProblem(enum.StrEnum):
    """Почему рисунок не годится в образцы — причина отказа и ключ текста сотруднику."""

    NOT_IMAGE = "not_image"
    TOO_LARGE = "too_large"
    BLANK = "blank"  # чернил нет или пара точек
    SOLID = "solid"  # сплошное пятно: фон не убран или фото прислали как есть


class SignatureRejectedError(Exception):
    def __init__(self, problem: SignatureProblem) -> None:
        super().__init__(problem.value)
        self.problem = problem


@dataclass(frozen=True)
class RebuiltSignature:
    png: bytes
    width: int
    height: int


def rebuild_signature(data: bytes) -> bytes:
    """PNG одним цветом чернил, обрезанный по ним; не подпись — `SignatureRejectedError`."""
    alpha = _ink_of(data)
    visible = alpha.point(lambda level: 255 if level >= _VISIBLE else 0)
    box = visible.getbbox()
    if box is None:
        raise SignatureRejectedError(SignatureProblem.BLANK)
    width, height = box[2] - box[0], box[3] - box[1]
    pixels = visible.histogram()[255]
    if pixels < _MIN_INK_PIXELS or max(width, height) < _MIN_LONG_SIDE:
        raise SignatureRejectedError(SignatureProblem.BLANK)
    if pixels > width * height * _MAX_INK_SHARE:
        raise SignatureRejectedError(SignatureProblem.SOLID)
    alpha = alpha.crop(box)
    alpha.thumbnail(SIGNATURE_BOX, Image.Resampling.LANCZOS)
    levels = alpha.point(lambda level: (level + _LEVEL_STEP // 2) // _LEVEL_STEP)
    # Палитра: 16 раз один цвет, ступени отличаются только прозрачностью.
    drawing = Image.frombytes("P", levels.size, levels.tobytes())
    drawing.putpalette(INK_COLOR * _LEVELS)
    out = io.BytesIO()
    drawing.save(
        out,
        format="PNG",
        bits=4,
        optimize=True,
        transparency=bytes(level * _LEVEL_STEP for level in range(_LEVELS)),
    )
    return out.getvalue()


def _ink_of(data: bytes) -> Image.Image:
    """Канал прозрачности присланного PNG; у картинки без него он сплошной."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data), formats=("PNG",)) as source:
                if max(source.size) > SOURCE_MAX_SIDE:
                    raise SignatureRejectedError(SignatureProblem.TOO_LARGE)
                return source.convert("RGBA").getchannel("A")
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise SignatureRejectedError(SignatureProblem.TOO_LARGE) from exc
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        raise SignatureRejectedError(SignatureProblem.NOT_IMAGE) from exc


def read_rebuilt(body: bytes) -> RebuiltSignature:
    """Ответ ребёнка → рисунок с размерами; не PNG в пределах `SIGNATURE_BOX` — `ValueError`."""
    if len(body) > SIGNATURE_MAX_BYTES or not body.startswith(_PNG_SIGNATURE) or len(body) < 24:
        raise ValueError("sandbox returned a signature that is not a PNG")
    width, height = struct.unpack(">II", body[16:24])
    if not (0 < width <= SIGNATURE_BOX[0] and 0 < height <= SIGNATURE_BOX[1]):
        raise ValueError("sandbox returned a signature over the ceilings")
    return RebuiltSignature(body, width, height)
