# ops/speech — сервис речи «Наставника»

Отдельный контейнер на сервере отеля ([ADR-035](../../docs/adr/ADR-035-speech-port-and-voice-device.md)
п. 2, 9, 10): распознаёт ответ сотрудника и озвучивает текст кабинета открытыми моделями на
процессоре. Приложение знает о нём только адрес — через адаптер `local_http` порта
`SpeechPort` ([integrations/speech](../../src/hospitality/integrations/speech/README.md)).

| Файл | Что делает |
|---|---|
| `service.py` | HTTP (Starlette): пределы входа, очередь, ответы; движки ему передают |
| `engines.py` | движки по файлам моделей: разбор звука PyAV, Whisper (faster-whisper), голоса Piper |
| `__main__.py` | запуск: `python -m ops.speech` — модели, затем uvicorn на порту 8000 |
| `Dockerfile`, `requirements.txt` | образ; зависимости — с версиями и хэшами (ADR-026) |

Piper — код под GPL-3.0-or-later — работает отдельным процессом (`python -m piper_tts` на вызов,
текст на вход, звук на выход), сервис его не импортирует. faster-whisper, CTranslate2 и
onnxruntime — MIT, PyAV — BSD-3-Clause.

## Протокол

| Запрос | Ответ |
|---|---|
| `GET /health/live` | 200 — процесс жив (healthcheck контейнера) |
| `GET /health` | 200 — модель распознавания загружена, 503 — нет; в теле `voices` — языки с голосом и подпись голоса: `{"kk": "…", "ru": ""}` |
| `POST /transcribe?language=ru\|kk`, тело — звук, `Content-Type` — его тип | 200 `{"text", "duration_seconds"}` |
| `POST /synthesize?language=ru\|kk`, тело — текст UTF-8 до 3000 знаков | 200, звук `audio/wav`, длительность — заголовок `X-Audio-Duration-Seconds` |

Отказы: 422 `{"reason"}` — звук не принят (`empty`, `too_long`, `unsupported_type`,
`unreadable`: те же причины, что у порта); 429 — очередь полна (ADR-035 п. 10); 503 — нет
модели или голоса этого языка, упал процесс озвучки; 400 — неизвестный язык или негодный текст.
Звук — WebM, Ogg, MP4 или WAV до 3 МБ и 60 секунд; разбирается тем контейнером, что назвал тип,
в памяти, и обрывается, как только длиннее минуты.

Звук и текст не пишутся ни на диск, ни в журнал (п. 9). В журнале — строка `speech_request` на
вызов: операция, язык, исход, причина отказа, длительность звука, время ответа. Корень
контейнера в compose — только для чтения.

## Модели

Каталог хоста `SPEECH_MODELS_DIR` (в контейнере — `/models`, только для чтения); в образе и в
git моделей нет, какие — выбирает проба на сервере отеля (spec 0110 §6, #1616):

- `asr/` — Whisper в формате CTranslate2 (`model.bin`, `config.json`, токенайзер);
  считается `int8` на процессоре;
- `voices/ru.onnx` и `voices/ru.onnx.json`, так же `kk` — голоса Piper;
- `voices/kk.credit.txt` — подпись голоса, которую кабинет показывает сотруднику: имя голоса, автор
  набора, лицензия. Все казахские голоса Piper — CC BY 4.0, автора показывать обязательно, поэтому
  без этого файла казахский голос не загружается. Пример для голоса `iseke`:
  `Iseke — набор Kazakh_TTS (ISSAI), CC BY 4.0, github.com/IS2AI/Kazakh_TTS`. Для `ru` — такой же
  файл `ru.credit.txt`, только если лицензия голоса просит (у `denis` и `dmitri` — CC0, не просит).

Чего нет, на то сервис отвечает 503 и пишет `speech_model_missing` при старте: без `asr/` —
распознавание и `/health`, без голоса языка — озвучка на нём, без подписи казахского —
`part=credit_kk`, озвучка по-казахски. Положили файл — перезапуск контейнера.

## Настройки контейнера

| Переменная | Умолчание | Что |
|---|---|---|
| `SPEECH_CPUS` | 1 | потоков распознавания; compose ставит то же число в `cpus` |
| `SPEECH_MAX_TRANSCRIPTIONS` | 1 | распознаваний разом, сверх — 429 |
| `SPEECH_MAX_SYNTHESES` | 2 | озвучек разом, сверх — 429 |
| `SPEECH_MODELS_DIR` | `/models` | каталог моделей внутри контейнера |

## Сборка и запуск

```sh
docker build -f ops/speech/Dockerfile -t hospitality-speech:local .   # из корня репозитория
docker compose -f ops/docker-compose.yml --profile speech up -d speech # локально; app — SPEECH_BACKEND=local_http
```

Контуры: сервис `speech` в `ops/deploy/docker-compose.staging.yml` — только с профилем `speech`
и образом `SPEECH_IMAGE`; строки `.env` — `ops/deploy/.env.staging.example`. Образ собирают на
сервере отеля (`pull_policy: never` — деплой его не тянет из реестра) и сразу включают профиль:
`deploy.sh` чистит образы, которые не использует ни один контейнер, и собранный, но ещё не
запущенный образ удалил бы. Порядок включения, проверка здоровья и замер — рунбук задачи #1616.

## Тесты

`tests/test_speech_port.py` гоняет контрактный набор порта через `local_http` и этот
`service.py`, движки которому — Fake; `tests/test_speech_local_http.py` — сервис без моделей,
очередь, пределы, журнал и compose. Движки с моделями в CI не проверяются: моделей там нет.
