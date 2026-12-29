"""Метрики и журнал вызовов речи — одни на все адаптеры (FOUNDATION §8 правило 1, ADR-035 п. 9).

`build_speech` кладёт в порт адаптер в этой обёртке: она сама порт `SpeechPort`,
зовёт адаптер и пишет исход — счётчик `speech_calls_total`, время ответа
`speech_call_duration_seconds` и строку журнала `speech_call`. В журнале —
операция, язык, исход, длительность звука и время ответа; звука и текста нет.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Mapping
from typing import Literal, TypeVar

from hospitality.shared.logging import get_logger
from hospitality.shared.metrics import record_speech_call
from hospitality.shared.ports.speech import (
    SpeechAudioRejectedError,
    SpeechBusyError,
    SpeechLanguage,
    SpeechPort,
    SpeechUnavailableError,
    SynthesizedSpeech,
    Transcript,
)

logger = get_logger(module=__name__)

_Result = TypeVar("_Result", Transcript, SynthesizedSpeech)
_Operation = Literal["transcribe", "synthesize"]


class MeteredSpeech:
    """Порт речи вокруг адаптера `adapter`; тесты управляют Fake через `adapter`."""

    def __init__(self, adapter: SpeechPort) -> None:
        self.adapter = adapter
        self.backend = adapter.backend

    async def transcribe(
        self, audio: bytes, content_type: str, language: SpeechLanguage
    ) -> Transcript:
        return await self._metered(
            "transcribe", language, self.adapter.transcribe(audio, content_type, language)
        )

    async def synthesize(self, text: str, language: SpeechLanguage) -> SynthesizedSpeech:
        return await self._metered("synthesize", language, self.adapter.synthesize(text, language))

    async def voices(self) -> Mapping[SpeechLanguage, str]:
        return await self.adapter.voices()

    async def check(self) -> bool:
        return await self.adapter.check()

    async def _metered(
        self, operation: _Operation, language: SpeechLanguage, call: Awaitable[_Result]
    ) -> _Result:
        started = time.perf_counter()
        try:
            result = await call
        except SpeechAudioRejectedError as error:
            self._record(operation, language, "rejected", started, error.error_code, error.reason)
            raise
        except SpeechBusyError as error:
            self._record(operation, language, "busy", started, error.error_code)
            raise
        except SpeechUnavailableError as error:
            self._record(operation, language, "unavailable", started, error.error_code)
            raise
        except Exception:
            # Не исключение порта — дефект адаптера; ход упадёт в ERR-PLATFORM-001.
            self._record(operation, language, "error", started)
            raise
        self._record(operation, language, "ok", started, audio_seconds=result.duration_seconds)
        return result

    def _record(
        self,
        operation: _Operation,
        language: SpeechLanguage,
        outcome: str,
        started: float,
        error_code: str | None = None,
        reason: str | None = None,
        audio_seconds: float | None = None,
    ) -> None:
        elapsed = time.perf_counter() - started
        record_speech_call(self.backend, operation, outcome, elapsed)
        log = logger.info if outcome in ("ok", "rejected") else logger.warning
        log(
            "speech_call",
            backend=self.backend,
            operation=operation,
            language=language.value,
            outcome=outcome,
            error_code=error_code,
            reason=reason,
            audio_seconds=None if audio_seconds is None else round(audio_seconds, 2),
            elapsed_ms=round(elapsed * 1000),
        )
