"""Список гостей группы файлом для PMS (spec 0100 §2): строка, проверка, код категории.

Типы метода `PmsPort.render_rooming_list` (`shared/ports/pms.py`). Файл только **создаёт**
записи в блоке группы: правка загруженного — руками в PMS, поэтому строки уже загруженных гостей
сюда не попадают (решает модуль `sales`). Импортирует файл в PMS менеджер, а не программа.

Строка — одна бронь на одного гостя: имя, даты, код категории и с кем в номере. Паспортов, дат
рождения, контактов и примечаний менеджера в файле нет: их в списке нет или PMS они не нужны.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Final

from hospitality.shared.ports.pms_sales import MAX_BLOCK_CODE_LENGTH

# Имя и фамилия — как в строке списка (`sales_rooming_rows`, ячейка файла до 100 знаков).
MAX_GUEST_NAME_LENGTH: Final = 100
# Код категории: прописные латинские буквы и цифры, до 20 знаков (`MAX_ROOM_TYPE_LENGTH`).
_ROOM_TYPE_CODE: Final = re.compile(r"[A-Z0-9][A-Z0-9_+-]{0,19}")


def is_room_type_code(text: str) -> bool:
    """Похоже ли на код категории PMS («DBL», «STD2»), а не на слова клиента («Стандарт»)."""
    return _ROOM_TYPE_CODE.fullmatch(text) is not None


def is_block_code(text: str) -> bool:
    """Годится ли как код блока: 1…20 знаков без пробелов по краям."""
    return bool(text) and text == text.strip() and len(text) <= MAX_BLOCK_CODE_LENGTH


@dataclass(frozen=True)
class PmsRoomingRow:
    """Гость группы для загрузки в блок.

    `record_number` — номер записи, свой у каждого гостя блока во всех файлах; `share_with` —
    номер записи соседа из этого же файла (`None` — номер свой). `room_type` — код категории
    PMS или `None`: категорию проставят в PMS.
    """

    record_number: int
    last_name: str
    first_name: str | None
    arrival: date
    departure: date
    room_type: str | None = None
    share_with: int | None = None

    def __post_init__(self) -> None:
        if self.record_number < 1:
            raise ValueError("record_number must be positive")
        if not self.last_name.strip():
            raise ValueError("last_name must not be blank")
        if max(len(self.last_name), len(self.first_name or "")) > MAX_GUEST_NAME_LENGTH:
            raise ValueError(f"names must be at most {MAX_GUEST_NAME_LENGTH} characters")
        if self.departure <= self.arrival:
            raise ValueError("departure must be after arrival")
        if self.room_type is not None and not is_room_type_code(self.room_type):
            raise ValueError("room_type must be a PMS code")


def check_rooming_list(block_code: str, rows: Sequence[PmsRoomingRow]) -> None:
    """Список, который PMS не разберёт однозначно, — `ValueError` (зовёт каждый адаптер):
    пустой, с повтором номера записи, с соседом не из файла или с соседом соседа."""
    if not is_block_code(block_code):
        raise ValueError(f"block_code must be 1..{MAX_BLOCK_CODE_LENGTH} characters")
    if not rows:
        raise ValueError("a rooming list needs at least one guest")
    own_room = {row.record_number for row in rows if row.share_with is None}
    if len({row.record_number for row in rows}) != len(rows):
        raise ValueError("record_number repeats within one list")
    if any(row.share_with is not None and row.share_with not in own_room for row in rows):
        raise ValueError("share_with must name a guest of this list who has the room")
