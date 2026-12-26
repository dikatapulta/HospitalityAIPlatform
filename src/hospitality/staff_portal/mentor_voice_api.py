"""Действия голоса «Наставника» (spec 0110 §5, issue #1615): что с ним на экране —
`mentor_voice.py`.

- `GET …/api/mentor/voice` — отвечает ли сервис речи: нет — экран прячет кнопки; на каких
  языках у него есть голос и чья подпись стоит рядом (spec 0116 §7);
- `POST …/voice/transcribe` — тело — сам звук (`audio/*`), ответ — текст для поля ответа;
  в проверку идёт то, что сотрудник подтвердил (`mentor_api.quiz_answer`). Распознаём на
  языке занятия сотрудника;
- `POST …/voice/speak` — ссылка на показанное (`VoiceTarget`) и номер куска, ответ — звук на
  языке показанного; сколько кусков всего — заголовок `X-Voice-Parts`.

Проверки до порта, по порядку: CSRF, личность, раздел и отметка «Наставника», флаг голоса
(выключен — 404), отметка `voice` (нет — 403), открытый вопрос утверждённой главы, дневной
лимит распознаваний (429 ERR-MENTOR-009). Предел тела поднимается только после них.

Звук живёт в памяти до ответа: на диск, в базу и в лог не пишется (ADR-035 п. 9), поэтому
тело — не форма (multipart Starlette сбрасывает на диск). Журнал вызова — `speech_call`
порта: длительность, язык, исход. `user_id` здесь пишет только отказ лимита (Н-17).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Final

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from hospitality.ai.mentor.common import MAX_MESSAGE_CHARS
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.body_limit import raise_body_limit
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger
from hospitality.shared.ports.speech import (
    MAX_AUDIO_BYTES,
    SpeechAudioRejectedError,
    SpeechLanguage,
    SpeechUnavailableError,
    get_speech,
)
from hospitality.shared.ratelimit import consume_rate_limit
from hospitality.staff_portal import ai_consent, mentor, mentor_voice
from hospitality.staff_portal.ai_consent import AiSection
from hospitality.staff_portal.browser import require_audio_same_origin, require_json_same_origin
from hospitality.staff_portal.mentor_voice import VoiceTarget

logger = get_logger(module=__name__)

router = APIRouter(prefix="/{tenant_slug}/api/mentor/voice", tags=["staff-portal"])

# Код каталога ошибок (docs/runbooks/errors.md, R-8).
ERR_MENTOR_VOICE_LIMIT: Final = "ERR-MENTOR-009"
# Распознаваний у сотрудника за UTC-сутки: 200 ходов в сутки (`mentor_limit.py`) — это не
# больше ста вопросов с проверками, и процессор сервера отеля один на всех.
VOICE_DAILY_TRANSCRIPTS: Final = 100
_DAY_SECONDS: Final = 86_400
PARTS_HEADER: Final = "X-Voice-Parts"
_NO_STORE: Final = {"Cache-Control": "no-store"}


class VoiceStatus(BaseModel):
    """`voices` — языки «Прослушать» и подпись голоса, которую показывает экран (CC BY)."""

    available: bool
    voices: dict[SpeechLanguage, str]


class TranscriptView(BaseModel):
    """Распознанный текст; пустой — речи в записи нет."""

    text: str


class SpeakBody(BaseModel):
    """Что озвучить: ссылка и номер куска; номер статьи — только у статьи."""

    model_config = ConfigDict(extra="forbid")

    target: VoiceTarget
    article_number: str | None = Field(default=None, pattern=r"^\d{1,4}(-\d{1,4})?$")
    part: int = Field(default=0, ge=0, le=1_000)

    @model_validator(mode="after")
    def _number_of_article_only(self) -> SpeakBody:
        if (self.article_number is not None) != (self.target is VoiceTarget.ARTICLE):
            raise ValueError("номер статьи задаётся только у статьи")
        return self


async def _actor(
    request: Request, csrf: Callable[[Request], None] | None
) -> tuple[StaffContext, TenantConfig]:
    if csrf is not None:
        csrf(request)
    staff = await mentor.any_role(request)
    config = await mentor.require_section(staff)
    if not mentor_voice.switched_on(config):
        raise HTTPException(status_code=404)
    ai_consent.require(staff, AiSection.MENTOR_VOICE)
    return staff, config


@contextmanager
def _speech_errors() -> Iterator[None]:
    """Исключения порта — конвертом с их кодом: 503 — экран прячет кнопки, 422 — «не расслышал»."""
    try:
        yield
    except SpeechUnavailableError as error:
        raise AppError(
            code=error.error_code, message="Speech service is unavailable or busy", status_code=503
        ) from error
    except SpeechAudioRejectedError as error:
        raise AppError(code=error.error_code, message=str(error), status_code=422) from error


async def _within_daily_limit(staff: StaffContext) -> None:
    """Запись — в счёт дневного лимита; Redis недоступен — идёт (fail-open канона)."""
    decision = await consume_rate_limit(
        "mentor_voice_transcripts",
        f"{staff.tenant_id}:{staff.user_id}",
        limit=VOICE_DAILY_TRANSCRIPTS,
        window_seconds=_DAY_SECONDS,
    )
    if decision.available and not decision.allowed:
        logger.warning(
            "mentor_voice_limit_reached",
            user_id=str(staff.user_id),
            limit=VOICE_DAILY_TRANSCRIPTS,
        )
        raise AppError(
            code=ERR_MENTOR_VOICE_LIMIT,
            message="Employee daily voice answer limit reached",
            status_code=429,
        )


@router.get("", summary="Голос «Наставника»: отвечает ли сервис речи (spec 0110 §5)")
async def voice_status(request: Request, response: Response) -> VoiceStatus:
    await _actor(request, None)
    response.headers.update(_NO_STORE)
    speech = get_speech()
    available = await speech.check()
    return VoiceStatus(available=available, voices=dict(await speech.voices()) if available else {})


@router.post("/transcribe", summary="«Ответить голосом»: звук — в текст поля (spec 0110 §5)")
async def transcribe(request: Request, response: Response) -> TranscriptView:
    staff, config = await _actor(request, require_audio_same_origin)
    await mentor_voice.require_voiced_question(staff.user_id, config)
    await _within_daily_limit(staff)
    language = await mentor_voice.answer_language(staff.user_id, config)
    raise_body_limit(request, MAX_AUDIO_BYTES)
    audio = await request.body()
    with _speech_errors():
        transcript = await get_speech().transcribe(
            audio, request.headers.get("content-type", ""), language
        )
    response.headers.update(_NO_STORE)
    return TranscriptView(text=transcript.text.strip()[:MAX_MESSAGE_CHARS])


@router.post(
    "/speak",
    summary="«Прослушать»: вопрос, разбор или статья (spec 0110 §5)",
    response_class=Response,
)
async def speak(request: Request, body: SpeakBody) -> Response:
    staff, config = await _actor(request, require_json_same_origin)
    speech = await mentor_voice.spoken(staff.user_id, config, body.target, body.article_number)
    if body.part >= len(speech.parts):
        raise mentor_voice.nothing_to_speak()
    with _speech_errors():
        sound = await get_speech().synthesize(speech.parts[body.part], speech.language)
    return Response(
        sound.audio,
        media_type=sound.content_type,
        headers={**_NO_STORE, PARTS_HEADER: str(len(speech.parts))},
    )
