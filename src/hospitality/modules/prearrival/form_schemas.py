"""Анкета до заезда на границах (spec 0104 §3): закрытый перечень полей, свободного текста нет.

`PrearrivalField` — всё, что анкета умеет спросить; отель только включает поля
(`fields_of`, NG-7). Данные документа приходят целиком или не приходят вовсе: половина
паспорта ресепшену не поможет, а хранить её незачем (закон о ПД, ст. 7 п. 9 — запись
docs/founder-review PR #1549).
"""

from __future__ import annotations

import enum
import re
import secrets
import uuid
from datetime import date, datetime
from typing import Annotated, Final

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
)

from hospitality.modules.prearrival.countries import COUNTRY_CODES
from hospitality.platform.config_values import LocalizedText
from hospitality.platform.prearrival_config import MAX_PREARRIVAL_REQUEST_OPTIONS
from hospitality.shared.db import utc_now


class PrearrivalField(enum.StrEnum):
    """Поля анкеты — закрытый перечень (§3)."""

    ARRIVAL_TIME = "arrival_time"
    REQUESTS = "requests"
    LAST_NAME = "last_name"
    FIRST_NAME = "first_name"
    CITIZENSHIP = "citizenship"
    BIRTH_DATE = "birth_date"
    DOCUMENT_KIND = "document_kind"
    DOCUMENT_NUMBER = "document_number"


DOCUMENT_FIELDS: Final = (
    PrearrivalField.LAST_NAME,
    PrearrivalField.FIRST_NAME,
    PrearrivalField.CITIZENSHIP,
    PrearrivalField.BIRTH_DATE,
    PrearrivalField.DOCUMENT_KIND,
    PrearrivalField.DOCUMENT_NUMBER,
)


class ArrivalTime(enum.StrEnum):
    """«Когда вы приедете?» — часы отеля."""

    BEFORE_14 = "before_14"
    FROM_14_TO_18 = "14_18"
    FROM_18_TO_22 = "18_22"
    AFTER_22 = "after_22"
    UNKNOWN = "unknown"


class DocumentKind(enum.StrEnum):
    PASSPORT = "passport"
    ID_CARD = "id_card"


# Латиница с диакритикой («Müller», «Nguyễn»), апостроф, дефис, точка и пробел. Страница
# берёт те же строки в `pattern` полей: гость видит ошибку до отправки.
LATIN_NAME_PATTERN: Final = r"[A-Za-zÀ-ÖØ-öø-ɏḀ-ỿ][A-Za-zÀ-ÖØ-öø-ɏḀ-ỿ' .\-]{0,59}"
# Не длиннее 15 знаков: номеру банковской карты здесь места нет (NG-3).
DOCUMENT_NUMBER_PATTERN: Final = r"[A-Z0-9]{4,15}"
_EARLIEST_BIRTH_DATE: Final = date(1900, 1, 1)


def _plain_apostrophe(value: object) -> object:
    # Клавиатура iPhone ставит «’» вместо «'» (O’Brien).
    return value.replace("’", "'") if isinstance(value, str) else value


def _without_separators(value: object) -> object:
    return re.sub(r"[\s\-]", "", value).upper() if isinstance(value, str) else value


def _known_country(value: str) -> str:
    if value not in COUNTRY_CODES:
        raise ValueError("unknown country code")
    return value


def _plausible_birth_date(value: date) -> date:
    if not _EARLIEST_BIRTH_DATE <= value < utc_now().date():
        raise ValueError("birth date is out of range")
    return value


LatinName = Annotated[
    str,
    BeforeValidator(_plain_apostrophe),
    StringConstraints(strip_whitespace=True, pattern=f"^{LATIN_NAME_PATTERN}$"),
]


class GuestDocument(BaseModel):
    """Данные документа — только держателя брони, текстом; оригинал он покажет у стойки."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    last_name: LatinName
    first_name: LatinName
    citizenship: Annotated[str, AfterValidator(_known_country)]
    birth_date: Annotated[date, AfterValidator(_plausible_birth_date)]
    document_kind: DocumentKind
    document_number: Annotated[
        str,
        BeforeValidator(_without_separators),
        StringConstraints(pattern=f"^{DOCUMENT_NUMBER_PATTERN}$"),
    ]


class PrearrivalAnswers(BaseModel):
    """Ответы гостя, как их прислала страница; поле вне перечня — отказ."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    arrival_time: ArrivalTime
    # Ключи галочек «Что подготовить?» (`PrearrivalRequestOption.key`).
    requests: tuple[Annotated[str, Field(max_length=16)], ...] = Field(
        default=(), max_length=MAX_PREARRIVAL_REQUEST_OPTIONS
    )
    document: GuestDocument | None = None


class PreRegistrationSubmit(BaseModel):
    """Отправка анкеты: токен ссылки заезда, версия показанного согласия, ответы."""

    token: str = Field(min_length=1, max_length=128)
    consent_version: str = Field(min_length=1, max_length=16)
    answers: PrearrivalAnswers


class PreRegistrationResult(enum.StrEnum):
    """Исход отправки — опора ответа гостю."""

    ACCEPTED = "accepted"
    # День заезда наступил: по ссылке уже спрашивают номер комнаты.
    DAY_HAS_COME = "day_has_come"
    # Отель сменил настройки, пока страница была открыта: такого поля или галочки больше нет.
    NOT_OFFERED = "not_offered"
    LOCKED = "locked"
    EXPIRED = "expired"


class PrearrivalRequestOption(BaseModel):
    """Галочка «Что подготовить?»: ключ — от текста, поэтому перестановка пунктов в настройках
    отеля не превратит «Детскую кроватку» в «Ранний заезд»."""

    key: str
    text: LocalizedText


class PrearrivalForm(BaseModel):
    """Что показать гостю: включённые поля и галочки отеля. Прежних ответов здесь нет."""

    fields: tuple[PrearrivalField, ...]
    request_options: tuple[PrearrivalRequestOption, ...]


class StoredAnswers(BaseModel):
    """Содержимое шифртекста: ответы, тексты галочек на день отправки и соль хэша."""

    # Ошибка разбора называет поле, но не значение: в нём может быть номер документа.
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    salt: str = Field(default_factory=lambda: secrets.token_hex(16))
    arrival_time: ArrivalTime
    requests: tuple[LocalizedText, ...] = ()
    document: GuestDocument | None = None


class SubmittedForm(BaseModel):
    """Анкета для ресепшена (§5): ответы, а о документе — только есть ли он."""

    invite_id: uuid.UUID
    booking_ref: str
    arrival_date: date
    submissions: int
    submitted_at: datetime
    reviewed_at: datetime | None
    # None — ответы не расшифровать: ключа на контуре нет или он сменился.
    arrival_time: ArrivalTime | None
    requests: tuple[LocalizedText, ...] = ()
    has_document: bool = False
    # Что подтверждает «Просмотрено»; None — в анкете есть документ (хэш даёт только показ)
    # или ответы не прочитать.
    review_sha256: str | None = None


class ShownDocument(BaseModel):
    """Данные документа, показанные ресепшену, и хэш показанного — предмет подтверждения."""

    document: GuestDocument
    content_sha256: str
