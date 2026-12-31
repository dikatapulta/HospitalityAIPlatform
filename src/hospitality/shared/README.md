# shared — общая инфраструктура kernel

Назначение: инфраструктурный фундамент, который используют все слои выше
(FOUNDATION §5.1). `shared` не знает ни о доменных модулях, ни о `platform/`,
ни об интеграциях — направление импортов проверяет import-linter (R-5).

## Состав

| Файл | Что даёт | Задача |
| --- | --- | --- |
| `config.py` | `get_settings()` — единственный способ читать конфигурацию окружения. Границу значения ставят на самом поле (`Literal` у `log_level`, `Field(ge=1)` у `llm_max_attempts`): негодная настройка обязана падать здесь, на сборке `Settings`, а не глубже в коде — процесс с ней не поднимается (issue #273; список fail-fast проверок старта — `hospitality/preflight.py`). Границу несёт каждое числовое поле (#283): ноль, ломающий рантайм, роняет старт; где 0 законен — `ge=0`; где ≤0 — выключатель (число попыток лимитов), границы нет. Класс каждого поля закреплён в `tests/test_config_bounds.py`: новое числовое поле без класса роняет CI | 0005, issue #273, #283 |
| `staging_features.py` | `apply_staging_all_features()` — выключатель staging `STAGING_ALL_FEATURES` (#940): все `enable_*`, кроме `STAGING_ALL_FEATURES_EXCLUDED`, включены, пустые модели разделов — из `STAGING_SECTION_MODELS` при ключе провайдера; зовёт валидатор `Settings`. Без строки — прежние умолчания: включение не выводится из хоста или `SENTRY_ENVIRONMENT` (у копии отеля метка `pilot` — строка `.env`, её можно забыть, #389). Строка действует только на staging по трём признакам — `staging_contour_refusals()` (`SENTRY_ENVIRONMENT`, отель `demo-hotel`, адрес `staging.…`; те же у демо-инструментов): иначе разделы не тронуты и ERROR `ERR-PLATFORM-012` (#1053). `staging_models_without_key()` — для лога деплоя (сид) | #940, #1053 |
| `health.py` | `/health/live`, `/health/ready` (с версией кода — тег образа, #411; Postgres — через пул приложения, #487) | 0005, #487 |
| `logging.py` | `configure_logging()`, `get_logger(module=__name__)` — канон JSON-логов (§10.1) | 0007 |
| `middleware.py` | `CorrelationIdMiddleware`, `get_correlation_id(request)` (§10.2) | 0007 |
| `errors.py` | `AppError(code=...)`, конверт `ErrorResponse`, `register_error_handlers` (§10.5, R-8) | 0007 |
| `body_limit.py` | `BodyLimitMiddleware` — предел тела любого запроса, 1 МиБ (CANONICAL): больше — 413 ERR-PLATFORM-011 до разбора, по `Content-Length` и по счёту прочитанных байтов; `raise_body_limit(request, n)` — маршрут, читающий тело сам, поднимает предел перед чтением, после входа и прав (файлы — `platform/upload_form.py`, кодекс «Наставника») | #968 |
| `db.py` | `session_scope()` — канон сессии БД; `Base`, `UTCDateTime`, `utc_now()` (§6, §9) | 0008 |
| `tenancy.py` | `tenant_context()` — канон контекста тенанта (CANONICAL, P-4, ADR-003); `TenantContextMiddleware` + `chain_resolvers()` — цепочка звеньев `TenantResolver` (ADR-008 §6: сервисный токен → staff-сессия; звенья живут в `platform/auth.py`) | 0009, #48 |
| `events.py` | `DomainEvent`, `publish()`, `subscribe()`, `deliver_pending_events()`, `cleanup_terminal_events()` — канон доменных событий: outbox, доставка с backoff, dead-letter, retention (P-6, P-8, ADR-005, ADR-009, ADR-015, ADR-016) | 0010, issue #18, #133, #134 |
| `outbox_alerts.py` | `alert_dead_letter_events()` — рассказать человеку о событиях, исчерпавших повторы доставки (ERR-EVENTS-002); вызывается из цикла воркера | issue #133 |
| `heartbeat.py` | `record_worker_heartbeat()` / `read_heartbeat_age_seconds()` — пульс воркера: отметка «круг цикла состоялся» в `worker_heartbeats`, по возрасту которой watchdog снаружи видит мёртвый процесс (ERR-OPS-003) | issue #136 |
| `alerting.py` | `format_alert()`, `send_alert()`, `alerting_configured()` — канон операционного алерта в Telegram-канал команды (CANONICAL, §10 п.8); им пользуются алертер и воркер | 0018, issue #133 |
| `telegram_api.py` | `TelegramApiError`, `raise_for_telegram_status(response, method)` — ответ-ошибка Bot API без адреса запроса: в адресе токен бота, а текст исключения уходит в логи, Sentry, `outbox_events.last_error` и алерт dead-letter. Зовут оба отправителя — гостевой бот и `alerting.py`; `raise_for_status()` к Bot API не звать | #485 |
| `sentry.py` | `init_sentry()` — сбор необработанных ошибок с тэгами tenant_id/correlation_id (§10.4, §10.12); зовут app, worker и alerter (#229); без тела запроса, секреты путей замаскированы во всём событии (#433); заголовки запроса — белым списком `_REQUEST_HEADERS_KEPT`, без строки запроса, в крошках Redis — без ключа (адрес клиента, секрет вебхука Telegram, #972); `release` — тег образа `Settings.app_release` (#411); `DATA_COLLECTION` — что SDK 3.x собирает сам: каждая категория названа и выключена (адрес и пользователь, куки, тело, параметры SQL, промпты), интеграция логов — явно: события от ERROR, сами логи в Sentry не уходят (#1216) | 0018, #972, #1216 |
| `metrics.py` | Метрики Prometheus-формата + роутер `GET /metrics`: RED по эндпоинтам, LLM, rate-limit гостя, ЧП-перехват и снятый гейт P-9 (spec 0034, #294), недоставленные реплики Telegram (#209, #294), логины кабинета (spec 0033), отказы «занято» дорогих хэшей (`hash_busy_total`, #1765), заявки из эскалаций (spec 0039 §8), отказы хода ИИ сотруднику (`mentor_turn_failures_total`, #1050), сигнал «тихий день» (`usage_quiet_alerts_total`, spec 0035 §8.1), выгрузки реквизитов для 1С (spec 0052), запросы к источникам погоды и курса (`concierge_source_calls_total`, spec 0084), вызовы порта речи (`speech_calls_total`, `speech_call_duration_seconds`, ADR-035), синхронизация отметок табеля (`time_clock_sync_total`, `timesheet_punches_ingested_total`, spec 0096 §8), глубина outbox и dead-letter, возраст пульса воркера, дневной расход LLM к лимиту (§10.7), возраст старейшего текста гостя по тенантам (`set_guest_text_oldest_ages`, считает ретеншн — #410), эскалации без адресата (`escalations_unaddressed_total`, #1050) и невзятые дольше срока команды заявки (`set_forgotten_requests`, считает кабинет — #1050); всё, что читается из БД, — не чаще раза в 15 с (#487) | 0018, #136, #103, #487, #410, #294, #1050 |
| `metrics_server.py` | `start_worker_metrics_server()` — свой адрес метрик воркера, `worker:9100/metrics` внутри docker-сети (issue #53, spec 0018 §2): счётчики процесса воркера без gauge'ей `metrics.py` (их выставляет только `/metrics` приложения); через прокси — 404; занятый порт — WARNING, воркер работает дальше | #53 |
| `static_cache.py` | `versioned_cache_control(requested, version)` — `Cache-Control` статики с версией в адресе: `immutable` на год — только когда `?v=` равен версии файла, иначе `no-store` (файл тот же, 200): адрес с ещё не выложенной версией не запоминает старый файл. Зовут статика кабинета и гостевого чата | #1709 |
| `ratelimit.py` | `consume_rate_limit()` — канонический Redis-счётчик rate-limit (CANONICAL, fail-open; `amount` — вес события, когда считаются не штуки, а объём: деньги чата, spec 0023 §5); `peek_rate_limit()` — остаток бюджета без списания (лимиты, которые тратит только исход, issue #207); `create_redis_client()` — канон подключения к Redis (§6) | issue #41 |
| `hash_slots.py` | `run_hash(kind, func, *args)` — единственный путь к дорогому хэшу (argon2 пароля, bcrypt кода): поток и не больше `*_CONCURRENCY` (2) разом на процесс; `hash_slot(kind)` — место заранее, его дверь берёт до `session_scope`, чтобы ожидание не держало соединение базы (внутри места `run_hash` того же вида второго не ждёт). Не дождался за `WAIT_SECONDS` (10 с) — `HashBusyError`, ERR-PLATFORM-015 (429); счётчик `hash_busy_total{kind}`. Канон семафора — `platform/file_sandbox.py` | #1765 |
| `redis_lock.py` | `hold_redis_lock(scope, key, *, ttl_seconds, wait_seconds)` — замок по ключу в Redis: дела одного ключа идут по очереди, и между процессами тоже (`SET NX PX`, снимает только владелец по токену). Fail-open, как rate-limit: Redis недоступен или ожидание вышло — дело идёт без замка с WARNING `redis_lock_*`. Клиент — из `ratelimit.create_redis_client`. Первый потребитель — ход гостя (`channels/common/guest_turn.py`) | issue #91 |
| `clientip.py` | `client_ip(request)` — канон настоящего адреса клиента (CANONICAL): `CF-Connecting-IP` от доверенного прокси (`TRUSTED_PROXY_IPS`), иначе адрес сокета. За туннелем без него весь отель приходит с одного адреса, и лимиты по IP становятся общими. Это ключ лимита: IPv4 — адрес, IPv6 — сеть `/64`, которую провайдер выдаёт клиенту целиком (#1954). В лог — не адрес, а `client_network(request)`: его сеть `/24` (IPv6 — `/48`), адрес — ПД (PII_REGISTRY, правило 2). `came_through_proxy(request)` — запрос пришёл снаружи через прокси (по заголовкам, не по сокету; #1447). | issue #207, #173, #1447, #1954 |
| `humanize.py` | `month_day_ru()`, `duration_label_ru()` — надписи «29 августа» и «6 мин» для тех чисел, которые показывают ДВЕ поверхности сразу (страница «Сводка дня» кабинета и утреннее сообщение канала). В kernel, потому что сиблинги композиционного слоя импортировать друг друга не вправе (контракт 7), а формулировка обязана быть одной | issue #301, spec 0035 |
| `alphabet.py` | `Alphabet` (latin, cyrillic, other), `letter_alphabet()`, `has_cyrillic()`, `dominant_alphabet(text, *, min_letters, min_share)`, `alphabet_share(text, alphabet)` (доля букв алфавита, без букв — None), `word_majority(text, *, min_letters)` (алфавит больше половины слов — смешанную реплику гостя рубеж решает по словам, #1284), пороги `MIN_LETTERS` (10) и `MIN_SHARE` (0.8) — алфавит текста по имени символа Unicode, без библиотек: казахские буквы и «ё» — кириллица, турецкие — латиница. Один источник для наборов evals («есть ли кириллица в ответе гостю en»), сверки языка ответа в ходе гостя (`channels/common/reply_language.py`) и рубежа перевода реплики (`ai/reply_language_gate.py`) — пороги у счётчика и рубежа одни; в kernel, потому что нужен обоим сиблингам композиционного слоя. Язык внутри алфавита (ru/kk) не различает | issue #1043, spec 0035 §8.2, spec 0089, #1284 |
| `language.py`, `language_model/` | `language_probabilities(text)` — вероятности языков текста (код ISO 639, ненулевые из 176): fastText `lid.176.ftz` из `language_model/` (CC BY-SA 3.0, `LICENSE.txt` рядом), библиотека `fasttext-predict` импортируется только здесь; модель грузится при первом вызове, +3 МБ памяти процесса, сети не нужно. Рубеж языка сверяет им латинский ответ латинскому гостю — испанский и английский алфавит не различает | #1284, spec 0089 §2 |
| `xlsx.py` | `build_book(sheets)` — книга XLSX своими руками, без библиотеки: `Sheet`, ячейки `Cell` со стилями `CellStyle`; текст пишется строкой («=…» формулой не станет); `build_sheet` — один лист, `XLSX_CONTENT_TYPE` — тип файла. В kernel, потому что книгу собирают и адаптеры бухгалтерии (`integrations/accounting/`), и модуль `budgets` ([ADR-029](../../../docs/adr/ADR-029-accounting-exchange-layer.md) п. 1), а модуль интеграций не импортирует | #517, #1317 |
| `rooms.py` | `floor_of_room()` и `floor_of_room_sql()` — этаж номера комнаты ([spec 0053](../../../docs/specs/0053-housekeeping-floors.md) §3: 704 → 7, «Люкс» → нет) одним правилом в двух формах: Python — адресация хаускипинга, SQL — срез лент заявок по этажам до `limit` (#856); их равенство держит тест `modules/requests/tests/test_floor_scope.py`. `FLOOR_MIN`/`FLOOR_MAX` — границы этажа |
| `pii.py` | `mask_payment_card_numbers()` — канон маскирования PAN в тексте (CANONICAL, NG-3): отрезок ряда из целых групп на 13–19 цифр + Луна → `[card ****1234]`, при любых соседях через пробел, дефис или точку (#239); применяется контрактом нормализации каналов (`channels/base.py`), переиспользовать в маскировании логов (#13) | issue #128, spec 0031 |
| `ports/file_storage.py` | CANONICAL — первый порт kernel'а ([spec 0047](../../../docs/specs/0047-file-storage.md), ADR-022): `FileStoragePort` (Protocol, async `put/get/delete/check`), исключения порта, формат ключа `{tenant}/{purpose}/{uuid}.{ext}`, `set_file_storage()`/`get_file_storage()` — адаптер кладёт composition root. Адаптеры — `integrations/file_storage/`; пользуется сервис `platform/files.py`; `/health/ready` зовёт `check()` | #491 |
| `ports/accounting/` | Порт учётной системы отеля `AccountingPort` (FOUNDATION §8; [ADR-029](../../../docs/adr/ADR-029-accounting-exchange-layer.md), [spec 0052](../../../docs/specs/0052-act-requisites-1c-export.md)) по канону `ports/file_storage.py` — пакет: одна дверь, четыре направления. `core.py` — ядро: `ExportFile`, реквизиты `CounterpartyRequisites` и строка `CounterpartyRow` с необязательным проживанием `CounterpartyStay`, `AccountingFileError`, направления `AccountingDirection` и этапы `ExchangeMode` с `DIRECTION_MODES`, `capabilities(direction)` и `check` у каждого адаптера, `exchange_mode` — этап направления по конфигу и умениям адаптера (ERR-ACCOUNTING-001). Направления, у каждого протокол, снимки и `get_<направление>_accounting()`: `documents.py` — `export_counterparties`, `render_act` (`ActDocument`, `ActFileFormat`, [spec 0086](../../../docs/specs/0086-work-completion-act-draft.md)); `timesheet.py` — `export_timesheet` (`TimesheetDocument`, [spec 0096](../../../docs/specs/0096-timesheet.md) §7), `read_employees` (`EmployeeRecord`); `budgets.py` — пока только ядро; `sales.py` — `export_counterparties` без проживания, `export_invoice_request` («Данные счёта», `InvoiceRequest`), `export_sale_lines` («Строки для акта», `SaleLines`) ([spec 0100](../../../docs/specs/0100-sales-integrations.md) §5). `port.py` — `AccountingPort` целиком и `set_accounting()` — для composition root; модуль видит только ядро и своё направление (контракты 8–11 import-linter). Адаптеры — `integrations/accounting/` (Excel для 1С, Fake) | #517, #953, #1478, #1477, #1520 |
| `ports/pms.py` | Порт PMS ([spec 0058](../../../docs/specs/0058-pms-stay-sync.md) §2.1, ADR-004) по канону `ports/file_storage.py`: `PmsPort` (async `fetch_snapshot(tenant_id) -> PmsSnapshot \| None`, `check`), снимок `PmsSnapshot` (`source_id`, `taken_at` UTC, строки) и строка `PmsStayRow` (комната, бронь, даты, гости) — проверяют себя при создании; свободные номера по ночам — `fetch_availability(tenant_id) -> PmsAvailability \| None` (`taken_at` UTC, ночи `PmsNightAvailability` подряд — [spec 0059](../../../docs/specs/0059-stay-extension-availability.md) §2.2); `set_pms()`/`get_pms()` — адаптер кладёт composition root. Адаптеры — `integrations/pms/` (Fake и отчёт Opera); пользуется сверка `modules/guests` (PR 3 серии) и `guests_api.get_extension_outlook` | #122, #234 |
| `ports/pms_sales.py` | Типы отчётов Opera для «Продаж» ([spec 0100](../../../docs/specs/0100-sales-integrations.md) §2): `PmsTypeAvailability` — наличие по категориям (`PmsRoomTypeNight`: ночь, код категории, свободно; у каждой ночи те же категории, ночи подряд) и `PmsBlockSnapshot` — блоки групп (`PmsBlock`, категории `PmsBlockRoomType`: номеров, подобрано, заехало, отменено), `PmsProduction` — выручка по источникам (`PmsProductionRow`: месяц, сегмент, источник, компания, ночи, сумма); методы `PmsPort.fetch_availability_by_type`, `fetch_blocks` и `fetch_production`; проверяют себя при создании. Читает `modules/sales` | #1522 |
| `ports/pms_rooming.py` | Файл списка гостей группы для импорта в PMS ([spec 0100](../../../docs/specs/0100-sales-integrations.md) §2): строка `PmsRoomingRow` (номер записи, имя, даты, код категории, номер записи соседа — проверяет себя при создании), `check_rooming_list` — список, который PMS не разберёт, `is_room_type_code`, `is_block_code`; метод `PmsPort.render_rooming_list`. Собирает `modules/sales` | #1521 |
| `ports/time_clock.py` | Порт источника отметок табеля ([spec 0096](../../../docs/specs/0096-timesheet.md) §3, ADR-028) по канону `ports/file_storage.py`: `TimeClockPort` (async `fetch_punches(tenant_id, *, cursor) -> ClockBatch` — отметки после непрозрачного курсора и новый курсор, `read_punch_file(tenant_id, data, *, zone, window=None)` — разбор файла программы терминалов, время без пояса — местное в `zone`, отметка вне окна `PunchWindow` (`around(now)`: 400 дней назад, сутки вперёд) — отказ `time` с номером строки, `terminal_states(tenant_id)`, `check`), отметка `ClockPunch` (терминал, номер, время UTC, направление — полей имени, способа проверки и фото нет), `TerminalState`, `PunchFileError` с классом причины `PunchFileProblem` и номером строки, `PUNCH_FILE_BACKEND` — имя адаптера файла; `set_time_clock()`/`get_time_clock()`/`time_clock_or_none()` — адаптер кладёт composition root (воркер; app — с PR загрузки файлом). Адаптеры — `integrations/time_clock/`; пользуется `modules/timesheet` | #1475, #1479 |
| `ports/web_push.py` | Порт веб-пуша ([spec 0050](../../../docs/specs/0050-staff-web-push.md)) по канону `ports/file_storage.py`: `WebPushPort` (`application_server_key`, async `send`, `check`), исходы `PushOutcome`, белый список хостов служб пуша `validate_push_endpoint` (SSRF) и разбор подписки браузера `build_push_target`, `set_web_push()`/`web_push_or_none()` — `None`: пуша на контуре нет. Адаптеры — `integrations/web_push/`; пользуется `platform/staff_push.py` | #477 |
| `ports/virus_scan.py` | Порт антивируса ([spec 0075](../../../docs/specs/0075-guest-file-antivirus.md)) по канону `ports/file_storage.py`: `VirusScanPort` (async `scan(data) -> ScanResult`, `check`), `ScanResult` (`infected`, `signature`), нет вердикта — `VirusScanUnavailableError`; `set_virus_scanner()`/`get_virus_scanner()` — адаптер кладёт composition root (`app.py`). Адаптеры — `integrations/virus_scan/` (clamd, Fake); пользуется `platform/file_antivirus.py` | #502 |
| `ports/weather.py` | Порт погоды консьержа ([spec 0084](../../../docs/specs/0084-concierge-weather-and-rates.md)) по канону `ports/file_storage.py`: `WeatherPort` (async `forecast(point) -> WeatherForecast`, `check`), точка `GeoPoint` (округляет до 4 знаков), час `WeatherHour` (UTC, температура, ветер, `WeatherCondition` или `None`, осадки), `without_finished_hours` — одно правило для всех адаптеров; нет прогноза — `WeatherUnavailableError`; `set_weather()`/`get_weather()`. Адаптеры — `integrations/weather/` (MET Norway, Fake); пользуется блок хода гостя (PR 2 spec 0084) | #951 |
| `ports/speech.py` | Порт речи «Наставника» ([ADR-035](../../../docs/adr/ADR-035-speech-port-and-voice-device.md), spec 0110 §5) по канону `ports/file_storage.py`: `SpeechPort` (async `transcribe(audio, content_type, language) -> Transcript`, `synthesize(text, language) -> SynthesizedSpeech`, `voices` — языки с голосом и подпись голоса, spec 0116 §7, — `check`), язык `SpeechLanguage` (`ru`, `kk`), пределы входа `validate_audio`/`validate_synthesis_text` — до адаптера; отказы `SpeechUnavailableError`, `SpeechBusyError`, `SpeechAudioRejectedError` (ERR-SPEECH-001…003); звук и текст не в `repr` и не в сообщениях; `set_speech()`/`get_speech()` — адаптер кладёт composition root (`app.py`). Адаптеры — `integrations/speech/` (Fake, сервис речи `local_http`) | #1614, #1619 |
| `ports/text_anonymizer.py` | Порт обезличивания текста ([spec 0100](../../../docs/specs/0100-sales-integrations.md) §10, ADR-030 п. 6) по канону `ports/file_storage.py`: `TextAnonymizerPort` (async `anonymize(text, known) -> Anonymized`, `check`), известное из карточки `KnownValues`, виды меток `PlaceholderKind`, текст с метками и таблица возврата `Anonymized` (`restore` ставит значения на место), предел `MAX_ANONYMIZE_CHARS`; обезличиватель не ответил — `TextAnonymizerUnavailableError`, исходного текста порт не отдаёт; `set_text_anonymizer()`/`get_text_anonymizer()` — адаптер кладёт composition root. Адаптеры — `integrations/text_anonymizer/`; потребитель — `ai/sales/letter.py` (#1530) |
| `ports/exchange_rates.py` | Порт официальных курсов валют ([spec 0084](../../../docs/specs/0084-concierge-weather-and-rates.md)) по канону `ports/file_storage.py`: `ExchangeRatesPort` (async `official_rates(on) -> OfficialRates`, `check`), курс `OfficialRate` — тенге за `units` единиц, как опубликовано; на день без курса — последний из `lookback_dates` (3 дня назад); нет — `ExchangeRatesUnavailableError`; `set_exchange_rates()`/`get_exchange_rates()`. Адаптеры — `integrations/exchange_rates/` (Национальный банк РК, Fake); пользуется блок хода гостя (PR 2 spec 0084) | #951 |

## Канонические паттерны (P-12: копируй, не изобретай)

**Логировать:**

```python
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)
logger.info("guest_checked_in", guest_id=guest_id)   # event — snake_case, контекст — kwargs
```

Каждая запись — JSON с обязательными полями `timestamp`, `level`, `tenant_id`,
`correlation_id`, `trace_id`, `module`, `event`. Correlation id привязывается
middleware автоматически; `tenant_id` заполнит Task 0009, `trace_id` — OpenTelemetry.
`print()` и `logging.getLogger()` в коде платформы не используются.

`configure_logging()` глушит логгер `httpx` до WARNING: на INFO он пишет полный
URL исходящего запроса, а у Telegram Bot API токен бота — часть пути, то есть
секрет утёк бы в логи (§11). Канонический след исходящих вызовов — структурные
события адаптеров, не сырой URL httpx (issue #63).

Тот же запрет для путей со секретом — `redact_secrets_in_path(path)`: маскирует
секретные сегменты, оставляя маршрут читаемым. Входящие — `/w/{slug}/b/***`
(токен bind-ссылки гостя, spec 0033 §6: пропуск в чат до выезда, многоразовый),
`/staff/invite/***` (ссылка-приглашение сотрудника, spec 0033 §3.4: 72 часа
и заводит учётку с ролью) и `/staff/reset/***` (ссылка нового пароля,
spec 0044 §4); исходящий — `/bot***/` (токен Telegram-бота в адресе Bot API,
#433). Зовут в точках, где путь покидает процесс: access-log `http_request`
(`middleware.py`), каждое строковое поле JSON-лога (#485) и `before_send` Sentry — там маска проходит по КАЖДОЙ строке
события, а не по списку полей: путь со секретом приезжает URL запроса,
`query_string`, заголовком `referer`, именем транзакции (до роутинга — из
сырого URL), текстом исключения и строками логов в хлебных крошках
(`HTTPStatusError` httpx несёт полный адрес Bot API), и список полей каждый раз
оказывался неполным (ревью PR #155, #433). С #972 `referer` и `query_string` до маски
не доезжают вовсе: от заголовков остаётся белый список, строка запроса стирается. Тело запроса Sentry не получает
вовсе (`http_bodies=[]` и `max_request_body_size="never"`: там сырой текст гостя до маскирования
карт), локальные переменные фреймов — тоже (`stack_frame_variables=False` в `DATA_COLLECTION` —
в них лежит сырой `scope` с путём). Обе опции глобальные: события обоих
процессов, включая ERROR-логи воркера, — без тела и значений переменных,
причину падения дают трейсбек и структурные логи. Сама маска — страховка:
отправители Bot API не кладут адрес в исключение вовсе (`telegram_api.py`, #485).
**Правило.** Появился новый секрет в пути — строка в `_SECRET_PATH_PATTERNS`
и тест рядом (в `tests/test_logging.py`: параметр в `test_redact_secrets_in_path`
+ проверка access-log для входящего пути + опора на НАСТОЯЩИЙ построитель
ссылки, чтобы переименование маршрута ломало тест, а не тишину в логах)
(ревью PR #155, PR F серии 0033).

**Ожидаемая ошибка:**

```python
from hospitality.shared.errors import AppError

raise AppError(
    code="ERR-REQUESTS-001",          # код обязан иметь статью в docs/runbooks/errors.md
    message=f"Request category {category_id} does not exist",  # виден клиенту — без внутренностей
    status_code=404,
)
```

Язык `message` — по умолчанию английский, разработчику; на языке экрана — только у кода,
чей `message` страница показывает человеку как есть. Правило и примеры — докстринг
`errors.py` (#47).

Ответ API при любой ошибке — один конверт (P-7):
`{"error": {"code": ..., "message": ..., "correlation_id": ...}}`.
Необработанные исключения наружу уходят как `ERR-PLATFORM-001` без деталей;
ошибки валидации — `ERR-PLATFORM-002` с `details` (не больше 20 нарушений, только
`loc`/`msg`/`type`, имена полей усечены — #968); тело больше предела — `ERR-PLATFORM-011`
(`body_limit.py`); `AppError(details=[...])` —
нарушения по частям запроса для показа у полей (строки списка приглашений,
spec 0072 §4), в лог не пишутся; 404/405 и прочие
`HTTPException` фреймворка — `ERR-PLATFORM-003`. `X-Correlation-ID` есть
в каждом ответе, включая 500. Одно исключение из конверта: браузер, открывший страницу
(`GET` с `text/html` в `Accept`) под префиксом из `register_error_handlers(html_pages=…)`,
на 500 получает HTML этого префикса — гостевые адреса `/g/`, `/w/` (#991); статус и лог те же.

**Работа с БД (§6, §9):**

```python
from hospitality.shared.db import session_scope

async with session_scope() as session:
    session.add(tenant)          # commit при выходе, rollback при исключении
```

`session_scope()` — единственный способ получить сессию; ручной engine/commit
запрещён: контекст тенанта (Task 0009, `tenancy.py`) ставится здесь через
`SET LOCAL` — обход паттерна станет дырой в изоляции. Движок создаётся с
`hide_parameters=True`: значения параметров SQL (текст гостя) в текст
исключения, а оттуда в лог, Sentry и `outbox_events.last_error`, не попадают
(#346). Модели наследуют `Base`;
колонки времени — только тип `UTCDateTime` (наивный datetime падает на
записи), «сейчас» — `utc_now()`. Схема БД меняется только миграциями:
`alembic revision --rev-id NNNN -m "slug" --autogenerate`, применение —
`make migrate`; CI проверяет применимость на чистый Postgres, обратимость
и отсутствие дрейфа моделей от миграций (`alembic check`).

**Публиковать доменное событие (Task 0010, P-6, ADR-005):**

```python
from hospitality.shared.events import publish

with tenant_context(tenant_id):
    async with session_scope() as session:
        session.add(service_request)              # бизнес-запись
        await publish(session, RequestCreated(...))  # та же транзакция
```

Событие — наследник `DomainEvent` с `event_name` (канон `<сущность>.<факт>`).
Публикация требует активный `tenant_context`; событие коммитится атомарно
с бизнес-записью (откат транзакции откатывает и его) и уходит в таблицу
`outbox_events`. Отдельный процесс `hospitality.worker` читает outbox и
вызывает подписчиков — доставка **at-least-once**, каждый подписчик обязан
быть идемпотентным (P-8). Подписка — `subscribe(EventType, handler)`,
регистрируется composition root'ом воркера (`hospitality/worker.py`), не
самими модулями. Канонический пример события и идемпотентного подписчика —
`hospitality/platform/events.py`. Настройки цикла воркера (период опроса,
размер пачки, предел попыток доставки) — `worker_poll_interval_seconds`,
`worker_batch_size`, `worker_max_delivery_attempts` в `Settings`.

**Backoff outbox (ADR-009):** неудачная доставка откладывает следующую попытку
того же события на `next_attempt_at` — экспоненциально,
`worker_retry_backoff_base_seconds` → `..._max_seconds`; диспетчер не берёт
строку в работу раньше этого момента.

**Сеть вне транзакции (ADR-016, issue #134):** доставка идёт тремя шагами —
короткая транзакция «взять пачку в работу», вызовы подписчиков БЕЗ единой
открытой транзакции, короткая транзакция «зафиксировать исход» на каждое
событие. Зависший Telegram больше не держит ни транзакцию, ни соединение, ни
блокировки на строках. Взятую строку от второго диспетчера держит аренда
`locked_until` (`worker_delivery_lease_seconds`, по умолчанию 300 сек), а не
`FOR UPDATE`: он остался, но только на время самой отметки о взятии. Падение
процесса между доставкой и фиксацией исхода даёт повторную доставку по
истечении аренды, а не потерю события (at-least-once, P-8) — попытка при этом
не сгорает. Исход ложится в строку, только пока в ней своя аренда (`WHERE
locked_until = <своя аренда>`, issue #260): пачка, шедшая дольше аренды, не
затрёт аренду диспетчера, взявшего строку после неё, и не похоронит событие,
которое он доставил; опоздавший исход отбрасывается с `event_outcome_lease_lost`
в логе. **Правило:** новый шаг доставки, которому нужна БД, открывает свою
короткую транзакцию — держать её вокруг сетевого вызова запрещено (тест-щит
`test_handler_runs_with_no_database_connection_held`).

**Полосы (issue #511):** `deliver_pending_events(only_events=…)` берёт только
события с этими именами, `skip_events=…` — все, кроме них. Воркер так отделяет
медленную полосу (`SLOW_LANE_EVENTS` в `worker.py`: подписчик держит дочерний
процесс песочницы секундами) от общего цикла — пачка доставляется по одному, и
медленное событие задержало бы эскалацию ЧП. Полоса — задача того же процесса,
по одному событию за раз; outbox, повторы и dead-letter у полос общие.
**Правило:** подписчик, которому законно нужны секунды (дочерний процесс, большой
файл), — его событие в `SLOW_LANE_EVENTS`; все подписчики такого события
доставляются медленной полосой. Тем же механизмом — срочная полоса
(`URGENT_LANE_EVENTS`, #416): эскалации, где гостю уже пообещали человека, не ждут
общий цикл, стоящий на переводе (у переводов свой потолок — spec 0055 §5).

**Dead-letter (ADR-015, issue #133):** исчерпав `worker_max_delivery_attempts`,
событие получает `dead_lettered_at` — терминальное состояние, по которому
диспетчер его больше не выбирает (выборка идёт по `dead_lettered_at IS NULL`, а
не по `attempts < max_attempts`: предел живёт в конфиге, похороны — в строке).
О похороненных событиях воркер докладывает в канал команды алертом
ERR-EVENTS-002 (`outbox_alerts.alert_dead_letter_events`, раз в
`worker_dead_letter_alert_interval_seconds`, ровно один раз на **каждые**
похороны — `dead_letter_alerted_at`, который `_record_outcome` обнуляет при
повторных похоронах). Ручное восстановление сбрасывает три поля (`attempts`,
`next_attempt_at`, `dead_lettered_at`) — см. ERR-EVENTS-002 в
`docs/runbooks/errors.md`.

**Retention outbox (ADR-009 + ADR-015):** строки, завершившиеся больше
`outbox_retention_days` назад (по умолчанию 30) — доставленные
(`processed_at`) и похороненные (`dead_lettered_at`), одна политика на оба
исхода, — периодически удаляет `cleanup_terminal_events()`: вызывается из
`run_worker()` на старте процесса и дальше раз в
`worker_cleanup_interval_seconds` (по умолчанию час), отдельная джоба не
заводится (NG-8).

**Пульс воркера (issue #136):** цикл `hospitality.worker` раз в
`worker_heartbeat_interval_seconds` зовёт `record_worker_heartbeat()` — upsert
одной строки в нетенантную таблицу `worker_heartbeats`. Возраст этой отметки
`/metrics` отдаёт метрикой `worker_heartbeat_age_seconds`, а сравнивает её с
порогом и алертит ДРУГОЙ процесс — `tools/alerter.py` (ERR-OPS-003): о
собственной смерти воркер доложить не может по построению. Хранилище — БД, а не
Redis, осознанно: в Redis отметка теряется при рестарте, и «пульса нет» стало бы
неотличимо от «воркер ни разу не стартовал» — ровно тот случай, ради которого
алерт заводился (докстринг `heartbeat.py`). Вторая линия на тот же симптом —
порог глубины `outbox_pending_events` (ERR-OPS-004): она ловит живой цикл,
который очередь всё равно не разбирает. **Правило:** новый фоновый процесс со
своим циклом заводит свою строку пульса (ключ — имя), а не флаг рядом.

**Rate-limit / счётчик в Redis (issue #41, spec 0023, §6):**

```python
from hospitality.shared.ratelimit import consume_rate_limit

decision = await consume_rate_limit(
    scope="guest_chat_window",       # имя лимита — часть ключа, логов и метрик
    key=f"{tenant_id}:{chat_id}",    # чей лимит; tenant_id обязателен (P-4)
    limit=20,
    window_seconds=600,
)
if not decision.allowed:
    ...  # отказ без дорогой работы; ответить один раз — decision.first_rejection
```

Единственный канон rate-limit'а и работы с Redis в бизнес-коде (P-12).
Fixed-window: номер окна в ключе, смена окна сама обнуляет счёт; всплеск до
2N на границе окон — принятый компромисс (spec 0023). **Fail-open:** Redis
недоступен → `allowed=True, available=False` + WARNING
`rate_limit_backend_unavailable` — отказ в обслуживании хуже перерасхода,
потолок расхода держит бюджет LLM (ERR-AI-002). У Redis нет RLS — изоляция
тенантов держится дисциплиной ключей (`key` начинается с `tenant_id`).
Клиент — `create_redis_client()` (из настроек, на один вызов: пул redis-py
привязан к event loop'у создания, синглтон ломался бы в тестах — по loop'у на
тест); прямое создание клиентов в остальном бизнес-коде запрещено (диагностика
`health.py` — отдельный путь).
Первый потребитель — общий ход гостя (`channels/common/guest_turn.py`, две
ступени, ERR-CHANNEL-003); значения лимитов — `GUEST_CHAT_RATE_LIMIT_*` в
`Settings`.

**Наблюдаемость (Task 0018, §10.4, §10.7):**

Sentry и метрики подключены инфраструктурно — новому коду обычно НЕ нужно
звать их напрямую: необработанные исключения и ERROR-логи уходят в Sentry
сами (с тэгами `tenant_id`/`correlation_id` из contextvars structlog;
исключение событие несёт и при `logger.error(..., exc_info=True)`, и при
`logger.exception` — #411),
HTTP-запросы учитываются в RED-метриках `CorrelationIdMiddleware`, вызовы LLM —
внутри gateway. Новая метрика = объявление в `metrics.py` + функция записи
рядом с существующими (`record_http_request`, `record_llm_call`) + вызов из
инфраструктурной точки (не из бизнес-логики модулей). Метрика, число для
которой живёт за границей слоя (kernel не видит таблиц `ai/` и `modules/`,
R-5), считается её владельцем и подключается через
`register_scrape_refresher(name, fn)` в composition root — так устроен снимок
дневного расхода LLM (`set_llm_daily_budget`, issue #103) и отказов модели
(`set_llm_call_outcomes`, issue #374). `GET /metrics` без токена —
явное решение §11 (симметрично `/health`): PII и секретов в метриках нет;
запрос через прокси (`clientip.came_through_proxy`) получает 404 — spec 0018 §2, #1447.
Реестр метрик — на процесс (#53): приложение — один процесс uvicorn, а счётчик,
который растёт в воркере, виден на адресе воркера (`metrics_server.py`), не в
`/metrics` приложения.
Алерты по метрикам шлёт `hospitality.tools.alerter`, алерт о dead-letter —
воркер (оба через `alerting.py`, docs/runbooks/alerts.md); за самим алертером
следит внешняя проверка по его пульсу (`ALERT_HEARTBEAT_URL`, issue #229); OTel — заготовка,
полный трейсинг Phase 1.

### Порт интеграции (CANONICAL: `ports/file_storage.py`, spec 0047, ADR-007)

Внешняя система (диск, PMS, 1С, платёжка) подключается портом: `typing.Protocol`
с async-методами в `shared/ports/<домен>.py`, исключения порта рядом, функция
`set_<домен>()` для composition root (`app.py`, `worker.py`) и `get_<домен>()`
для ядра. Адаптеры — `integrations/<домен>/` (контракт 2 и 3 import-linter): Fake
обязателен и рождается в том же PR (ADR-007), выбор — настройкой окружения или
конфигом тенанта в `integrations/<домен>/__init__.py`. Один набор контрактных
тестов на все адаптеры — параметризацией фикстуры (`tests/test_file_storage_port.py`,
R-7). Health адаптера — метод порта, его зовёт `/health/ready`.

## Типовые сценарии изменения

- Новая настройка окружения → поле в `Settings` + строка в `.env.example`; если
  её читает процесс в контейнере (`app`, `worker`, алертер) — ещё и поимённо в
  `environment` обоих compose-файлов, иначе правка `.env` на сервере молча ничего
  не изменит: docker передаёт внутрь только перечисленное (класс #261/#263).
- Новый выключатель раздела `ENABLE_*` или флаг тенанта `*_enabled` подчиняется
  `STAGING_ALL_FEATURES` сам, по имени; исключение — строкой с причиной в
  `STAGING_ALL_FEATURES_EXCLUDED`. Новая модель раздела `LLM_MODEL_*` — строкой в
  `STAGING_SECTION_MODELS`, иначе `tests/test_staging_all_features.py` красный.
- Новая таблица → модель от `Base` в `models.py` своего модуля + импорт модуля
  в `alembic/env.py` + `alembic revision --rev-id NNNN --autogenerate` + тесты.
- Новый порт → копия канона «Порт интеграции» выше: порт здесь, адаптеры с
  Fake в `integrations/`, контрактные тесты, строка в композиции `app.py` и
  `worker.py`, README адаптеров (§8 правило 1).
- Новый код ошибки → константа рядом с местом использования + статья в
  `docs/runbooks/errors.md` в том же PR.
- Новое обязательное поле лога → процессор в `logging.py` + обновить §10.1-список здесь
  и тест обязательных полей.
- Новое доменное событие → класс `DomainEvent` в `events.py` своего модуля
  (копия канона `platform/events.py`) + подписчик там же, если нужен +
  регистрация пары в `hospitality/worker.py`.

## Известные отступления (зафиксировано, §12)

- `/openapi.json` описывает 422 дефолтной схемой FastAPI (`{"detail": [...]}`),
  фактический ответ — конверт `ERR-PLATFORM-002`. Потребителей спеки в Фазе 0 нет;
  выправить схему — при первом генерируемом по спеке клиенте.
- Автоматического маскирования PII в логах (§10.1) ещё нет; сейчас сырой ввод клиента
  в логи просто не пишется (см. `_handle_validation_error`). Полноценное маскирование —
  отдельной задачей (#13); основа уже есть — `pii.py` (spec 0031).
- `/metrics` без токена (явное решение §11, Task 0018); снаружи, через прокси, —
  404 (#1447). Токен — при выходе в прод. Нагрузку держат предел
  «БД — раз в 15 с» и пул у `/health/ready` (#487); описание API (`/docs`,
  `/redoc`, `/openapi.json`) вне dev не отдаётся (ADR-006 §7 п. 7).
- Заголовки Sentry-событий из ERROR-логов выглядят как сериализованный
  event-dict structlog (косметика ProcessorFormatter); у события с исключением
  группировка корректна — по exc_info (до #411 `exc_info=True` до записи stdlib
  не доходил). Причёсывать — только если начнёт мешать.

## Зависимости

Внешние: fastapi/starlette, pydantic, structlog, asyncpg, redis,
sqlalchemy (async), alembic, sentry-sdk, prometheus-client.
Внутренние: только внутри `shared` (`errors` → `middleware` → `metrics` →
`events`/`heartbeat`/`db`/`clientip`; `metrics_server` → `clientip`/`logging`; `health` → `db`/`config`; `outbox_alerts` → `events`/`alerting`/`db`; `alerting` →
`config`; `middleware` → `logging`; `db` → `config`; `config` ни от чего
не зависит — уровень логирования в `configure_logging` передаёт composition
root `app.py`).
