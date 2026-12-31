"""Приём жалобы без кода (spec 0119 §6, ADR-039): лимиты, тело, фото, дело.

Порядок — условие ADR: лимиты считаются до чтения тела, модели в запросе нет, ЧП-слова ищет
код (`ai/urgency.py`). Проживание, имя и прежние жалобы не читаются вовсе, поэтому ответ не
зависит от того, живёт ли кто-нибудь в номере. Слова и контакт гостя в лог не идут.

Тело с фото читается, заняв место (`slots.py`): сколько их в памяти разом, лимиты не считают.

Лимиты fail-open, как у всех гостевых дверей (spec 0023): Redis лёг — жалобу принимаем, а
срочные карточки всё равно держит домен (`complaints._form_may_ring`) — их счёт в базе.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from typing import Annotated, Final, Literal, NoReturn

from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from hospitality.ai.urgency import detect_emergency, emergency_reply
from hospitality.channels.common.consent import CONSENT_VERSION
from hospitality.channels.web.complaint import slots
from hospitality.channels.web.complaint.hotel import ComplaintForm, form_photos_on
from hospitality.channels.web.complaint.page import DEVICE_HEADER, WHERE_OTHER
from hospitality.modules.feedback import api as feedback_api
from hospitality.modules.guests import api as guests_api
from hospitality.platform.files import (
    ERR_FILE_TOO_LARGE,
    FilePurpose,
    delete_file,
    store_upload,
)
from hospitality.platform.upload_form import (
    UploadBodyTooLargeError,
    UploadedPart,
    UploadForm,
    UploadFormError,
    read_upload_form,
)
from hospitality.shared.alphabet import MIN_LETTERS, MIN_SHARE, Alphabet, dominant_alphabet
from hospitality.shared.clientip import client_ip
from hospitality.shared.db import utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_guest_rate_limited
from hospitality.shared.ratelimit import consume_rate_limit
from hospitality.shared.tenancy import current_tenant_id

logger = get_logger(module=__name__)

_HOUR: Final = 3600
_DAY: Final = 86400
# (scope, предел, окно) в порядке проверки: лишние нажатия одного телефона не тратят предел
# адреса — за ним весь отель, один Wi-Fi.
DEVICE_LIMIT: Final = ("complaint_form_device", 3, _HOUR)
ADDRESS_LIMIT: Final = ("complaint_form_ip", 20, _HOUR)
HOTEL_LIMIT: Final = ("complaint_form_hotel", 100, _DAY)

# Канал записи о согласии (`consent_records`), данного кнопкой «Отправить».
CONSENT_CHANNEL: Final = "complaint_form"
_HONEYPOT_FIELD: Final = "website"
# Три фото по 5 МБ у узла файлов и запас на разметку и поля.
MAX_BODY_BYTES: Final = (5 * feedback_api.MAX_COMPLAINT_PHOTOS + 1) * 1024 * 1024
# Буквы, которых нет в русском алфавите.
_KAZAKH_LETTERS: Final = re.compile("[әғқңөұүһі]", re.IGNORECASE)


class ComplaintAccepted(BaseModel):
    """Ответ гостю: номер жалобы и, если в его словах ЧП, — куда звонить (ADR-039 п. 1)."""

    number: int
    emergency: str | None = None


class _Fields(BaseModel):
    """Поля формы. `where` — ответ на «Где это было?»: ключ места либо «в номере» и «в другом
    месте» страницы; комнату и место QR даёт адрес, а не тело."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    client_key: uuid.UUID
    language: Literal["kk", "ru", "en"]
    text: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True,
            min_length=1,
            max_length=feedback_api.COMPLAINT_TEXT_MAX_CHARS,
        ),
    ]
    where: str = Field(default="", max_length=32)
    contact: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, max_length=feedback_api.COMPLAINT_CONTACT_MAX_CHARS
        ),
    ] = ""


async def accept(form: ComplaintForm, request: Request) -> ComplaintAccepted:
    """Принять жалобу (внутри `tenant_context`); отказ — ERR-COMPLAINT-004…007, ERR-FILES-*."""
    await _consume_limits(request)
    photo_ids: list[uuid.UUID] = []
    try:
        if _is_light(request):
            fields = await _receive(request, photo_ids, max_body_bytes=slots.LIGHT_BODY_BYTES)
        else:
            async with slots.photo_slot():
                fields = await _receive(request, photo_ids, max_body_bytes=MAX_BODY_BYTES)
        emergency = detect_emergency(fields.text)
        complaint = await feedback_api.open_complaint(
            feedback_api.ComplaintCreate(
                source=feedback_api.ComplaintSource.QR_FORM,
                # Приставка: чужую жалобу из чата по её ключу отсюда не нащупать.
                client_key=f"form:{fields.client_key}",
                text=fields.text,
                language=text_language(fields.text, fields.language),
                contact=fields.contact or None,
                room_number=form.room_number,
                room_confirmed=False,
                place_key=_place_key(form, fields.where),
                is_serious=emergency is not None,
                photo_file_ids=tuple(photo_ids),
            )
        )
    finally:
        await _drop_unattached(photo_ids)
    return ComplaintAccepted(
        number=complaint.number,
        emergency=(
            emergency_reply(
                fields.language,
                form.reception_phone,
                reception_room_dial=form.reception_room_dial,
                kind=emergency.kind,
            )
            if emergency is not None
            else None
        ),
    )


def _is_light(request: Request) -> bool:
    """Тело заведомо маленькое: длина названа, и больше неё `_read_body` не прочтёт."""
    declared = request.headers.get("content-length", "")
    return declared.isdecimal() and int(declared) <= slots.LIGHT_BODY_BYTES


async def _receive(request: Request, photo_ids: list[uuid.UUID], *, max_body_bytes: int) -> _Fields:
    """Тело → проверенные поля и id сохранённых фото; байты фото живут только здесь."""
    upload = await _read_body(request, max_body_bytes)
    if upload.fields.pop(_HONEYPOT_FIELD, "").strip():
        # Бот. Но поле мог заполнить и сам браузер гостя, поэтому не «передана», а отказ:
        # человеку страница скажет подойти на ресепшен.
        logger.info("complaint_form_trap")
        _refuse("The form was filled by a machine")
    fields = _fields(upload)
    # Доказательство раньше дела: упади запись — жалобы нет, и гость нажмёт ещё раз.
    await guests_api.record_consent_evidence(
        channel=CONSENT_CHANNEL, consent_version=CONSENT_VERSION, consent_at=utc_now()
    )
    await _store_photos(upload.files, photo_ids)
    return fields


def text_language(text: str, page_language: str) -> str | None:
    """Язык слов гостя; None — неизвестен. По-русски написанное не переводится, поэтому русской
    страницы мало: на ней пишут и по-казахски, и по-английски, а ответственный читает по-русски."""
    if page_language != "ru":
        return page_language
    if _KAZAKH_LETTERS.search(text):
        return "kk"
    alphabet = dominant_alphabet(text, min_letters=MIN_LETTERS, min_share=MIN_SHARE)
    return "ru" if alphabet in (None, Alphabet.CYRILLIC) else None


def _place_key(form: ComplaintForm, where: str) -> str | None:
    """Место из ответа гостя. Места уже нет в настройке или ответ пуст — место самого QR: из-за
    устаревшей страницы жалобу не теряем."""
    if where == WHERE_OTHER:
        return None
    if any(place.key == where for place in form.places):
        return where
    return form.place_key


async def _consume_limits(request: Request) -> None:
    """Три ступени до чтения тела; ключи — с отелем (P-4), в лог не пишутся: там адрес гостя."""
    try:
        device = uuid.UUID(request.headers.get(DEVICE_HEADER, ""))
    except ValueError:
        _refuse("The page key is missing")
    tenant_id = current_tenant_id()
    for (scope, limit, window_seconds), key in (
        (DEVICE_LIMIT, f"{tenant_id}:{device}"),
        (ADDRESS_LIMIT, f"{tenant_id}:{client_ip(request)}"),
        (HOTEL_LIMIT, str(tenant_id)),
    ):
        decision = await consume_rate_limit(scope, key, limit=limit, window_seconds=window_seconds)
        if decision.available and not decision.allowed:
            logger.warning(
                "complaint_form_rate_limited",
                error_code=feedback_api.ERR_COMPLAINT_RATE_LIMITED,
                scope=scope,
                count=decision.count,
                limit=decision.limit,
            )
            record_guest_rate_limited(scope)
            raise AppError(
                code=feedback_api.ERR_COMPLAINT_RATE_LIMITED,
                message="Too many complaints from this form",
                status_code=429,
            )


async def _read_body(request: Request, max_body_bytes: int) -> UploadForm:
    max_files = feedback_api.MAX_COMPLAINT_PHOTOS if form_photos_on() else 0
    try:
        # Потолок времени: медленный отправитель не вправе держать место, сколько захочет.
        async with asyncio.timeout(slots.BODY_SECONDS):
            return await read_upload_form(
                request, max_body_bytes=max_body_bytes, max_files=max_files
            )
    except TimeoutError:
        raise slots.busy("slow_body") from None
    except UploadBodyTooLargeError as exc:
        raise AppError(
            code=ERR_FILE_TOO_LARGE, message="The photos are too large", status_code=413
        ) from exc
    except UploadFormError:
        _refuse("The form could not be read")


def _fields(upload: UploadForm) -> _Fields:
    """Поля → схема; отказ называет поля, но не значения: там слова и контакт гостя."""
    try:
        return _Fields.model_validate(upload.fields)
    except ValidationError as error:
        known = set(_Fields.model_fields)
        names = sorted({str(item["loc"][0]) for item in error.errors()} & known)
        _refuse(f"Fields out of the form rules: {', '.join(names) or 'unknown field'}")


def _refuse(reason: str) -> NoReturn:
    raise AppError(
        code=feedback_api.ERR_COMPLAINT_FORM_INVALID, message=reason, status_code=422
    ) from None


async def _store_photos(files: list[UploadedPart], stored: list[uuid.UUID]) -> None:
    """Фото — в узел файлов; id — сразу в `stored`: сорвись следующее, первые надо убрать."""
    for part in files:
        try:
            saved = await store_upload(FilePurpose.REQUEST_PHOTO, part.data, part.filename)
        except AppError as error:
            logger.warning(
                "complaint_form_photo_rejected",
                error_code=error.code,
                status_code=error.status_code,
            )
            raise
        stored.append(saved.id)


async def _drop_unattached(file_ids: list[uuid.UUID]) -> None:
    """Файлы, которые к делу не легли, — прочь: повтор ключа принёс вторые копии или дело не
    записалось. Приложенные остаются, даже когда карточка не завелась (ERR-COMPLAINT-006). Не
    удалился — уйдёт со сроком `request_photo`: ответ гостю о жалобе от этого не зависит."""
    if not file_ids:
        return
    attached = await feedback_api.complaint_photo_ids(file_ids)
    for file_id in file_ids:
        if file_id in attached:
            continue
        try:
            await delete_file(file_id)
        except AppError as error:
            logger.warning(
                "complaint_form_photo_not_deleted", file_id=str(file_id), error_code=error.code
            )
