"""Адаптеры порта речи (ADR-035) и сборка адаптера процесса."""

from __future__ import annotations

from hospitality.integrations.speech.fake import FakeSpeechAdapter
from hospitality.integrations.speech.metered import MeteredSpeech
from hospitality.shared.ports.speech import SpeechPort

__all__ = ["FakeSpeechAdapter", "MeteredSpeech", "build_speech"]


def build_speech() -> SpeechPort:
    """Адаптер процесса в обёртке метрик и журнала. Зовёт только composition root.

    Настройки пока нет: адаптер один — Fake. Адаптер к сервису речи на сервере отеля
    (`local_http`) и настройка выбора приходят вместе — второй PR #1614.
    """
    return MeteredSpeech(FakeSpeechAdapter())
