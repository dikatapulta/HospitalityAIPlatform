# payments — журнал платежей и онлайн-оплата через провайдера

## Назначение

Онлайн-оплата ссылкой платёжного провайдера отеля ([spec 0112](../../../../docs/specs/0112-payments-port.md),
[ADR-037](../../../../docs/adr/ADR-037-payment-flow.md), issue #1193). Деньги идут гостем напрямую на
счёт отеля у провайдера: модуль денег не принимает и карт не видит (NG-3), он ведёт **журнал** — что,
за что и сколько, что сообщил провайдер — и начинает платёж через порт `PaymentPort`
(`shared/ports/payments.py`). Потребитель (`room_service` — заказ в номер, `sales` — веха оплаты,
[spec 0100](../../../../docs/specs/0100-sales-integrations.md) §6) начинает платёж на свою сущность и сам
решает, что значит `payment.succeeded`: модуль о потребителях не знает.

Всё за выключателем `ENABLE_ONLINE_PAYMENTS`; выключено или адаптера нет — каждая функция отвечает
`ERR-PAYMENTS-001` (404), сверка ничего не делает.

## Состав

| Файл | Что даёт |
| --- | --- |
| `models.py` | `Payment` (`payments`), `PaymentEvent` (`payment_events`) — тенантные, RLS-канон, только вставка; `PaymentPurpose`, `PaymentEventKind`, `PaymentEventSource` |
| `service.py` | Начало платежа под advisory-блокировкой ссылки, переиспользование живой ссылки, состояние из событий (`payment_status`), запись события (`record_event`), коды 001–008 |
| `notifications.py` | Приём уведомления (подпись — у адаптера), запись итога провайдера и `payment.succeeded` (`payment.amount_differs`), сверка всех отелей |
| `cancellation.py` | Отзыв неоплаченной ссылки: `cancelled` или `cancel_failed`; успевшая оплата — `paid` |
| `return_page.py` | `GET /payments/return` — «Спасибо» на трёх языках для плательщика без своей страницы; итога не утверждает |
| `refunds.py` | Возврат сотрудником (confirm-staff) |
| `router.py` | Вебхук `POST /payments/notifications/{tenant_slug}`; доставка уведомления по адресу без HTTP — для страницы Fake |
| `events.py` | `PaymentSucceeded`, `PaymentAmountDiffers` |
| `schemas.py` | `PaymentStart` → `PaymentLinkRead`; `PaymentRead`, `PaymentStatus`, `RefundRead` |
| `api.py` | Публичный интерфейс (единственная точка входа извне) |
| `tests/` | Начало и повтор ссылки, новая после отказа, провайдер лёг, уведомление — повтор, раньше ответа на создание, не та сумма, чужая подпись; изоляция отелей, UPDATE отвергает база, сверка потерянного уведомления и пачка без закрытых, `paid_at` двух оплат, возврат частью, целиком, сверх и повтором; отзыв — повтор, провайдер не умеет или лёг, оплата раньше отзыва, срок от потребителя, другая сумма, сверка длинной ссылки (`test_cancellation.py`); вебхук и страница Fake по HTTP |

## Публичный API

Каждая функция — внутри `tenant_context` (кроме сверки: она обходит отели сама).

- `start_payment(PaymentStart) -> PaymentLinkRead` — ссылка на оплату (confirm-guest): уже оплачено —
  `ERR-PAYMENTS-003` (409); живая ссылка на ту же сумму (истекает позже чем через 2 минуты) — та же, `reused=True`,
  без вызова провайдера; иначе строка платежа коммитом, `create_payment` с нашим id как ключом
  повтора, событие `link_issued`. Провайдер не ответил — `create_failed` и `ERR-PAYMENTS-002` (503).
  Срок ссылки — 30 минут или `expires_at` потребителя; `actor_user_id` — сотрудник, выпустивший ссылку.
- `cancel_payment(payment_id, actor_user_id=) -> PaymentRead` — отозвать неоплаченную ссылку. Не вышло —
  не ошибка: платёж `pending`, `cancel_failed_at` говорит когда.
- `list_payments(purpose, reference_id) -> list[PaymentRead]` — платежи сущности, старые первыми, с
  состоянием, суммами оплаченного и возвращённого, `paid_at` — когда записана оплата, ссылкой со сроком и
  возвратами (`refunds`: `done` — провайдер вернул). `list_payments_by_reference` — то же для нескольких
  сущностей, `get_payment(payment_id)` — один платёж или None.
- `refund_payment(payment_id, amount_minor=, refund_id=, acting_user=) -> RefundRead` — возврат
  (confirm-staff, `StaffActor` обязателен); не оплачен или сверх оплаченного — `ERR-PAYMENTS-007`.
- `reconcile_pending_payments() -> int` — воркер: платежи, ждущие уведомления от 10 минут до 2 суток
  после срока ссылки, спрашиваются у провайдера, расхождение — событием `provider_status`. Пачку (100 на
  отель) отбирает запрос только из ждущих и случайно: закрытые и длинные ссылки её не занимают.
- `online_payments_enabled() -> bool` — показывать ли «Оплатить онлайн».
- `router`, `deliver_to_notification_url` — вебхук и его вызов без HTTP (composition root).

## События

Публикует `payment.succeeded` (`PaymentSucceeded`: платёж, назначение, сущность, сумма, валюта) — одной
транзакцией с событием `paid`, только если сумма уведомления равна сумме платежа; иначе —
`payment.amount_differs` (`PaymentAmountDiffers`: ещё и ожидавшаяся сумма) и ERROR ERR-PAYMENTS-006.
Подписчики — `room_service.on_payment_succeeded` и `sales.receipt_on_link_payment` (оба события). Не
потребляет.

## Таблицы

Миграция 0138, RLS-канон 0002; право UPDATE у роли приложения отозвано — правку отвергает база.

- `payments` — `purpose`, `reference_id`, `amount_minor` BIGINT > 0, `currency`, `backend`, `created_at`.
- `payment_events` — `payment_id` (CASCADE), `kind`, `source`, `provider_payment_id`, `provider_event_id`
  (UNIQUE с `tenant_id`), `amount_minor`, `payment_url`, `expires_at`, `refund_id`, `actor_user_id`
  (кто вернул, выпустил или отозвал), `detail`, `occurred_at`, `recorded_at`. Частичные UNIQUE: один `link_issued` и один
  `paid` на платёж, один `refunded` на `refund_id`.

ПД: только `actor_user_id` — строка [PII_REGISTRY](../../../../docs/PII_REGISTRY.md). Плательщика порт
не передаёт. Строки не удаляются, как заказы, на которые они ссылаются; срок по закону —
[later](../../../../docs/later/2026-12-23-pr1737-payments-retention.md).

## Зависимости

Внутренние: `hospitality.shared` (Base, session_scope, AppError, логирование, tenancy, events, порт
`payments`), `hospitality.platform` (`Tenant` — slug вебхука, `list_configured_tenant_ids`, `StaffActor`).
Других модулей не импортирует.

## Типовые сценарии изменения

- Новый потребитель → значение `PaymentPurpose` и подписчик `payment.succeeded` в своём модуле, как у
  `sales/link_receipts.py`; здесь — ничего больше.
- Настоящий провайдер → адаптер в `integrations/payments/` и значение `PAYMENT_BACKEND`; модуль не
  меняется (P-3). Не умеет отзывать ссылку — пустые `capabilities`.
- Кнопка возврата заказа в номер (у «Продаж» она есть) → маршрут кабинета зовёт `refund_payment` с `StaffActor` и
  подтверждением действия.
