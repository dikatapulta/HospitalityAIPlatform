"""Fake-адаптер речи (ADR-007, ADR-035): движков нет, звук разбирается в памяти.

Обычный адаптер порта `SpeechPort`: тот же контракт и те же контрактные тесты,
что у сервиса речи. Распознавание — `transcript_text` на любой принятый звук: у
WAV (PCM) Fake читает заголовок и знает длительность, как сервис после ffmpeg; у
WebM, Ogg и MP4 сверяет только сигнатуру контейнера — длительности не знает, и
битый звук с верной сигнатурой пропустит. Синтез — WAV с короткими гудками, по
длительности как чтение текста вслух. Голоса есть на обоих языках; тест убирает лишний
из `voice_credits`. `unavailable = True` — сервис речи лежит, `busy = True` — занят. Для
dev, CI и staging (ADR-035 п. 2).
"""

from __future__ import annotations

import io
import math
import struct
import wave
from collections.abc import Mapping
from typing import Final

from hospitality.shared.ports.speech import (
    MAX_AUDIO_SECONDS,
    SpeechAudioRejectedError,
    SpeechBusyError,
    SpeechLanguage,
    SpeechUnavailableError,
    SynthesizedSpeech,
    Transcript,
    validate_audio,
    validate_synthesis_text,
)

DEFAULT_TRANSCRIPT: Final = "Пробная расшифровка: на этом контуре распознавание речи не подключено."
# Русскому голосу подпись не нужна (CC0), казахскому — обязательна (CC BY 4.0): как у сервиса.
DEFAULT_VOICES: Final[Mapping[SpeechLanguage, str]] = {
    SpeechLanguage.RU: "",
    SpeechLanguage.KK: "сынақ дауысы, сөйлеудің орнына дыбыс белгісі",
}
# Чтение вслух — около 14 знаков в секунду; озвучка Fake не короче половины секунды.
_CHARS_PER_SECOND: Final = 14.0
_MIN_SYNTHESIS_SECONDS: Final = 0.5
_SAMPLE_RATE: Final = 8000
# Гудок 400 Гц четверть секунды, затем столько же тишины: 20 отсчётов — один период.
_TONE_PERIOD: Final = struct.pack(
    "<20h", *(round(2000 * math.sin(2 * math.pi * i / 20)) for i in range(20))
)
_BEEP: Final = _TONE_PERIOD * (_SAMPLE_RATE // 4 // 20) + b"\0\0" * (_SAMPLE_RATE // 4)

_WEBM_SIGNATURE: Final = b"\x1a\x45\xdf\xa3"
_OGG_SIGNATURE: Final = b"OggS"
_MP4_BOX: Final = b"ftyp"


class FakeSpeechAdapter:
    backend = "fake"

    def __init__(self) -> None:
        self.unavailable = False
        self.busy = False
        self.transcript_text = DEFAULT_TRANSCRIPT
        self.voice_credits = dict(DEFAULT_VOICES)

    async def transcribe(
        self, audio: bytes, content_type: str, language: SpeechLanguage
    ) -> Transcript:
        audio_type = validate_audio(audio, content_type)
        self._raise_if_down()
        duration = _probe_duration(audio, audio_type)
        return Transcript(text=self.transcript_text, language=language, duration_seconds=duration)

    async def synthesize(self, text: str, language: SpeechLanguage) -> SynthesizedSpeech:
        validate_synthesis_text(text)
        self._raise_if_down()
        if language not in self.voice_credits:
            raise SpeechUnavailableError(f"fake speech service has no {language.value} voice")
        seconds = max(len(text.strip()) / _CHARS_PER_SECOND, _MIN_SYNTHESIS_SECONDS)
        frames = round(seconds * _SAMPLE_RATE)
        return SynthesizedSpeech(
            audio=_wav(frames), content_type="audio/wav", duration_seconds=frames / _SAMPLE_RATE
        )

    async def voices(self) -> Mapping[SpeechLanguage, str]:
        return {} if self.unavailable else dict(self.voice_credits)

    async def check(self) -> bool:
        return not self.unavailable

    def _raise_if_down(self) -> None:
        if self.unavailable:
            raise SpeechUnavailableError("fake speech service is marked unavailable")
        if self.busy:
            raise SpeechBusyError("fake speech service is marked busy")


def _probe_duration(audio: bytes, audio_type: str) -> float | None:
    """Длительность WAV или None у сжатого; не тот контейнер — `unreadable`."""
    if audio_type == "audio/wav":
        return _wav_duration(audio)
    if audio_type == "audio/webm" and audio.startswith(_WEBM_SIGNATURE):
        return None
    if audio_type == "audio/ogg" and audio.startswith(_OGG_SIGNATURE):
        return None
    if audio_type == "audio/mp4" and audio[4:8] == _MP4_BOX:
        return None
    raise SpeechAudioRejectedError("unreadable")


def _wav_duration(audio: bytes) -> float:
    try:
        with wave.open(io.BytesIO(audio), "rb") as reader:
            frames, rate = reader.getnframes(), reader.getframerate()
    except (wave.Error, EOFError):
        raise SpeechAudioRejectedError("unreadable") from None
    if frames == 0 or rate == 0:
        raise SpeechAudioRejectedError("empty")
    duration = frames / rate
    if duration > MAX_AUDIO_SECONDS:
        raise SpeechAudioRejectedError("too_long")
    return duration


def _wav(frames: int) -> bytes:
    """WAV 8 кГц моно 16 бит из гудков ровно на `frames` отсчётов — в памяти, не на диске."""
    beeps = _BEEP * (frames * 2 // len(_BEEP) + 1)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(_SAMPLE_RATE)
        writer.writeframes(beeps[: frames * 2])
    return buffer.getvalue()
