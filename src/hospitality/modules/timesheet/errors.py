"""Коды каталога ошибок модуля timesheet (docs/runbooks/errors.md, R-8; spec 0096 §8)."""

from __future__ import annotations

from typing import Final

ERR_TIMESHEET_NOT_FOUND: Final = "ERR-TIMESHEET-001"
ERR_TIMESHEET_FILE_UNREADABLE: Final = "ERR-TIMESHEET-005"
ERR_TIMESHEET_NUMBER_TAKEN: Final = "ERR-TIMESHEET-006"
