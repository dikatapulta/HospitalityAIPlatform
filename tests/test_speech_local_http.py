"""Адаптер `local_http` и сервис речи сверх контракта (ADR-035 п. 2, 9, 10; spec 0110 §5).

Контракт порта оба проходят в `tests/test_speech_port.py`. Здесь — то, чего у Fake нет:
сервис без моделей честно отвечает «недоступен», полная очередь — «занят», пределы
входа у самого сервиса, ответы сервиса, которых адаптер не ждёт, журнал сервиса без
звука и текста, выбор адаптера настройкой и контейнер речи в compose. Моделей в CI нет:
движки с моделями (`ops/speech/engines.py`) здесь проверяются только без них.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from ops.speech.engines import LocalEngines, cpu_threads, load_engines
from ops.speech.service import EngineUnavailableError, Limits, Recognized, create_app

from hospitality.integrations.speech import (
    FakeSpeechAdapter,
    LocalHttpSpeechAdapter,
    MeteredSpeech,
    build_speech,
)
from hospitality.shared.config import Settings
from hospitality.shared.ports.speech import (
    MAX_AUDIO_BYTES,
    MAX_SYNTHESIS_CHARS,
    SpeechBusyError,
    SpeechLanguage,
    SpeechUnavailableError,
)
from tests.speech_server import ServiceEnginesOnFake, local_http_on

_ROOT = Path(__file__).resolve().parent.parent
_WAV = b"RIFF" + b"\x00" * 40  # сервис проверяет только тип и размер; разбирает Fake
_OGG = b"OggS" + b"\x00" * 200


def _service(engines: Any) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=create_app(engines))
    return httpx.AsyncClient(transport=transport, base_url="http://speech:8000")


def _answering(handler: Any) -> LocalHttpSpeechAdapter:
    return LocalHttpSpeechAdapter(
        "http://speech:8000/", 5.0, transport=httpx.MockTransport(handler)
    )


# --- Сервис без моделей -----------------------------------------------------------


async def test_service_without_models_answers_unavailable(tmp_path: Path) -> None:
    engines = load_engines(str(tmp_path))
    port = local_http_on(engines)

    assert await port.check() is False
    with pytest.raises(SpeechUnavailableError) as caught:
        await port.transcribe(_OGG, "audio/ogg", SpeechLanguage.RU)
    assert not isinstance(caught.value, SpeechBusyError)
    with pytest.raises(SpeechUnavailableError):
        await port.synthesize("Статья 4.2.", SpeechLanguage.KK)
    async with _service(engines) as client:
        assert (await client.get("/health/live")).status_code == 200
        health = await client.get("/health")
    assert (health.status_code, health.json()) == (503, {"status": "unavailable", "voices": {}})


async def test_loader_takes_a_voice_only_with_its_model_and_config(tmp_path: Path) -> None:
    voices = tmp_path / "voices"
    voices.mkdir()
    (voices / "ru.onnx").write_bytes(b"onnx")
    (voices / "ru.onnx.json").write_text(json.dumps({"audio": {"sample_rate": 22050}}))
    (voices / "kk.onnx").write_bytes(b"onnx")
    (voices / "kk.onnx.json").write_text("{not json")

    engines = load_engines(str(tmp_path))

    assert engines.voices() == {"ru": ""}
    assert engines.voice_files["ru"].sample_rate == 22050
    assert engines.ready() is False  # без модели распознавания health — 503


async def test_kazakh_voice_needs_its_credit(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Казахские голоса — CC BY 4.0: без подписи автора голос не загружается, распознаванию
    подпись не нужна. У русского (CC0) подпись необязательна."""
    voices = tmp_path / "voices"
    voices.mkdir()
    for language in ("ru", "kk"):
        (voices / f"{language}.onnx").write_bytes(b"onnx")
        (voices / f"{language}.onnx.json").write_text(json.dumps({"audio": {"sample_rate": 16000}}))
    credit = voices / "kk.credit.txt"
    for content in (None, b" \n", b"\xff\xfe"):
        if content is not None:
            credit.write_bytes(content)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="speech"):
            assert load_engines(str(tmp_path)).voices() == {"ru": ""}
        assert "part=credit_kk" in caplog.text

    credit.write_text("raya, набор Kazakh_TTS — ISSAI,\n  CC BY 4.0\n", encoding="utf-8")
    engines = load_engines(str(tmp_path))
    assert engines.voices() == {"kk": "raya, набор Kazakh_TTS — ISSAI, CC BY 4.0", "ru": ""}
    async with _service(engines) as client:
        assert (await client.get("/health")).json()["voices"] == engines.voices()


async def test_engines_without_models_refuse_every_call() -> None:
    engines = LocalEngines()
    with pytest.raises(EngineUnavailableError):
        await engines.transcribe(_OGG, "audio/ogg", "ru")
    with pytest.raises(EngineUnavailableError):
        await engines.synthesize("Статья 4.2.", "kk")


@pytest.mark.parametrize(("cpus", "threads"), [(None, 1), ("0.5", 1), ("1.0", 1), ("4", 4)])
def test_recognition_threads_follow_container_cpus(
    monkeypatch: pytest.MonkeyPatch, cpus: str | None, threads: int
) -> None:
    if cpus is None:
        monkeypatch.delenv("SPEECH_CPUS", raising=False)
    else:
        monkeypatch.setenv("SPEECH_CPUS", cpus)
    assert cpu_threads() == threads


# --- Очередь (ADR-035 п. 10) -------------------------------------------------------


class _HeldEngines(ServiceEnginesOnFake):
    """Распознавание ждёт `release`: пока ждёт — слот сервиса занят."""

    def __init__(self) -> None:
        super().__init__(FakeSpeechAdapter())
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def transcribe(self, audio: bytes, audio_type: str, language: str) -> Recognized:
        self.entered.set()
        await self.release.wait()
        return await super().transcribe(audio, audio_type, language)


async def test_full_queue_answers_busy_at_once_and_frees_after() -> None:
    engines = _HeldEngines()
    port = local_http_on(engines, limits=Limits(transcriptions=1, syntheses=1))
    first = asyncio.create_task(port.transcribe(_OGG, "audio/ogg", SpeechLanguage.RU))
    await asyncio.wait_for(engines.entered.wait(), timeout=5)

    with pytest.raises(SpeechBusyError):
        await port.transcribe(_OGG, "audio/ogg", SpeechLanguage.RU)
    # У озвучки своя очередь: распознавание её не занимает.
    assert (await port.synthesize("Статья 4.2.", SpeechLanguage.RU)).audio
    assert await port.check() is True

    engines.release.set()
    assert (await asyncio.wait_for(first, timeout=5)).text
    assert (await port.transcribe(_OGG, "audio/ogg", SpeechLanguage.RU)).text


def test_limits_come_from_container_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPEECH_MAX_TRANSCRIPTIONS", "3")
    monkeypatch.setenv("SPEECH_MAX_SYNTHESES", "0")
    assert Limits.from_env() == Limits(transcriptions=3, syntheses=1)


# --- Пределы входа у самого сервиса -------------------------------------------------


@pytest.mark.parametrize(
    ("path", "headers", "content", "status", "answer"),
    [
        ("/transcribe?language=ru", {"Content-Type": "audio/ogg"}, b"", 422, {"reason": "empty"}),
        (
            "/transcribe?language=ru",
            {"Content-Type": "audio/ogg"},
            b"\x00" * (MAX_AUDIO_BYTES + 1),
            422,
            {"reason": "too_long"},
        ),
        (
            "/transcribe?language=ru",
            {"Content-Type": "audio/flac"},
            _OGG,
            422,
            {"reason": "unsupported_type"},
        ),
        ("/transcribe?language=en", {"Content-Type": "audio/ogg"}, _OGG, 400, None),
        ("/transcribe", {"Content-Type": "audio/ogg"}, _OGG, 400, None),
        ("/synthesize?language=ru", {}, b"  \n", 400, None),
        ("/synthesize?language=ru", {}, "я".encode() * (MAX_SYNTHESIS_CHARS + 1), 400, None),
        ("/synthesize?language=ru", {}, b"\xff\xfe", 400, None),
        ("/synthesize?language=de", {}, "Статья".encode(), 400, None),
    ],
)
async def test_service_checks_input_itself(
    path: str, headers: dict[str, str], content: bytes, status: int, answer: Any
) -> None:
    async with _service(ServiceEnginesOnFake(FakeSpeechAdapter())) as client:
        response = await client.post(path, headers=headers, content=content)
    assert response.status_code == status
    if answer is not None:
        assert response.json() == answer


async def test_service_speaks_wav_with_its_duration() -> None:
    async with _service(ServiceEnginesOnFake(FakeSpeechAdapter())) as client:
        response = await client.post("/synthesize?language=kk", content="а".encode() * 140)
    assert response.headers["content-type"] == "audio/wav"
    assert float(response.headers["X-Audio-Duration-Seconds"]) == pytest.approx(10.0)


# --- Ответы, которых адаптер не ждёт ----------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [httpx.ConnectError("refused"), httpx.ReadTimeout("slow"), httpx.RemoteProtocolError("x")],
)
async def test_unreachable_service_is_unavailable(error: httpx.HTTPError) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    port = _answering(handler)
    with pytest.raises(SpeechUnavailableError) as caught:
        await port.transcribe(_OGG, "audio/ogg", SpeechLanguage.RU)
    assert not isinstance(caught.value, SpeechBusyError)
    with pytest.raises(SpeechUnavailableError):
        await port.synthesize("Статья 4.2.", SpeechLanguage.RU)
    assert await port.check() is False


@pytest.mark.parametrize(
    ("status", "content"),
    [
        (500, b"Internal Server Error"),
        (404, b"Not Found"),
        (400, b'{"error": "unknown_language"}'),
        (422, b'{"reason": "too_quiet"}'),
        (422, b"not json"),
        (200, b"not json"),
        (200, b'{"text": 5, "duration_seconds": 1.0}'),
        (200, b'{"text": "ok", "duration_seconds": "NaN"}'),
        (200, b'{"text": "ok"}'),
        (200, b'{"text": "' + b"x" * (64 * 1024) + b'", "duration_seconds": 1.0}'),
    ],
)
async def test_unexpected_transcription_answer_is_unavailable(status: int, content: bytes) -> None:
    port = _answering(lambda request: httpx.Response(status, content=content))
    with pytest.raises(SpeechUnavailableError) as caught:
        await port.transcribe(_WAV, "audio/wav", SpeechLanguage.RU)
    assert not isinstance(caught.value, SpeechBusyError)


@pytest.mark.parametrize(
    "headers",
    [
        {"Content-Type": "text/html", "X-Audio-Duration-Seconds": "1.0"},
        {"Content-Type": "audio/wav"},
        {"Content-Type": "audio/wav", "X-Audio-Duration-Seconds": "0"},
        {"Content-Type": "audio/wav", "X-Audio-Duration-Seconds": "soon"},
    ],
)
async def test_unexpected_synthesis_answer_is_unavailable(headers: dict[str, str]) -> None:
    port = _answering(lambda request: httpx.Response(200, headers=headers, content=b"RIFF"))
    with pytest.raises(SpeechUnavailableError):
        await port.synthesize("Статья 4.2.", SpeechLanguage.RU)


@pytest.mark.parametrize(
    ("content", "voices"),
    [
        (b"not json", {}),
        (b"[]", {}),
        (b'{"status": "ok"}', {}),
        (b'{"voices": ["ru", "kk"]}', {}),
        (b'{"voices": {"ru": "", "kk": null, "en": "x"}}', {SpeechLanguage.RU: ""}),
    ],
)
async def test_unexpected_health_answer_means_no_voice(
    content: bytes, voices: dict[SpeechLanguage, str]
) -> None:
    port = _answering(lambda request: httpx.Response(200, content=content))
    assert await port.voices() == voices
    assert await port.check() is True


async def test_adapter_sends_language_and_audio_type() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"text": "", "duration_seconds": 1.5})

    transcript = await _answering(handler).transcribe(
        _OGG, "audio/ogg; codecs=opus", SpeechLanguage.KK
    )

    assert (transcript.text, transcript.duration_seconds) == ("", 1.5)
    (request,) = seen
    assert str(request.url) == "http://speech:8000/transcribe?language=kk"
    assert request.headers["content-type"] == "audio/ogg"
    assert request.content == _OGG


# --- Журнал сервиса, выбор адаптера, контейнер ------------------------------------------


async def test_service_log_has_outcome_but_no_audio_or_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = FakeSpeechAdapter()
    fake.transcript_text = "Гостя встречаю у двери"
    port = local_http_on(ServiceEnginesOnFake(fake))
    with caplog.at_level(logging.INFO, logger="speech"):
        await port.transcribe(_OGG + b"VOICE-OF-THE-WAITER", "audio/ogg", SpeechLanguage.RU)
        await port.synthesize("Статья 4.2. Официант подходит", SpeechLanguage.KK)

    lines = [record.getMessage() for record in caplog.records if record.name == "speech"]
    assert len(lines) == 2
    assert "operation=transcribe language=ru outcome=ok" in lines[0]
    assert "operation=synthesize language=kk outcome=ok" in lines[1]
    for line in lines:
        for secret in ("VOICE-OF-THE-WAITER", "Гостя встречаю", "Официант подходит"):
            assert secret not in line


def test_build_speech_follows_settings() -> None:
    fake = build_speech(Settings(speech_backend="fake"))
    assert isinstance(fake, MeteredSpeech)
    assert isinstance(fake.adapter, FakeSpeechAdapter)

    local = build_speech(Settings(speech_backend="local_http"))
    assert isinstance(local, MeteredSpeech)
    assert isinstance(local.adapter, LocalHttpSpeechAdapter)
    assert local.backend == "local_http"


def test_settings_default_to_fake_and_compose_service_address() -> None:
    settings = Settings()
    assert (settings.speech_backend, settings.speech_service_url) == ("fake", "http://speech:8000")


@pytest.mark.parametrize(
    "compose", ["ops/docker-compose.yml", "ops/deploy/docker-compose.staging.yml"]
)
def test_speech_container_starts_only_on_request_and_keeps_audio_off_disk(compose: str) -> None:
    stack = yaml.safe_load((_ROOT / compose).read_text(encoding="utf-8"))
    services, networks = stack["services"], stack["networks"]
    speech = services["speech"]
    assert speech["profiles"] == ["speech"]  # сам не поднимается ни на staging, ни у отеля
    assert speech["read_only"] is True  # корень контейнера: записать звук некуда
    assert any(volume.endswith(":/models:ro") for volume in speech["volumes"])
    assert "ports" not in speech  # app ходит к нему по сети compose
    # Выхода наружу нет: голос не уйдёт из контейнера, даже если движок позвонит домой.
    assert speech["networks"] == ["speech"]
    assert networks["speech"]["internal"] is True
    assert services["app"]["networks"] == ["default", "speech"]
    assert services["app"]["environment"]["SPEECH_BACKEND"] == "${SPEECH_BACKEND:-fake}"
    if compose == "ops/deploy/docker-compose.staging.yml":
        # Образ собран на сервере отеля: `compose pull` деплоя его не ищет в реестре.
        assert speech["pull_policy"] == "never"
