"""Движки сервиса речи (ADR-035 п. 2, 3): Whisper для распознавания, голоса Piper для озвучки.

Модели — файлы каталога `SPEECH_MODELS_DIR` сервера отеля (в образе и в git их нет):

- `asr/` — модель Whisper в формате CTranslate2 (`model.bin` и файлы рядом), её грузит
  faster-whisper;
- `voices/<язык>.onnx` и `voices/<язык>.onnx.json` — голос Piper на `ru` и на `kk`;
- `voices/<язык>.credit.txt` — подпись голоса для экрана: имя, автор набора, лицензия.
  Казахские голоса — CC BY 4.0, автора показывать обязательно: без подписи казахский голос не
  загружается.

Чего нет, то не работает и честно отвечает «недоступен» (503): без `asr/` — распознавание
и health, без голоса языка — озвучка на нём. Файл появился — перезапуск контейнера.

Звук разбирается в памяти (PyAV — библиотеки ffmpeg внутри пакета): контейнер — тот, что
назвал тип, иначе `unreadable`; дальше 16 кГц моно и предел в минуту — разбор обрывается,
не дожидаясь конца файла. Piper — код под GPL — работает отдельным процессом: текст ему
на вход, сырой звук на выход, без файлов (`-f -` пишет временный файл — им не пользуемся).

Тяжёлые библиотеки (`av`, `numpy`, `faster_whisper`) импортируются внутри функций: их
нет в окружении приложения, где этот файл проверяют mypy и тесты.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import math
import os
import sys
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from ops.speech.service import (
    LANGUAGES,
    MAX_AUDIO_SECONDS,
    AudioRejectedError,
    EngineUnavailableError,
    Recognized,
    Spoken,
)

logger = logging.getLogger("speech")

SAMPLE_RATE: Final = 16000
# Запись, остановленная на 60-й секунде, выходит чуть длиннее: запас на остановку записи.
_MAX_SAMPLES: Final = round((MAX_AUDIO_SECONDS + 0.25) * SAMPLE_RATE)
_DEMUXERS: Final = {
    "audio/webm": "webm",
    "audio/ogg": "ogg",
    "audio/mp4": "mp4",
    "audio/wav": "wav",
}
# Языки, чьи голоса без подписи автора не работают (ADR-035 п. 3): все казахские — CC BY 4.0.
_CREDIT_REQUIRED: Final = frozenset({"kk"})
# Озвучка 3000 знаков — около трёх с половиной минут звука; Piper на процессоре быстрее чтения.
_SYNTHESIS_TIMEOUT_SECONDS: Final = 60.0


@dataclass(frozen=True)
class _Voice:
    model: Path
    sample_rate: int
    credit: str = ""


@dataclass
class LocalEngines:
    """Движки с моделями сервера; `recognizer` — модель faster-whisper или None."""

    recognizer: Any = None
    voice_files: dict[str, _Voice] = field(default_factory=dict)

    def ready(self) -> bool:
        return self.recognizer is not None

    def voices(self) -> dict[str, str]:
        return {language: voice.credit for language, voice in sorted(self.voice_files.items())}

    async def transcribe(self, audio: bytes, audio_type: str, language: str) -> Recognized:
        if self.recognizer is None:
            raise EngineUnavailableError("speech recognition model is not loaded")
        pcm = await asyncio.to_thread(decode_pcm, audio, audio_type)
        text = await asyncio.to_thread(_recognize, self.recognizer, pcm, language)
        return Recognized(text=text, duration_seconds=len(pcm) / 2 / SAMPLE_RATE)

    async def synthesize(self, text: str, language: str) -> Spoken:
        voice = self.voice_files.get(language)
        if voice is None:
            raise EngineUnavailableError(f"no voice for language {language}")
        pcm = await _run_piper(voice, text)
        frames = len(pcm) // 2
        return Spoken(
            audio=_wav(pcm, voice.sample_rate),
            content_type="audio/wav",
            duration_seconds=frames / voice.sample_rate,
        )


def decode_pcm(audio: bytes, audio_type: str) -> bytes:
    """Звук телефона → PCM 16 бит, 16 кГц, моно; в памяти, без файлов."""
    import av  # type: ignore[import-not-found]

    resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
    pcm = bytearray()
    try:
        with av.open(io.BytesIO(audio), mode="r", format=_DEMUXERS[audio_type]) as container:
            if not container.streams.audio:
                raise AudioRejectedError("unreadable")
            for frame in container.decode(audio=0):
                frame.pts = None
                for chunk in resampler.resample(frame):
                    pcm += bytes(chunk.planes[0])[: chunk.samples * 2]
                if len(pcm) // 2 > _MAX_SAMPLES:
                    raise AudioRejectedError("too_long")
            for chunk in resampler.resample(None):
                pcm += bytes(chunk.planes[0])[: chunk.samples * 2]
    except av.FFmpegError:
        raise AudioRejectedError("unreadable") from None
    if len(pcm) // 2 > _MAX_SAMPLES:
        raise AudioRejectedError("too_long")
    if not pcm:
        raise AudioRejectedError("empty")
    return bytes(pcm)


def _recognize(model: Any, pcm: bytes, language: str) -> str:
    import numpy  # type: ignore[import-not-found]

    samples = numpy.frombuffer(pcm, dtype=numpy.int16).astype(numpy.float32) / 32768.0
    # vad_filter: тишина — пустой текст, а не фраза, которую Whisper додумывает на паузе.
    segments, _info = model.transcribe(
        samples, language=language, beam_size=5, vad_filter=True, condition_on_previous_text=False
    )
    return "".join(str(segment.text) for segment in segments).strip()


async def _run_piper(voice: _Voice, text: str) -> bytes:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "piper_tts",
        "--model",
        str(voice.model),
        "--output-raw",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        pcm, _ = await asyncio.wait_for(
            process.communicate(text.encode("utf-8")), timeout=_SYNTHESIS_TIMEOUT_SECONDS
        )
    except TimeoutError:
        process.kill()
        await process.wait()
        raise EngineUnavailableError("piper did not finish in time") from None
    if process.returncode != 0 or not pcm:
        raise EngineUnavailableError(f"piper exited with code {process.returncode}")
    return pcm


def _wav(pcm: bytes, sample_rate: int) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(sample_rate)
        writer.writeframes(pcm)
    return buffer.getvalue()


def cpu_threads() -> int:
    """Потоков распознавания — столько, сколько ядер дал контейнеру `cpus` (SPEECH_CPUS)."""
    return max(1, math.floor(float(os.environ.get("SPEECH_CPUS", "1"))))


def load_engines(models_dir: str, workers: int = 1) -> LocalEngines:
    """Движки по файлам каталога; чего нет — строка журнала и «недоступен» на этой части."""
    root = Path(models_dir)
    engines = LocalEngines()
    asr = root / "asr"
    if (asr / "model.bin").is_file():
        try:
            from faster_whisper import WhisperModel  # type: ignore[import-not-found]

            engines.recognizer = WhisperModel(
                str(asr),
                device="cpu",
                compute_type="int8",
                cpu_threads=cpu_threads(),
                num_workers=workers,
                local_files_only=True,
            )
        except Exception as error:  # битая модель — сервис живёт и отвечает 503
            logger.error("speech_model_failed part=asr error=%s", type(error).__name__)
    else:
        logger.warning("speech_model_missing part=asr path=%s", asr)
    for language in sorted(LANGUAGES):
        model = root / "voices" / f"{language}.onnx"
        config = model.with_name(f"{model.name}.json")
        try:
            sample_rate = int(
                json.loads(config.read_text(encoding="utf-8"))["audio"]["sample_rate"]
            )
        except (OSError, ValueError, KeyError, TypeError):
            logger.warning("speech_model_missing part=voice_%s path=%s", language, model)
            continue
        if not model.is_file():
            logger.warning("speech_model_missing part=voice_%s path=%s", language, model)
            continue
        credit_file = root / "voices" / f"{language}.credit.txt"
        credit = _read_credit(credit_file)
        if not credit and language in _CREDIT_REQUIRED:
            logger.warning("speech_model_missing part=credit_%s path=%s", language, credit_file)
            continue
        engines.voice_files[language] = _Voice(model, sample_rate, credit)
    return engines


def _read_credit(path: Path) -> str:
    """Подпись голоса одной строкой; файла нет или он не текст — пусто."""
    try:
        return " ".join(path.read_text(encoding="utf-8").split())
    except (OSError, ValueError):
        return ""
