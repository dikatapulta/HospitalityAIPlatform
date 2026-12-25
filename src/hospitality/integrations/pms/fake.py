"""Fake-адаптер PMS (ADR-007, spec 0058 §2.1): «Opera» в памяти процесса.

Обычный адаптер порта `PmsPort`: тот же контракт и те же контрактные тесты,
что у адаптера Opera (PR 4 серии #122). У тенанта две вещи — «дом сейчас»
(брони, которые тесты и dev двигают методами ниже) и последний выпущенный
снимок. Правки дома в снимок не попадают, пока не вызван `publish`: так
сверка видит то же, что видела бы при выгрузке раз в 5 минут. Свободные номера
по ночам (spec 0059), отчёт заездов (spec 0101 §3) и отчёт оплат (spec 0103 §7) — отдельно:
`set_availability`, `set_arrivals` и `set_payment_totals` кладут «принятый файл» сразу,
каждый `set_arrivals` — новый `source_id`. Так же — отчёты для «Продаж» (spec 0100 §2):
`set_availability_by_type`, `set_blocks` (каждый `set_blocks` — новый `source_id`)
и `set_production`.

Список гостей группы (`render_rooming_list`) — JSON тех же строк. Менеджера, который импортирует
файл, играет `import_rooming_list`: он, как Opera, только создаёт записи — строка с уже занятым
номером записи отвергается, вторая строка того же гостя даёт вторую бронь (`rooming_guests`).
«Opera приняла не всё» — `reject_rooming_guest`.

Для тестов, dev и демо; на staging и копии сверки по нему нет — у тенанта
там `pms_source: manual`, а память у каждого процесса своя.
"""

from __future__ import annotations

import dataclasses
import json
import uuid
from collections.abc import Sequence
from datetime import date, datetime

from hospitality.shared.db import utc_now
from hospitality.shared.ports.accounting.core import ExportFile
from hospitality.shared.ports.pms import (
    ARRIVAL_CONTACTS_TTL,
    PmsArrivalRow,
    PmsArrivals,
    PmsAvailability,
    PmsNightAvailability,
    PmsPaymentRow,
    PmsPaymentTotals,
    PmsSnapshot,
    PmsStayRow,
)
from hospitality.shared.ports.pms_rooming import PmsRoomingRow, check_rooming_list
from hospitality.shared.ports.pms_sales import (
    PmsBlock,
    PmsBlockSnapshot,
    PmsProduction,
    PmsProductionRow,
    PmsRoomTypeNight,
    PmsTypeAvailability,
)


class FakePmsAdapter:
    backend = "fake"

    def __init__(self) -> None:
        self._house: dict[uuid.UUID, dict[str, PmsStayRow]] = {}
        self._published: dict[uuid.UUID, PmsSnapshot] = {}
        self._availability: dict[uuid.UUID, PmsAvailability] = {}
        self._type_availability: dict[uuid.UUID, PmsTypeAvailability] = {}
        self._blocks: dict[uuid.UUID, PmsBlockSnapshot] = {}
        self._production: dict[uuid.UUID, PmsProduction] = {}
        self._arrivals: dict[uuid.UUID, PmsArrivals] = {}
        self._payments: dict[uuid.UUID, PmsPaymentTotals] = {}
        self._rooming: dict[str, dict[int, str]] = {}
        self._rooming_refusals: dict[str, str] = {}

    async def fetch_snapshot(self, tenant_id: uuid.UUID) -> PmsSnapshot | None:
        return self._published.get(tenant_id)

    async def fetch_availability(self, tenant_id: uuid.UUID) -> PmsAvailability | None:
        return self._availability.get(tenant_id)

    async def fetch_availability_by_type(self, tenant_id: uuid.UUID) -> PmsTypeAvailability | None:
        return self._type_availability.get(tenant_id)

    async def fetch_blocks(self, tenant_id: uuid.UUID) -> PmsBlockSnapshot | None:
        return self._blocks.get(tenant_id)

    async def fetch_production(self, tenant_id: uuid.UUID) -> PmsProduction | None:
        return self._production.get(tenant_id)

    async def fetch_arrivals(self, tenant_id: uuid.UUID) -> PmsArrivals | None:
        arrivals = self._arrivals.get(tenant_id)
        if arrivals is None:
            return None
        return dataclasses.replace(
            arrivals,
            rows=tuple(dataclasses.replace(row, email=None, lang=None) for row in arrivals.rows),
        )

    async def fetch_arrival_contacts(self, tenant_id: uuid.UUID) -> PmsArrivals | None:
        arrivals = self._arrivals.get(tenant_id)
        if arrivals is None or utc_now() - arrivals.taken_at >= ARRIVAL_CONTACTS_TTL:
            return None
        return arrivals

    async def fetch_payment_totals(self, tenant_id: uuid.UUID) -> PmsPaymentTotals | None:
        return self._payments.get(tenant_id)

    async def render_rooming_list(
        self, block_code: str, rows: Sequence[PmsRoomingRow]
    ) -> ExportFile:
        check_rooming_list(block_code, rows)
        payload = {
            "block_code": block_code,
            "rows": [
                {
                    **dataclasses.asdict(row),
                    "arrival": row.arrival.isoformat(),
                    "departure": row.departure.isoformat(),
                }
                for row in rows
            ],
        }
        return ExportFile(
            filename="rooming-list-fake.json",
            content_type="application/json",
            content=json.dumps(payload, ensure_ascii=False, indent=2).encode(),
        )

    async def check(self) -> bool:
        return True

    # --- Дом отеля: правки до следующего `publish` -------------------------

    def check_in_room(
        self,
        tenant_id: uuid.UUID,
        room_number: str,
        booking_ref: str,
        *,
        arrival: date,
        departure: date,
        guests_count: int | None = None,
    ) -> None:
        """Заселить бронь в комнату; бронь уже в доме — `ValueError` (опечатка теста)."""
        house = self._house.setdefault(tenant_id, {})
        if booking_ref in house:
            raise ValueError(f"booking {booking_ref!r} is already in the house")
        house[booking_ref] = PmsStayRow(
            room_number=room_number,
            booking_ref=booking_ref,
            arrival=arrival,
            departure=departure,
            guests_count=guests_count,
        )

    def check_out_booking(self, tenant_id: uuid.UUID, booking_ref: str) -> None:
        """Выезд брони: её строки в следующем снимке нет."""
        self._row(tenant_id, booking_ref)
        del self._house[tenant_id][booking_ref]

    def move_booking(self, tenant_id: uuid.UUID, booking_ref: str, room_number: str) -> None:
        """Переселение брони в другую комнату."""
        row = self._row(tenant_id, booking_ref)
        self._house[tenant_id][booking_ref] = dataclasses.replace(row, room_number=room_number)

    def set_departure(self, tenant_id: uuid.UUID, booking_ref: str, departure: date) -> None:
        """Новая дата выезда брони (продление или ранний выезд)."""
        row = self._row(tenant_id, booking_ref)
        self._house[tenant_id][booking_ref] = dataclasses.replace(row, departure=departure)

    def publish(self, tenant_id: uuid.UUID, *, taken_at: datetime | None = None) -> PmsSnapshot:
        """Выпустить снимок дома: новый `source_id`, `taken_at` — сейчас или заданный тестом."""
        rows = sorted(
            self._house.get(tenant_id, {}).values(),
            key=lambda row: (row.room_number, row.booking_ref),
        )
        snapshot = PmsSnapshot(
            source_id=uuid.uuid4(),
            taken_at=taken_at if taken_at is not None else utc_now(),
            rows=tuple(rows),
        )
        self._published[tenant_id] = snapshot
        return snapshot

    # --- Свободные номера по ночам (spec 0059) ----------------------------

    def set_availability(
        self,
        tenant_id: uuid.UUID,
        nights: Sequence[PmsNightAvailability],
        *,
        taken_at: datetime | None = None,
    ) -> PmsAvailability:
        """Принять «файл» свободных номеров: `taken_at` — сейчас или заданный тестом.

        Ночи не подряд или вразнобой — `ValueError` от `PmsAvailability`.
        """
        availability = PmsAvailability(
            taken_at=taken_at if taken_at is not None else utc_now(),
            nights=tuple(nights),
        )
        self._availability[tenant_id] = availability
        return availability

    # --- Отчёты для «Продаж»: наличие по категориям, блоки, выручка (spec 0100 §2) ---

    def set_availability_by_type(
        self,
        tenant_id: uuid.UUID,
        rows: Sequence[PmsRoomTypeNight],
        *,
        taken_at: datetime | None = None,
    ) -> PmsTypeAvailability:
        """Принять «файл» наличия по категориям: строки — в любом порядке, Fake их сортирует.

        Дыра в ночах, ночь без категории или повтор — `ValueError` от `PmsTypeAvailability`.
        """
        availability = PmsTypeAvailability(
            taken_at=taken_at if taken_at is not None else utc_now(),
            rows=tuple(sorted(rows, key=lambda row: (row.night, row.room_type))),
        )
        self._type_availability[tenant_id] = availability
        return availability

    def set_blocks(
        self,
        tenant_id: uuid.UUID,
        blocks: Sequence[PmsBlock],
        *,
        taken_at: datetime | None = None,
    ) -> PmsBlockSnapshot:
        """Принять «файл» блоков: новый `source_id`; блок дважды — `ValueError`."""
        snapshot = PmsBlockSnapshot(
            source_id=uuid.uuid4(),
            taken_at=taken_at if taken_at is not None else utc_now(),
            blocks=tuple(blocks),
        )
        self._blocks[tenant_id] = snapshot
        return snapshot

    def set_production(
        self,
        tenant_id: uuid.UUID,
        rows: Sequence[PmsProductionRow],
        *,
        taken_at: datetime | None = None,
    ) -> PmsProduction:
        """Принять «файл» выручки по источникам: заменяет прежний со всеми месяцами.

        Месяц, сегмент, источник и компания дважды — `ValueError` от `PmsProduction`.
        """
        production = PmsProduction(
            taken_at=taken_at if taken_at is not None else utc_now(), rows=tuple(rows)
        )
        self._production[tenant_id] = production
        return production

    # --- Отчёт заездов (spec 0101 §3) ----------------------------------------

    def set_arrivals(
        self,
        tenant_id: uuid.UUID,
        rows: Sequence[PmsArrivalRow],
        *,
        taken_at: datetime | None = None,
    ) -> PmsArrivals:
        """Принять «файл» заездов: новый `source_id`, `taken_at` — сейчас или заданный тестом.

        Бронь дважды — `ValueError` от `PmsArrivals`.
        """
        arrivals = PmsArrivals(
            source_id=uuid.uuid4(),
            taken_at=taken_at if taken_at is not None else utc_now(),
            rows=tuple(rows),
        )
        self._arrivals[tenant_id] = arrivals
        return arrivals

    # --- Отчёт оплат за бизнес-дату (spec 0103 §7) ----------------------------

    def set_payment_totals(
        self,
        tenant_id: uuid.UUID,
        rows: Sequence[PmsPaymentRow],
        *,
        business_date: date,
        taken_at: datetime | None = None,
    ) -> PmsPaymentTotals:
        """Принять «файл» оплат: заменяет прежний целиком, `taken_at` — сейчас или заданный тестом.

        Код оплаты дважды — `ValueError` от `PmsPaymentTotals`.
        """
        totals = PmsPaymentTotals(
            business_date=business_date,
            taken_at=taken_at if taken_at is not None else utc_now(),
            rows=tuple(rows),
        )
        self._payments[tenant_id] = totals
        return totals

    # --- Список гостей группы: импорт файла менеджером (spec 0100 §2) ----------

    def reject_rooming_guest(self, last_name: str, reason: str) -> None:
        """«Opera приняла не всё»: гостя с этой фамилией импорт не примет — с причиной."""
        self._rooming_refusals[last_name] = reason

    def accept_rooming_guest(self, last_name: str) -> None:
        """Причину отказа устранили (завели категорию, расширили блок)."""
        self._rooming_refusals.pop(last_name, None)

    def import_rooming_list(self, content: bytes) -> dict[str, str | None]:
        """Менеджер импортировал файл: фамилия → причина отказа или None — бронь создана."""
        payload = json.loads(content)
        block = self._rooming.setdefault(payload["block_code"], {})
        result: dict[str, str | None] = {}
        for row in payload["rows"]:
            name, number = row["last_name"], row["record_number"]
            reason = self._rooming_refusals.get(name)
            if number in block:
                reason = "record number is already used"
            if reason is None:
                block[number] = name
            result[name] = reason
        return result

    def rooming_guests(self, block_code: str) -> list[str]:
        """Фамилии броней блока: импорт дважды — гость в списке дважды."""
        return sorted(self._rooming.get(block_code, {}).values())

    def _row(self, tenant_id: uuid.UUID, booking_ref: str) -> PmsStayRow:
        try:
            return self._house[tenant_id][booking_ref]
        except KeyError:
            raise KeyError(f"booking {booking_ref!r} is not in the house") from None
