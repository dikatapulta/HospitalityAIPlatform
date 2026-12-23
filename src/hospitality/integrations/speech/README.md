# integrations/speech — адаптеры речи

Реализации порта `SpeechPort` (`shared/ports/speech.py`,
[ADR-035](../../../../docs/adr/ADR-035-speech-port-and-voice-device.md),
[spec 0110](../../../../docs/specs/0110-mentor-voice.md) §5). Подключает только composition root —
`app.py` зовёт `build_speech()` и кладёт результат в порт (`set_speech`). Ядро и модули адаптеры
не импортируют (контракт 2 import-linter).

## Что умеет

- `transcribe(audio, content_type, language) -> Transcript` — звук в текст на русском или
  казахском (`SpeechLanguage`). Пустой текст — звук разобран, речи нет.
- `synthesize(text, language) -> SynthesizedSpeech` — текст в звук, который играет браузер
  телефона (`PLAYABLE_AUDIO_TYPES`).
- `check()` — отвечает ли сервис речи.

Звук не хранится (ADR-035 п. 9): ни порт, ни адаптеры не пишут его на диск и в журнал.

| Адаптер | Файл | Для чего |
|---|---|---|
| `FakeSpeechAdapter` | `fake.py` | dev, CI, staging (ADR-007): на любой принятый звук — `transcript_text`; длительность знает у WAV, у WebM, Ogg и MP4 сверяет сигнатуру; озвучка — WAV с гудками по длительности чтения; `unavailable` — сервис лежит, `busy` — занят |
| `MeteredSpeech` | `metered.py` | не адаптер, а обёртка: её кладёт в порт `build_speech` вокруг адаптера — метрики и журнал одни на все адаптеры |

Адаптер к сервису речи на сервере отеля (`local_http`) и сам сервис — второй PR #1614.

## Конфигурация

Пока нет: адаптер один. Настройка выбора адаптера и адрес сервиса речи приходят вместе с
`local_http`. Ключей нет и не будет: сервис речи — в сети compose сервера отеля.

## Лимиты

Проверяются в порту, до адаптера (`validate_audio`, `validate_synthesis_text`):

- звук — до 60 секунд и 3 МБ; типы — WebM, Ogg, MP4 и WAV (`SUPPORTED_AUDIO_TYPES`), параметры
  типа (`;codecs=opus`) отбрасываются. Иначе — `SpeechAudioRejectedError` с причиной
  `empty`, `too_long`, `unsupported_type` или `unreadable` (ERR-SPEECH-003);
- текст озвучки — до 3000 знаков; пустой или длиннее — `ValueError`: длинное вызывающий
  делит сам.

## Health и метрики

- `check()` — сервис отвечает; занятый сервис тоже `True`: занятость видна по отказу вызова
  (`SpeechBusyError`, ERR-SPEECH-002). Fake — `not unavailable`. В `/health/ready` не входит:
  без речи кабинет работает текстом (ADR-035 п. 10).
- `speech_calls_total{backend, operation, outcome}` — исход каждого вызова: `ok`, `rejected`,
  `busy`, `unavailable`, `error` (дефект адаптера); `speech_call_duration_seconds{backend,
  operation}` — время ответа, мерило «сервер успевает» пробы (spec 0110 §10).
- Журнал — строка `speech_call` на вызов: операция, язык, исход, код и причина отказа,
  длительность звука, время ответа. Отказы сервиса — WARNING.

## Тесты

Один контрактный набор на все адаптеры — `tests/test_speech_port.py` (R-7): Fake, Fake в
обёртке, а с `local_http` — он сам против тестового сервера, ответы которому даёт Fake. В
наборе — что звук не пишется на диск, а звук и текст не попадают в журнал и сообщения
исключений.
