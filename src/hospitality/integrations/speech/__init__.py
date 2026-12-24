"""Адаптеры порта речи (ADR-035) и выбор по настройкам."""

from __future__ import annotations

from hospitality.integrations.speech.fake import FakeSpeechAdapter
from hospitality.integrations.speech.local_http import LocalHttpSpeechAdapter
from hospitality.integrations.speech.metered import MeteredSpeech
from hospitality.shared.config import Settings
from hospitality.shared.ports.speech import SpeechPort

__all__ = ["FakeSpeechAdapter", "LocalHttpSpeechAdapter", "MeteredSpeech", "build_speech"]


def build_speech(settings: Settings) -> SpeechPort:
    """Адаптер по `SPEECH_BACKEND` в обёртке метрик и журнала. Зовёт только composition root."""
    if settings.speech_backend == "local_http":
        adapter: SpeechPort = LocalHttpSpeechAdapter(
            settings.speech_service_url, settings.speech_timeout_seconds
        )
    else:
        adapter = FakeSpeechAdapter()
    return MeteredSpeech(adapter)
