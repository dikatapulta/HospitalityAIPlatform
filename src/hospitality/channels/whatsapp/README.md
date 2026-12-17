# channels/whatsapp — гостевой канал WhatsApp по Cloud API (spec 0102, ADR-031)

## Назначение

Второй мессенджер гостя: вебхук официального WhatsApp Cloud API (NG-6 — никаких
неофициальных библиотек), согласие, привязка кодом заселения и общий ход гостя из
`channels/common`, ответы и уведомления с учётом окна 24 часа. Транспорт по образцу
`channels/telegram` (карта канонов CLAUDE.md); персонала здесь нет — он в Telegram.
Канал — не порт интеграции: Fake-адаптера нет, в тестах — `RecordingWhatsAppSender`
и payload'ы по документации Meta (FOUNDATION §8, spec 0102 §7).

## Состав

| Файл | Что даёт |
| --- | --- |
| `router.py` | `GET /channels/whatsapp/webhook` — подтверждение адреса (`hub.verify_token`, ответ — `hub.challenge` текстом); `POST` — проверка `X-Hub-Signature-256` (HMAC-SHA256 сырого тела ключом приложения; пустой ключ — 403, `ERR-WHATSAPP-001`), разбор и `process_webhook`. Кривой JSON — 200 и WARNING: Meta не повторяет вечно. Выключатель `ENABLE_WHATSAPP` выключен — 404 на оба метода |
| `schemas.py` | Pydantic-схемы вебхука (`extra=ignore` — Meta добавляет поля) и ответа |
| `service.py` | `process_webhook`: настройки (`ERR-WHATSAPP-002`) → тенант по `WHATSAPP_TENANT_SLUG` → только `field=messages` нашего `phone_number_id` → статусы → сообщения. Сообщение: псевдоним чата → нормализация → диалог → гейт согласия → привязка → запись входящего (дубль wamid — выход, P-8) → окно → ход |
| `normalize.py` | `chat_key` — псевдоним чата `wa-` + HMAC(`WHATSAPP_CHAT_KEY`, номер): номер в `conversations`, `guest_identities` и журнал не попадает; `message_ref` — SHA-256 от wamid (в wamid номер собеседника): только он идёт в историю, ключи и счётчик; `normalize_message` — текст, нажатие кнопки (CALLBACK), реакции и системные — пропуск, прочее — UNSUPPORTED; ключ входящего `whatsapp:message:<ref>` |
| `consent.py` | Гейт согласия: экран — канон `channels/common/consent.py` и три кнопки языка (`consent:<версия>:<язык>`); нажатие пишет согласие, номер и язык (`store.remember_contact`) и приветствие; ЧП до согласия — текст без тревоги, один на окно чата; лимит экрана — общий `refuse_if_rate_limited` |
| `guest.py` | Обвязка хода: непривязанный — `channels/common/binding.py` с видом `whatsapp` (ответ ЧП — один на окно чата), привязанный — `run_guest_turn` с ключом лимита `stay_id`; ответ на не текстовое — под тем же лимитом чата |
| `ceiling.py` | Потолки исходящих (spec 0102 §4.6): дневной на отель `WHATSAPP_DAILY_OUTBOUND_LIMIT` (сверх — не уходит, кроме текста ЧП, `ERR-WHATSAPP-007`, первый отказ суток — событие и алерт воркера) и ответ ЧП одному чату — один за 5 минут |
| `client.py` | `WhatsAppSender` (текст, до трёх кнопок, шаблон) и боевая реализация на httpx; ошибка API — `WhatsAppApiError` с кодом Meta, без токена; `131047` — окно закрыто |
| `outbound.py` | `send_reply` — дневной потолок, отправка ответа и запись исходящего (`ref`, не wamid); сбой — в дожим (`redelivery.py`), потолок — `CAPPED` без дожима |
| `redelivery.py` | `whatsapp_reply.undelivered` + подписчик: ответ доезжает через outbox не позже 10 минут; в событии — псевдоним, не номер; потеря — `ERR-WHATSAPP-006` |
| `push.py` | Доставка уведомления гостю (регистрация в `channels/common/guest_push.py` воркером): окно открыто (`last_inbound_at` + 24 ч − 10 мин) — текст; закрыто или `131047` — шаблон из `TenantConfig.whatsapp_templates` на языке гостя; шаблона нет или Meta отказала по существу (4xx, не лимит частоты) — не уходит, `ERR-WHATSAPP-004`, предупреждение в чат службы шлёт `telegram/guest_delivery.py`, а без чата службы — плашку в кабинете (`common/undelivered.py`, #1571); сеть, 5xx и лимиты — исключение, воркер повторит событие |
| `store.py` | `whatsapp_contacts` (номер, язык, окно) и `whatsapp_sent_messages` (счётчик): upsert окна только вперёд, запись отправленного, статусы Meta, сумма с начала месяца |
| `usage.py` | Строка «💬 WhatsApp с начала месяца…» для копии сводки основателю (`telegram/daily_summary.py`) |
| `models.py` | Таблицы `WhatsAppContact`, `WhatsAppSentMessage` |

## Таблицы (миграция `0102`, RLS — канон `0002`)

- `whatsapp_contacts` — ключ `conversation_id` (FK на `conversations`, **ON DELETE
  CASCADE**), `tenant_id`, `wa_id` (номер телефона — ПД, строка в `docs/PII_REGISTRY.md`),
  `language`, `last_inbound_at`. Строка появляется только после согласия; уходит с
  диалогом ретеншном (spec 0032) — отдельного шага ретеншна у неё нет.
- `whatsapp_sent_messages` — `wamid` (уникален в тенанте; хранит `message_ref` — SHA-256
  от wamid, сам wamid несёт номер гостя), `message_type` (`text` | `buttons` | `template`),
  `template_name`, `status`, `billable`, `pricing_category`, `sent_at`. Без ПД и без текста.

## События

Публикует: `whatsapp_reply.undelivered` (дожим ответа), `whatsapp_outbound.ceiling_reached`
(дневной потолок выбран — подписчик `ceiling.build_ceiling_alert_handler` в воркере шлёт алерт).
Потребляет: ничего — итог и поправку гостю доставляют подписчики `channels/telegram` через
реестр `guest_push`.

## Наблюдаемость

Журнал (номера нет — только псевдоним `chat_id`): `whatsapp_webhook_verified`,
`whatsapp_webhook_rejected` (`reason`: `signature` — подпись неверна, нет или пуст
ключ приложения; `verify_token`, `foreign_number`, `malformed`), `whatsapp_message_ignored`,
`whatsapp_duplicate_message`, `whatsapp_send_failed` (код Meta, без текста),
`whatsapp_reply_queued`, `whatsapp_push_sent` (`mode`: `text` | `template`),
`whatsapp_window_closed_by_meta`, `whatsapp_push_undelivered`, `whatsapp_outbound_ceiling_reached`,
`whatsapp_emergency_reply_throttled`, `whatsapp_ceiling_alert_sent`; коды `ERR-WHATSAPP-001…007` —
[errors.md](../../../../docs/runbooks/errors.md). Ввод кода комнаты — метрика двери
`guest_code_verify_whatsapp` (алерт ERR-OPS-014).

## Конфигурация

Окружение (`shared/config.py`, секреты — [secrets.md](../../../../docs/runbooks/secrets.md)):
`ENABLE_WHATSAPP`, `WHATSAPP_APP_SECRET`, `WHATSAPP_VERIFY_TOKEN`,
`WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_CHAT_KEY`, `WHATSAPP_PHONE_NUMBER_ID`,
`WHATSAPP_TENANT_SLUG`, `WHATSAPP_API_BASE_URL`, `WHATSAPP_API_VERSION`,
`WHATSAPP_DAILY_OUTBOUND_LIMIT` (дневной потолок исходящих, 500; 0 — выключен). Тенант:
`whatsapp_templates` (`platform/config.py`). Подключение у Meta —
[runbook whatsapp.md](../../../../docs/runbooks/whatsapp.md).

## Зависимости

Kernel (`shared`, `platform`), `modules/guests` (api), `channels/common`, `channels/base`,
`ai` (оркестратор — через общий ход). `channels/common` этот пакет не импортирует
(контракт import-linter 6).

## Типовые сценарии изменения

- **Новый вид уведомления гостю** — значение в `GuestNoticeKind`
  (`channels/common/guest_push.py`), вид в `WHATSAPP_TEMPLATE_KINDS`
  (`platform/config.py`), текст шаблона — на одобрение у Meta и запись в founder-review.
- **Смена версии Graph API** — `WHATSAPP_API_VERSION` в окружении; код не меняется.
- **Второй отель на одном номере** — вне скоупа (spec 0102 §6): таблица номер → тенант
  вместо `WHATSAPP_TENANT_SLUG`.
