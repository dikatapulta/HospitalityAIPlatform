# billing — учёт подписки отеля без приёма денег

## Назначение

Сколько выставить отелю за месяц и почему ([spec 0097](../../../../docs/specs/0097-subscription-ledger.md),
#1195): тариф отеля данными, ведомость за месяц по счётчикам и тарифу, отметки «выставлен» и
«оплачен». Модель биллинга — [ADR-029](../../../../docs/adr/ADR-029-billing-model.md): ставка за номер
× номерной фонд, расход на модель до суммы тарифа включён, сверх — по цене за $1. Платформа денег
не принимает: счёт выставляет оператор. Модели на пути нет.

Чисел модуль не считает: счётчики месяца (`UsageCounts`) собирает `tools/billing_usage.py` у их
владельцев — часть из них в `ai/` и `channels/`, которых доменный модуль не видит (FOUNDATION §5.1).
Панели нет (блок #1194): вход — команда оператора `tools/billing.py`.

## Состав

| Файл | Что даёт |
| --- | --- |
| `api.py` | Публичный интерфейс: единственная точка импорта извне (R-5) |
| `models.py` | `BillingPlan`, `BillingStatement`, `BillingStatementMark` — тенантные таблицы `billing_plans`, `billing_statements`, `billing_statement_marks` (канон RLS, миграция 0101); `StatementMarkKind` — `issued` / `paid` |
| `schemas.py` | `BillingPlanCreate` / `BillingPlanRead`, `UsageCounts`, `StatementLine`, `StatementRead`, `StatementMarkRead`; `clean_note` |
| `periods.py` | Месяц отеля: `month_window` (UTC-окно по полуночам пояса отеля), `month_start`; проверка «месяц закончился и ещё хранится»; коды ошибок |
| `pricing.py` | `price_usage(plan, usage)` → строки, `total_of` — чистые функции |
| `plans.py` | `add_plan`, `list_plans`, `plan_for_month` |
| `statements.py` | `compose_statement`, `list_statements`, `current_statement`, `mark_statement` |
| `export.py` | `statement_csv` — файл для счёта: BOM, `;`, без формул |
| `tests/` | Цена и округление, тариф с даты и задним числом, ведомость: незаконченный и просроченный месяц, без тарифа, редакции с причиной, отказ базы в UPDATE, отметки по порядку и по редакции, изоляция отелей, файл |

## Публичный API

- `month_window(month) -> MonthWindow(month, start, end, hotel_today)` — окно месяца (первое
  число) текущего отеля: полночь 1-го и полночь 1-го следующего месяца по поясу отеля в UTC; отель
  без конфига — UTC. Счётчики `UsageCounts` считаются ровно за него.
- `add_plan(BillingPlanCreate) -> BillingPlanRead` — тариф с `starts_on` (первое число); раньше
  текущего месяца отеля — ERR-BILLING-002. `plan_for_month(month)` — запись с наибольшей
  `starts_on` не позже месяца, на одну дату — последняя внесённая; нет — `None`. `list_plans()` —
  новые сверху.
- `compose_statement(month, usage, *, reason=None) -> StatementRead` — следующая редакция: месяц
  закончился и кончился не раньше `messages_retention_days` назад (иначе ERR-BILLING-002), тариф
  месяца есть (иначе ERR-BILLING-001), со второй редакции — причина (иначе ERR-BILLING-003).
  `usage` не за окно месяца — `ValueError` (ошибка вызывающего).
- `list_statements()` — все редакции с отметками, новые месяцы и редакции сверху;
  `current_statement(month)` — последняя редакция месяца или `None`.
- `mark_statement(month, kind, *, note=None) -> (StatementRead, written)` — отметка на текущую
  редакцию; «оплачен» без «выставлен» и месяц без ведомости — ERR-BILLING-003; повтор вида —
  `written=False` без новой строки.
- `statement_csv(statement, *, hotel_name) -> bytes` — шапка, строки с итогом, счётчики.

Деньги — `Decimal`: строки — до сотых, половина вверх; итог — сумма строк. Коды ERR-BILLING-001…003 —
[errors.md](../../../../docs/runbooks/errors.md). Логи `billing_plan_added`,
`billing_statement_composed`, `billing_statement_marked` — id, месяц, редакция, без сумм.

## Неизменяемость

Записи всех трёх таблиц не правятся: миграция 0101 отзывает у роли приложения право UPDATE —
правку отвергает база. Поэтому `SELECT … FOR UPDATE` здесь недоступен: порядок держат
уникальные `(tenant_id, month, revision)` и `(statement_id, kind)`. DELETE остаётся — отель
удаляется целиком каскадом от `tenants` (оффбординг, #1191).

## События и зависимости

Событий не публикует и не потребляет. Импортирует kernel: `platform.config` (пояс отеля),
`platform.hotel_rooms` (предел номеров), `shared`. Его импортируют `tools/billing.py` и
`tools/billing_usage.py`.

## Конфигурация

`ENABLE_BILLING_LEDGER` (умолчание `false`) читает команда, а не модуль: выключено — команда
отказывает (spec 0097 §2.6). Тариф — данные отеля, а не настройка окружения.

## Типовые изменения

- **Новая строка тарифа** (например, плата за учётки): поле в `BillingPlanCreate` и миграция,
  строка в `pricing.price_usage`, тест цены; старые ведомости не меняются — у них свой снимок.
- **Новый счётчик:** поле `UsageCounts` с умолчанием (старые снимки читаются), счёт у владельца
  данных, строка в `tools/billing_usage.py` и в `export.py`.
