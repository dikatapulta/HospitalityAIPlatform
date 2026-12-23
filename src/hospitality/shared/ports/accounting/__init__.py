"""Порт учётной системы отеля (FOUNDATION §8 — `AccountingPort`, P-3; ADR-029, spec 0052).

Одна дверь, четыре направления (ADR-029 п. 1): `core.py` — общее ядро (файл выгрузки,
реквизиты контрагента, этапы обмена и `capabilities`, отказ разбора выгрузки);
`documents.py`, `timesheet.py`, `budgets.py`, `sales.py` — протокол и снимки своего модуля;
`port.py` — `AccountingPort` целиком и `set_accounting` для composition root. Канон порта —
`shared/ports/file_storage.py`: `typing.Protocol` с async-методами, адаптеры —
`integrations/accounting/` (Fake обязателен, ADR-007), общие контрактные тесты на все адаптеры
(`tests/test_accounting_port*.py`, R-7).

Пакет ничего не реэкспортирует: модуль импортирует ядро и своё направление по полному пути,
и контракт import-linter «Accounting directions» не даёт взять чужое.
"""
