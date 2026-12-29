# integrations/speech — адаптеры речи

Реализации порта `SpeechPort` (`shared/ports/speech.py`,
[ADR-035](../../../../docs/adr/ADR-035-speech-port-and-voice-device.md),
[spec 0110](../../../../docs/specs/0110-mentor-voice.md) §5). Подключает только composition root —
`app.py` зовёт `build_speech(settings)` и кладёт результат в порт (`set_speech`). Ядро и модули
адаптеры не импортируют (контракт 2 import-linter).

## Что умеет

- `transcribe(audio, content_type, language) -> Transcript` — звук в текст на русском или
  казахском (`SpeechLanguage`). Пустой текст — звук разобран, речи нет.
- `synthesize(text, language) -> SynthesizedSpeech` — текст в звук, который играет браузер
  телефона (`PLAYABLE_AUDIO_TYPES`).
- `voices()` — на каких языках есть голос и его подпись: имя, автор набора, лицензия; пусто —
  показывать нечего. Сервис не отвечает — пусто, без исключения; озвучка на языке без голоса —
  `SpeechUnavailableError`, а распознаванию голос не нужен
  ([spec 0116](../../../../docs/specs/0116-mentor-kazakh.md) §7).
- `check()` — отвечает ли сервис речи.

Звук не хранится (ADR-035 п. 9): ни порт, ни адаптеры не пишут его на диск и в журнал.

| Адаптер | Файл | Для чего |
|---|---|---|
| `FakeSpeechAdapter` | `fake.py` | dev, CI, staging (ADR-007): на любой принятый звук — `transcript_text`; длительность знает у WAV, у WebM, Ogg и MP4 сверяет сигнатуру; озвучка — WAV с гудками по длительности чтения; голоса — на обоих языках (`voice_credits`; у казахского подпись есть, у русского пустая); `unavailable` — сервис лежит, `busy` — занят |
| `LocalHttpSpeechAdapter` | `local_http.py` | сервер отеля: HTTP к сервису речи [`ops/speech/`](../../../../ops/speech/README.md) — отдельный контейнер с открытыми моделями (ADR-035 п. 2); 422 с причиной — `SpeechAudioRejectedError`, 429 — `SpeechBusyError`, нет ответа, таймаут и любой другой ответ — `SpeechUnavailableError` |
| `MeteredSpeech` | `metered.py` | не адаптер, а обёртка: её кладёт в порт `build_speech` вокруг адаптера — метрики и журнал одни на все адаптеры |

## Конфигурация

| Переменная | Значение |
|---|---|
| `SPEECH_BACKEND` | `fake` (умолчание кода и обоих compose — staging и сервер отеля тоже) или `local_http` |
| `SPEECH_SERVICE_URL` | адрес сервиса речи; умолчание `http://speech:8000` — имя сервиса в сети compose |
| `SPEECH_TIMEOUT_SECONDS` | таймаут распознавания и озвучки, 90 с: минуту ответа процессор распознаёт десятки секунд, а ответ кабинету Cloudflare обрывает через 100 с; `check()` — 3 с |

Ключей нет и не будет: сервис речи — в сети compose без выхода наружу (`speech`), порт не
открыт. Контейнер `speech` поднимается только с профилем compose `speech`; включение на
сервере отеля, образ и модели — [ops/speech/README.md](../../../../ops/speech/README.md).

## Лимиты

Проверяются в порту, до адаптера (`validate_audio`, `validate_synthesis_text`):

- звук — до 60 секунд и 3 МБ; типы — WebM, Ogg, MP4 и WAV (`SUPPORTED_AUDIO_TYPES`), параметры
  типа (`;codecs=opus`) отбрасываются. Иначе — `SpeechAudioRejectedError` с причиной
  `empty`, `too_long`, `unsupported_type` или `unreadable` (ERR-SPEECH-003);
- текст озвучки — до 3000 знаков; пустой или длиннее — `ValueError`: длинное вызывающий
  делит сам.

## Health и метрики

- `check()` — сервис отвечает; занятый сервис тоже `True`: занятость видна по отказу вызова
  (`SpeechBusyError`, ERR-SPEECH-002). Fake — `not unavailable`; `local_http` — `GET /health`
  сервиса отвечает 200, то есть модель распознавания загружена. В `/health/ready` не входит:
  без речи кабинет работает текстом (ADR-035 п. 10).
- `speech_calls_total{backend, operation, outcome}` — исход каждого вызова: `ok`, `rejected`,
  `busy`, `unavailable`, `error` (дефект адаптера); `speech_call_duration_seconds{backend,
  operation}` — время ответа, мерило «сервер успевает» пробы (spec 0110 §10).
- Журнал — строка `speech_call` на вызов: операция, язык, исход, код и причина отказа,
  длительность звука, время ответа. Отказы сервиса — WARNING.

## Тесты

Один контрактный набор на все адаптеры — `tests/test_speech_port.py` (R-7): Fake, Fake в
обёртке и `local_http` против настоящего приложения сервиса речи (`ops/speech/service.py`) в
том же процессе, движки которому — Fake (`tests/speech_server.py`). В наборе — что звук не
пишется на диск, а звук и текст не попадают в журнал и сообщения исключений. Сверх контракта —
`tests/test_speech_local_http.py`: сервис без моделей отвечает «недоступен», полная очередь —
«занят», ответы сервиса, которых адаптер не ждёт, выбор адаптера настройкой, контейнер речи
в compose. Движки с моделями в CI не проверяются — моделей там нет.
