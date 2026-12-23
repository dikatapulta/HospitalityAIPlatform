"""Ядро порта учётной системы: общее у четырёх направлений (ADR-029 п. 1).

Здесь — то, что нужно каждому направлению или двум сразу: файл выгрузки, реквизиты
контрагента (без проживания — оно приложение строки у направления «документы», spec 0052 Р-3),
классы отказа разбора выгрузки, этапы обмена и `capabilities`, место адаптера направления.
Чужих данных учёта ядро не несёт: акт, табель и счёт — в файлах своих направлений.
"""

from __future__ import annotations

import enum
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Final, Protocol

from pydantic import BaseModel, ConfigDict

from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

# Лог-код: режим направления в конфиге отеля адаптер не умеет — работаем ступенью ниже.
ERR_ACCOUNTING_MODE_UNSUPPORTED: Final = "ERR-ACCOUNTING-001"


class AccountingDirection(enum.StrEnum):
    """Направление обмена — модуль-потребитель (таблица ADR-029 п. 1)."""

    DOCUMENTS = "documents"
    TIMESHEET = "timesheet"
    BUDGETS = "budgets"
    SALES = "sales"


class ExchangeMode(enum.StrEnum):
    """Этап обмена направления (ADR-029 п. 2), по возрастанию: следующий умеет и прежнее."""

    FILE = "file"
    ODATA_READ = "odata_read"
    ODATA_DRAFTS = "odata_drafts"


_MODE_ORDER: Final = (ExchangeMode.FILE, ExchangeMode.ODATA_READ, ExchangeMode.ODATA_DRAFTS)

# Этапы, которые у направления вообще бывают: у документов нет снимка внутрь и черновиков,
# у бюджетов — черновиков (таблица ADR-029 п. 1).
DIRECTION_MODES: Final[Mapping[AccountingDirection, frozenset[ExchangeMode]]] = {
    AccountingDirection.DOCUMENTS: frozenset({ExchangeMode.FILE}),
    AccountingDirection.TIMESHEET: frozenset(_MODE_ORDER),
    AccountingDirection.BUDGETS: frozenset({ExchangeMode.FILE, ExchangeMode.ODATA_READ}),
    AccountingDirection.SALES: frozenset(_MODE_ORDER),
}


class ExportFile(BaseModel):
    """Файл выгрузки: имя для «Сохранить как», тип и байты."""

    model_config = ConfigDict(frozen=True)

    filename: str
    content_type: str
    content: bytes


class CounterpartyRequisites(BaseModel):
    """Реквизиты контрагента для учётной системы — то, что ложится в карточку 1С.

    Значения — проверенные человеком (spec 0049 Р-5, spec 0100 §5), пусто — поле не заполнено.
    """

    model_config = ConfigDict(frozen=True)

    company_name: str
    bin_iin: str
    address: str
    iik: str
    bik: str
    bank_name: str


class CounterpartyStay(BaseModel):
    """Приложение строки — проживание, к которому акт (spec 0052 Р-3): подсказка бухгалтеру."""

    model_config = ConfigDict(frozen=True)

    room_number: str
    check_in: date
    check_out: date


class CounterpartyRow(CounterpartyRequisites):
    """Строка выгрузки контрагентов: реквизиты и, у направления «документы», проживание.

    У плательщика сделки продаж проживания нет — у банкета на двести человек номера нет
    (spec 0100 §5): `stay` None, колонки номера и дат в файле пусты.
    """

    stay: CounterpartyStay | None = None


class AccountingFileProblem(enum.StrEnum):
    """Класс причины, по которой выгрузка учётной системы не разобрана."""

    FORMAT = "format"  # не CSV и не XLSX, кодировка, битый архив
    SIZE = "size"  # больше потолка: байтов, строк или времени разбора
    COLUMNS = "columns"  # нет обязательных колонок
    VALUE = "value"  # обязательная ячейка пуста или значение не подходит


class AccountingFileError(ValueError):
    """Выгрузка не разобрана. `line` — строка файла (с 1), `None` — файл целиком.

    Текст — класс причины и номер строки, без содержимого: в строке ФИО и табельный номер,
    а сообщение уходит в лог.
    """

    def __init__(self, problem: AccountingFileProblem, *, line: int | None = None) -> None:
        super().__init__(problem.value if line is None else f"line {line}: {problem.value}")
        self.problem = problem
        self.line = line


class AccountingNotConfiguredError(RuntimeError):
    """Composition root не положил адаптер — программная ошибка сборки процесса."""


class AccountingCore(Protocol):
    """Общее у всех направлений.

    - `capabilities(direction)` — этапы, которые адаптер отеля умеет для направления; `file`
      есть всегда (файловый путь не выключается, ADR-029 п. 2), прочие — только из
      `DIRECTION_MODES` этого направления;
    - `check` — health адаптера (FOUNDATION §8 правило 1): `True`, если готов к обмену.
    """

    backend: str

    def capabilities(self, direction: AccountingDirection) -> frozenset[ExchangeMode]: ...

    async def check(self) -> bool: ...


class CounterpartiesExport(Protocol):
    """Контрагенты файлом — у направлений «документы» и «продажи» (spec 0052).

    Строка заголовка и по строке на контрагента в переданном порядке, ничего сверх; пустой
    список — только заголовок; значения — текст как есть (не формула, ведущие нули БИН/ИИН
    целы, управляющие символы, которых не допускает формат, выброшены); строка без
    проживания — с пустыми колонками номера и дат; имя файла содержит период и кончается
    расширением формата.
    """

    async def export_counterparties(
        self, rows: Sequence[CounterpartyRow], *, period_from: date, period_to: date
    ) -> ExportFile: ...


def exchange_mode(
    adapter: AccountingCore, direction: AccountingDirection, configured: ExchangeMode
) -> ExchangeMode:
    """Режим направления у отеля: выбранный в конфиге, если адаптер его умеет, иначе
    ближайший этап ниже, в конце — файл. По нему кабинет показывает «Скачать для 1С»
    или «Передать в 1С» (ADR-029 п. 1); ступень ниже — warning оператору, не отказ человеку.
    """
    supported = adapter.capabilities(direction)
    allowed = _MODE_ORDER[: _MODE_ORDER.index(configured) + 1]
    mode = next((m for m in reversed(allowed) if m in supported), ExchangeMode.FILE)
    if mode is not configured:
        logger.warning(
            "accounting_mode_unsupported",
            error_code=ERR_ACCOUNTING_MODE_UNSUPPORTED,
            direction=direction.value,
            configured=configured.value,
            mode=mode.value,
            backend=adapter.backend,
        )
    return mode


class AdapterSlot[T]:
    """Адаптер процесса для одного направления. Кладёт только `port.set_accounting`."""

    def __init__(self, direction: AccountingDirection) -> None:
        self._direction = direction
        self._adapter: T | None = None

    def put(self, adapter: T) -> None:
        self._adapter = adapter

    def get(self) -> T:
        if self._adapter is None:
            raise AccountingNotConfiguredError(
                f"accounting ({self._direction.value}) is not configured: "
                "composition root must call set_accounting()"
            )
        return self._adapter
