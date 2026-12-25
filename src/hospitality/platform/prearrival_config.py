"""Самозаселение по этапам — настройки отеля (spec 0101 §7, ADR-033, #1550) — данные тенанта (NG-7).

Поле `TenantConfig.prearrival`; отдельный файл, а не ещё один класс в `config_schema.py`:
тот за границей R-3. Каждый этап лестницы — свой выключатель и стоит на предыдущем (§2):
ссылки заезда — на чтении Opera (`pms_source: opera_report` — проверка в `TenantConfig`),
письма и анкета — на ссылках, анкета — на письмах в `auto` (без писем она до гостя заранее
не доходит), блок документа — на анкете. Иного сочетания конфиг не принимает.

Умолчания (§7) — всё выключено, письма `off`; заезды на день вперёд (предел 3); письмо
в 12 часов по поясу отеля; тихие часы 21–9; потолок писем за день — 200; пять неверных
номеров комнаты запирают ссылку заезда; отчёт заездов — раз в 60 минут (от 30 до 60, §3).
"""

from __future__ import annotations

from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hospitality.platform.config_values import LocalizedText
from hospitality.shared.ports.mailbox import normalize_address

PrearrivalMessages = Literal["off", "dry_run", "auto"]

DEFAULT_PREARRIVAL_ROOM_ATTEMPTS: Final = 5
DEFAULT_ARRIVALS_INTERVAL_MINUTES: Final = 60
# Пунктов «Что подготовить?» в анкете — не больше (spec 0104 §3).
MAX_PREARRIVAL_REQUEST_OPTIONS: Final = 8


class PrearrivalConfig(BaseModel):
    """Этапы 2а–3 лестницы у отеля: выключатели, горизонт заездов, расписание писем."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # Этап 2а: приглашения к заезду из отчёта заездов и ссылки заезда (§4–§5).
    links_enabled: bool = False
    # Этап 2б: письмо до заезда (§6); `dry_run` — приглашения считаются, письма не уходят.
    messages: PrearrivalMessages = "off"
    # Общий ящик ресепшена, от которого уходит письмо и куда гость отвечает; без него `auto`
    # не включить. Серверы и пароль — `mailbox_accounts` адаптера почты (spec 0100 §3).
    mailbox: str | None = None
    # Этап 3: анкета до заезда (spec 0104) и её блок документа.
    form_enabled: bool = False
    document_fields: bool = False
    request_options: tuple[LocalizedText, ...] = Field(
        default=(), max_length=MAX_PREARRIVAL_REQUEST_OPTIONS
    )
    # Брони от бизнес-даты на столько дней вперёд (§3).
    days_ahead: int = Field(default=1, ge=1, le=3)
    # Час письма накануне заезда и тихие часы [начало, конец) — по поясу отеля (§6).
    send_hour: int = Field(default=12, ge=0, le=23)
    quiet_hours: tuple[int, int] = (21, 9)
    # Писем за день отеля вместе с проходом больше — проход придерживается целиком, алерт (§6).
    daily_cap: int = Field(default=200, ge=1, le=2000)
    # Неверных номеров комнаты до замка ссылки заезда (§4 п. 4).
    room_attempts: int = Field(default=DEFAULT_PREARRIVAL_ROOM_ATTEMPTS, ge=1, le=10)
    # Как часто отель шлёт отчёт заездов, минуты: три интервала без файла — «устарел» (§3, §7).
    arrivals_interval_minutes: int = Field(default=DEFAULT_ARRIVALS_INTERVAL_MINUTES, ge=30, le=60)

    @field_validator("mailbox")
    @classmethod
    def _mailbox_is_an_address(cls, value: str | None) -> str | None:
        return None if value is None else normalize_address(value)

    @model_validator(mode="after")
    def _stages_stand_on_previous(self) -> PrearrivalConfig:
        if self.messages != "off" and not self.links_enabled:
            raise ValueError("prearrival.messages requires prearrival.links_enabled")
        if self.messages == "auto" and self.mailbox is None:
            raise ValueError("prearrival.messages = auto requires prearrival.mailbox")
        if self.form_enabled and self.messages != "auto":
            raise ValueError("prearrival.form_enabled requires prearrival.messages = auto")
        if self.document_fields and not self.form_enabled:
            raise ValueError("prearrival.document_fields requires prearrival.form_enabled")
        start, end = self.quiet_hours
        if not (0 <= start <= 23 and 0 <= end <= 23) or start == end:
            raise ValueError("prearrival.quiet_hours must be two different hours 0..23")
        return self
