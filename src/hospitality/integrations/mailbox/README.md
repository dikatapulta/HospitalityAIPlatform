# integrations/mailbox — адаптеры почтового ящика отдела

Реализации порта `MailboxPort` (`shared/ports/mailbox.py`, [spec 0100](../../../../docs/specs/0100-sales-integrations.md)
§3, [spec 0098](../../../../docs/specs/0098-sales-core.md) §7). Подключает только composition root —
`app.py` (отправка из кабинета) и `worker.py` (приём и отправка из outbox) зовут
`build_mailbox(settings)` и кладут результат в порт (`set_mailbox`). Модуль `sales` адаптеры не
импортирует (контракт 2 import-linter).

## Что умеет

Ящик — общий адрес отдела (`sales@…`), его задаёт конфиг тенанта (`sales.mailboxes`). Порт знает
только письма; запросы, клиенты и права — работа модуля `sales`.

- `fetch_messages(tenant_id, mailbox, cursor=…)` — пачка входящих после курсора и новый курсор.
  Курсор, которого адаптер не выдавал, — `UnknownCursorError`: модуль читает ящик с начала, повтор
  гасит `UNIQUE(tenant_id, mailbox, external_id)`.
- `send_message(tenant_id, mailbox, message, idempotency_key=…)` — письмо с `Message-ID` из ключа
  (`build_message_id`): повтор с тем же ключом не шлёт второе письмо. Исход — `sent`, `failed`
  (сервер отказал) или `unknown` (связь оборвалась после передачи, «Отправленные» не прочитаны) —
  тогда кабинет просит менеджера проверить «Отправленные» и отметить «Оно ушло».
- `check()` — health; `MailboxUnavailableError` — ящик не отвечает (ERR-SALES-050).

Адреса — в нижнем регистре без пробелов (`normalize_address`), время — UTC, вложения входящих —
байты с именем и типом; их проверяет антивирус и кладёт `platform/files.store_upload`
(назначение `sales_attachment`), а не адаптер.

| Адаптер | Файл | Где ящик | Когда |
|---|---|---|---|
| `FakeMailboxAdapter` | `fake.py` | память процесса: входящие — `deliver()`, «Отправленные» — `sent()`; сбои — `reject_next_send()`, `break_next_send()`, `set_available()` | тесты, CI, dev, staging (ADR-007) |
| `ImapSmtpMailboxAdapter` | `imap_smtp/` | IMAP и SMTP ящика отеля; сервер, логин и пароль — таблица `mailbox_accounts` | копия отеля, когда IT отеля дал ящик (#1523) |
| `ms_graph` | — | Microsoft Graph, вход приложением с доступом к одному ящику | если почта отеля в Microsoft 365 — после ответа IT |

**Fake.** Курсор — число уже отданных писем строкой; курсор длиннее журнала — `UnknownCursorError`.
Письма клиентам не уходят — раздел «Продажи» показывает плашку «Учебный режим». Память у каждого
процесса своя: письмо, положенное в `deliver()` процесса приложения, воркер не увидит.

**`imap_smtp`.** Годится любой почтовой системе с IMAP и SMTP; стандартная библиотека (`imaplib`,
`smtplib`) в потоке, своё соединение на каждый вызов, таймаут 30 с на операцию сокета.

- **Ящик не меняется чтением**: «Входящие» открываются `EXAMINE`, письмо — `BODY.PEEK[]`; команд
  STORE, COPY, MOVE, EXPUNGE и DELETE в адаптере нет. Читаются только «Входящие»: письмо, которое
  отдел убрал в папку до прохода воркера (раз в 5 минут), не придёт.
- **Курсор** — `«UIDVALIDITY»:«последний UID»`; ящик пересоздали (другой UIDVALIDITY) или UID из
  будущего — `UnknownCursorError`. Пачка — до 25 писем.
- **Письмо**: текст — `text/plain`, нет его — `text/html` без разметки; негодные адреса
  отбрасываются; без годного отправителя письмо пропускается (ERR-MAILBOX-003) и остаётся в ящике;
  без `Message-ID` — свой из SHA-256 байтов письма; больше 25 МБ — только заголовки и строка
  «Письмо больше 25 МБ…».
- **Отправка**: сначала поиск нашего `Message-ID` в «Отправленных» (нашёлся — `sent`, второго нет;
  папку не прочитать — `failed`), затем SMTP по одной команде: отказ хоть одному получателю или
  ответ 4xx/5xx — `failed`; обрыв после последней точки — поиск в «Отправленных»: нашёл — `sent`,
  нет — `unknown`; 250 — `sent` и, если `save_to_sent`, копия в «Отправленные» с флагом «прочитано».
  Сервер, который кладёт копию сам (Gmail, Microsoft 365), заводится с `--no-save-to-sent`.
- **«Отправленные»** — папка с флагом `\Sent` (RFC 6154), иначе по имени (`Sent`, `Sent Items`,
  «Отправленные»…), иначе заданная `--sent-folder`.
- **Только TLS**: `ssl` (993, 465) или `starttls` (143, 587), сертификат сервера проверяется;
  пароль по сети открытым не ходит. Самоподписанный сертификат почты отеля не примется.
- **Пауза после сбоев**: 3 сбоя связи или входа подряд — ящик на паузе 15 минут, дальше вдвое до
  2 часов (ERR-MAILBOX-002); на паузе адаптер к серверу не ходит. Так неверный пароль не выбивает
  блокировку ящика у сервера отеля. Пауза — в памяти процесса.

Сбой — `MailboxUnavailableError` с классом причины: `unreachable`, `timeout`, `tls`, `auth`,
`protocol`, `not_configured` (ящика нет в таблице), `secret` (ключ шифрования не тот), `paused`.

## Конфигурация

| Переменная | Значение |
|---|---|
| `MAILBOX_BACKEND` | `fake` (умолчание) или `imap_smtp`; у app и worker — одно значение (по нему кабинет пишет плашку); compose передаёт переменную насквозь |
| `WORKER_MAILBOX_SYNC_INTERVAL_SECONDS` | период чтения ящиков воркером, по умолчанию 300 |

Ключей у Fake нет. Ящик `imap_smtp` — строка таблицы адаптера `mailbox_accounts` (миграция 0128,
RLS): адрес как в `sales.mailboxes` отдела, серверы IMAP и SMTP с портом и способом TLS, логин,
пароль шифртекстом (`FILE_ENCRYPTION_KEY`, [secrets.md](../../../../docs/runbooks/secrets.md)),
`save_to_sent`, `sent_folder`. Заводит её суперадмин на сервере, внутри контейнера `app`, без `-T`:

    python -m hospitality.tools.mailbox_account set <код-отеля> <адрес> \
        --imap-host <сервер> --smtp-host <сервер> --username <логин> [--no-save-to-sent]
    python -m hospitality.tools.mailbox_account check <код-отеля> <адрес>

Пароль спрашивается дважды без эха. `check` входит в IMAP и SMTP, считает письма во «Входящих»,
ищет «Отправленные» и письма не шлёт; `list` показывает ящики без паролей, `remove` убирает.
Адреса, логины и пароли ящиков отеля в репозиторий и issue не пишутся.

## Health и метрики

- `check()` Fake — `True`, пока тест не выключил ящик `set_available(False)`; `imap_smtp` — каждый
  ящик таблицы пускает по IMAP и не стоит на паузе.
- Логи адаптера: `mailbox.unavailable` (ERR-MAILBOX-001, `operation`, `reason`), `mailbox.paused`
  (ERR-MAILBOX-002), `mailbox.letter_skipped` (ERR-MAILBOX-003, UID письма),
  `mailbox.send_refused`, `mailbox.send_broken`, `mailbox.sent_copy_missing`; адресов, тем
  и паролей в них нет.
- Метрики пишет модуль вокруг вызовов порта — одни на все адаптеры:
  `sales_mailbox_sync_total{outcome}`, `sales_mailbox_sync_age_seconds{tenant_id, department}`,
  `sales_mail_sent_total{outcome}`.

## Тесты

Один контрактный набор на все адаптеры — `tests/test_mailbox_port.py` (R-7). Новый адаптер —
строкой в `ADAPTERS` этого файла: не прошёл контракт — дефект адаптера. `imap_smtp` проходит его
против почтового сервера `tests/mail_server_sim.py` (IMAP и SMTP на TLS и STARTTLS, журнал
команд и флаги писем); сверх контракта — `tests/test_mailbox_imap_smtp.py` (ящик не меняется
чтением, разбор письма, пауза, копия в «Отправленные», чужой сертификат, пароль шифртекстом)
и `tests/test_mailbox_account_tool.py` (команда суперадмина). К настоящей почте тесты
не подключаются.
