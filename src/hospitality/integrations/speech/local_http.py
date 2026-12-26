"""Адаптер к сервису речи на сервере отеля (ADR-035 п. 1, 2): HTTP в сети compose.

Сервис — `ops/speech/` (протокол — его README): `POST /transcribe?language=` со звуком в
теле и его типом в `Content-Type` — JSON с текстом и длительностью; `POST /synthesize?language=`
с текстом UTF-8 — звук и длительность в заголовке; `GET /health` — 200, когда модель
распознавания загружена, в теле `voices` — языки с голосом и подписи голосов. Ответы сервиса —
в исключения порта: 422 с причиной — `SpeechAudioRejectedError`, 429 — `SpeechBusyError`, нет
ответа, таймаут и любой другой ответ — `SpeechUnavailableError`. Ни звук, ни текст в сообщения
исключений не попадают.

Таймаут — `SPEECH_TIMEOUT_SECONDS`: минуту ответа процессор распознаёт десятки секунд,
а ответ кабинету Cloudflare обрывает через 100 с. Прокси окружения не используются:
сервис — сосед по сети compose.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from typing import Final, cast, get_args

import httpx

from hospitality.shared.ports.speech import (
    PLAYABLE_AUDIO_TYPES,
    AudioRejection,
    SpeechAudioRejectedError,
    SpeechBusyError,
    SpeechLanguage,
    SpeechUnavailableError,
    SynthesizedSpeech,
    Transcript,
    normalize_audio_type,
    validate_audio,
    validate_synthesis_text,
)

DURATION_HEADER: Final = "X-Audio-Duration-Seconds"
_CHECK_TIMEOUT_SECONDS: Final = 3.0
# Ответ распознавания — текст до минуты речи; озвучка 3000 знаков в WAV 22 кГц — около 10 МБ.
_MAX_TRANSCRIPT_BYTES: Final = 64 * 1024
_MAX_SPEECH_BYTES: Final = 16 * 1024 * 1024
_REJECTIONS: Final = frozenset(get_args(AudioRejection))
_TEXT_TYPE: Final = "text/plain; charset=utf-8"


class LocalHttpSpeechAdapter:
    backend = "local_http"

    def __init__(
        self,
        base_url: str,
        timeout_seconds: float,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._transport = transport

    async def transcribe(
        self, audio: bytes, content_type: str, language: SpeechLanguage
    ) -> Transcript:
        audio_type = validate_audio(audio, content_type)
        status, body, _headers = await self._post(
            "/transcribe", language, audio, audio_type, _MAX_TRANSCRIPT_BYTES
        )
        _raise_for_status(status, body)
        try:
            answer = json.loads(body)
            text, seconds = answer["text"], answer["duration_seconds"]
            duration = None if seconds is None else float(seconds)
        except (ValueError, KeyError, TypeError):
            raise SpeechUnavailableError("speech service sent a malformed transcript") from None
        if not isinstance(text, str) or (duration is not None and not math.isfinite(duration)):
            raise SpeechUnavailableError("speech service sent a malformed transcript")
        return Transcript(text=text, language=language, duration_seconds=duration)

    async def synthesize(self, text: str, language: SpeechLanguage) -> SynthesizedSpeech:
        validate_synthesis_text(text)
        status, body, headers = await self._post(
            "/synthesize", language, text.encode("utf-8"), _TEXT_TYPE, _MAX_SPEECH_BYTES
        )
        _raise_for_status(status, body)
        content_type = normalize_audio_type(headers.get("content-type", ""))
        try:
            duration = float(headers.get(DURATION_HEADER, ""))
        except ValueError:
            duration = 0.0
        if content_type not in PLAYABLE_AUDIO_TYPES or not body or not duration > 0:
            raise SpeechUnavailableError("speech service sent malformed audio")
        return SynthesizedSpeech(audio=body, content_type=content_type, duration_seconds=duration)

    async def voices(self) -> Mapping[SpeechLanguage, str]:
        health = await self._health()
        if health is None:
            return {}
        try:
            answered = json.loads(health.content)["voices"]
            credits = {language: answered.get(language.value) for language in SpeechLanguage}
        except (ValueError, KeyError, TypeError, AttributeError):
            return {}
        return {language: credit for language, credit in credits.items() if isinstance(credit, str)}

    async def check(self) -> bool:
        return await self._health() is not None

    async def _health(self) -> httpx.Response | None:
        """Ответ живого сервиса; не ответил или модели распознавания нет — `None`."""
        try:
            async with self._client(_CHECK_TIMEOUT_SECONDS) as client:
                response = await client.get(f"{self._base_url}/health")
        except httpx.HTTPError:
            return None
        return response if response.status_code == 200 else None

    def _client(self, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=self._transport, timeout=timeout, follow_redirects=False, trust_env=False
        )

    async def _post(
        self, path: str, language: SpeechLanguage, content: bytes, content_type: str, limit: int
    ) -> tuple[int, bytes, httpx.Headers]:
        try:
            async with (
                self._client(self._timeout) as client,
                client.stream(
                    "POST",
                    f"{self._base_url}{path}",
                    params={"language": language.value},
                    content=content,
                    headers={"Content-Type": content_type},
                ) as response,
            ):
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body += chunk
                    if len(body) > limit:
                        raise SpeechUnavailableError("speech service answer is too large")
        except httpx.HTTPError as error:
            name = type(error).__name__
            raise SpeechUnavailableError(f"speech service did not answer: {name}") from error
        return response.status_code, bytes(body), response.headers


def _raise_for_status(status: int, body: bytes) -> None:
    if status == 200:
        return
    if status == 429:
        raise SpeechBusyError("speech service is busy")
    if status == 422:
        try:
            reason = json.loads(body).get("reason")
        except (ValueError, AttributeError):
            reason = None
        if reason in _REJECTIONS:
            raise SpeechAudioRejectedError(cast(AudioRejection, reason))
    raise SpeechUnavailableError(f"speech service answered {status}")
