"""Схемы границ клиентов (spec 0098 §3): клиент, контактное лицо, условия договора, реквизиты."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Final, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hospitality.modules.sales.client_models import ClientKind
from hospitality.modules.sales.schemas import Money

MAX_REMEMBER_CHARS: Final = 2000
MAX_AGREEMENT_RATES: Final = 50

_ListKey = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,31}$")]
_Terms = Annotated[str, Field(min_length=1, max_length=500)]


class ClientCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    kind: ClientKind
    name: str = Field(min_length=1, max_length=255)
    # БИН компании или ИИН частного заказчика — 12 цифр (РК).
    bin_iin: str | None = Field(default=None, pattern=r"^[0-9]{12}$")
    segment_key: _ListKey | None = None
    source_key: _ListKey | None = None
    manager_user_id: uuid.UUID | None = None
    remember: str | None = Field(default=None, min_length=1, max_length=MAX_REMEMBER_CHARS)


class ClientUpdate(BaseModel):
    """Правка клиента: применяются только переданные поля (None — очистить)."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    kind: ClientKind | None = None
    name: str | None = Field(default=None, min_length=1, max_length=255)
    bin_iin: str | None = Field(default=None, pattern=r"^[0-9]{12}$")
    segment_key: _ListKey | None = None
    source_key: _ListKey | None = None
    manager_user_id: uuid.UUID | None = None
    remember: str | None = Field(default=None, min_length=1, max_length=MAX_REMEMBER_CHARS)

    @model_validator(mode="after")
    def _required_stay(self) -> Self:
        for field in ("kind", "name"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be cleared")
        return self


class ClientRead(BaseModel):
    id: uuid.UUID
    kind: ClientKind
    name: str
    bin_iin: str | None
    segment_key: str | None
    source_key: str | None
    manager_user_id: uuid.UUID | None
    remember: str | None
    created_at: datetime
    updated_at: datetime


class ContactInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    full_name: str = Field(min_length=1, max_length=255)
    position: str | None = Field(default=None, min_length=1, max_length=120)
    phone: str | None = Field(default=None, pattern=r"^\+?[0-9 ()\-]{5,31}$")
    email: str | None = Field(default=None, max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    language: str | None = Field(default=None, pattern=r"^[a-z]{2}$")


class ContactRead(ContactInput):
    model_config = ConfigDict(from_attributes=True, extra="ignore")

    id: uuid.UUID
    client_id: uuid.UUID


class AgreementRate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    room_type: str = Field(min_length=1, max_length=63)
    rate: Money


class AgreementInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    number: str = Field(min_length=1, max_length=64)
    valid_from: date
    valid_to: date
    rates: list[AgreementRate] = Field(default_factory=list, max_length=MAX_AGREEMENT_RATES)
    included: _Terms | None = None
    payment_terms: _Terms | None = None
    cancellation_terms: _Terms | None = None
    # Комиссия агентству, % (обычно нет).
    commission_percent: Decimal | None = Field(default=None, ge=0, le=100, decimal_places=2)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.valid_to < self.valid_from:
            raise ValueError("valid_to must not be before valid_from")
        types = [rate.room_type.casefold() for rate in self.rates]
        if len(set(types)) != len(types):
            raise ValueError("one rate per room type")
        return self


class AgreementRead(AgreementInput):
    model_config = ConfigDict(from_attributes=True, extra="ignore")

    id: uuid.UUID
    client_id: uuid.UUID


class RequisitesInput(BaseModel):
    """Реквизиты для счёта (§3, spec 0100 §5). ИИК — казахстанский IBAN (KZ, 20 знаков), БИК —
    8 или 11 знаков; пробелы из скопированного текста убираются, буквы — заглавные."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    legal_address: str = Field(min_length=1, max_length=500)
    iik: str = Field(pattern=r"^KZ[0-9]{2}[0-9A-Z]{16}$")
    bik: str = Field(pattern=r"^[A-Z0-9]{8}([A-Z0-9]{3})?$")
    bank_name: str = Field(min_length=1, max_length=255)

    @field_validator("iik", "bik", mode="before")
    @classmethod
    def _compact_upper(cls, value: object) -> object:
        return "".join(value.split()).upper() if isinstance(value, str) else value


class RequisitesRead(RequisitesInput):
    """«Проверено бухгалтером: {кто}, {когда}» · «Не проверено»; код контрагента 1С — #1520."""

    model_config = ConfigDict(from_attributes=True, extra="ignore")

    client_id: uuid.UUID
    onec_counterparty_code: str | None
    verified_at: datetime | None
    verified_by_user_id: uuid.UUID | None
    updated_at: datetime
    updated_by_user_id: uuid.UUID

    @property
    def verified(self) -> bool:
        return self.verified_at is not None
