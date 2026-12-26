"""Контрактные тесты порта речи (R-7, ADR-007, ADR-035 п. 9, spec 0110 §11).

Канон — `tests/test_file_storage_port.py`: один набор на все адаптеры параметризацией
фикстуры. Фикстура отдаёт пару: порт под тестом и Fake, который решает за сервис речи —
лежит ли он, занят ли, что расслышал. `local_http` говорит с настоящим приложением
сервиса речи (`ops/speech/service.py`) в том же процессе, а движки сервиса — тот же
Fake (`tests/speech_server.py`): адаптер, HTTP и сервис обязаны пройти тот же набор.
`metered` — обёртка метрик и журнала, которую кладёт в порт `build_speech`. Сверх
контракта `local_http` и сервис проверяет `tests/test_speech_local_http.py`.

Образцы WebM, Ogg и MP4 — только сигнатура контейнера: настоящий сжатый звук без ffmpeg
не собрать, а сервис речи в CI не поднимается.
"""

from __future__ import annotations

import builtins
import io
import os
import wave
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from prometheus_client import REGISTRY
from structlog.testing import capture_logs

from hospitality.integrations.speech import FakeSpeechAdapter, MeteredSpeech
from hospitality.shared.ports import speech
from hospitality.shared.ports.speech import (
    MAX_AUDIO_BYTES,
    MAX_AUDIO_SECONDS,
    MAX_SYNTHESIS_CHARS,
    PLAYABLE_AUDIO_TYPES,
    SpeechAudioRejectedError,
    SpeechBusyError,
    SpeechLanguage,
    SpeechNotConfiguredError,
    SpeechPort,
    SpeechUnavailableError,
    SynthesizedSpeech,
    Transcript,
    get_speech,
)
from tests.speech_server import ServiceEnginesOnFake, local_http_on


@dataclass(frozen=True)
class SpeechUnderTest:
    port: SpeechPort
    engine: FakeSpeechAdapter


def _fake() -> SpeechUnderTest:
    engine = FakeSpeechAdapter()
    return SpeechUnderTest(port=engine, engine=engine)


def _metered() -> SpeechUnderTest:
    engine = FakeSpeechAdapter()
    return SpeechUnderTest(port=MeteredSpeech(engine), engine=engine)


def _local_http() -> SpeechUnderTest:
    engine = FakeSpeechAdapter()
    return SpeechUnderTest(port=local_http_on(ServiceEnginesOnFake(engine)), engine=engine)


ADAPTERS: dict[str, Callable[[], SpeechUnderTest]] = {
    "fake": _fake,
    "local_http": _local_http,
    "metered": _metered,
}

_ANSWER = "Гостя встречаю у двери и предлагаю меню"
_ARTICLE = "Статья 4.2. Официант подходит к столу в течение двух минут."
_CREDIT = "raya, набор Kazakh_TTS — ISSAI, CC BY 4.0"


@pytest.fixture(params=sorted(ADAPTERS))
def subject(request: pytest.FixtureRequest) -> SpeechUnderTest:
    under_test = ADAPTERS[request.param]()
    under_test.engine.transcript_text = _ANSWER
    return under_test


def _wav(seconds: float, rate: int = 16000) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(rate)
        writer.writeframes(b"\x01\x00" * round(seconds * rate))
    return buffer.getvalue()


_SAMPLES: dict[str, bytes] = {
    "audio/wav": _wav(1.5),
    "audio/webm": b"\x1a\x45\xdf\xa3" + b"\x9f" * 200,
    "audio/ogg": b"OggS" + b"\x00" * 200,
    "audio/mp4": b"\x00\x00\x00\x20ftypM4A " + b"\x00" * 200,
}


async def _rejection(port: SpeechPort, audio: bytes, content_type: str) -> str:
    with pytest.raises(SpeechAudioRejectedError) as caught:
        await port.transcribe(audio, content_type, SpeechLanguage.RU)
    return caught.value.reason


# --- Распознавание ------------------------------------------------------------


@pytest.mark.parametrize("language", list(SpeechLanguage))
@pytest.mark.parametrize("content_type", sorted(_SAMPLES))
async def test_transcribe_returns_text_in_requested_language(
    subject: SpeechUnderTest, content_type: str, language: SpeechLanguage
) -> None:
    transcript = await subject.port.transcribe(_SAMPLES[content_type], content_type, language)
    assert transcript.text == _ANSWER
    assert transcript.language is language


@pytest.mark.parametrize(
    ("content_type", "sample"),
    [
        ("audio/webm;codecs=opus", "audio/webm"),
        ("audio/ogg; codecs=opus", "audio/ogg"),
        ("AUDIO/MP4", "audio/mp4"),
        ("audio/x-wav", "audio/wav"),
        ("audio/wave", "audio/wav"),
    ],
)
async def test_transcribe_accepts_browser_type_spellings(
    subject: SpeechUnderTest, content_type: str, sample: str
) -> None:
    transcript = await subject.port.transcribe(_SAMPLES[sample], content_type, SpeechLanguage.RU)
    assert transcript.text == _ANSWER


async def test_wav_duration_is_measured(subject: SpeechUnderTest) -> None:
    transcript = await subject.port.transcribe(_wav(2.5), "audio/wav", SpeechLanguage.KK)
    assert transcript.duration_seconds == pytest.approx(2.5)


async def test_silence_is_an_empty_transcript_not_an_error(subject: SpeechUnderTest) -> None:
    subject.engine.transcript_text = ""
    transcript = await subject.port.transcribe(_wav(1.0), "audio/wav", SpeechLanguage.RU)
    assert transcript.text == ""


async def test_empty_audio_is_rejected(subject: SpeechUnderTest) -> None:
    assert await _rejection(subject.port, b"", "audio/webm") == "empty"
    assert await _rejection(subject.port, _wav(0), "audio/wav") == "empty"


async def test_audio_longer_than_a_minute_is_rejected(subject: SpeechUnderTest) -> None:
    oversized = _SAMPLES["audio/webm"] + b"\x00" * MAX_AUDIO_BYTES
    assert await _rejection(subject.port, oversized, "audio/webm") == "too_long"
    long_wav = _wav(MAX_AUDIO_SECONDS + 1, rate=8000)
    assert await _rejection(subject.port, long_wav, "audio/wav") == "too_long"
    exactly_a_minute = _wav(MAX_AUDIO_SECONDS, rate=8000)
    transcript = await subject.port.transcribe(exactly_a_minute, "audio/wav", SpeechLanguage.RU)
    assert transcript.duration_seconds == pytest.approx(MAX_AUDIO_SECONDS)


@pytest.mark.parametrize("content_type", ["audio/flac", "text/plain", "video/mp4", ""])
async def test_unsupported_type_is_rejected(subject: SpeechUnderTest, content_type: str) -> None:
    assert await _rejection(subject.port, _SAMPLES["audio/wav"], content_type) == (
        "unsupported_type"
    )


@pytest.mark.parametrize(
    ("audio", "content_type"),
    [
        (b"not audio at all, just text", "audio/webm"),
        (b"not audio at all, just text", "audio/ogg"),
        (b"not audio at all, just text", "audio/mp4"),
        (b"not audio at all, just text", "audio/wav"),
        (_SAMPLES["audio/wav"][:20], "audio/wav"),
        (_SAMPLES["audio/ogg"], "audio/webm"),
    ],
)
async def test_unreadable_audio_is_rejected(
    subject: SpeechUnderTest, audio: bytes, content_type: str
) -> None:
    assert await _rejection(subject.port, audio, content_type) == "unreadable"


# --- Озвучка ------------------------------------------------------------------


@pytest.mark.parametrize("language", list(SpeechLanguage))
async def test_synthesize_returns_playable_audio(
    subject: SpeechUnderTest, language: SpeechLanguage
) -> None:
    result = await subject.port.synthesize(_ARTICLE, language)
    assert result.content_type in PLAYABLE_AUDIO_TYPES
    assert result.audio
    assert result.duration_seconds > 0


@pytest.mark.parametrize("text", ["", "   \n", "я" * (MAX_SYNTHESIS_CHARS + 1)])
async def test_synthesize_rejects_blank_and_overlong_text(
    subject: SpeechUnderTest, text: str
) -> None:
    with pytest.raises(ValueError):
        await subject.port.synthesize(text, SpeechLanguage.RU)


async def test_synthesize_accepts_text_at_the_limit(subject: SpeechUnderTest) -> None:
    result = await subject.port.synthesize("я" * MAX_SYNTHESIS_CHARS, SpeechLanguage.RU)
    assert result.audio


# --- Голоса (spec 0116 §7) --------------------------------------------------------


async def test_voices_name_languages_and_credits(subject: SpeechUnderTest) -> None:
    subject.engine.voice_credits = {SpeechLanguage.RU: "", SpeechLanguage.KK: _CREDIT}
    assert await subject.port.voices() == {SpeechLanguage.RU: "", SpeechLanguage.KK: _CREDIT}


async def test_language_without_a_voice_is_heard_but_not_spoken(subject: SpeechUnderTest) -> None:
    subject.engine.voice_credits = {SpeechLanguage.RU: ""}
    assert await subject.port.voices() == {SpeechLanguage.RU: ""}
    with pytest.raises(SpeechUnavailableError) as caught:
        await subject.port.synthesize(_ARTICLE, SpeechLanguage.KK)
    assert not isinstance(caught.value, SpeechBusyError)
    assert (await subject.port.synthesize(_ARTICLE, SpeechLanguage.RU)).audio
    heard = await subject.port.transcribe(_wav(1.0), "audio/wav", SpeechLanguage.KK)
    assert heard.text == _ANSWER


# --- Отказ сервиса и health -----------------------------------------------------


async def test_unavailable_service_raises_and_check_reports_it(subject: SpeechUnderTest) -> None:
    subject.engine.unavailable = True
    with pytest.raises(SpeechUnavailableError) as caught:
        await subject.port.transcribe(_SAMPLES["audio/webm"], "audio/webm", SpeechLanguage.RU)
    assert not isinstance(caught.value, SpeechBusyError)
    with pytest.raises(SpeechUnavailableError):
        await subject.port.synthesize(_ARTICLE, SpeechLanguage.RU)
    assert await subject.port.check() is False
    assert await subject.port.voices() == {}


async def test_busy_service_raises_busy_error(subject: SpeechUnderTest) -> None:
    subject.engine.busy = True
    with pytest.raises(SpeechBusyError):
        await subject.port.transcribe(_SAMPLES["audio/webm"], "audio/webm", SpeechLanguage.RU)
    with pytest.raises(SpeechBusyError):
        await subject.port.synthesize(_ARTICLE, SpeechLanguage.RU)
    # Занят — не лежит: health отвечает, кнопки прячет отказ вызова.
    assert await subject.port.check() is True


async def test_check_reports_ready(subject: SpeechUnderTest) -> None:
    assert await subject.port.check() is True


def test_port_errors_carry_catalog_codes() -> None:
    assert SpeechUnavailableError.error_code == "ERR-SPEECH-001"
    assert SpeechBusyError.error_code == "ERR-SPEECH-002"
    assert SpeechAudioRejectedError.error_code == "ERR-SPEECH-003"


# --- Звук не хранится (ADR-035 п. 9) ------------------------------------------

_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC


@pytest.fixture
def disk_writes(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Любое открытие файла на запись во время теста — строка здесь и отказ."""
    writes: list[str] = []
    real_open, real_os_open = builtins.open, os.open

    def guarded_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if any(flag in mode for flag in "wax+"):
            writes.append(str(file))
            raise AssertionError(f"speech wrote a file: {file!r}")
        return real_open(file, mode, *args, **kwargs)

    def guarded_os_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if flags & _WRITE_FLAGS:
            writes.append(str(path))
            raise AssertionError(f"speech wrote a file: {path!r}")
        return real_os_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded_open)
    monkeypatch.setattr(io, "open", guarded_open)
    monkeypatch.setattr(os, "open", guarded_os_open)
    yield writes


async def _every_outcome(subject: SpeechUnderTest, audio: bytes) -> list[BaseException]:
    """Успех и каждый отказ обоих методов; отказы — списком исключений."""
    errors: list[BaseException] = []
    await subject.port.transcribe(audio, "audio/wav", SpeechLanguage.RU)
    await subject.port.synthesize(_ARTICLE, SpeechLanguage.KK)
    for content_type in ("audio/webm", "audio/flac"):
        try:
            await subject.port.transcribe(audio, content_type, SpeechLanguage.RU)
        except SpeechAudioRejectedError as error:
            errors.append(error)
    for flag in ("busy", "unavailable"):
        setattr(subject.engine, flag, True)
        try:
            await subject.port.transcribe(audio, "audio/wav", SpeechLanguage.RU)
        except SpeechUnavailableError as error:
            errors.append(error)
        setattr(subject.engine, flag, False)
    return errors


async def test_nothing_is_written_to_disk(subject: SpeechUnderTest, disk_writes: list[str]) -> None:
    await _every_outcome(subject, _wav(1.0))
    assert disk_writes == []


async def test_audio_and_text_never_reach_logs_or_errors(subject: SpeechUnderTest) -> None:
    marker = b"VOICE-OF-THE-WAITER"
    audio = _wav(1.0)[: -len(marker)] + marker
    with capture_logs() as logs:
        errors = await _every_outcome(subject, audio)

    assert len(errors) == 4
    for value in [str(error) for error in errors] + [str(v) for log in logs for v in log.values()]:
        assert "VOICE-OF-THE-WAITER" not in value
        assert _ANSWER not in value
        assert _ARTICLE not in value
    assert not [v for log in logs for v in log.values() if isinstance(v, bytes | bytearray)]


def test_results_keep_text_and_audio_out_of_repr() -> None:
    transcript = Transcript(text=_ANSWER, language=SpeechLanguage.RU, duration_seconds=1.0)
    spoken = SynthesizedSpeech(audio=b"RIFF-secret", content_type="audio/wav", duration_seconds=1)
    assert _ANSWER not in repr(transcript)
    assert "RIFF-secret" not in repr(spoken)


# --- Обёртка метрик и журнала ---------------------------------------------------


def _calls(operation: str, outcome: str) -> float:
    labels = {"backend": "fake", "operation": operation, "outcome": outcome}
    return REGISTRY.get_sample_value("speech_calls_total", labels) or 0.0


def _timed(operation: str) -> float:
    labels = {"backend": "fake", "operation": operation}
    return REGISTRY.get_sample_value("speech_call_duration_seconds_count", labels) or 0.0


async def test_metered_counts_every_outcome_and_times_it() -> None:
    subject = _metered()
    before = {
        outcome: _calls("transcribe", outcome)
        for outcome in ("ok", "rejected", "busy", "unavailable")
    }
    timed_before = _timed("transcribe")

    await _every_outcome(subject, _wav(1.0))

    assert _calls("transcribe", "ok") - before["ok"] == 1
    assert _calls("transcribe", "rejected") - before["rejected"] == 2
    assert _calls("transcribe", "busy") - before["busy"] == 1
    assert _calls("transcribe", "unavailable") - before["unavailable"] == 1
    assert _timed("transcribe") - timed_before == 5


async def test_metered_counts_adapter_defect_as_error(monkeypatch: pytest.MonkeyPatch) -> None:
    subject = _metered()

    async def broken(text: str, language: SpeechLanguage) -> SynthesizedSpeech:
        raise KeyError("adapter bug")

    monkeypatch.setattr(subject.engine, "synthesize", broken)
    before = _calls("synthesize", "error")
    with pytest.raises(KeyError):
        await subject.port.synthesize(_ARTICLE, SpeechLanguage.RU)
    assert _calls("synthesize", "error") - before == 1


async def test_metered_log_line_names_duration_language_and_outcome() -> None:
    subject = _metered()
    with capture_logs() as logs:
        await subject.port.transcribe(_wav(2.0), "audio/wav", SpeechLanguage.KK)
        with pytest.raises(SpeechAudioRejectedError):
            await subject.port.transcribe(b"", "audio/wav", SpeechLanguage.RU)

    ok, rejected = [log for log in logs if log["event"] == "speech_call"]
    assert ok["log_level"] == "info"
    assert (ok["operation"], ok["language"], ok["outcome"]) == ("transcribe", "kk", "ok")
    assert ok["audio_seconds"] == 2.0
    assert rejected["outcome"] == "rejected"
    assert (rejected["error_code"], rejected["reason"]) == ("ERR-SPEECH-003", "empty")


# --- Fake сверх контракта и сборка процесса ---------------------------------------


async def test_fake_speaks_a_wav_as_long_as_reading_the_text() -> None:
    result = await FakeSpeechAdapter().synthesize("а" * 140, SpeechLanguage.RU)
    with wave.open(io.BytesIO(result.audio), "rb") as reader:
        seconds = reader.getnframes() / reader.getframerate()
    assert result.content_type == "audio/wav"
    assert seconds == pytest.approx(10.0)
    assert result.duration_seconds == pytest.approx(seconds)


def test_get_speech_without_composition_root_fails_loudly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(speech, "_speech", None)
    with pytest.raises(SpeechNotConfiguredError):
        get_speech()
