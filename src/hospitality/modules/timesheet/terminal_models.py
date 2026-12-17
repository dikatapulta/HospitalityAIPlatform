"""ORM-модель состояния терминалов отеля (spec 0096 §8; #1481).

Строка на терминал: что адаптер сказал о нём при последнем опросе и какие эпизоды наблюдения
сейчас идут — «молчит», «журнал очищен», «часы расходятся». Пишет только проход синхронизации
воркера (`terminals.py`); кабинет читает её для плашек и терминал не опрашивает. ПД нет: ключ
и название терминала, время и флаги. Канон RLS — `TenantIsolationCanary`, миграция 0111.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from hospitality.shared.db import Base, UTCDateTime
from hospitality.shared.ports.time_clock import MAX_TERMINAL_KEY_LENGTH
from hospitality.shared.tenancy import current_tenant_id

MAX_FAILURE_LENGTH = 16


class TimesheetTerminal(Base):
    """Терминал отеля глазами сервера.

    `last_seen_at` — когда терминал последний раз отвечал (`None` — ни разу с `first_seen_at`):
    от него считается молчание. `*_alerted_at` и `log_cleared_at` — начало идущего эпизода,
    о котором команде уже сказано; `None` — эпизода нет.
    """

    __tablename__ = "timesheet_terminals"

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True, default=current_tenant_id
    )
    terminal_key: Mapped[str] = mapped_column(String(MAX_TERMINAL_KEY_LENGTH), primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    responding: Mapped[bool] = mapped_column(Boolean)
    # `TerminalFailure` адаптера; `None` при `responding=False` — источник не ответил вовсе.
    failure: Mapped[str | None] = mapped_column(String(MAX_FAILURE_LENGTH))
    # Последнее известное расхождение часов: опрос без него прежнее не стирает.
    clock_drift_seconds: Mapped[int | None] = mapped_column(Integer)
    first_seen_at: Mapped[datetime] = mapped_column(UTCDateTime())
    last_seen_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    checked_at: Mapped[datetime] = mapped_column(UTCDateTime())
    silent_alerted_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    log_cleared_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    drift_alerted_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
