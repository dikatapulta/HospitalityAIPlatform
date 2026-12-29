"""Тестовый сервер речи для адаптера `local_http` (ADR-035): настоящее приложение сервиса.

`local_http_on(engines)` — адаптер, который говорит с `ops/speech/service.py` в том же
процессе (`httpx.ASGITransport`), без сети. `ServiceEnginesOnFake` — движки сервиса,
ответы которым даёт Fake-адаптер: так `local_http`, HTTP и сервис проходят контрактный
набор `tests/test_speech_port.py` с теми же ответами, что у Fake.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator

import httpx
from ops.speech.service import (
    AudioRejectedError,
    EngineBusyError,
    Engines,
    EngineUnavailableError,
    Limits,
    Recognized,
    Spoken,
    create_app,
)

from hospitality.integrations.speech import FakeSpeechAdapter, LocalHttpSpeechAdapter
from hospitality.shared.ports.speech import (
    SpeechAudioRejectedError,
    SpeechBusyError,
    SpeechLanguage,
    SpeechUnavailableError,
)


@contextlib.contextmanager
def _as_service_errors() -> Iterator[None]:
    """Отказ Fake — тем исключением, которое сервис речи переводит в ответ HTTP."""
    try:
        yield
    except SpeechAudioRejectedError as error:
        raise AudioRejectedError(error.reason) from None
    except SpeechBusyError:
        raise EngineBusyError from None
    except SpeechUnavailableError:
        raise EngineUnavailableError from None


class ServiceEnginesOnFake:
    """Движки сервиса речи, ответы которым даёт Fake: тестовый сервер для `local_http`."""

    def __init__(self, fake: FakeSpeechAdapter) -> None:
        self.fake = fake

    def ready(self) -> bool:
        return not self.fake.unavailable

    def voices(self) -> dict[str, str]:
        return {language.value: credit for language, credit in self.fake.voice_credits.items()}

    async def transcribe(self, audio: bytes, audio_type: str, language: str) -> Recognized:
        with _as_service_errors():
            heard = await self.fake.transcribe(audio, audio_type, SpeechLanguage(language))
        return Recognized(text=heard.text, duration_seconds=heard.duration_seconds)

    async def synthesize(self, text: str, language: str) -> Spoken:
        with _as_service_errors():
            spoken = await self.fake.synthesize(text, SpeechLanguage(language))
        return Spoken(spoken.audio, spoken.content_type, spoken.duration_seconds)


def local_http_on(
    engines: Engines, timeout: float = 5.0, limits: Limits | None = None
) -> LocalHttpSpeechAdapter:
    """`local_http` против приложения сервиса речи над `engines` — без сети."""
    transport = httpx.ASGITransport(app=create_app(engines, limits))
    return LocalHttpSpeechAdapter("http://speech:8000", timeout, transport=transport)
