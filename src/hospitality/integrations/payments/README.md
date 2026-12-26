# integrations/payments — адаптеры платёжного провайдера

Реализации порта `PaymentPort` (`shared/ports/payments.py`, [spec 0112](../../../../docs/specs/0112-payments-port.md),
[ADR-037](../../../../docs/adr/ADR-037-payment-flow.md)). Подключает только composition root: `app.py`
(ссылка, вебхук, страница Fake) и `worker.py` (сверка) зовут `build_payments(settings)` и кладут
результат в порт (`set_payments`). Модуль `payments` адаптеры не импортирует (контракт 2 import-linter).

## Что умеет

- `create_payment(PaymentCreate) -> PaymentLink` — платёж на сумму в тиынах с нашим id как ключом
  повтора: тот же id — та же ссылка, тот же id с другой суммой — `PaymentRejectedError`.
- `get_payment(provider_payment_id) -> PaymentState` — статус для сверки; ссылка после срока без
  оплаты — `expired`.
- `cancel_payment(provider_payment_id) -> PaymentState` — снять неоплаченную ссылку; уже оплаченная —
  `paid` без изменений. Умеет не каждый провайдер: умение — `PaymentCapability.CANCEL` в `capabilities`,
  без него — `PaymentRejectedError`.
- `refund(RefundCreate) -> RefundResult` — возврат частью или целиком, повтор `refund_id` — тот же итог.
- `parse_notification(body, headers) -> PaymentNotification` — подпись сначала, разбор потом.
- `check()` — health. Сбой связи в любом методе — `PaymentProviderUnavailableError`.

| Адаптер | Файл | Где провайдер | Когда |
|---|---|---|---|
| `FakePaymentAdapter` | `fake.py` | память процесса; «гость оплатил / отказался / срок вышел» — `pay()`, `decline()`, `expire()`; «провайдер лёг» — `unavailable` | тесты, CI, dev, staging (ADR-007) |
| Kaspi | — | — | после договора отеля с Kaspi на удалённую оплату и описания протокола (тело #1193) |

**Fake.** Подпись уведомления — HMAC-SHA256 тела в заголовке `x-fake-signature`, ключ — случайный
на процесс. Страница «Тестовая оплата» (`fake_page.py`, `/payments/fake/{id}`) заменяет страницу
провайдера: «Оплатить» и «Отказаться» доставляют уведомление тем же путём, что вебхук, и возвращают
гостя к заказу. Деньги не списываются. Память у каждого процесса своя: воркер платежей приложения не
видит, его сверка получает «не найден» и ждёт уведомления. После выкладки или перезапуска прежние
ссылки Fake забывает: страница отвечает 404, отзыв и возврат по ним — «провайдер не отозвал». На контуре `SENTRY_ENVIRONMENT=pilot`
Fake не собирается (ERROR `ERR-PAYMENTS-001`): на копии отеля он «принял» бы оплату без денег.

## Конфигурация

| Переменная | Значение |
|---|---|
| `ENABLE_ONLINE_PAYMENTS` | `false` — адаптера нет, онлайн-оплаты нет; staging — `STAGING_ALL_FEATURES` |
| `PAYMENT_BACKEND` | `fake` — пока единственный |

Ключей у Fake нет. Лимиты API, ключи и метрики вызовов настоящего провайдера — README его адаптера.
