"""Типизированные настройки приложения (Task 0005, FOUNDATION P-7).

Единственный канонический способ прочитать конфигурацию окружения. Значения
читаются из переменных окружения / `.env` (см. `.env.example`); значения по
умолчанию совпадают с `.env.example`, чтобы `pytest`/`make check` работали без
дополнительной настройки, а `docker compose` (Task 0004) переопределял их
реальными значениями сети контейнеров.
"""

from __future__ import annotations

import base64
import binascii
from functools import lru_cache
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import Field, IPvAnyNetwork, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from hospitality.shared.staging_features import apply_staging_all_features


class Settings(BaseSettings):
    # Каждое числовое поле несёт границу на себе (#283, приём #273): 0 или
    # отрицательное, ломающее рантайм, роняет старт здесь, а не гостя потом.
    # Где ≤0 — задокументированный выключатель, границы нет, и это сказано у
    # поля. Разметку всех полей держит `tests/test_config_bounds.py`.
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    postgres_host: str = "localhost"
    postgres_port: int = Field(default=5432, ge=1, le=65535)
    postgres_user: str = "hospitality"
    postgres_password: str = "hospitality"  # noqa: S105 — локальный дефолт; staging задаёт свой
    postgres_db: str = "hospitality"

    redis_host: str = "localhost"
    redis_port: int = Field(default=6379, ge=1, le=65535)

    app_port: int = Field(default=8000, ge=1, le=65535)

    # Внешний адрес инсталляции (issue #65: постоянный вход через Cloudflare-туннель).
    # Уже был переменной деплоя — ей `ops/deploy/deploy.sh` регистрирует вебхук
    # Telegram; теперь её читает и приложение: из неё собирается АБСОЛЮТНАЯ ссылка
    # на политику конфиденциальности в тексте согласия (spec 0029 §2). Абсолютная,
    # потому что текст уходит в Telegram, где относительный путь бессмыслен.
    # Локальный дефолт совпадает с `alert_target_base_url` — тот же смысл «где
    # живёт это приложение».
    public_base_url: str = "http://localhost:8000"

    # Аутентификация HTTP API (Task 0013, FOUNDATION §11): статический сервисный
    # токен Phase 0 — один системный клиент, привязанный к одному тенанту по slug
    # (клиент не выбирает себе тенанта, §11). Значение по умолчанию — только для
    # локальной разработки и тестов; на staging токен обязан быть заменён
    # случайным (ops/deploy/.env.staging.example, docs/runbooks/secrets.md).
    service_token: str = "dev-service-token"  # noqa: S105 — локальный дефолт; staging без своего не встаёт (compose :?)
    service_token_tenant_slug: str = "demo-hotel"  # noqa: S105 — slug тенанта, не секрет

    # Воркер доменных событий (Task 0010, ADR-005): период опроса outbox при
    # пустой очереди, размер пачки и предел попыток доставки одного события
    # (исчерпание — ERR-EVENTS-002 в docs/runbooks/errors.md).
    # Опрос — `gt=0`: при нуле пустая очередь крутит запросы к БД без паузы.
    # Интервалы шагов цикла ниже (`worker_*_interval_seconds`, кроме пуша) —
    # `ge=0`: ноль законен, шаг идёт каждым кругом, а частоту кругов держит
    # эта граница.
    worker_poll_interval_seconds: float = Field(default=1.0, gt=0)
    worker_batch_size: int = Field(default=50, ge=1)
    worker_max_delivery_attempts: int = Field(default=10, ge=1)

    # Backoff между попытками доставки одного события (issue #18, ADR-009):
    # после неудачи следующая попытка не раньше, чем через
    # min(base * 2**(attempts-1), max) секунд.
    worker_retry_backoff_base_seconds: float = Field(default=2.0, gt=0)
    worker_retry_backoff_max_seconds: float = Field(default=300.0, gt=0)

    # Аренда строки outbox на время доставки (issue #134, ADR-016): сеть теперь
    # вне транзакции, и от второго диспетчера взятую строку держит эта отметка,
    # а не блокировка. Столько же ждёт возврата в очередь событие, чей воркер
    # умер посреди доставки, — поэтому не часы. Пачка, идущая дольше аренды,
    # даёт повторную доставку (P-8), а не потерю.
    worker_delivery_lease_seconds: float = Field(default=300.0, gt=0)

    # Retention терминальных строк outbox (issue #18, ADR-009; issue #133,
    # ADR-015; FOUNDATION §9): воркер периодически удаляет строки, доставленные
    # (processed_at) или похороненные (dead_lettered_at) больше
    # outbox_retention_days назад, проверяя раз в worker_cleanup_interval_seconds.
    outbox_retention_days: int = Field(default=30, ge=1)
    worker_cleanup_interval_seconds: float = Field(default=3600.0, ge=0)

    # Алерт о событиях, ушедших в dead-letter (issue #133, ADR-015): как часто
    # воркер докладывает в канал команды о похороненных событиях. Минута, а не
    # час очистки: непришедшее службе уведомление — сигнал минут, а не суток;
    # шум ограничивает не период, а пометка «о нём уже сказали».
    worker_dead_letter_alert_interval_seconds: float = Field(default=60.0, ge=0)

    # Пульс воркера (issue #136): как часто цикл обновляет отметку «я жив» в
    # таблице `worker_heartbeats`. Не «каждый круг»: при периоде опроса 1 с это
    # была бы запись в секунду ради сигнала, который читают раз в минуту.
    # 30 секунд — десятая часть порога устаревания ниже: пропуск одной-двух
    # записей (деплой, рестарт) в алерт не превращается.
    worker_heartbeat_interval_seconds: float = Field(default=30.0, ge=0)

    # Ретеншн гостевых текстов (issue #42, spec 0032, копия канона
    # OUTBOX_RETENTION_DAYS): воркер раз в worker_retention_interval_seconds
    # удаляет messages старше messages_retention_days, опустевшие давно не
    # обновлявшиеся conversations и обезличивает свободный текст заявок того же
    # возраста. 90 дней — обещание опубликованной политики конфиденциальности
    # (docs/legal/privacy-policy.md п. 7), поэтому срок один на инсталляцию,
    # а не конфиг тенанта.
    messages_retention_days: int = Field(default=90, ge=1)
    worker_retention_interval_seconds: float = Field(default=3600.0, ge=0)
    # Запись о согласии гостя (`consent_records`, spec 0032 §6) переживает его
    # данные: три года с даты согласия — общий срок исковой давности. Число —
    # обещание шаблона DPA (N.2 п. 4), поэтому в `.env.example` ручки нет:
    # меняется кодом вместе с текстом договора.
    consent_record_retention_days: int = Field(default=1095, ge=1)

    # Напоминания о невзятых заявках (issue #57, spec 0028): как часто воркер
    # ищет заявки, которые никто не взял дольше срока тенанта. Сам СРОК — конфиг
    # тенанта (`request_reminder_after_minutes`, P-11), здесь только частота
    # прогона: она — свойство инсталляции, как период очистки outbox. 5 минут
    # при типовом сроке 30 минут дают задержку сигнала не больше ~10%.
    worker_reminder_interval_seconds: float = Field(default=300.0, ge=0)

    # Утреннее сообщение со сводкой дня (issue #301, spec 0035 §8): как часто
    # воркер проверяет, не наступило ли у кого-то из отелей локальное время
    # рассылки. САМО ВРЕМЯ — конфиг тенанта (`daily_summary_local_time`, P-11),
    # здесь только частота проверки. 10 минут — точность попадания в 09:00,
    # которой для утренней сводки достаточно; планировщика не заводим (NG-8).
    worker_daily_summary_interval_seconds: float = Field(default=600.0, ge=0)

    # Автовыезд по сроку (issue #225, spec 0043): как часто воркер закрывает
    # Stay, у которых вышел запас после расчётного часа. Сам ЗАПАС — конфиг
    # тенанта (`stay_auto_checkout_grace_hours`, P-11), здесь только частота.
    # 10 минут против запаса в часы — комната освобождается практически вовремя.
    worker_stay_auto_checkout_interval_seconds: float = Field(default=600.0, ge=0)

    # Сверка проживаний со снимком Opera (spec 0058 §2.2): как часто воркер
    # применяет новый снимок у тенантов с `pms_source: opera_report`. Минута
    # против выгрузки раз в 5 минут — снимок применяется почти сразу; повтор
    # того же снимка — ноль действий.
    worker_pms_sync_interval_seconds: float = Field(default=60.0, ge=0)
    # Адаптер источника проживаний (spec 0058 §2.1): `fake` — память процесса
    # (ADR-007: dev, CI, тесты); `opera_report` — приём выгрузки Opera маршрутом
    # `/integrations/pms/...` и снимок в БД. Compose-файлы задают `opera_report`
    # сами: у app и worker значение обязано совпадать — снимок, принятый app,
    # воркер читает из БД, а память Fake у каждого процесса своя.
    pms_backend: Literal["fake", "opera_report"] = "fake"

    # Синхронизация отметок табеля (spec 0096 §3): как часто воркер забирает новые отметки
    # у отелей с `timesheet_enabled`. Пять минут — табель считается днями, а не секундами.
    worker_timesheet_sync_interval_seconds: float = Field(default=300.0, ge=0)
    # Адаптер источника отметок (spec 0096 §3): `fake` — память процесса (ADR-007),
    # `punch_file` — отметки файлом выгрузки программы подрядчика из кабинета, журнала нет.
    # `zk_pull` (#1480) добавит своё значение. У app и worker значение обязано совпадать.
    time_clock_backend: Literal["fake", "punch_file"] = "fake"

    # Почта отдела продаж (spec 0100 §3): как часто воркер читает общие ящики отделов
    # у отелей с разделом «Продажи». Пять минут — норма первого ответа меряется часами.
    worker_mailbox_sync_interval_seconds: float = Field(default=300.0, ge=0)
    # Адаптер ящика (spec 0100 §3, ADR-007): `fake` — ящики в памяти процесса, письма
    # клиентам не уходят (раздел пишет «Учебный режим»); `imap_smtp` — настоящий ящик отдела
    # по IMAP и SMTP, сервер и пароль — таблица адаптера (#1523). У app и worker значение
    # обязано совпадать: кабинет по нему пишет плашку.
    mailbox_backend: Literal["fake", "imap_smtp"] = "fake"
    # Ленты новостей города (spec 0100 §7, #1524): `fake` — ленты в памяти процесса (ADR-007),
    # `rss` — ленты RSS и Atom из интернета. Читать их будет воркер оценки новостей (#1524 п. 2):
    # до него значение никем не читается и в compose не передаётся.
    news_feed_backend: Literal["fake", "rss"] = "fake"

    # Платёжный провайдер (spec 0112 §2, ADR-037): `fake` — провайдер в памяти процесса со
    # страницей «Тестовая оплата» (деньги не списываются). На контуре `pilot` Fake не
    # собирается вовсе — онлайн-оплаты там нет, пока не придёт настоящий адаптер.
    payment_backend: Literal["fake"] = "fake"
    # Сверка платежей с провайдером (spec 0112 §4): как часто воркер спрашивает статус
    # платежей, ждущих уведомления дольше 10 минут.
    worker_payment_reconcile_interval_seconds: float = Field(default=300.0, ge=0)

    # Рассылка пуша на телефоны персонала (spec 0050 §6): как часто воркер
    # зовёт телефоны о новом в сигнале кабинета. 15 с — как опрос вкладки
    # (`signal.js`): телефон в кармане узнаёт о заявке не позже компьютера.
    worker_staff_push_interval_seconds: float = Field(default=15.0, gt=0)

    # AI Gateway (Task 0014, FOUNDATION §7.2): единственная дверь к LLM.
    # Одна модель без маршрутизации (Non-Goal Task 0014); ключ провайдера —
    # только из окружения (docs/runbooks/secrets.md), пустой ключ валиден для
    # тестов/CI — боевой AnthropicProvider при нём не создастся.
    # `llm_model` — модель гостевого диалога (Task 0015). Sonnet 5 — выбор для
    # пилота (§7.7, ADR-010: приоритет казахского). Живой прогон при фиксе #71
    # показал: на казахском Haiku 4.5 лезет в русский (на вопрос про цену отвечал
    # по-русски) и коряво переводит, тогда как Sonnet 5 держит чистый kk и честно
    # отказывается выдумывать цену. Haiku дешевле по тарифу (прайс-лист шлюза), но
    # на нашем промпте вызов выходит дешевле лишь на ~10%: токенов на тот же текст
    # у него почти вдвое больше (журнал 10.09.2026, issue #348). Вернуть его на
    # простые ходы можно в Фазе 1 через маршрутизацию моделей (не Phase 0,
    # Non-Goal Task 0014). Выбор фиксирует bake-off (python -m ...ai.evals.bakeoff).
    anthropic_api_key: str = ""
    # Ключ второго провайдера (ADR-020): провайдер выводится из `llm_model` по
    # прайс-листу шлюза. Пустой валиден, пока модель — не OpenAI; модель OpenAI
    # без ключа процесс не поднимет (fail-fast старта, `validate_configured_model`).
    openai_api_key: str = ""
    llm_model: str = "claude-sonnet-5"
    llm_timeout_seconds: float = Field(default=30.0, gt=0)
    # `ge=1` — не украшение (issue #273): при нуле цикл попыток в `complete()`
    # не выполняется ни разу, и вызов падает на `assert result is not None`, то
    # есть гость получает 500 вместо кода каталога (R-8). Граница стоит на
    # границе конфигурации, а не защитой в коде: процесс не поднимается с
    # бессмысленной настройкой — как и с моделью вне прайс-листа (issue #137).
    # Канон значения с границей — `LlmRequest.max_tokens` (`Field(gt=0)`).
    llm_max_attempts: int = Field(default=3, ge=1)
    # Пауза перед следующей попыткой после таймаута или временного отказа
    # провайдера (issue #46, ADR-017; #409 — `ai/gateway/retry.py`): база
    # экспоненты, как у доставки outbox (ADR-009, `worker_retry_backoff_base_seconds`).
    # Потолок паузы отдельной настройкой не заводится — им служит
    # `llm_timeout_seconds`: ждать дольше одной попытки на ходе гостя, который
    # ждёт ответа прямо сейчас, бессмысленно. Ноль законен — повтор без паузы.
    llm_retry_backoff_base_seconds: float = Field(default=1.0, ge=0)
    # Простейший бюджет Phase 0: один дневной лимит (USD, UTC-сутки) на КАЖДОГО
    # тенанта; превышение — отказ ERR-AI-002. Пер-тенантный бюджет — Phase 1.
    # Цена хода гостя (#343) — оценка по замеру `messages.count_tokens` 10.09,
    # пересчитанная по знакам на `concierge_v9`, без кэша #138. Вход: промпт
    # ≈2 900 токенов; описания инструментов ≈1 000 в режиме «только консультации»
    # (плюс его блок ≈330) и ≈2 300 с заявками; справочник до ≈1 950 (spec 0036
    # §4); история диалога — ≈300–600 в среднем, до 20 реплик. Выход ≈150. По
    # прайс-листу шлюза (Sonnet 5, $2/$10) это ≈$0,011–0,013 за ход с пустым
    # справочником и ≈$0,015 (консультации) / ≈$0,017 (заявки) с полным; ход с
    # вызовом инструмента платит ещё вызов гейта подтверждения.
    # Нагрузка пилота — ~50–100 диалогов в сутки по 4–8 ходов, 200–800 ходов: с
    # полным справочником $3–13,5 в сутки, и $10 пробивается примерно с 600
    # ходов (заявки) или 680 (консультации) — внутри диапазона, а не выше него.
    # Это осознанно: $10 остаётся (решение основателя 10.09 в #343; было $5 —
    # #125). Потолок, а не план траты: платится фактический расход, приближение
    # видно заранее (ERR-OPS-006 на ALERT_LLM_BUDGET_RATIO). Пересмотр — по
    # факту, не по оценке: ERR-OPS-006 или ERR-AI-002 на живом трафике, расход
    # первых дней и ещё раз через неделю после включения заявок — ход с ними
    # дороже. Фактическая цена хода — `avg(cost_usd)` из `llm_call_log`
    # (`purpose = 'guest'`, `status = 'ok'`). Ноль законен у бюджета каждого
    # назначения — стоп-кран: каждый вызов назначения получает ERR-AI-002 до
    # провайдера.
    llm_tenant_daily_budget_usd: float = Field(default=10.0, ge=0)
    # Назначение `mentor` — «Наставник» персонала (ADR-024, spec 0048): своя
    # модель и свой дневной бюджет тенанта, отдельно от гостевого. Пустая модель —
    # назначение выключено (ERR-AI-006): dev и CI поднимаются без ключа OpenAI.
    # Заданная модель обязана быть в прайс-листе чатов, уметь поток и иметь ключ
    # провайдера — иначе процесс не стартует (`validate_configured_model`).
    # $2 в день — потолок решения 27.10 (spec 0048 §8: ~$0,4 в день при 100
    # сотрудниках по 3 вопроса), а не план траты.
    llm_model_mentor: str = ""
    llm_mentor_daily_budget_usd: float = Field(default=2.0, ge=0)
    # Назначение `documents` — черновик реквизитов для АВР по фото гостя (spec 0049
    # Р-13): своя модель и свой дневной бюджет тенанта. Пустая модель — выключено,
    # поля фото заполняет бухгалтер; так dev, CI и пилот до правки политики (§8).
    # Заданная модель обязана быть в прайс-листе и у провайдера с картинками
    # (`IMAGE_PROVIDERS`) — иначе процесс не стартует. $1 в день — потолок: фото
    # стоит около цента, а 25 фото одного проживания — меньше $0,3.
    llm_model_documents: str = ""
    llm_documents_daily_budget_usd: float = Field(default=1.0, ge=0)
    # Назначение `showroom` — помощник 3D-витрины ведёт камеру по фразе посетителя
    # (spec 0069 §2.3): своя модель и свой дневной бюджет тенанта. Посетитель
    # анонимен, поэтому кошелёк отдельный — витрина не вправе съесть бюджет гостя.
    # Пустая модель — выключено: страница работает правилами и кнопками. Заданная
    # обязана быть в прайс-листе и иметь ключ провайдера — иначе процесс не стартует.
    # $1 в день — потолок (spec 0069 §2.3): при ≈ полценте за вызов это около двухсот
    # фраз моделью в сутки отеля, дальше — правила и кнопки, как при пустой модели.
    llm_model_showroom: str = ""
    llm_showroom_daily_budget_usd: float = Field(default=1.0, ge=0)
    # Назначение `ideas` — «Предложить идею» и интервью служб (spec 0071 §7): свой
    # кошелёк, чтобы интервью не съели бюджет гостя и «Наставника». Пустая модель —
    # раздел без модели (ERR-AI-006). Заданная обязана быть в прайс-листе и иметь
    # ключ провайдера — иначе процесс не стартует. $2 в день — потолок (§7): около
    # 20 идей или 4 интервью на Sonnet 5, дальше ERR-AI-002 до завтра.
    llm_model_ideas: str = ""
    llm_ideas_daily_budget_usd: float = Field(default=2.0, ge=0)
    # Назначение `memos` — кнопка «Оформить» в черновике служебной записки (spec 0077
    # §7): свой кошелёк, как у идей. Пустая модель — кнопки нет. Заданная обязана быть
    # в прайс-листе и иметь ключ провайдера — иначе процесс не стартует. $1 в день —
    # потолок (§7): около 70 оформлений на Sonnet 5, дальше ERR-AI-002 до завтра.
    llm_model_memos: str = ""
    llm_memos_daily_budget_usd: float = Field(default=1.0, ge=0)
    # Назначение `staff_help` — помощник в кабинете персонала (spec 0094 §5): свой
    # кошелёк, как у записок. Пустая модель — кнопки нет. Заданная обязана быть в
    # прайс-листе и иметь ключ провайдера — иначе процесс не стартует; на staging и
    # копии — `claude-haiku-5-5`. $3 в день на отель — потолок слова основателя 09.12:
    # больше 2 тыс. вопросов при ≈ $0,0005–0,0013 за вопрос, дальше ERR-AI-002 до завтра.
    llm_model_staff_help: str = ""
    llm_staff_help_daily_budget_usd: float = Field(default=3.0, ge=0)
    # Модель эмбеддингов (поиск статьи кодекса по смыслу, ADR-024 §3). Ключ
    # группы эмбеддингов прайс-листа; размерность 1536 зашита в схему
    # (`vector(1536)`), смена модели — миграция плюс пересчёт статей.
    llm_embedding_model: str = "text-embedding-3-small"

    # Режим «только консультации»: включён ли AI-инструмент создания заявки
    # (`ai/tools/create_service_request.py`). False — инструмент НЕ попадает в
    # запрос к модели вовсе (`tools.registry.build_tool_specs`), и вместо
    # раздела «Service requests» промпта модель получает блок-запрет
    # (`system_prompt_blocks.consultation_only_block`): модель не знает об инструменте
    # и не обещает гостю действий, которых не совершит. Умолчание — выключено:
    # обратно включается одной строкой `ENABLE_SERVICE_REQUESTS=true` в
    # окружении, код инструмента и канал Telegram при этом не трогаются.
    # Читает и воркер: с ним очередь открыта поверх набора разделов отеля
    # (spec 0087), и пуш зовёт по тому же правилу, что вкладка.
    enable_service_requests: bool = False

    # Демо «Передача смены» к собранию в отеле 19.10 (issue #450): касса к сдаче
    # смены одним кликом в кабинете на выдуманных данных — без БД, без модели и
    # без интеграций. False — страницы нет (404), карточки на главной нет.
    # Включается только на staging одной строкой `ENABLE_DEMO_HANDOVER=true`.
    enable_demo_handover: bool = False

    # Касса передачи смены — только ручной бланк (issue #469): та же страница
    # без примера и без листа передачи, суммы вписывает сотрудник и печатает;
    # без БД, модели и интеграций. Для гостевой копии. Включённое демо
    # (выше) главнее: на staging остаётся демо целиком.
    enable_handover_manual: bool = False

    # Демо «Забытые вещи» к показу руководству 05.11 (issue #604): находки с
    # картинкой, номером и датой выезда, поиск и «Найдена вещь» в кабинете на
    # выдуманных данных — без БД, без загрузки файлов и без модели. False —
    # страницы нет (404), пункта меню нет. Только staging: на гостевую копию не
    # включается.
    enable_demo_lost_found: bool = False

    # «Сообщить о проблеме» в подвале кабинета (spec 0097, #1055): поле без ИИ, строка в
    # таблице без имени автора. Новые данные работников — на копии отеля только после
    # подписанного допсоглашения (pilot-copy.md). False — ссылки нет, форма — 404.
    enable_staff_problem_report: bool = False

    # Лента календаря «Продаж» по личной ссылке сотрудника (spec 0100 §9, #1526): сроки
    # запросов без имён, названий и сумм — её читают серверы календаря за границей. False —
    # кнопки «Подписаться на календарь» нет, лента и её действия — 404. Гостевая копия — по
    # слову основателя после включения «Продаж» (docs/runbooks/pilot-copy.md). Читает только app.
    enable_sales_calendar: bool = False

    # Пункты меню-ссылки к показу руководству 05.11 (issue #628): отдельный
    # «Наставник» (hr.necturn.com) и кодекс отеля (standart.necturn.com) в новой
    # вкладке, пока модуль #492 выключен. Пусто — пункта нет. Только `https://`:
    # адрес попадает в `href` меню, и `javascript:` там — скрипт в кабинете.
    demo_mentor_url: str = ""
    demo_codex_url: str = ""
    # 3D-витрина отеля для групповых продаж (issue #792) — тем же пунктом-ссылкой,
    # только менеджеру. Сама модель — вне репозитория: в ней планировка отеля.
    demo_3d_url: str = ""

    @field_validator("demo_mentor_url", "demo_codex_url", "demo_3d_url", mode="after")
    @classmethod
    def _require_https_link(cls, value: str) -> str:
        value = value.strip()
        if value and not (value.startswith("https://") and urlsplit(value).hostname):
            raise ValueError("menu link must be an https:// URL")
        return value

    # Доска «Выезды и уборка» (spec 0046 §5, issue #476): False — раздела нет
    # (404, в меню пункта нет), «Выселить» только выселяет. Служба «Уборка» у
    # сотрудников доску сама не включает: на гостевой копии — только после
    # согласования с отелем (docs/runbooks/pilot-copy.md).
    enable_turnover_board: bool = False

    # Доска «Номера» (spec 0061 §7, issue #666): все номера отеля по этажам на живых
    # проживаниях и путях после выезда. Работает только вместе с доской выездов
    # (`ENABLE_TURNOVER_BOARD`): её кнопки ведут туда. False — раздела нет (404, в
    # меню пункта нет). Гостевая копия — не раньше доски выездов и по слову
    # основателя (docs/runbooks/pilot-copy.md).
    enable_room_board: bool = False

    # Этажи хаускипинга (spec 0053 §7, issue #478): False — раздела «Этажи» нет
    # (404, в меню пункта нет), сигнал и пуш зовут как без этажей. Читают и app
    # (страница, вкладка), и worker (рассылка пуша). «Кто на каком этаже» — новые
    # данные работников: гостевая копия — после согласования с отелем
    # (docs/runbooks/pilot-copy.md).
    enable_housekeeping_floors: bool = False

    # Страница «Статистика» — итоги по сотруднику для старшего и менеджера (spec 0065
    # §2.4, issue #704): False — пункта меню нет, страница 404. Поимённые данные о
    # работе сотрудника: гостевая копия — после уведомления сотрудников (spec 0048 §9)
    # и по подписанному допсоглашению (docs/runbooks/pilot-copy.md). Читает только app.
    enable_staff_stats: bool = False

    # Лист «Отчёт» — неделя или месяц одним листом для менеджера (spec 0083 §2.5,
    # issue #950): False — пункта меню нет, страница 404. Черновик analytics v1:
    # гостевая копия — по слову основателя (docs/runbooks/pilot-copy.md). Читает только app.
    enable_manager_report: bool = False
    # Учёт подписки отеля (issue #1195, spec 0097 §2.6): ведомость за месяц командой
    # оператора `tools/billing`. Выключено — каждая команда отказывает и ничего не пишет;
    # staging — через STAGING_ALL_FEATURES. Читает только команда в app.
    enable_billing_ledger: bool = False
    # Панель оператора платформы `/operator/…` (issue #1194, spec 0097 §7): вход оператора
    # и список отелей. False — все `/operator/…` отвечают 404. Копия отеля — выключено;
    # staging — через STAGING_ALL_FEATURES. Читает только app.
    enable_operator_panel: bool = False

    # Онлайн-оплата заказа в номер ссылкой провайдера (spec 0112, issue #1193): False —
    # кнопки «Оплатить онлайн» нет, маршруты оплаты и вебхук провайдера 404. Staging —
    # через STAGING_ALL_FEATURES (там — Fake); гостевая копия — после настоящего адаптера,
    # правовой позиции (ADR-037) и слова основателя. Читают app и worker.
    enable_online_payments: bool = False

    # Раздел «Диалоги» — переписка гостя с ботом для ресепшена и менеджера (spec 0067
    # §2.6, issue #767): False — пункта меню и ссылки «Открыть диалог» нет, страницы 404.
    # Гостевая копия — по подписанному допсоглашению: на этапе «Консультации» договор не передаёт
    # сообщения гостей персоналу (docs/runbooks/pilot-copy.md). Читает только app.
    enable_staff_conversations: bool = False

    # «Гости спрашивали, а ответа не было» — пересказ вопроса гостя без факта в справочнике
    # (spec 0036 §6–§7, issue #1161): False — строка `unanswered_questions` не пишется, блока
    # на «Справочнике отеля» и строки листа «Отчёт» нет; сигнал модели остаётся. Гостевая
    # копия — по подписанному допсоглашению, как «Диалоги» (docs/runbooks/pilot-copy.md).
    # Читает только app.
    enable_unanswered_questions: bool = False

    # Приём реквизитов для АВР от гостя (spec 0049 Р-7): где лежат документы
    # гостя — свойство контура и его хостинга, не отеля. False — скрепки и
    # маршрутов формы нет (PR 4 серии), пункта «Документы для АВР» в меню нет;
    # сама страница по ссылке открывает прошлые запросы до их срока. Отель
    # включает функцию данными — службой «Бухгалтерия» (`accounting`).
    enable_guest_documents: bool = False

    # Черновик АВР по кнопке бухгалтера (spec 0086 Р-9): False — на странице «Документы
    # для АВР» нет «Сформировать АВР» и списка актов, маршруты актов 404. Гостевая
    # копия — по слову основателя после переезда в РК (docs/runbooks/pilot-copy.md).
    # Читает только app.
    enable_work_completion_acts: bool = False
    # Фото гостя к заявке в веб-чате (spec 0081 §4): кнопка с камерой и маршруты
    # `…/photos` — только вместе с `enable_service_requests` (без заявок фото
    # некуда). False — кнопки нет, маршруты 404 ERR-WEB-006. Гостевая копия — по
    # слову основателя после допсоглашения (docs/runbooks/pilot-copy.md). Читает только app.
    enable_guest_request_photos: bool = False

    # Погода и официальный курс в ходе гостя (spec 0084 §4): False — блока
    # `# Weather and exchange rates` нет, источники не спрашиваются. Город — поле
    # `concierge_city` конфига тенанта. Гостевая копия — по слову основателя
    # (docs/runbooks/pilot-copy.md). Читает только app.
    enable_concierge_city: bool = False

    # «Отель и рынок» обзора «Продаж» и «Загрузить отчёт о рынке» (spec 0100 §8, #1525):
    # False — блока и формы нет, загрузка 404 ERR-SALES-001. Не в первой версии раздела
    # (spec 0109 §2): гостевая копия — по слову основателя; staging — через
    # STAGING_ALL_FEATURES. Читает только app.
    enable_sales_market_report: bool = False

    # Staging показывает всё из `main` одной строкой `.env` (#940): все `enable_*`
    # и модели разделов — правило и исключения в `shared/staging_features.py`.
    # Только `.env` staging; на гостевой копии отеля строки нет никогда.
    staging_all_features: bool = False

    @model_validator(mode="after")
    def _apply_staging_all_features(self) -> Settings:
        apply_staging_all_features(self)
        return self

    # Хранилище файлов (spec 0047, ADR-022): фото блюд и товаров, файлы гостя,
    # фото к заявке. `fake` — память процесса (ADR-007: dev, CI, тесты);
    # `local` — каталог `file_storage_root`, в compose — именованный том
    # `files_data`. Compose-файлы задают `local` явно: Fake при двух воркерах
    # uvicorn делил бы файлы между процессами и терял их на рестарте.
    file_storage_backend: Literal["local", "fake"] = "fake"
    file_storage_root: str = "/var/lib/hospitality/files"
    # Антивирус для PDF и DOCX, которые узел файлов хранит как прислано (spec 0075).
    # `fake` — dev, CI, тесты (ADR-007): находит тестовый файл EICAR; `clamav` —
    # демон clamd по адресу ниже. Compose контуров задаёт `clamav`: контур, где
    # включат документы гостя, без антивируса файл не примет (ERR-FILES-008), а не
    # примет непроверенным. Staging на выдуманных данных — `fake` в своём `.env`.
    virus_scan_backend: Literal["fake", "clamav"] = "fake"
    clamav_host: str = "clamav"
    clamav_port: int = Field(default=3310, ge=1, le=65535)
    # Речь «Наставника» (ADR-035, spec 0110 §5). `fake` — dev, CI, staging (ADR-007);
    # `local_http` — сервис речи `ops/speech/` по адресу ниже: контейнер `speech` в сети
    # compose сервера отеля, только с профилем `speech`. Ключей нет: наружу он не открыт.
    # Ответ до минуты процессор распознаёт десятки секунд, а ответ кабинету Cloudflare
    # обрывает через 100 с — отсюда таймаут вызова.
    speech_backend: Literal["fake", "local_http"] = "fake"
    speech_service_url: str = "http://speech:8000"
    speech_timeout_seconds: float = Field(default=90.0, gt=0)
    # Ключ AES-256-GCM файлов на томе (FOUNDATION §11: документы и реквизиты
    # шифруются приложением): 32 байта в base64 — `openssl rand -base64 32`.
    # Пусто — приём и выдача файлов отвечают ERR-FILES-005, остальное работает.
    # Секрет: docs/runbooks/secrets.md; потеря ключа = потеря файлов.
    # Формат проверяет preflight, а не валидатор поля: ValidationError pydantic
    # печатает `input_value`, то есть секрет, в лог контейнера.
    file_encryption_key: str = ""

    # Уведомления персоналу на телефон — веб-пуш кабинета (spec 0050, issue #477).
    # `fake` — память процесса (ADR-007: pytest, uvicorn с хоста); `vapid` —
    # настоящие службы пуша, compose задаёт его явно. При `vapid` без ключа
    # пуша нет совсем: кнопки на телефоне нет, рассылка молчит.
    staff_push_backend: Literal["vapid", "fake"] = "fake"
    # Приватный ключ VAPID — 32 байта в base64url (`python -m
    # hospitality.tools.generate_vapid_key`). Секрет: docs/runbooks/secrets.md;
    # смена ключа обрывает все подписки, телефоны переподписываются сами при
    # открытии кабинета. Формат проверяет preflight — по той же причине, что
    # у `file_encryption_key`: ValidationError печатает значение.
    staff_push_vapid_private_key: str = ""
    # Контакт отправителя для служб пуша (RFC 8292 `sub`): mailto: или https:.
    staff_push_vapid_subject: str = "mailto:support@necturn.com"

    # Погода и официальный курс для консьержа (spec 0084 Р-2, Р-4). `fake` — dev, CI,
    # тесты (ADR-007); `met_norway` и `nbk` — открытые источники без ключа. User-Agent
    # обязателен по условиям MET Norway: имя приложения и контакт, иначе 403.
    weather_backend: Literal["fake", "met_norway"] = "fake"
    weather_user_agent: str = "necturn-hospitality/1.0 necturn.com support@necturn.com"
    exchange_rates_backend: Literal["fake", "nbk"] = "fake"

    # Rate-limit гостевого чата (issue #41, spec 0023, §6): защита общего
    # LLM-бюджета тенанта (ERR-AI-002) от одного болтливого/злонамеренного чата.
    # Две ступени на chat_id: всплеск (N сообщений за окно) и дневной потолок
    # (UTC-сутки, окно не настраивается). Значение ≤0 отключает ступень.
    # Счётчики — Redis (shared/ratelimit.py, fail-open при его недоступности);
    # пер-тенантные значения — конфиг тенанта, Phase 1 (P-11).
    # Так у всех лимитов ниже: у числа попыток границы нет — ≤0 выключатель;
    # у окна `ge=1` — ноль делил бы время на ноль в ключе счётчика.
    guest_chat_rate_limit_messages: int = 20
    guest_chat_rate_limit_window_seconds: int = Field(default=600, ge=1)
    guest_chat_rate_limit_messages_per_day: int = 200
    # Денежная ступень (issue #404, spec 0023 §5): доля дневного бюджета LLM
    # тенанта, которую один чат вправе потратить за UTC-сутки. Число сообщений
    # деньги не ограничивает — цена сообщения растёт с длиной текста и истории.
    # 0,1 — $1 из $10: обнулить отель смогут только 10+ чатов. ≤0 — ступень
    # выключена, поэтому границы нет.
    guest_chat_daily_budget_share: float = 0.1

    # Сессии кабинета персонала (spec 0033 §3.3, ADR-008 §1). Idle-срок
    # продлевается активностью (по last_used_at), absolute — жёсткий предел от
    # создания (expires_at). Долгие сроки осознанны: сессии живут на личных
    # телефонах персонала, частый re-login убьёт удобство (критерий приёмки
    # кабинета), а отзыв решается деактивацией пользователя, не TTL.
    staff_session_idle_ttl_days: int = Field(default=30, ge=1)
    staff_session_absolute_ttl_days: int = Field(default=180, ge=1)
    # Сессия без «Запомнить меня» (spec 0073): после стольких минут без действий
    # человека она запирается — общий компьютер стойки не работает под чужим
    # именем, а сигнал звенит дальше. 15 — как у OPERA Cloud. Рычаг отката —
    # большое число в env.
    staff_session_short_idle_minutes: int = Field(default=15, ge=1)
    # Сколько запертая живёт после запирания (#969): компьютер стойки звенит
    # ночь, а cookie, унесённая с него, не читает очередь 180 дней. Истекла —
    # сигнал один раз звучит отказом и показывает плашку «Вы вышли из кабинета».
    staff_session_locked_ttl_hours: int = Field(default=24, ge=1)

    # Срок жизни ссылки-приглашения сотрудника (spec 0033 §3.4): ссылку
    # менеджер передаёт сам (WhatsApp/лично), 72 часов хватает «переслал —
    # открыл вечером»; истёкший инвайт перевыпускается новой ссылкой.
    staff_invite_ttl_hours: int = Field(default=72, ge=1)
    # Лимит выпуска приглашений по (tenant, менеджер) — `platform/staff_invite_limit.py`
    # (#163): ссылок за сутки на всех трёх дверях выпуска. Просторный — день запуска
    # раздаёт приглашения сотням сотрудников; ловит скрипт угнанной сессии. ≤0 отключает.
    staff_invite_issue_rate_limit_attempts: int = 1000
    staff_invite_issue_rate_limit_window_seconds: int = Field(default=86400, ge=1)

    # Суперадмин (spec 0044): сессия на час — он заходит сделать дело, вход с
    # кодом из приложения, — и ссылка нового пароля на сутки: суперадмин
    # передаёт её сам, как приглашение, но доступ она даёт к готовой учётке.
    staff_superadmin_session_ttl_minutes: int = Field(default=60, ge=1)
    staff_password_reset_ttl_hours: int = Field(default=24, ge=1)

    # Rate-limit логина кабинета (spec 0033 §3.3, канон Redis-счётчика 0023):
    # три ключа на попытку — пара «отель + логин» (подбор пароля к одной
    # учётке, spec 0037 §3), IP по настоящим логинам (подбор к учёткам отеля
    # с одного адреса) и IP по всем отказам, выдуманные логины тоже (поток,
    # issue #486). Тратят бюджет только НЕУДАЧНЫЕ попытки (issue #207). За
    # учёткой один человек, за IP — весь отель, ушедший в интернет через один
    # адрес (NAT), поэтому IP-бюджеты просторные, а поток — вдесятеро: его
    # может нагнать гость из Wi-Fi отеля, не зная ни одного логина. Значение
    # ≤0 отключает свой ключ (страховочный люк, как у гостевых лимитов).
    staff_login_rate_limit_attempts: int = 10
    staff_login_ip_rate_limit_attempts: int = 60
    staff_login_ip_flood_rate_limit_attempts: int = 600
    staff_login_rate_limit_window_seconds: int = Field(default=600, ge=1)

    # Лимит попыток ввода кода заселения в веб-чате (spec 0027 §3.3, ADR-008):
    # ключ — (tenant, room), а не клиент — перебор с многих клиентов не обходит
    # лимит. Значение ≤0 отключает (страховочный люк, как ступени выше).
    guest_code_verify_rate_limit_attempts: int = 10
    guest_code_verify_rate_limit_window_seconds: int = Field(default=600, ge=1)
    # Вторая ступень того же ввода — по IP (аудит 26.10 К-1, #483): ключ по
    # комнате не видит потока выдуманных комнат с одного адреса, а bcrypt
    # (~230 мс CPU) выполняется на каждую. Бюджет просторный, как у bind-ссылки
    # ниже: гости за NAT отеля делят адрес; тратится каждой попыткой, и
    # успешной тоже — bcrypt стоит одинаково. Окно — общее с ключом комнаты.
    guest_code_verify_ip_rate_limit_attempts: int = 60

    # Rate-limit'ы ссылки привязки — QR листка гостю (spec 0033 §6/§9, канон 0023).
    # Выпуск — по (tenant, stay): кнопки на карточке заселения; лимит ловит
    # залипший скрипт, а не человека. Привязка — по IP: у анонима с QR нет
    # ключа тенанта; лимит просторный — гости за NAT отеля делят один адрес.
    # Значение ≤0 отключает (страховочный люк, как у лимитов выше).
    guest_bind_link_issue_rate_limit_attempts: int = 30
    guest_bind_link_issue_rate_limit_window_seconds: int = Field(default=600, ge=1)
    guest_bind_link_consume_rate_limit_attempts: int = 60
    guest_bind_link_consume_rate_limit_window_seconds: int = Field(default=600, ge=1)
    # Ввод номера комнаты по ссылке заезда (spec 0101 §4, #1552) — ключ по самой ссылке,
    # тратится каждой попыткой: «заселения ещё не видно» замок ссылки не считает. Ступень
    # по IP — общая с привязкой выше. Значение ≤0 отключает.
    guest_arrival_link_rate_limit_attempts: int = 20
    guest_arrival_link_rate_limit_window_seconds: int = Field(default=600, ge=1)

    # Канал Telegram (Task 0016, §8.4). `telegram_webhook_secret` — секрет вебхука:
    # Telegram шлёт его в заголовке `X-Telegram-Bot-Api-Secret-Token` на каждом
    # запросе (задаётся при setWebhook); пустой = вебхук закрыт и отвергает всё
    # (fail-closed, §11). `telegram_bot_token` — токен бота для отправки ответов
    # (пустой валиден для тестов: они подставляют фейк-отправитель). `telegram_
    # tenant_slug` — маппинг чата на тенанта Phase 0 (один бот = демо-тенант, как
    # `service_token_tenant_slug`). `telegram_api_base_url` — база Bot API
    # (в тестах отправитель фейковый; переопределяется только для локального стенда).
    telegram_webhook_secret: str = ""
    telegram_bot_token: str = ""
    telegram_tenant_slug: str = "demo-hotel"
    telegram_api_base_url: str = "https://api.telegram.org"
    # Staff-чат службы (Task 0017, сквозная сборка). `chat.id` Telegram-чата, куда
    # подписчик события `request.created` шлёт уведомления о новых заявках и где
    # персонал закрывает их командами `/start|/done|/cancel <#N>` (ADR-013). Входящий
    # чат с этим id канал трактует как команды персонала, а не как реплики гостя
    # оркестратору. Пусто = уведомления службе выключены (для staging скелета чат
    # обязателен). Строка, а не int: chat.id групп бывает отрицательным, а сравнение
    # с chat_id гостя — строковое (как `Conversation.external_id`). Кабинет
    # персонала и RBAC — Phase 1 (§17.7, ADR-011).
    telegram_staff_chat_id: str = ""

    # Канал WhatsApp по Cloud API Meta (spec 0102, ADR-031). False — вебхук 404, push
    # гостю в WhatsApp не регистрируется. Секреты — docs/runbooks/secrets.md:
    # `whatsapp_app_secret` (подпись вебхука), `whatsapp_verify_token` (подтверждение
    # адреса), `whatsapp_access_token` (отправка), `whatsapp_chat_key` (ключ HMAC
    # псевдонима номера гостя — его смена отвязывает всех гостей WhatsApp). Пустой секрет
    # закрывает вебхук (§11). Гостевая копия — по слову основателя после шагов у Meta
    # (docs/runbooks/whatsapp.md). Читают app и worker.
    enable_whatsapp: bool = False
    whatsapp_app_secret: str = ""
    whatsapp_verify_token: str = ""
    whatsapp_access_token: str = ""
    whatsapp_chat_key: str = ""
    whatsapp_phone_number_id: str = ""
    whatsapp_tenant_slug: str = "demo-hotel"
    whatsapp_api_base_url: str = "https://graph.facebook.com"
    whatsapp_api_version: str = "v26.0"
    # Дневной потолок исходящих WhatsApp отеля за UTC-сутки (spec 0102 §4.6): сообщения Meta
    # платные, а отвечает канал и незнакомым номерам. Сверх — не уходят (ERR-WHATSAPP-007),
    # первый отказ суток — алерт воркера. 0 — потолок выключен. Читают app и worker.
    whatsapp_daily_outbound_limit: int = Field(default=500, ge=0)

    # Наблюдаемость (Task 0018, FOUNDATION §10.4, §10.12). Пустой SENTRY_DSN —
    # Sentry выключен (dev/CI работают без внешнего сервиса); DSN — не секрет
    # в строгом смысле, но живёт в .env как весь конфиг окружения.
    # SENTRY_ENVIRONMENT — имя контура: разделяет события dev/staging/pilot
    # (копия отеля, #389) в одном проекте и служит префиксом текста алертов.
    sentry_dsn: str = ""
    sentry_environment: str = "dev"
    # Образ, на котором работает процесс (#411): compose staging и гостевой копии
    # пробрасывает сюда тот же APP_IMAGE, по которому поднимает контейнер.
    # Пусто — версия неизвестна (dev, CI). Версию из него — `app_release`.
    app_image: str = ""

    # Алертер (Task 0018, §10.8): watchdog-процесс `hospitality.tools.alerter`
    # опрашивает /health/ready и /metrics приложения и шлёт алерты в
    # Telegram-канал команды. Токен может совпадать с TELEGRAM_BOT_TOKEN
    # (тот же бот, другой чат). Оба пустые = алертер пассивен (WARNING в лог);
    # заполнен только один — ошибка конфигурации, немедленное падение.
    telegram_alert_bot_token: str = ""
    telegram_alert_chat_id: str = ""
    alert_target_base_url: str = "http://localhost:8000"
    alert_poll_interval_seconds: float = Field(default=60.0, gt=0)
    # Сколько опросов /health/ready подряд должны провалиться до алерта
    # ERR-OPS-001 (защита от одиночного сетевого чиха) и какой прирост 5xx за
    # один интервал считается всплеском ERR-OPS-002; cooldown ограничивает
    # частоту повторных алертов о всплесках. Порог всплеска 0 слал бы алерт
    # каждым опросом и без ошибок; cooldown 0 законен — повтор без паузы.
    alert_ready_failure_threshold: int = Field(default=2, ge=1)
    alert_error_spike_threshold: int = Field(default=5, ge=1)
    alert_cooldown_seconds: float = Field(default=900.0, ge=0)
    # Напоминание о незакрытом алерте состояния, пока нет ✅ (issue #1050, часть 3) —
    # только на контуре pilot (tools/alerter_repeat.py). Час — пропущенный днём алерт
    # всплывает в пределах часа, а ночь копит 6–7 напоминаний, не ленту. 0 — выключено.
    alert_state_repeat_seconds: float = Field(default=3600.0, ge=0)
    # Прирост отказов 429 у входа персонала за опрос, о котором алертер говорит
    # (ERR-OPS-016, issue #486); повтор — не чаще alert_cooldown_seconds. 1 —
    # на пилоте каждый такой отказ — сотрудник, который сейчас не может войти,
    # а у отеля один внешний адрес на персонал и гостевой Wi-Fi. 0 — линия выключена.
    alert_login_rate_limited_threshold: int = Field(default=1, ge=0)
    # Неверных логинов и паролей у входа персонала за скользящий час, о которых
    # алертер говорит (ERR-OPS-020, issue #967): подбор под лимитом попыток.
    # 30 — подбор одной учётки на пределе лимита (54 в час) виден через полчаса,
    # пароль по всем учёткам с адреса (до 59 за 10 минут) — через пять минут, а
    # опечатки смены за час до порога не доходят. 0 — линия выключена.
    alert_login_rejected_hourly_threshold: int = Field(default=30, ge=0)
    # Отказов хода ИИ сотруднику у тенанта за скользящие 10 минут, о которых алертер
    # говорит (ERR-OPS-021, issue #1050); неразобранная оценка — алерт с первой. 3 —
    # аудит процесса 11.11 §4: случайный сбой — один-два отказа, три за 10 минут —
    # смена, которая сидит без ответа. 0 — линия выключена.
    alert_mentor_turn_failures_threshold: int = Field(default=3, ge=0)
    # Две линии на один симптом «доставка событий встала» (issue #136).
    # Первая — возраст пульса воркера (`worker_heartbeat_age_seconds` в
    # /metrics): старше порога → ERR-OPS-003. 5 минут — десять пропущенных
    # пульсов: рестарт воркера на деплое (секунды) ложным алертом не станет,
    # а мёртвый процесс виден заметно раньше, чем гость успеет пожаловаться.
    # Вторая — глубина очереди (`outbox_pending_events`): выше порога →
    # ERR-OPS-004. Она ловит и то, чего пульс не видит: живой цикл, который
    # не справляется или ходит по кругу неудачных доставок. 100 событий —
    # заведомо выше рабочего фона отеля (очередь разбирается за секунды).
    alert_worker_heartbeat_max_age_seconds: float = Field(default=300.0, gt=0)
    alert_outbox_depth_threshold: int = Field(default=100, ge=1)
    # Доля дневного LLM-бюджета тенанта, на которой алертер предупреждает
    # (ERR-OPS-006, issue #103): расход из `llm_daily_spend_usd` делится на
    # `llm_daily_budget_usd` — обе метрики отдаёт /metrics. Времени на реакцию
    # после алерта — пятая часть бюджета, делённая на нынешнюю скорость расхода,
    # а не пятая часть суток: в день, когда потолок вообще пробивается, расход
    # идёт днём, и окно — пара часов (спрос $12 в сутки — около 2,7 ч при
    # дневном профиле трафика, разбор — #343), а выжигание одним чатом съедает его
    # за минуты — от него защищают лимиты гостевого чата (spec 0023), а не этот
    # порог. Значение ≤0 или ≥1 отключает линию (страховочный
    # люк, как у гостевых лимитов): на 1.0 предупреждать уже не о чем — бот
    # к этому моменту молчит. Поэтому границы нет.
    alert_llm_budget_ratio: float = 0.8
    # Сколько вызовов провайдера LLM подряд должны провалиться (ошибкой или
    # исчерпанными таймаутами) у одного тенанта, чтобы алертер сказал «модель
    # не отвечает» (ERR-OPS-009, issue #374). Серия, а не окно времени: на
    # пилоте ночью сообщение в час, и любое окно было бы для ночи глухим или для
    # дня шумным. 3 — одиночный сбой среди успехов алерта не даёт, а пустой
    # баланс виден на третьем госте без ответа. 0 отключает линию (страховочный
    # люк — пока транзитные 429/529 неотличимы от пустого баланса, #409).
    # Отдельной настройки у ERR-OPS-010 (бюджет исчерпан) нет: первый же отказ
    # по бюджету — уже молчащий бот, порог там ничего не отфильтровал бы.
    # Тот же порог у «Наставника» — ERR-OPS-018 (issue #911).
    alert_llm_failure_streak_threshold: int = Field(default=3, ge=0)
    # Свежесть бэкапа БД (issue #106). Каталог бэкапов ХОСТА, видимый алертеру
    # (в staging-стеке он смонтирован в контейнер только для чтения как
    # /backups); пусто — линия выключена, и это дефолт dev/CI, где каталога нет.
    # Порог 30 часов = суточный цикл cron (03:00 UTC, docs/runbooks/restore.md)
    # плюс 6 часов запаса: пропущенный ночной прогон виден тем же утром, а
    # медленный дамп или сдвиг расписания на час ложным алертом не станут.
    # Граница `gt=0` на самом поле (канон #137/#282): 0 или отрицательное
    # означало бы «любой бэкап устарел» — линия шумела бы непрерывно.
    alert_backup_dir: str = ""
    alert_backup_max_age_hours: float = Field(default=30.0, gt=0)
    # Копия бэкапа вне сервера (issue #1061, ERR-OPS-023): метку offsite-copy.stamp
    # в том же каталоге ставит забор с машины основателя (ops/backup/fetch.sh) после
    # проверки ключом. Старше порога или её нет — алерт. 0 — линия выключена: это
    # умолчание, потому что копию вне сервера сторожат только у копии отеля (48 —
    # строкой в её .env, docs/runbooks/pilot-copy.md), а staging — синтетика.
    alert_offsite_backup_max_age_hours: float = Field(default=0.0, ge=0)
    # Место на диске сервера (issue #414, ERR-OPS-012). Путь ВНУТРИ контейнера
    # на той файловой системе, которую сторожим; в staging-стеке — /backups:
    # каталог бэкапов хоста лежит на одной ФС с образами docker, логами и томами
    # Postgres обоих стеков. Пусто — линия выключена (dev, CI). Порог — доля
    # свободного места: 0.15 на диске 40 ГБ — около 6 ГБ, запас на несколько дней
    # деплоев, чтобы успеть почистить. Границы на поле: 0 не алертил бы никогда,
    # 1 — всегда.
    alert_disk_path: str = ""
    alert_disk_min_free_ratio: float = Field(default=0.15, gt=0, lt=1)
    # Зеркало дисков сервера (issue #1473, ERR-OPS-026): файл состояния массивов md
    # глазами контейнера — /proc/mdstat, его docker не маскирует, и он у хоста и
    # контейнера один. Пусто — линия выключена (dev, CI): тест не должен зависеть от
    # дисков машины, где идёт. Порогов нет — алерт, когда у массива выпал диск.
    alert_raid_mdstat_path: str = ""
    # Гости упираются в лимит у входа в чат (issue #415, ERR-OPS-014): сколько
    # отказов 429 у двери (ссылка с листка, ввод кода) за интервал опроса — уже
    # алерт. 1 — любой: исправная ссылка бюджет не тратит, и отказ у двери —
    # гость, не попавший в чат, или чужой подбор. Частоту держит общий
    # ALERT_COOLDOWN_SECONDS. 0 отключает линию (страховочный люк).
    alert_guest_door_threshold: int = Field(default=1, ge=0)
    # Запас сверх `messages_retention_days`, после которого самый старый текст
    # гостя — алерт ERR-OPS-017 (issue #410): ретеншн идёт раз в час, 48 часов
    # покрывают его период и простой воркера (тот громок сам — ERR-OPS-003).
    # Срок берётся из той же `messages_retention_days`, что у воркера: один
    # факт на инсталляцию, compose его ни одному процессу не пробрасывает.
    alert_guest_text_retention_grace_hours: float = Field(default=48.0, gt=0)
    # Пульс самого алертера наружу (issue #229): адрес проверки внешнего сервиса
    # (healthchecks.io), который алертер дёргает каждым кругом активного цикла.
    # Пульс перестал приходить — сервис сам пишет основателю: алертер упал, стоит
    # в пассивном режиме или умер весь сервер. Пусто — пульса нет (dev/CI).
    # Секрет: с адресом кто угодно держал бы проверку зелёной (secrets.md).
    alert_heartbeat_url: str = ""
    # Ссылка на runbook в каждом алерте (§10.8: алерт обязан вести к диагнозу).
    alert_runbook_url: str = (
        "https://github.com/dikatapulta/HospitalityAIPlatform/blob/main/docs/runbooks/alerts.md"
    )

    # Доверенные прокси (issue #207): список IP/CIDR через запятую, чьему
    # заголовку `CF-Connecting-IP` приложение верит как адресу клиента
    # (`shared/clientip.py`). Пусто (дефолт локальной разработки) — не верить
    # никому, адрес берётся из сокета. На staging сюда идёт подсеть
    # docker-сети: единственный сосед app по ней — cloudflared, наружу порт
    # не открыт. Типизация сетью, а не строкой: опечатка в CIDR обязана
    # падать на старте — иначе она молча вернула бы дефект #207 (весь отель
    # в одном ключе rate-limit), и заметить это было бы нечем.
    # `NoDecode` — список в env через запятую (как привыкли ops), а не
    # JSON-массивом, который pydantic-settings иначе ждёт от list.
    trusted_proxy_ips: Annotated[list[IPvAnyNetwork], NoDecode] = []

    @field_validator("trusted_proxy_ips", mode="before")
    @classmethod
    def _split_trusted_proxy_ips(cls, value: object) -> object:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    # Literal, а не str: опечатка в LOG_LEVEL должна падать здесь внятной ошибкой
    # конфигурации, а не ValueError из глубин logging при старте (crash-loop
    # контейнера с непонятным трейсбеком).
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalize_log_level(cls, value: object) -> object:
        # LOG_LEVEL=info или значение с пробелом — валидная конфигурация.
        return value.strip().upper() if isinstance(value, str) else value

    @property
    def app_release(self) -> str:
        """Версия кода — тег образа (в CI это git sha); пусто — неизвестна (#411).

        Только тег, а не ссылка целиком: в имени релиза Sentry запрещён «/»
        (docs.sentry.io/platforms/python/configuration/releases/), а ссылка
        `ghcr.io/<owner>/hospitality-app:<sha>` им полна. Разбор — как у
        метки снимка в `ops/deploy/deploy.sh`: последний сегмент, часть после «:».
        """
        last_segment = self.app_image.rsplit("/", 1)[-1]
        _name, separator, tag = last_segment.partition(":")
        return tag if separator else ""

    @property
    def postgres_dsn(self) -> str:
        return (
            f"postgresql://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @property
    def postgres_dsn_async(self) -> str:
        # DSN для SQLAlchemy async engine (Task 0008): тот же Postgres,
        # но с явным драйвером asyncpg в схеме URL.
        return (
            f"postgresql+asyncpg://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @property
    def redis_dsn(self) -> str:
        return f"redis://{self.redis_host}:{self.redis_port}/0"


class InvalidFileEncryptionKeyError(ValueError):
    """`FILE_ENCRYPTION_KEY` задан, но это не 32 байта в base64. Значения в тексте нет."""


def file_encryption_key_bytes(settings: Settings) -> bytes | None:
    """Ключ шифрования файлов байтами; не задан — `None`, негоден — исключение без значения."""
    value = settings.file_encryption_key.strip()
    if not value:
        return None
    try:
        key = base64.b64decode(value, validate=True)
    except binascii.Error:
        key = b""
    if len(key) != 32:
        raise InvalidFileEncryptionKeyError("FILE_ENCRYPTION_KEY must be 32 bytes in base64")
    return key


# Порядок группы кривой P-256: приватный ключ — число от 1 до n-1 (SEC 1 §3.2.1).
_P256_ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


class InvalidStaffPushConfigError(ValueError):
    """Настройка веб-пуша кабинета негодна (spec 0050 §8). Значения ключа в тексте нет."""


def staff_push_vapid_key_bytes(settings: Settings) -> bytes | None:
    """Приватный ключ VAPID байтами; не задан — `None` (пуша нет), негоден — исключение.

    Проверяется и контакт `sub`: служба пуша Apple отвергает сообщения без
    `mailto:`/`https:` — лучше отказ старта, чем тихо не доходящие пуши.
    """
    subject = settings.staff_push_vapid_subject
    if not subject.startswith(("mailto:", "https://")):
        raise InvalidStaffPushConfigError(
            "STAFF_PUSH_VAPID_SUBJECT must start with mailto: or https://"
        )
    value = settings.staff_push_vapid_private_key.strip()
    if not value:
        return None
    try:
        key = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    except binascii.Error:
        key = b""
    if len(key) != 32 or not 0 < int.from_bytes(key, "big") < _P256_ORDER:
        raise InvalidStaffPushConfigError(
            "STAFF_PUSH_VAPID_PRIVATE_KEY must be a P-256 private key: 32 bytes in base64url"
        )
    return key


@lru_cache
def get_settings() -> Settings:
    return Settings()
