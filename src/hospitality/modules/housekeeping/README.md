# housekeeping — уборка номера после выезда

## Назначение

Путь одного номера от выезда до «готов к заселению» ([spec 0046](../../../../docs/specs/0046-checkout-turnover.md),
issue #476): ресепшен отмечает выезд по номеру комнаты, хаускипинг проверяет (с
замечанием или без), убирает, старший хаускипинга принимает. Отдельный модуль, а не
категория заявок — [ADR-021](../../../../docs/adr/ADR-021-room-turnover-module.md): путь
рождает факт выезда, а не просьба, он живёт по номеру комнаты и у него есть приёмка;
100–150 выездов в сутки не должны занимать дневные номера и отчёты заявок.

Кабинет ведёт работу, а не статус номера — тот остаётся в OPERA у менеджера
хаускипинга (NG-2). Модуль не знает ни о ролях, ни о Stay: кто какой шаг вправе
нажать и выселение гостя — забота кабинета (`staff_portal/turnovers.py`); здесь —
порядок шагов и запись «кто/когда».

## Состав

| Файл | Что даёт |
| --- | --- |
| `models.py` | `RoomTurnover` (тенантная, RLS-канон, миграция 0035), `TurnoverStatus`; partial UNIQUE «один открытый путь на номер»; `FloorAssignment` — раздача этажей (миграция 0047), `FLOOR_MIN`/`FLOOR_MAX` |
| `floors.py` | Этаж номера `floor_of_room` (правило — `shared/rooms.py`, там же его SQL-форма для лент заявок, #856), чтение и замена раздачи этажей ([spec 0053](../../../../docs/specs/0053-housekeeping-floors.md)) |
| `service.py` | `report_checkout`, `change_turnover_status` с картой `TURNOVER_TRANSITIONS`, «срочно к часу» `set_turnover_deadline`, чтения доски, «сегодня убрано», ретеншн замечаний; коды ошибок |
| `schemas.py` | `RoomTurnoverRead`, `TurnoverReport`, `CleanedByStaff`; `ActingUser` — реэкспорт `StaffActor` |
| `events.py` | `room_turnover.reported`, `room_turnover.status_changed` |
| `api.py` | Публичный интерфейс (единственная точка входа извне) |
| `erased_staff.py` | `clear_erased_staff_names(user_ids)` — снимки имён стёртых учёток на шести шагах пути номера → NULL, их раздача этажей удаляется ([spec 0105](../../../../docs/specs/0105-erased-staff-anonymization.md) §2.2; зовёт `channels/common/retention_staff.py`) |
| `tests/` | Шаги и порядок, повторная отметка в окне и за ним, гонки (две отметки; закрытие забытого пути против «Принять»), изоляция тенантов, границы списков и счёта, ретеншн; «срочно к часу» — `test_deadline.py` |

## Публичный API

- `report_checkout(room_number, *, acting_user=None) -> TurnoverReport` — новый путь в
  `reported` + `room_turnover.reported`. У номера уже есть открытый путь, отмеченный не
  раньше `DUPLICATE_REPORT_WINDOW` (6 ч), — он и возвращается (`created=False`), без строки
  и события. Открытый путь старше окна — забытый путь прошлого проживания: закрывается
  отменой без «кто» (`room_turnover.status_changed`, warning `room_turnover_stale_closed`)
  под `FOR UPDATE`, и выезд открывает новый путь (spec 0046 §3). Гонку двух отметок решает
  partial UNIQUE: проигравший перечитывает путь победителя.
- `change_turnover_status(turnover_id, status, *, acting_user=None, inspection_note=None)
  -> RoomTurnoverRead` — следующий шаг под `FOR UPDATE` + `room_turnover.status_changed`.
  Порядок строгий: `reported → inspected → cleaning → cleaned → ready`; `cancelled` — из
  любого открытого. Не по порядку — `ERR-HOUSEKEEPING-002` (409), нет пути —
  `ERR-HOUSEKEEPING-001` (404). «Когда» пишется всегда, «кто» — только с личностью
  (канон spec 0035 §3). `inspection_note` — только на переходе в `inspected`.
- `set_turnover_deadline(turnover_id, needed_by: datetime | None) -> RoomTurnoverRead` —
  «срочно к часу» ([spec 0062](../../../../docs/specs/0062-housekeeping-urgent-and-extensions.md)
  §2): момент «номер нужен к» под `FOR UPDATE`, `None` снимает метку. Только открытый
  путь — иначе `ERR-HOUSEKEEPING-002` (409); момент не позже текущего —
  `ERR-HOUSEKEEPING-007` (422). Лог `room_turnover_deadline_set` (`cleared`); событий нет —
  метка нужна только доске (NG-2). Кто поставил — не хранится.
- `get_turnover(turnover_id)`; `list_open_turnovers(*, limit)` — открытые, давние сверху,
  упёрлись в `limit` — WARNING `open_turnover_scan_truncated` (#971: свежий выезд не виден
  ни на доске, ни в сигнале); `list_turnovers_ready_since(ready_after, *, limit)` — принятые с границы, свежие сверху
  (полночь отеля считает вызывающий).
- `count_cleaned_since(cleaned_after) -> list[CleanedByStaff]` — кто сколько раз нажал
  «Убрано» с границы, без отменённых путей.
- `clear_expired_inspection_notes(*, created_before) -> int` — замечания старше границы →
  NULL (spec 0046 §8; зовёт `channels/common/retention.py`). Идемпотентна.
- `TURNOVER_TRANSITIONS`, `OPEN_TURNOVER_STATUSES`, `TurnoverStatus` — для подписей и
  кнопок кабинета; `DUPLICATE_REPORT_WINDOW` — окно дубля отметки (тесты).
- **Этажи** (spec 0053, #478): `floor_of_room(room) -> int | None` — номер из 3–4 цифр без
  двух последних (704 → 7), этаж 1–99 (`FLOOR_MIN`/`FLOOR_MAX`), иначе None — «вся служба»;
  `list_floor_assignments() -> list[FloorAssignmentRead]` — раздача отеля;
  `replace_floor_assignments(floors_by_user) -> int` — «Сохранить раздачу»: строки отеля
  заменяются целиком под `LOCK TABLE … EXCLUSIVE` (два сохранения не смешиваются, чтение не
  ждёт). Кто из сотрудников активен и в службе уборки, модуль не знает — строки фильтрует и
  проверяет кабинет (`staff_portal/floors.py`).

## События

- Публикует: `room_turnover.reported` (`turnover_id`, `room_number`),
  `room_turnover.status_changed` (+ `old_status`, `new_status`). Имён и замечания в
  payload нет. Подписчиков пока нет — вход будущей синхронизации с OPERA через порт PMS.
- Потребляет: ничего.

## Таблицы

`room_turnovers` (миграция 0035, RLS-канон 0002): номер, статус, замечание, по каждому
шагу — момент, FK на `users` (`ON DELETE SET NULL`) и снапшот имени; `needed_by_at` —
«срочно к часу» (миграция 0054), NULL — метки нет. Partial UNIQUE
`uq_room_turnovers_tenant_room_open` по открытым статусам. PII — строки в
`docs/PII_REGISTRY.md`.

`housekeeping_floor_assignments` (миграция 0047, RLS-канон 0002): `user_id` (FK `users`
ON DELETE CASCADE), `floor` (CHECK 1–99), `assigned_at`; PK `(tenant_id, user_id, floor)`.
Текущее состояние раздачи, не история; кто раздал — не хранится. PII — строка в реестре.

## Зависимости

Внутренние: `hospitality.shared` (Base/UTCDateTime/utc_now, session_scope,
DomainEvent/publish, AppError, логирование), `hospitality.platform.staff_actions`
(`StaffActor` — личность сотрудника). Внешних сверх общих нет.

## Типовые сценарии изменения

- Новый шаг пути → значение `TurnoverStatus`, строка карты `TURNOVER_TRANSITIONS`, колонки
  шага миграцией, ветка `_stamp_step`, условие partial UNIQUE в модели и миграции —
  оба места разом.
- Синхронизация с OPERA → подписчик `room_turnover.status_changed` в composition root
  воркера, вызов порта PMS (P-3); модуль не меняется.
- Исключения нумерации этажей («Люкс» → 26) → настройка отеля и её чтение в
  `floor_of_room`; сегодня номер без этажа зовёт всю службу (spec 0053 §3).
