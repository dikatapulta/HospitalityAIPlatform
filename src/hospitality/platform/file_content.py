"""Содержимое загружаемого файла: что принимаем, как проверяем, как шифруем (spec 0047 §4–§5).

Чистые функции без БД и без хранилища. `prepare_upload` исполняется в дочернем
процессе (`platform/file_sandbox.py`, FOUNDATION §11), шифрование — в сервисе
`platform/files.py`.

Тип определяется по байтам, а не по имени и не по `Content-Type` клиента:
`%PDF-` — PDF, zip с `word/document.xml` — DOCX, с `xl/workbook.xml` — XLSX, иначе —
попытка декодировать
картинку (JPEG, PNG, WebP). Картинка перекодируется в WebP со стороной не
больше лимита назначения и без метаданных: EXIF с геолокацией не уезжает, а
сама перекодировка и есть проверка — не декодируется, значит не картинка.
Из EXIF читается только тег ориентации — снимок с телефона ложится прямо.
Цвета переводятся в sRGB по встроенному профилю ICC, а сам профиль не уезжает:
без перевода фото iPhone (Display P3) в браузере выходят тусклее.
PDF, DOCX и XLSX хранятся как есть: здесь их не разбирают (FOUNDATION §11 — разбор
документов в воркере, это #493), только проверяют сигнатуру, а у DOCX и XLSX — что
в пакете нет макросов, встроенных объектов и внешних связей (`office_package.py`).
"""

from __future__ import annotations

import enum
import hashlib
import io
import os
import warnings
import zipfile
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from PIL import Image, ImageCms, UnidentifiedImageError

from hospitality.platform.office_package import OfficePackageError, OfficeVerdict, inspect_package


class FilePurpose(enum.StrEnum):
    """Назначение файла: от него зависят допустимые типы, лимиты и срок хранения."""

    MENU_PHOTO = "menu_photo"  # фото блюда или товара (#418)
    GUEST_DOCUMENT = "guest_document"  # реквизиты, доверенность и т.п. от гостя (#493)
    REQUEST_PHOTO = "request_photo"  # фото к заявке (#82)
    HOTEL_LOGO = "hotel_logo"  # знак отеля в шапке гостевого чата (spec 0066 §4)
    DOCUMENT_LOGO = "document_logo"  # логотип на печатных бумагах отеля (spec 0077 §5.1)
    # Знак отеля в кабинете и собранные из него иконки приложения (spec 0115).
    CABINET_MARK = "cabinet_mark"
    MEMO_DEMAND = "memo_demand"  # фото бумажного требования объяснения (spec 0077 §6)
    MEMO_ATTACHMENT = "memo_attachment"  # вложение служебной записки (spec 0077 §5.2)
    SALES_ATTACHMENT = "sales_attachment"  # вложение письма отдела продаж (spec 0100 §3)
    WELCOME_PHOTO = "welcome_photo"  # фото курса и людей Welcome-тренинга (spec 0118 §9)


class FileKind(enum.StrEnum):
    IMAGE = "image"
    PDF = "pdf"
    DOCX = "docx"
    XLSX = "xlsx"


IMAGE_MAX_BYTES = 5 * 1024 * 1024
DOCUMENT_MAX_BYTES = 10 * 1024 * 1024
# Предел декодирования: 40 Мп — фото любого телефона с запасом; больше —
# «бомба» (PNG в килобайты, разворачивающийся в гигабайты памяти).
IMAGE_MAX_PIXELS = 40_000_000
WEBP_QUALITY = 82

DOCX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
# Что ложится в хранилище по виду файла: content type и расширение. Одна таблица
# на проверку и на родителя песочницы — тот не берёт их из ответа ребёнка.
KIND_FORMATS: dict[FileKind, tuple[str, str]] = {
    FileKind.IMAGE: ("image/webp", "webp"),
    FileKind.PDF: ("application/pdf", "pdf"),
    FileKind.DOCX: (DOCX_CONTENT_TYPE, "docx"),
    FileKind.XLSX: (XLSX_CONTENT_TYPE, "xlsx"),
}
# Тег ориентации EXIF → поворот, который ставит снимок прямо (таблица
# `ImageOps.exif_transpose`). Сам EXIF не пересобирается: на кривом теге
# (разрешение строкой) пересборка падала `TypeError` (ревью PR #495, Н-1).
_EXIF_ORIENTATION_TAG = 0x0112
_ORIENTATION_TRANSPOSE = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}


# Цель перевода цветов: профиль ICC файл теряет вместе с метаданными, а
# картинка без профиля браузер рисует как sRGB (ревью PR #495, Н-22).
_SRGB_PROFILE = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB"))


@dataclass(frozen=True)
class PurposeRules:
    kinds: frozenset[FileKind]
    image_max_side: int
    # Потолок любого типа у назначения; `None` — потолок по виду (`_KIND_MAX_BYTES`).
    max_bytes: int | None = None


# Фото блюда и фото к заявке смотрят на экране — 960 px хватает. Фото
# реквизитов читают глазами и моделью (#493): цифры БИН/ИИК на 960 px
# неразборчивы, поэтому сторона больше.
PURPOSE_RULES: dict[FilePurpose, PurposeRules] = {
    FilePurpose.MENU_PHOTO: PurposeRules(frozenset({FileKind.IMAGE}), 960),
    FilePurpose.REQUEST_PHOTO: PurposeRules(frozenset({FileKind.IMAGE}), 960),
    # Знак отеля — кружок 44 px: 256 px хватает экрану с тремя пикселями на точку.
    FilePurpose.HOTEL_LOGO: PurposeRules(frozenset({FileKind.IMAGE}), 256),
    # Логотип на бумаге — около 36 мм шириной: 1024 px — с запасом на 600 точек на дюйм.
    FilePurpose.DOCUMENT_LOGO: PurposeRules(frozenset({FileKind.IMAGE}), 1024),
    # Из знака собирается иконка 512 px (`file_icons.py`): запас вдвое — чёткие тонкие линии.
    FilePurpose.CABINET_MARK: PurposeRules(frozenset({FileKind.IMAGE}), 1024),
    FilePurpose.GUEST_DOCUMENT: PurposeRules(
        frozenset({FileKind.IMAGE, FileKind.PDF, FileKind.DOCX}), 1600
    ),
    # Фото подписанного требования читают глазами — текст и подпись, как у реквизитов.
    FilePurpose.MEMO_DEMAND: PurposeRules(frozenset({FileKind.IMAGE}), 1600),
    # Вложение записки — КП, счёт, фото поломки (spec 0077 §5.2): снимок счёта с телефона
    # бывает больше 5 МБ, а автор записки видит одно число — 10 МБ на любой файл.
    FilePurpose.MEMO_ATTACHMENT: PurposeRules(
        frozenset({FileKind.IMAGE, FileKind.PDF, FileKind.DOCX, FileKind.XLSX}),
        1600,
        max_bytes=DOCUMENT_MAX_BYTES,
    ),
    # Карточка курса — во всю ширину телефона, как фото блюда (spec 0118 §9).
    FilePurpose.WELCOME_PHOTO: PurposeRules(frozenset({FileKind.IMAGE}), 960),
    # Вложение письма клиента (spec 0100 §3): договор, список гостей, реквизиты, фото зала —
    # читают глазами, как вложение записки; прочие типы отклоняются строкой в ленте.
    FilePurpose.SALES_ATTACHMENT: PurposeRules(
        frozenset({FileKind.IMAGE, FileKind.PDF, FileKind.DOCX, FileKind.XLSX}),
        1600,
        max_bytes=DOCUMENT_MAX_BYTES,
    ),
}

_KIND_MAX_BYTES = {
    FileKind.IMAGE: IMAGE_MAX_BYTES,
    FileKind.PDF: DOCUMENT_MAX_BYTES,
    FileKind.DOCX: DOCUMENT_MAX_BYTES,
    FileKind.XLSX: DOCUMENT_MAX_BYTES,
}


class RejectReason(enum.StrEnum):
    TOO_LARGE = "too_large"
    UNSUPPORTED_TYPE = "unsupported_type"
    MACROS = "macros"
    # Встроенный объект или связь вне пакета у DOCX и XLSX (sec#62) — тот же ERR-FILES-003.
    EXTERNAL_CONTENT = "external_content"


class FileRejectedError(Exception):
    """Файл не принят; `reason` решает код ошибки (ERR-FILES-001…003)."""

    def __init__(self, reason: RejectReason, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason


@dataclass(frozen=True)
class PreparedFile:
    """Что ляжет в хранилище (до шифрования) и в строку `uploaded_files`."""

    kind: FileKind
    data: bytes
    content_type: str
    extension: str
    sha256: str


def max_upload_bytes(purpose: FilePurpose) -> int:
    """Потолок сырого файла для назначения — свой у назначения или по самому крупному
    допустимому типу."""
    rules = PURPOSE_RULES[purpose]
    return rules.max_bytes or max(_KIND_MAX_BYTES[kind] for kind in rules.kinds)


def prepare_upload(purpose: FilePurpose, data: bytes) -> PreparedFile:
    """Проверить и подготовить файл; негодный — `FileRejectedError`.

    Синхронная и тяжёлая (декодирование картинки): сервис зовёт её в потоке.
    """
    rules = PURPOSE_RULES[purpose]
    if len(data) > max_upload_bytes(purpose):
        raise FileRejectedError(RejectReason.TOO_LARGE, f"{len(data)} bytes")
    kind = _detect_kind(data)
    if kind not in rules.kinds:
        raise FileRejectedError(RejectReason.UNSUPPORTED_TYPE, f"{kind} not allowed")
    if len(data) > (rules.max_bytes or _KIND_MAX_BYTES[kind]):
        raise FileRejectedError(RejectReason.TOO_LARGE, f"{len(data)} bytes for {kind}")
    if kind in (FileKind.DOCX, FileKind.XLSX):
        _check_office(data)
    prepared = reencode_image(data, rules.image_max_side) if kind is FileKind.IMAGE else data
    content_type, extension = KIND_FORMATS[kind]
    return PreparedFile(
        kind=kind,
        data=prepared,
        content_type=content_type,
        extension=extension,
        sha256=hashlib.sha256(prepared).hexdigest(),
    )


def _detect_kind(data: bytes) -> FileKind:
    if data.startswith(b"%PDF-"):
        return FileKind.PDF
    if data.startswith(b"PK\x03\x04"):
        return _office_kind(data)
    # Остальное обязано оказаться картинкой — это решит декодирование.
    return FileKind.IMAGE


def _office_kind(data: bytes) -> FileKind:
    """Zip — документ Word или таблица Excel по оглавлению; другой zip — отказ."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = set(archive.namelist())
    except (zipfile.BadZipFile, ValueError):
        names = set()
    if "[Content_Types].xml" in names:
        if "word/document.xml" in names:
            return FileKind.DOCX
        if "xl/workbook.xml" in names:
            return FileKind.XLSX
    raise FileRejectedError(RejectReason.UNSUPPORTED_TYPE, "zip that is not a .docx or .xlsx")


_OFFICE_REASONS = {
    OfficeVerdict.MACROS: RejectReason.MACROS,
    OfficeVerdict.EXTERNAL: RejectReason.EXTERNAL_CONTENT,
    # Битый архив, разметка, потолок — «не тот формат», а не сбой: повтор его не спасёт
    # (ревью PR #495, Н-1).
    OfficeVerdict.BROKEN: RejectReason.UNSUPPORTED_TYPE,
}


def _check_office(data: bytes) -> None:
    """Пакет Word или Excel без макросов, встроенных объектов и внешних связей (spec 0047 §4)."""
    try:
        inspect_package(data)
    except OfficePackageError as exc:
        raise FileRejectedError(_OFFICE_REASONS[exc.verdict], str(exc)) from exc


def reencode_image(data: bytes, max_side: int, *, method: int = 4) -> bytes:
    """Картинка заново собранной WebP; `method` ниже — быстрее, но файл чуть больше."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as source:
                if source.width * source.height > IMAGE_MAX_PIXELS:
                    raise FileRejectedError(
                        RejectReason.TOO_LARGE, f"{source.width}x{source.height} pixels"
                    )
                # Ориентация — до уменьшения, пока EXIF исходника на месте:
                # иначе фото с телефона легло бы набок.
                transpose = _orientation_transpose(source)
                # Сначала уменьшение на месте (JPEG — сразу декодированием в
                # уменьшенном масштабе): копии ниже делаются уже с маленькой
                # картинки. Рамка квадратная — поворот её не нарушит.
                source.thumbnail((max_side, max_side))
                image = source.transpose(transpose) if transpose is not None else source
                has_alpha = image.mode in ("RGBA", "LA", "PA") or (
                    image.mode == "P" and "transparency" in image.info
                )
                image = image.convert("RGBA" if has_alpha else "RGB")
                image = _to_srgb(image, source.info.get("icc_profile"))
                # Сохраняется пиксельная копия без info: EXIF, XMP, ICC и
                # комментарии остаются в исходнике и в файл не попадают.
                clean = Image.new(image.mode, image.size)
                clean.paste(image)
                out = io.BytesIO()
                clean.save(out, format="WEBP", quality=WEBP_QUALITY, method=method)
                return out.getvalue()
    except FileRejectedError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise FileRejectedError(RejectReason.TOO_LARGE, "decompression bomb") from exc
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        raise FileRejectedError(RejectReason.UNSUPPORTED_TYPE, "not a decodable image") from exc


def _to_srgb(image: Image.Image, icc: object) -> Image.Image:
    """Цвета — в sRGB по встроенному профилю; профиля нет или он не читается —
    картинка как есть: лучше принять фото чуть тусклее, чем отказать."""
    if not isinstance(icc, bytes) or not icc:
        return image
    try:
        profile = ImageCms.ImageCmsProfile(io.BytesIO(icc))
        converted = ImageCms.profileToProfile(image, profile, _SRGB_PROFILE, outputMode=image.mode)
    except Exception:
        # Профиль CMYK у картинки, уже ставшей RGB, битый профиль и любой иной
        # сбой перевода: картинка уже декодирована, и отказ ей стал бы 415
        # законному фото (ревью PR #549, Н-7) — как у кривого EXIF ниже.
        return image
    return converted if converted is not None else image


def _orientation_transpose(source: Image.Image) -> Image.Transpose | None:
    """Поворот по тегу ориентации EXIF; EXIF не читается — снимок как есть.

    Нечитаемый EXIF не делает картинку негодной: она декодируется, и гостю
    лучше принять её неповёрнутой, чем отказать.
    """
    try:
        orientation = source.getexif().get(_EXIF_ORIENTATION_TAG)
    except Exception:  # кривой EXIF — любой сбой разбора, а не только OSError
        return None
    return _ORIENTATION_TRANSPOSE.get(orientation) if isinstance(orientation, int) else None


# --- Шифрование на томе (FOUNDATION §11, ADR-022) ----------------------------
# Формат объекта: версия (1 байт) + nonce (12) + шифртекст с тегом GCM. Версия —
# задел на смену ключа без миграции схемы. AAD — ключ объекта в хранилище:
# файл, переложенный под чужой ключ (другой тенант, другое назначение), не
# расшифруется.

_CIPHER_VERSION = b"\x01"
_NONCE_BYTES = 12


class FileDecryptError(Exception):
    """Объект не расшифровался: другой ключ шифрования или объект подменён."""


def encrypt_object(plaintext: bytes, key: bytes, storage_key: str) -> bytes:
    nonce = os.urandom(_NONCE_BYTES)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, storage_key.encode())
    return _CIPHER_VERSION + nonce + ciphertext


def decrypt_object(blob: bytes, key: bytes, storage_key: str) -> bytes:
    if not blob.startswith(_CIPHER_VERSION) or len(blob) < 1 + _NONCE_BYTES:
        raise FileDecryptError("unknown object format")
    nonce = blob[1 : 1 + _NONCE_BYTES]
    try:
        return AESGCM(key).decrypt(nonce, blob[1 + _NONCE_BYTES :], storage_key.encode())
    except InvalidTag as exc:
        raise FileDecryptError("authentication tag mismatch") from exc
