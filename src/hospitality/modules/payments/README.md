# payments — журнал платежей и онлайн-оплата через провайдера

## Назначение

Онлайн-оплата ссылкой платёжного провайдера отеля ([spec 0112](../../../../docs/specs/0112-payments-port.md),
[ADR-037](../../../../docs/adr/ADR-037-payment-flow.md), issue #1193). Деньги идут гостем напрямую на
счёт отеля у провайдера: модуль денег не принимает и карт не видит (NG-3), он ведёт **журнал** — что,
за что и сколько, что сообщил провайдер — и начинает платёж через порт `PaymentPort`
(`shared/ports/payments.py`). Потребитель (первый — `room_service`) начинает платёж на свою сущность
и сам ставит свою отметку по событию `payment.succeeded`: модуль о потребителях не знает.

Всё за выключателем `ENABLE_ONLINE_PAYMENTS`; выключено или адаптера нет — каждая функция отвечает
`ERR-PAYMENTS-001` (404), сверка ничего не делает.

## Состав

| Файл | Что даёт |
| --- | --- |
| `models.py` | `Payment` (`payments`), `PaymentEvent` (`payment_events`) — тенантные, RLS-канон, только вставка; `PaymentPurpose`, `PaymentEventKind`, `PaymentEventSource` |
| `service.py` | Начало платежа под advisory-блокировкой ссылки, переиспользование живой ссылки, состояние из событий (`payment_status`), запись события (`record_event`), коды 001–008 |
| `notifications.py` | Приём уведомления (подпись — у адаптера), запись итога провайдера и `payment.succeeded`, сверка всех отелей |
| `refunds.py` | Возврат сотрудником (confirm-staff) |
| `router.py` | Вебхук `POST /payments/notifications/{tenant_slug}`; доставка уведомления по адресу без HTTP — для страницы Fake |
| `events.py` | `PaymentSucceeded` |
| `schemas.py` | `PaymentStart` → `PaymentLinkRead`; `PaymentRead`, `PaymentStatus`, `RefundRead` |
| `api.py` | Публичный интерфейс (единственная точка входа извне) |
| `tests/` | Начало и повтор ссылки, новая после отказа, провайдер лёг, уведомление — повтор, раньше ответа на создание, не та сумма, чужая подпись; изоляция отелей, UPDATE отвергает база, сверка потерянного уведомления и пачка без закрытых, `paid_at` двух оплат, возврат частью, целиком, сверх и повтором; вебхук и страница Fake по HTTP |

## Публичный API

Каждая функция — внутри `tenant_context` (кроме сверки: она обходит отели сама).

- `start_payment(PaymentStart) -> PaymentLinkRead` — ссылка на оплату (confirm-guest): уже оплачено —
  `ERR-PAYMENTS-003` (409); живая ссылка (истекает позже чем через 2 минуты) — та же, `reused=True`,
  без вызова провайдера; иначе строка платежа коммитом, `create_payment` с нашим id как ключом
  повтора, событие `link_issued`. Провайдер не ответил — `create_failed` и `ERR-PAYMENTS-002` (503).
- `list_payments(purpose, reference_id) -> list[PaymentRead]` — платежи сущности, старые первыми, с
  состоянием, суммами оплаченного и возвращённого и `paid_at` — когда записана оплата.
- `refund_payment(payment_id, amount_minor=, refund_id=, acting_user=) -> RefundRead` — возврат
  (confirm-staff, `StaffActor` обязателен); не оплачен или сверх оплаченного — `ERR-PAYMENTS-007`.
- `reconcile_pending_payments() -> int` — воркер: ждущие уведомления 10 минут…2 суток платежи
  спрашиваются у провайдера, расхождение — событием `provider_status`. Пачку (100 на отель) отбирает
  запрос только из ждущих: закрытые платежи её не занимают.
- `online_payments_enabled() -> bool` — показывать ли «Оплатить онлайн».
- `router`, `deliver_to_notification_url` — вебхук и его вызов без HTTP (composition root).

## События

Публикует `payment.succeeded` (`PaymentSucceeded`: платёж, назначение, сущность, сумма, валюта) — одной
транзакцией с событием `paid`, только если сумма уведомления равна сумме платежа. Подписчик —
`room_service.on_payment_succeeded`. Не потребляет.

## Таблицы

Миграция 0135, RLS-канон 0002; право UPDATE у роли приложения отозвано — правку отвергает база.

- `payments` — `purpose`, `reference_id`, `amount_minor` BIGINT > 0, `currency`, `backend`, `created_at`.
- `payment_events` — `payment_id` (CASCADE), `kind`, `source`, `provider_payment_id`, `provider_event_id`
  (UNIQUE с `tenant_id`), `amount_minor`, `payment_url`, `expires_at`, `refund_id`, `actor_user_id`
  (кто вернул), `detail`, `occurred_at`, `recorded_at`. Частичные UNIQUE: один `link_issued` и один
  `paid` на платёж, один `refunded` на `refund_id`.

ПД: только `actor_user_id` — строка [PII_REGISTRY](../../../../docs/PII_REGISTRY.md). Плательщика порт
не передаёт. Строки не удаляются, как заказы, на которые они ссылаются; срок по закону —
[later](../../../../docs/later/2026-12-23-pr1737-payments-retention.md).

## Зависимости

Внутренние: `hospitality.shared` (Base, session_scope, AppError, логирование, tenancy, events, порт
`payments`), `hospitality.platform` (`Tenant` — slug вебхука, `list_configured_tenant_ids`, `StaffActor`).
Других модулей не импортирует.

## Типовые сценарии изменения

- Второй потребитель (продажи, spec 0100 §6) → значение `PaymentPurpose` и подписчик `payment.succeeded`
  в своём модуле; здесь — ничего больше.
- Настоящий провайдер → адаптер в `integrations/payments/` и значение `PAYMENT_BACKEND`; модуль не
  меняется (P-3).
- Кнопка возврата в кабинете → маршрут кабинета зовёт `refund_payment` с `StaffActor` и
  подтверждением действия.
