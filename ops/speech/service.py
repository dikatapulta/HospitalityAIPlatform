"""Сервис речи «Наставника» (ADR-035 п. 2, 9, 10): HTTP поверх движков распознавания и озвучки.

Отдельный процесс в своём контейнере на сервере отеля; приложение говорит с ним через
адаптер `local_http` (`src/hospitality/integrations/speech/local_http.py`) и больше
ничего о нём не знает. Протокол и запуск — `ops/speech/README.md`.

Здесь — только HTTP, пределы входа и очередь: сколько распознаваний и озвучек идёт
разом (`SPEECH_MAX_TRANSCRIPTIONS`, `SPEECH_MAX_SYNTHESES`); сверх — 429 сразу, без
ожидания (ADR-035 п. 10). Движки — `engines.py`; тесты подставляют свои, ответы
которым даёт Fake-адаптер (`tests/test_speech_port.py`).

Звук и текст не пишутся ни на диск, ни в журнал (ADR-035 п. 9): тело запроса живёт в
памяти до ответа. В журнале — операция, язык, исход, длительность звука и время ответа.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Final, Protocol, TypeVar

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

# Пределы — те же, что у порта (`shared/ports/speech.py`): адаптер проверяет вход до
# вызова, сервис — ещё раз, чтобы чужой вызов не уронил его памятью.
MAX_AUDIO_BYTES: Final = 3 * 1024 * 1024
MAX_AUDIO_SECONDS: Final = 60
MAX_TEXT_CHARS: Final = 3000
AUDIO_TYPES: Final = frozenset({"audio/webm", "audio/ogg", "audio/mp4", "audio/wav"})
LANGUAGES: Final = frozenset({"ru", "kk"})
DURATION_HEADER: Final = "X-Audio-Duration-Seconds"

logger = logging.getLogger("speech")

_Result = TypeVar("_Result")


class AudioRejectedError(Exception):
    """Звук не принят; `reason` — как у порта: empty, too_long, unsupported_type, unreadable."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"audio rejected: {reason}")
        self.reason = reason


class EngineUnavailableError(Exception):
    """Движок не готов: нет файла модели или голоса, упал процесс синтеза."""


class EngineBusyError(Exception):
    """Движок занят. Сервис отвечает так сам, когда очередь полна."""


@dataclass(frozen=True)
class Recognized:
    text: str
    # None — движок длительность не измерил (так отвечает только тестовый Fake).
    duration_seconds: float | None


@dataclass(frozen=True)
class Spoken:
    audio: bytes
    content_type: str
    duration_seconds: float


class Engines(Protocol):
    """Распознавание и озвучка. Ошибки — исключения выше; любое другое — 500."""

    def ready(self) -> bool: ...

    def voices(self) -> dict[str, str]:
        """Языки, на которых есть голос, и подпись голоса; пустая — показывать нечего."""
        ...

    async def transcribe(self, audio: bytes, audio_type: str, language: str) -> Recognized: ...

    async def synthesize(self, text: str, language: str) -> Spoken: ...


@dataclass(frozen=True)
class Limits:
    transcriptions: int = 1
    syntheses: int = 2

    @classmethod
    def from_env(cls) -> Limits:
        return cls(
            transcriptions=max(1, int(os.environ.get("SPEECH_MAX_TRANSCRIPTIONS", "1"))),
            syntheses=max(1, int(os.environ.get("SPEECH_MAX_SYNTHESES", "2"))),
        )


def _error(status: int, **body: str) -> JSONResponse:
    return JSONResponse(body, status_code=status)


async def _read_body(request: Request, limit: int) -> bytes | None:
    """Тело запроса не больше `limit` байт; больше — None, дочитывать не нужно."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            return None
    return bytes(body)


def create_app(engines: Engines, limits: Limits | None = None) -> Starlette:
    """Приложение сервиса над `engines`. Зовут `main()` и тесты."""
    limits = limits or Limits()
    transcription_slots = asyncio.Semaphore(limits.transcriptions)
    synthesis_slots = asyncio.Semaphore(limits.syntheses)

    async def live(request: Request) -> Response:
        return JSONResponse({"status": "ok"})

    async def health(request: Request) -> Response:
        status = "ok" if engines.ready() else "unavailable"
        body = {"status": status, "voices": engines.voices()}
        return JSONResponse(body, status_code=200 if status == "ok" else 503)

    async def transcribe(request: Request) -> Response:
        language = request.query_params.get("language", "")
        if language not in LANGUAGES:
            return _error(400, error="unknown_language")
        audio_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if audio_type not in AUDIO_TYPES:
            return _error(422, reason="unsupported_type")
        audio = await _read_body(request, MAX_AUDIO_BYTES)
        if audio is None:
            return _error(422, reason="too_long")
        if not audio:
            return _error(422, reason="empty")
        return await _run(
            "transcribe",
            language,
            transcription_slots,
            lambda: engines.transcribe(audio, audio_type, language),
            lambda result: JSONResponse(
                {"text": result.text, "duration_seconds": result.duration_seconds}
            ),
            lambda result: result.duration_seconds,
        )

    async def synthesize(request: Request) -> Response:
        language = request.query_params.get("language", "")
        if language not in LANGUAGES:
            return _error(400, error="unknown_language")
        # Знак UTF-8 — до четырёх байт.
        raw = await _read_body(request, MAX_TEXT_CHARS * 4)
        try:
            text = "" if raw is None else raw.decode("utf-8")
        except UnicodeDecodeError:
            text = ""
        if not text.strip() or len(text) > MAX_TEXT_CHARS:
            return _error(400, error="bad_text")
        return await _run(
            "synthesize",
            language,
            synthesis_slots,
            lambda: engines.synthesize(text, language),
            lambda spoken: Response(
                spoken.audio,
                media_type=spoken.content_type,
                headers={DURATION_HEADER: f"{spoken.duration_seconds:.3f}"},
            ),
            lambda spoken: spoken.duration_seconds,
        )

    async def _run(
        operation: str,
        language: str,
        slots: asyncio.Semaphore,
        call: Callable[[], Awaitable[_Result]],
        respond: Callable[[_Result], Response],
        seconds: Callable[[_Result], float | None],
    ) -> Response:
        started = time.perf_counter()

        def done(outcome: str, audio_seconds: float | None = None, reason: str = "") -> None:
            level = logging.WARNING if outcome in ("busy", "unavailable") else logging.INFO
            logger.log(
                level,
                "speech_request operation=%s language=%s outcome=%s reason=%s "
                "audio_seconds=%s elapsed_ms=%d",
                operation,
                language,
                outcome,
                reason or "-",
                "-" if audio_seconds is None else f"{audio_seconds:.2f}",
                round((time.perf_counter() - started) * 1000),
            )

        # Проверка и захват — без await между ними: в одном цикле событий это атомарно.
        if slots.locked():
            done("busy")
            return _error(429, error="busy")
        async with slots:
            try:
                result = await call()
            except AudioRejectedError as error:
                done("rejected", reason=error.reason)
                return _error(422, reason=error.reason)
            except EngineBusyError:
                done("busy")
                return _error(429, error="busy")
            except EngineUnavailableError:
                done("unavailable")
                return _error(503, error="unavailable")
        done("ok", seconds(result))
        return respond(result)

    return Starlette(
        routes=[
            Route("/health/live", live, methods=["GET"]),
            Route("/health", health, methods=["GET"]),
            Route("/transcribe", transcribe, methods=["POST"]),
            Route("/synthesize", synthesize, methods=["POST"]),
        ]
    )
