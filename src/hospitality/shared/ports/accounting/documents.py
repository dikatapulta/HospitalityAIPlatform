"""Направление «документы» порта учётной системы — модуль `documents` (ADR-029 п. 1).

Наружу файлом: контрагенты из реквизитов гостя с проживанием (spec 0052) и черновик АВР
по форме Р-1 из снимка, который подтвердил бухгалтер (spec 0086). Снимка внутрь и черновиков
в 1С у направления нет (`DIRECTION_MODES`). Модуль берёт адаптер `get_documents_accounting()`
и чужих направлений не импортирует (контракт import-linter «Accounting directions»).
"""

from __future__ import annotations

import enum
from datetime import date
from decimal import Decimal
from typing import Final, Protocol

from pydantic import BaseModel, ConfigDict

from hospitality.shared.ports.accounting.core import (
    AccountingCore,
    AccountingDirection,
    AdapterSlot,
    CounterpartiesExport,
    ExportFile,
)


class ActParty(BaseModel):
    """Сторона акта формы Р-1: «полное наименование, адрес, данные о средствах связи», ИИН/БИН."""

    model_config = ConfigDict(frozen=True)

    name: str
    bin_iin: str
    address: str
    contact: str = ""


class ActLine(BaseModel):
    """Строка таблицы акта: графы 2, 3, 5–8 формы (графа 4 у услуг отеля пуста)."""

    model_config = ConfigDict(frozen=True)

    service: str
    service_date: str
    unit: str
    quantity: Decimal
    price: Decimal
    cost: Decimal


class ActDocument(BaseModel):
    """Снимок черновика АВР (spec 0086 Р-2): всё, что ляжет в файл, уже посчитано.

    `quantity_total` — количество в «Итого», когда у всех строк одна единица,
    иначе None (Р-3). Адаптер ничего не считает и не округляет.
    """

    model_config = ConfigDict(frozen=True)

    number: str
    composed_on: date
    contract: str
    customer: ActParty
    executor: ActParty
    lines: tuple[ActLine, ...]
    quantity_total: Decimal | None
    total: Decimal


class ActFileFormat(enum.StrEnum):
    """Формат файла черновика АВР (spec 0086 Р-7).

    Порядок — порядок ссылок под строкой акта в кабинете: «PDF», «Excel» (§4).
    """

    PDF = "pdf"
    XLSX = "xlsx"


class DocumentsAccounting(CounterpartiesExport, AccountingCore, Protocol):
    """Учётная система для модуля `documents` (общие тесты — `tests/test_accounting_port.py`
    и `tests/test_accounting_port_acts.py`).

    `export_counterparties` — контракт `CounterpartiesExport`; `render_act` отдаёт файл акта:
    номер, дата, обе стороны, строки по порядку и суммы — ровно из снимка; имя — «АВР № <номер>
    от <дата>» и расширение формата; тот же снимок — те же байты.
    """

    async def render_act(self, act: ActDocument, *, file_format: ActFileFormat) -> ExportFile: ...


SLOT: Final[AdapterSlot[DocumentsAccounting]] = AdapterSlot(AccountingDirection.DOCUMENTS)


def get_documents_accounting() -> DocumentsAccounting:
    """Адаптер процесса для направления; не положен — `AccountingNotConfiguredError`."""
    return SLOT.get()
