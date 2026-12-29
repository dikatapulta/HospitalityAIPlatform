# integrations/market_report — адаптеры отчёта о рынке

Реализации порта `MarketReportPort` (`shared/ports/market_report.py`,
[spec 0100](../../../../docs/specs/0100-sales-integrations.md) §8). Подключает только composition
root — `app.py` зовёт `build_market_report_reader()` и кладёт результат в порт
(`set_market_report_reader`). Модуль `sales` адаптеры не импортирует (контракт 2 import-linter).

## Что умеет

- `read_report(data)` — байты файла, который загрузил руководитель отдела, → `MarketSnapshot`:
  период, валюта, по отелю и по конкурентной группе загрузка (%), средняя цена ночи и доход на
  номер (с двумя знаками), индексы отеля к рынку × 100 (`market_index`, один знак).
- Файл не того формата, без колонки, с неверным числом или больше 5 МБ — `MarketReportFormatError`
  с причиной по-русски; частичного снимка нет. Модуль отвечает на это ERR-SALES-060.
- `check()` — health.

Файл адаптер не хранит и никуда не передаёт; где хранить числа, решает модуль.

| Адаптер | Файл | Что читает | Когда |
|---|---|---|---|
| `FakeMarketReportAdapter` | `fake.py` | простой CSV: строка заголовка и строка чисел | тесты, CI, dev, staging (ADR-007) |
| файл STR | — | файл отчёта STR | #1525 п. 3 — по образцу отчёта от отдела продаж, формат без образца не угадывается |

**Fake.** Колонки: `period_start`, `period_end` (ГГГГ-ММ-ДД, обе включительно, не длиннее года),
`currency` (три буквы), `hotel_occupancy`, `hotel_adr`, `hotel_revpar`, `market_occupancy`,
`market_adr`, `market_revpar`. Разделитель — запятая или «;» (так сохраняет Excel в русской
локали, тогда десятичная запятая допустима), пробелы в числах не мешают. Индексы считает сам.
Кабинет пишет «Учебный режим».

## Конфигурация

Переменных нет: адаптер один. Адаптер файла STR добавит `MARKET_REPORT_BACKEND`. Включает блок и
загрузку `ENABLE_SALES_MARKET_REPORT` (`shared/config.py`).

## Health и метрики

`check()` Fake — всегда `True`. Метрику пишет модуль: `sales_market_reports_total{outcome}`.

## Тесты

Один контрактный набор на все адаптеры — `tests/test_market_report_port.py` (R-7). Новый
адаптер — строкой в `ADAPTERS` этого файла.
