"""Этапы обмена с учётной системой отеля по направлениям (ADR-029 п. 1) — `TenantConfig.accounting`.

Режим — у направления, а не у отеля: `directions.<направление>` — `file` | `odata_read` |
`odata_drafts`, нет ключа — `file`. Какие этапы у направления вообще бывают — `DIRECTION_MODES`
порта; что из них умеет адаптер отеля — его `capabilities`; работает меньшее из двух
(`exchange_mode` порта). Следующий этап включают руками, когда выполнено его условие (ADR-029
п. 2), — у каждого направления своё.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator

from hospitality.shared.ports.accounting.core import (
    DIRECTION_MODES,
    AccountingDirection,
    ExchangeMode,
)


class AccountingSettings(BaseModel):
    """Этап обмена каждого направления; пусто — все направления файлом."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    directions: dict[AccountingDirection, ExchangeMode] = Field(default_factory=dict)

    @field_validator("directions")
    @classmethod
    def _mode_exists_for_direction(
        cls, value: dict[AccountingDirection, ExchangeMode]
    ) -> dict[AccountingDirection, ExchangeMode]:
        for direction, mode in value.items():
            if mode not in DIRECTION_MODES[direction]:
                raise ValueError(f"accounting direction {direction.value} has no mode {mode.value}")
        return value

    def mode(self, direction: AccountingDirection) -> ExchangeMode:
        """Этап направления по конфигу отеля (что умеет адаптер — `exchange_mode` порта)."""
        return self.directions.get(direction, ExchangeMode.FILE)
