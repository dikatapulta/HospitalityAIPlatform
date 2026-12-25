"""Направление «продажи» порта учётной системы — модуль `sales` (ADR-029 п. 1, spec 0100 §5).

Наружу файлом, этап 1: реквизиты плательщика сделки — `export_counterparties` строкой без
проживания; «Данные счёта» по принятой версии коммерческого предложения —
`export_invoice_request`; «Строки для акта» после выезда — `export_sale_lines`. Это листы
для переноса бухгалтером: загрузит ли их 1С сама, зависит от конфигурации отеля и до пробы
на копии базы не обещается (spec 0100 §5). Внутрь — оплаты покупателей и контрагенты
(`read_customer_payments`, `read_counterparties`) — вторым PR задачи #1520, по образцам
выгрузок. Модуль берёт адаптер `get_sales_accounting()` и чужих направлений не импортирует:
сведения о работниках и табель менеджеру продаж не видны.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Final, Protocol

from pydantic import BaseModel, ConfigDict, model_validator

from hospitality.shared.ports.accounting.core import (
    AccountingCore,
    AccountingDirection,
    AdapterSlot,
    CounterpartiesExport,
    CounterpartyRequisites,
    ExportFile,
)

# Отказ проверки снимка — без входа в тексте: в снимке ФИО гостя и реквизиты плательщика,
# а текст `ValidationError` уходит в журнал и Sentry (ревью #1719).
_SNAPSHOT: Final = ConfigDict(frozen=True, hide_input_in_errors=True)


class InvoiceLine(BaseModel):
    """Строка «Данных счёта»: услуга, период оказания, единица, количество, цена, скидка
    суммой и сумма строки (spec 0100 §5). Период — у проживания; у строки сметы без дат —
    None обоих концов."""

    model_config = _SNAPSHOT

    service: str
    period_from: date | None = None
    period_to: date | None = None
    unit: str
    quantity: Decimal
    price: Decimal
    discount: Decimal = Decimal("0.00")
    amount: Decimal

    @model_validator(mode="after")
    def _period_is_whole(self) -> InvoiceLine:
        if (self.period_from is None) != (self.period_to is None):
            raise ValueError("invoice line period needs both ends or none")
        if self.period_from and self.period_to and self.period_to < self.period_from:
            raise ValueError("invoice line period ends before it starts")
        return self


class InvoiceRequest(BaseModel):
    """«Данные счёта» по версии коммерческого предложения, которую принял клиент (spec 0106).

    `reference` — номер версии («КП П-17/2»), по нему бухгалтер найдёт, из чего счёт.
    Плательщик — реквизиты, проверенные бухгалтером (spec 0100 §5, spec 0052 Р-2); заказчик
    и получатель услуг — названия, у них в счёте одна строка. `contract` — «№ 12 от
    01.11.2026», пусто — не заключён. `composed_on` — день отеля. Всё посчитано модулем:
    `total` — сумма строк; адаптер ничего не считает и не округляет.
    """

    model_config = _SNAPSHOT

    reference: str
    composed_on: date
    payer: CounterpartyRequisites
    customer: str
    recipient: str
    contract: str
    prices_include_vat: bool
    lines: tuple[InvoiceLine, ...]
    total: Decimal

    @model_validator(mode="after")
    def _total_is_sum_of_lines(self) -> InvoiceRequest:
        if not self.lines:
            raise ValueError("invoice request has no lines")
        if sum((line.amount for line in self.lines), Decimal(0)) != self.total:
            raise ValueError("invoice request total is not the sum of its lines")
        return self


class SaleLine(BaseModel):
    """Строка «Строк для акта»: гость или номер, заезд и выезд, ночей, цена за ночь и сумма.

    Пустой `guest` — строка по номеру, пустой `room` — номер ещё не назван; хотя бы одно есть.
    """

    model_config = _SNAPSHOT

    guest: str
    room: str
    check_in: date
    check_out: date
    nights: int
    price: Decimal
    amount: Decimal

    @model_validator(mode="after")
    def _stay_is_consistent(self) -> SaleLine:
        if not (self.guest or self.room):
            raise ValueError("sale line needs a guest or a room")
        if self.nights < 1 or (self.check_out - self.check_in).days != self.nights:
            raise ValueError("sale line nights do not match its dates")
        return self


class SaleLines(BaseModel):
    """«Строки для акта» после выезда (spec 0100 §5) — для клиента, которому нужен подробный
    акт: бухгалтер переносит их в реализацию. `reference` — запрос («П-17»), `customer` —
    заказчик акта по названию; `total` — сумма строк, адаптер ничего не считает."""

    model_config = _SNAPSHOT

    reference: str
    composed_on: date
    customer: str
    prices_include_vat: bool
    lines: tuple[SaleLine, ...]
    total: Decimal

    @model_validator(mode="after")
    def _total_is_sum_of_lines(self) -> SaleLines:
        if not self.lines:
            raise ValueError("sale lines document has no lines")
        if sum((line.amount for line in self.lines), Decimal(0)) != self.total:
            raise ValueError("sale lines total is not the sum of its lines")
        return self


class SalesAccounting(CounterpartiesExport, AccountingCore, Protocol):
    """Учётная система для модуля `sales` (общие тесты — `tests/test_accounting_port_sales.py`).

    - `export_counterparties` — контракт `CounterpartiesExport`; у продаж строка без проживания;
    - `export_invoice_request` отдаёт файл «Данных счёта»: номер версии, дата, плательщик с
      реквизитами, заказчик, получатель услуг, договор, «цены с НДС», строки по порядку
      и итог — ровно из снимка; БИН/ИИН и ИИК — текст с ведущими нулями; имя — «Данные
      счёта <номер версии> от <дата>» и расширение формата; тот же снимок — те же байты;
    - `export_sale_lines` отдаёт файл «Строк для акта»: запрос, дата, заказчик, «цены
      с НДС», строки по порядку (гость, номер, заезд, выезд, ночей, цена, сумма) и итог —
      ровно из снимка; имя — «Строки для акта <запрос> от <дата>» и расширение формата;
      тот же снимок — те же байты.

    Файлы не хранятся: модуль отдаёт их в ответ и забывает (spec 0100 §5).
    """

    async def export_invoice_request(self, invoice: InvoiceRequest) -> ExportFile: ...

    async def export_sale_lines(self, sale: SaleLines) -> ExportFile: ...


SLOT: Final[AdapterSlot[SalesAccounting]] = AdapterSlot(AccountingDirection.SALES)


def get_sales_accounting() -> SalesAccounting:
    """Адаптер процесса для направления; не положен — `AccountingNotConfiguredError`."""
    return SLOT.get()
