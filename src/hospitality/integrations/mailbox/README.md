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
| `imap_smtp` | — | IMAP + SMTP ящика отеля | задача #1523 |

**Fake.** Курсор — число уже отданных писем строкой; курсор длиннее журнала — `UnknownCursorError`.
Письма клиентам не уходят — раздел «Продажи» показывает плашку «Учебный режим». Память у каждого
процесса своя: письмо, положенное в `deliver()` процесса приложения, воркер не увидит.

## Конфигурация

| Переменная | Значение |
|---|---|
| `MAILBOX_BACKEND` | `fake` — пока единственный; compose передаёт переменную насквозь |
| `WORKER_MAILBOX_SYNC_INTERVAL_SECONDS` | период чтения ящиков воркером, по умолчанию 300 |

Ключей у Fake нет; пароль ящика живого адаптера — задача #1523 и [secrets.md](../../../../docs/runbooks/secrets.md).

## Health и метрики

- `check()` Fake — `True`, пока тест не выключил ящик `set_available(False)`.
- Метрики пишет модуль вокруг вызовов порта — одни на все адаптеры:
  `sales_mailbox_sync_total{outcome}`, `sales_mailbox_sync_age_seconds{tenant_id, department}`,
  `sales_mail_sent_total{outcome}`.

## Тесты

Один контрактный набор на все адаптеры — `tests/test_mailbox_port.py` (R-7). Новый адаптер —
строкой в `ADAPTERS` этого файла: не прошёл контракт — дефект адаптера.
