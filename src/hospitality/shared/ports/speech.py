"""Порт речи «Наставника» (ADR-035, spec 0110 §5, FOUNDATION §8, P-3).

Устроен по канону `shared/ports/file_storage.py`: `typing.Protocol` с
async-методами, исключения порта рядом, адаптеры — `integrations/speech/`
(Fake обязателен, ADR-007), общий контрактный набор `tests/test_speech_port.py`,
адаптер в порт кладёт только composition root (`set_speech`).

Порт распознаёт звук в текст и озвучивает текст. О тенантах, сотрудниках и
согласиях он не знает: кого и когда пускать к голосу, решает вызывающий.
Звук порт не хранит (ADR-035 п. 9): адаптеры не пишут его на диск и в журнал,
а исключения порта не несут ни звука, ни текста. Проверки входа, которым не
нужен разбор звука, — здесь, до любого адаптера (`validate_audio`,
`validate_synthesis_text`); битый звук находит тот, кто звук разбирает, — адаптер.
"""

from __future__ import annotations

import enum
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import ClassVar, Final, Literal, Protocol

# Ответ голосом — до минуты (spec 0110 §5).
MAX_AUDIO_SECONDS: Final = 60
# Минута сжатого звука телефона — около 1 МБ при 128 кбит/с; минута WAV 16 кГц моно —
# 1,9 МБ. Больше — заведомо длиннее минуты или не голос из браузера.
MAX_AUDIO_BYTES: Final = 3 * 1024 * 1024
# Озвучивается то, что сервер показал: вопрос, разбор, статья. Длиннее — вызывающий
# делит текст сам: минуты озвучки одним куском телефон ждёт слишком долго.
MAX_SYNTHESIS_CHARS: Final = 3000

# Что записывает браузер телефона: Chrome и Android — WebM, Firefox — Ogg, Safari — MP4;
# WAV — тесты и ручная проба. Параметры (`;codecs=opus`) отбрасываются.
SUPPORTED_AUDIO_TYPES: Final = frozenset({"audio/webm", "audio/ogg", "audio/mp4", "audio/wav"})
_AUDIO_TYPE_ALIASES: Final = {
    "audio/x-wav": "audio/wav",
    "audio/wave": "audio/wav",
    "audio/x-m4a": "audio/mp4",
}
# Что адаптер вправе вернуть из `synthesize`: эти типы играют браузеры iOS и Android.
PLAYABLE_AUDIO_TYPES: Final = frozenset({"audio/wav", "audio/mpeg", "audio/mp4"})

AudioRejection = Literal["empty", "too_long", "unsupported_type", "unreadable"]


class SpeechLanguage(enum.StrEnum):
    """Язык речи: русский первым, казахский — следом (ADR-035)."""

    RU = "ru"
    KK = "kk"


class SpeechUnavailableError(Exception):
    """Сервис речи не ответил: нет соединения, таймаут, ошибка на его стороне."""

    error_code: ClassVar[str] = "ERR-SPEECH-001"


class SpeechBusyError(SpeechUnavailableError):
    """Сервис речи занят: уже идёт столько распознаваний, сколько он тянет (ADR-035 п. 10)."""

    error_code: ClassVar[str] = "ERR-SPEECH-002"


class SpeechAudioRejectedError(Exception):
    """Звук не принят; `reason` — почему. Ни звука, ни его размера в сообщении нет."""

    error_code: ClassVar[str] = "ERR-SPEECH-003"

    def __init__(self, reason: AudioRejection) -> None:
        super().__init__(f"audio rejected: {reason}")
        self.reason: AudioRejection = reason


class SpeechNotConfiguredError(RuntimeError):
    """Composition root не положил адаптер — программная ошибка сборки процесса."""


@dataclass(frozen=True)
class Transcript:
    """Распознанный текст. Пустой — звук разобран, речи в нём нет (тишина)."""

    # Ответ работника: в `repr` не попадает, чтобы случайный лог объекта его не унёс.
    text: str = field(repr=False)
    language: SpeechLanguage
    # None — адаптер длительность не измерил: Fake не разбирает сжатый звук.
    duration_seconds: float | None


@dataclass(frozen=True)
class SynthesizedSpeech:
    """Озвученный текст: звук типа из `PLAYABLE_AUDIO_TYPES` и его длительность."""

    audio: bytes = field(repr=False)
    content_type: str
    duration_seconds: float


def normalize_audio_type(content_type: str) -> str:
    """`audio/webm;codecs=opus` → `audio/webm`; синонимы WAV и M4A — к одному имени."""
    base = content_type.split(";", 1)[0].strip().lower()
    return _AUDIO_TYPE_ALIASES.get(base, base)


def validate_audio(audio: bytes, content_type: str) -> str:
    """Проверки звука без его разбора; адаптеры зовут это первым. Возвращает тип звука."""
    if not audio:
        raise SpeechAudioRejectedError("empty")
    if len(audio) > MAX_AUDIO_BYTES:
        raise SpeechAudioRejectedError("too_long")
    audio_type = normalize_audio_type(content_type)
    if audio_type not in SUPPORTED_AUDIO_TYPES:
        raise SpeechAudioRejectedError("unsupported_type")
    return audio_type


def validate_synthesis_text(text: str) -> str:
    """Текст озвучки; пустой или длиннее предела — `ValueError`: это ошибка вызывающего."""
    if not text.strip():
        raise ValueError("nothing to synthesize: the text is blank")
    if len(text) > MAX_SYNTHESIS_CHARS:
        raise ValueError(f"text is longer than {MAX_SYNTHESIS_CHARS} characters: split it")
    return text


class SpeechPort(Protocol):
    """Распознавание и синтез речи.

    Контракт (общие тесты — `tests/test_speech_port.py`):
    - `transcribe` — текст на языке `language`; пустой звук, звук больше
      `MAX_AUDIO_BYTES` или длиннее `MAX_AUDIO_SECONDS`, тип вне
      `SUPPORTED_AUDIO_TYPES` и звук, который не разбирается, —
      `SpeechAudioRejectedError` с причиной;
    - `synthesize` — непустой звук типа из `PLAYABLE_AUDIO_TYPES`; пустой текст или
      длиннее `MAX_SYNTHESIS_CHARS` — `ValueError`;
    - сервис не ответил — `SpeechUnavailableError`, занят — `SpeechBusyError`
      (её подкласс), а не пустой результат: вызывающий прячет кнопки голоса;
    - `voices` — языки, на которых есть голос, и подпись голоса (имя, автор набора,
      лицензия — CC BY требует показать её рядом); пустая подпись — показывать нечего.
      Сервис не отвечает — пусто, без исключения. `synthesize` на языке без голоса —
      `SpeechUnavailableError`; распознаванию голос не нужен (spec 0116 §7);
    - звук не пишется на диск и в журнал (ADR-035 п. 9);
    - `check` — health адаптера (FOUNDATION §8 правило 1): `True`, если сервис отвечает.
    """

    backend: str

    async def transcribe(
        self, audio: bytes, content_type: str, language: SpeechLanguage
    ) -> Transcript: ...

    async def synthesize(self, text: str, language: SpeechLanguage) -> SynthesizedSpeech: ...

    async def voices(self) -> Mapping[SpeechLanguage, str]: ...

    async def check(self) -> bool: ...


_speech: SpeechPort | None = None


def set_speech(speech: SpeechPort) -> None:
    """Положить адаптер процесса. Зовёт только composition root (и тесты)."""
    global _speech
    _speech = speech


def get_speech() -> SpeechPort:
    """Адаптер процесса; не положен — `SpeechNotConfiguredError`."""
    if _speech is None:
        raise SpeechNotConfiguredError(
            "speech is not configured: composition root must call set_speech()"
        )
    return _speech


def speech_or_none() -> SpeechPort | None:
    """То же без исключения — тестам, которым нужно вернуть прежний адаптер."""
    return _speech
