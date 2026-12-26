# guests — гости, проживания, привязка гостя к Stay

## Назначение

Доменный модуль гостевой идентичности (FOUNDATION §5.1: «гости, проживания,
профили»; ADR-008 §3–§4, spec 0027, spec 0033 §6): `Guest` и его
идентификаторы в каналах, `Stay` — источник истины про доступ гостя, per-stay
код заселения, ссылка привязки (QR листка гостю) и гостевые сессии. Модуль не знает о
каналах и AI (R-5): проверку кода/ссылки и выдачу сессии зовут каналы
(`channels/web`, `channels/telegram` — spec 0074, `channels/whatsapp` — spec 0102), заселение и операции над Stay —
кабинет персонала (`staff_portal`, #48) и CLI (`tools/checkin`). Ссылку заезда к Stay
привязывает модуль `prearrival` ([spec 0101](../../../../docs/specs/0101-self-checkin-ladder.md)
§4): он зовёт `attach_arrival_link` и считает неверные номера комнаты, `guests` о нём не знает.

Инварианты (ADR-008): секреты в БД — только хэши (код — bcrypt, токены —
SHA-256); срок жизни кода и сессий производен от Stay — продление/переселение/
ранний выезд правят Stay, доступ следует автоматически; валидность сессии
перепроверяется на каждом действии («истёкшая сессия не может действовать»,
DoD #79); после выезда доступ гаснет без grace-периода (Q8).

Код заселения — **6 цифр** (spec 0033 Ф-2, решение 30.07.2026): надёжнее
рукописно и по телефону. Пространство 10⁶ держат bcrypt + rate-limit по
(tenant, room), а основной путь привязки — QR листка вовсе без ввода.

## Состав

| Файл | Что даёт |
| --- | --- |
| `models.py` | `Guest`, `GuestIdentity`, `Stay` (с `source` и номером брони Opera), `StayAccessCode`, `StayBindLink`, `GuestSession`, `ConsentRecord`, `PmsSyncState` (все — RLS-канон 0002) |
| `service.py` | Заселение/выезд/перевыпуск кода (гасят и ссылки привязки); переселение/продление; привязка тройкой тенант+комната+код; общий путь рождения идентичности и сессии; резолв сессии; счётчик привязок |
| `expiry.py` | Просроченные Stay (spec 0043): автовыезд по запасу тенанта шагом воркера (тем же `close_stay`, что ручной выезд, строка `FOR UPDATE SKIP LOCKED`) и выборка «Не выехали в срок» для кабинета |
| `pms_plan.py` | Сверка со снимком PMS (spec 0058 §2.2–§2.3): чистая функция «снимок + активные Stay → план» — заезды, усыновление ручного Stay, переселения, сроки, выезды со второго пропуска, защита от массового закрытия, расхождения |
| `pms_apply.py` | Шаги плана по одному Stay в транзакции тем же путём, что кабинет (`open_stay`, `close_stay`, `FOR UPDATE` с перепроверкой), журнал «автоматически» |
| `pms_sync.py` | Шаг воркера `sync_stays_from_pms`: тенанты с `pms_source: opera_report`, снимок из порта PMS, повтор снимка — ноль действий, конец прогона одной транзакцией, алерты ERR-GUESTS-009/010, метрики |
| `pms_status.py` | Состояние выгрузки Opera для кабинета (spec 0058 §2.5): последний снимок из порта, придержанные выезды и расхождения из `pms_sync_state`; порог «устарел» (три интервала) — один на полосу кабинета и алерт ERR-GUESTS-010 |
| `extension.py` | Что бот знает о продлении ([spec 0059](../../../../docs/specs/0059-stay-extension-availability.md) §2.3): Stay гостя + последний файл свободных номеров из порта PMS → дата выезда, до какой ночи файл знает и ночи без мест; иначе — `None` (бот как v1) |
| `arrivals.py` | Заселения за отрезок времени для кабинета «Заселены за день» (#832): Stay любого статуса и подключался ли гость (сессия, в том числе погашенная выездом) |
| `logins.py` | Подключения гостей за отрезок времени — новые гостевые сессии, число «пульса пользы» (spec 0035 §8.1, #1050) |
| `identity_rooms.py` | Комната идентичности гостя для раздела «Диалоги» кабинета ([spec 0067](../../../../docs/specs/0067-staff-conversations.md) §2.1): идентичность → сессия → Stay, и обратно — идентичности привязок к проживаниям номера (фильтр «Комната») |
| `swap.py` | Обмен комнатами двух активных Stay (#237): обе строки под блокировкой, одной транзакцией через временный номер со «/» |
| `bindlink.py` | Ссылка привязки с листка: выпуск (в БД — SHA-256 токена) и привязка по ней тем же путём, что код; срок — от Stay, многоразова; повторное сканирование из браузера с сессией того же Stay — прежняя идентичность (#223) |
| `arrival_links.py` | Ссылка заезда модуля `prearrival` становится доступом ([spec 0101](../../../../docs/specs/0101-self-checkin-ladder.md) §4): `attach_arrival_link` — активный Stay брони в названной комнате, хэш ссылки строкой `stay_bind_links` с `ask_room` (активный код — под `FOR SHARE`: перевыпуск в пути ждёт вставки или она — его), сессия тем же путём, что код; брони в доме и живые Stay — для сверки и срока приглашений; `arrival_link_hashes` — чем гость вошёл |
| `schemas.py` | Pydantic-границы: `StayCheckIn(Result)`, `GuestSessionStart/Bind/Grant`, `ArrivalLinkAttach(Result)`, `ArrivalAttachOutcome`, `ActiveGuestSession`, `StayRead`, `StayArrival`, `PmsDiscrepancy`, `PmsStatus`, `StayExtensionOutlook` |
| `events.py` | `stay.checked_in` / `stay.checked_out` (подписчиков в серии 0027 нет) |
| `consent_records.py` | Запись о согласии гостя ([spec 0032](../../../../docs/specs/0032-guest-text-retention.md) §6): строка `consent_records` при каждой привязке к Stay (той же транзакцией, что сессия) и `record_consent_evidence` для согласия до привязки (consent-gate Telegram) |
| `stay_retention.py` | Срок хранения данных о проживании (spec 0032 §6): `delete_expired_stay_data` — Stay с выездом старше границы, гости без Stay, записи о согласии старше своего срока; идентичность с сессией на живом Stay другого гостя переезжает к нему |
| `api.py` | Публичный интерфейс (единственная точка входа извне) |

## Публичный API

- `check_in(StayCheckIn) -> StayCheckInResult` — Guest + Stay(`checked_in`,
  `guests_count`) + код одной транзакцией; plaintext кода возвращается РОВНО
  ОДИН РАЗ. Комната с активным Stay — `ERR-GUESTS-002` (409). Номер комнаты
  схема не принимает со «/» (`ROOM_NUMBER_PATTERN` в `api.py`, #359): маршрут
  чата комнаты веб-канала не совпадает с таким адресом даже при `%2F` — гость
  получил бы 404. Тот же запрет — у строки снимка PMS и у «Переселить» кабинета.
- `reissue_access_code(stay_id) -> str` — новый код гасит старый и все ссылки
  привязки Stay (потерянный листок умирает целиком); привязки и сессии живут.
  `check_out(stay_id) -> StayRead` — выезд: код, ссылки и сессии гаснут.
  `move_stay(stay_id, room) -> StayRead` — переселение (занятая комната —
  `ERR-GUESTS-002`); `swap_stay_rooms(stay_id, room) -> StayRead` — обмен
  комнатами с активным Stay комнаты `room` (#237, аудит 05.08 Г-6): partial unique
  не мешает, журнал — два «Переселения»; гостя там уже нет — `ERR-GUESTS-001`; `extend_stay(stay_id, check_out_at) -> StayRead` — правка
  срока (прошлое — `ERR-GUESTS-004`, 422); `set_checkout_time(stay_id,
  check_out_at) -> StayRead` — поздний выезд и «Вернуть выезд в 12:00» тем же
  путём, другой строкой журнала (`stay_checkout_time_changed`; час и день
  считает кабинет, [spec 0060](../../../../docs/specs/0060-late-checkout.md) §3);
  доступ гостя во всех случаях следует за Stay сам. Все — `ERR-GUESTS-001` (404),
  если активного Stay нет. Все семь (заселение, перевыпуск, выезд, переселение,
  обмен, продление, время выезда) принимают
  kw-only `acting_user: StaffActor | None` — сотрудник кабинета: строка
  журнала изменений той же транзакцией (spec 0041 §2.2; снапшот — комната,
  у переселения откуда и куда, имени гостя нет). `extend_stay` принимает и
  `nights` — число ночей для журнала явно, а не разницей сроков: у
  просроченного Stay новый срок считается от сегодня. `None` (CLI) — журнал
  не пишется. Срок вырос — `extend_stay` и сверка Opera (`apply_extend`) пишут
  `extended_at`/`extended_from` (когда и с какого срока, `StayRead`; миграция
  0055, [spec 0062](../../../../docs/specs/0062-housekeeping-urgent-and-extensions.md)
  §3): ранний выезд из Opera и `set_checkout_time` их не трогают.
- `issue_bind_link(stay_id) -> str` — ссылка привязки для QR листка (spec
  0033 §6, #354): plaintext токена — РОВНО ОДИН РАЗ, в БД SHA-256. Своего
  срока нет — действует, пока Stay в `checked_in` и `now < check_out_at`;
  повторный выпуск прежние ссылки не гасит. Нет активного Stay —
  `ERR-GUESTS-001`. Rate-limit'ы — забота вызывающих (кабинет/канал).
- `start_guest_session(GuestSessionStart) -> GuestSessionGrant | None` —
  привязка по коду: активный Stay комнаты → bcrypt-verify → новая
  `GuestIdentity` + `GuestSession`. Любой невалидный исход — `None` без
  уточнения причины (перечисление комнат запрещено). Rate-limit ввода — забота
  канала (spec 0027 §3.3). bcrypt — вне транзакции и не больше двух разом на
  процесс (`shared/hash_slots.py`, #1765): первая транзакция читает Stay и хэш,
  вторая пишет привязку, сверив, что проверенный код не погашен (иначе `None`,
  в лог — `code_changed`). Место не освободилось — `HashBusyError`
  (`ERR-PLATFORM-015`): канал отвечает гостю «попробуйте через минуту».
- `start_guest_session_by_bind_link(GuestSessionBind) -> GuestSessionGrant |
  None` — привязка по токену с листка (многоразово): ссылка, её Stay и срок
  проверяются одним запросом с рождением сессии; дальше ТОТ ЖЕ путь, что у
  кода (P-12). Погашена, чужой тенант, Stay погас — `None`.
  `GuestSessionBind.current_session_token` — сессия, которую браузер уже держит:
  живая и того же Stay — новая сессия встаёт на её идентичность, и гость
  возвращается в свой диалог (#223, лог `guest_session_started` с
  `kept_identity=True`); другая, отозванная или мусор — привязка как без неё.
  Строка ссылки заезда (`ask_room`) без такой сессии — `None`: новое устройство
  входит номером комнаты.
- `attach_arrival_link(ArrivalLinkAttach) -> ArrivalLinkAttachResult` — привязка ссылки
  заезда (spec 0101 §4 п. 2–4, зовёт `prearrival`): активный Stay брони
  (`pms_booking_ref`) нет — `not_in_house`; есть, но не в названной комнате — `wrong_room`
  (попытки считает `prearrival`); код Stay перевыпускался или эта строка у Stay погашена —
  `refused`; иначе хэш ссылки — строкой `stay_bind_links` с `ask_room = true`
  (`ON CONFLICT DO NOTHING`: два устройства разом входят оба), сессия и согласие — тем же
  путём, что код, живая сессия того же Stay — прежняя идентичность; `attached` с
  `GuestSessionGrant`. Дальше — канон ссылки привязки: выезд и перевыпуск кода её гасят.
- `arrival_link_hashes(stay_id) -> frozenset[str]` — хэши ссылок заезда, которыми гость вошёл
  в это проживание, и погашенные тоже: по ним `prearrival` узнаёт, листок это был или письмо.
- `booking_refs_in_house(refs) -> frozenset[str]` — брони списка с Stay в `checked_in`
  (сверка заездов); `existing_stay_ids(ids) -> frozenset[UUID]` — ещё не удалённые Stay
  (срок приглашения от выезда).
- `resolve_session(token) -> ActiveGuestSession | None` — валидность на каждом
  действии; `None` — канал отвечает статическим auth-only ответом.
- `resolve_identity_session(kind, external_id) -> ActiveGuestSession | None` —
  то же для канала без токена (Telegram: идентичность — chat_id, spec 0074 §2):
  самая свежая живая сессия идентичности по тем же правилам, что у
  `resolve_session`.
- `rooms_for_identities(identity_ids) -> dict[UUID, str]` / `identities_in_room(room)
  -> list[UUID]` — комната веб-диалога для раздела «Диалоги» кабинета (spec 0067
  §2.1): идентичность → её сессия → Stay, номер — текущий номер проживания;
  выехавшие проживания в счёт (переписка живёт дольше проживания).
- `find_active_stay(room)` / `get_active_stay(stay_id)` / `list_active_stays()`
  — взгляд ПЕРСОНАЛА: `checked_in` без фильтра по сроку (просроченный Stay
  занимает комнату и обязан быть видимым); гостевая привязка, наоборот, срок
  проверяет. `list_overdue_stays()` — `checked_in` со сроком в прошлом,
  давние сверху, до 100 (список кабинета, spec 0043 §2.5).
  `list_stays_leaving_between(after, before)` — `checked_in` со сроком строго
  между границами, по сроку и номеру, до 100 (доска «Поздний выезд сегодня»,
  spec 0060 §2.3). `list_recent_extensions(since)` — `checked_in`, продлённые
  не раньше `since`, по номеру, до 200 (доска выездов, spec 0062 §3: что из них
  важно хаускипингу, решает кабинет).
  `list_stays_checked_in_between(start, end) -> list[StayArrival]` — Stay любого
  статуса с `check_in_at` в `[start, end)`, свежие сверху, до 300 (больше — WARNING
  `stay_arrivals_truncated`); `guest_connected` — хоть одна сессия, включая погашенные
  выездом (список кабинета «Заселены за день», #832: границы — сутки отеля, их считает кабинет).
  `count_stays_checked_in_between(start, end) -> int` — число таких Stay без потолка: счётчик
  «Проживания» ведомости подписки (spec 0097 §2.1, окно — месяц отеля от вызывающего).
  `count_stay_sessions(stay_id)` — живые привязки (индикатор
  «гость подключился»). `count_guest_logins(*, created_after, created_before)` — новые
  гостевые сессии отеля в полуоткрытом окне, веб и Telegram (`logins.py`, «пульс пользы»
  копии сводки основателю, spec 0035 §8.1). `format_access_code(code)`, `WEB_IDENTITY_KIND` — для
  кабинета, CLI и канала web. Гонка перевыпусков — `ERR-GUESTS-003` (409).

- `close_overdue_stays() -> int` — один прогон автовыезда по всем
  настроенным тенантам (зовёт воркер, spec 0043 §2.2): Stay, у которого с
  `check_out_at` прошло `TenantConfig.stay_auto_checkout_grace_hours`
  (умолчание 2, `null` — выключено), закрывается тем же путём, что
  `check_out` (код, ссылки, сессии гаснут, `stay.checked_out`), строка журнала
  «Выезд по сроку» — без личности. Гостю ничего не меняет: доступ погас ещё в
  `check_out_at`. Сбой прогона — `ERR-GUESTS-007`. Выезд, продление и переселение
  берут строку `FOR UPDATE`: «Продлить» в секунду автовыезда либо успевает,
  либо получает `ERR-GUESTS-001`.

- `sync_stays_from_pms(*, alert_sender=None) -> int` — один прогон сверки
  проживаний со снимком Opera ([spec 0058](../../../../docs/specs/0058-pms-stay-sync.md)
  §2.2, ADR-004; зовёт воркер раз в `WORKER_PMS_SYNC_INTERVAL_SECONDS`, 60 с). Только
  у тенанта с `TenantConfig.pms_source: opera_report`; снимок — порт `PmsPort`.
  Новая бронь — `check_in` с `source=pms` (plaintext кода никто не видит: листок —
  выпуском QR, код — перевыпуском); ручной Stay этой брони (дата заезда — `arrival`
  или следующий день) усыновляется — код и сессии живут; иная комната — переселение,
  иная дата выезда — срок (`departure` + `stay_checkout_hour`); нет в двух
  применённых снимках подряд — выезд. Ручной Stay снимок не закрывает никогда. Выездов
  больше 20 % PMS-Stay и больше десяти — придержаны (ERR-GUESTS-009). Что применить
  нельзя — расхождение в `pms_sync_state.discrepancies` (`PmsDiscrepancy`), Stay не
  тронут. Снимок старше трёх интервалов — ERR-GUESTS-010. Сбой — ERR-GUESTS-008.
  Журнал — пять действий `stay_pms_*` «автоматически». `refresh_pms_snapshot_age_metrics()`
  — возраст снимка в `/metrics` (обновлятор scrape, подключает `app.py`).
- `get_pms_status(*, interval_minutes) -> PmsStatus` — что видит ресепшен о
  выгрузке Opera текущего тенанта (spec 0058 §2.5): момент последнего снимка (None —
  ещё не приходили), устарел ли он (старше трёх интервалов), число придержанных
  выездов и расхождения последнего применённого снимка; `last_applied_at` — когда
  сверка последний раз применила снимок (None — ни разу), `applied_stale` — раньше
  трёх интервалов назад (доска «Номера» верит «свободен» только свежему применённому,
  [spec 0061](../../../../docs/specs/0061-room-board.md) §3). Кабинет зовёт только у
  тенанта с `pms_source: opera_report`. `missing_from_pms(stay, status) -> bool` —
  ручной Stay, которого Opera не связала, хотя снимок взят позже заезда больше чем
  на три интервала (строка карточки «Нет в выгрузке Opera»). `StaySource`,
  `PmsDiscrepancy(Kind)` — тоже для кабинета.
- `get_extension_outlook(stay_id, *, now=None) -> StayExtensionOutlook | None` —
  что бот знает о продлении Stay гостя текущего тенанта
  ([spec 0059](../../../../docs/specs/0059-stay-extension-availability.md) §2.3): `today`
  и `departure` (даты по поясу отеля), `checkout_hour` (час выезда самого Stay),
  `updated_at` (когда принят файл, UTC), `known_through` (последняя ночь файла) и
  `full_nights` — ночи с `departure` по `known_through` без свободных номеров. Файл —
  `fetch_availability` порта PMS. `None` — бот ведёт себя как v1: у отеля не
  `pms_source: opera_report` или конфиг не читается, Stay не `checked_in` или срок вышел
  (как у гостевой сессии), файла нет, он старше `AVAILABILITY_MAX_AGE` (60 минут) или не
  покрывает ночь выезда. Лог `stay_extension_outlook` — исход классом (`free`,
  `full_nights`, `not_opera`, `stay_inactive`, `no_file`, `stale`, `not_covered`,
  `config_unavailable`), без дат и комнаты.

- `delete_expired_stay_data(*, checked_out_before, consents_before) -> StayDataRetentionStats`
  — ретеншн данных о проживании текущего тенанта
  ([spec 0032](../../../../docs/specs/0032-guest-text-retention.md) §6), зовёт проход
  ретеншна канального ядра. Удаляет Stay с `check_out_at` старше границы при любом
  статусе (каскадом — коды, ссылки привязки, сессии), гостей без Stay, заведённых
  раньше границы (каскадом — идентичности), и записи о согласии старше
  `consents_before`. Идентичность уходящего гостя, у которой есть сессия на уцелевшем
  Stay другого гостя (чат Telegram вернувшегося гостя), переезжает к этому гостю и
  не удаляется. `deleted_identity_ids` — удалённые идентичности: по ним канал обнуляет
  ссылки своих диалогов. Идемпотентна; за прогон — не больше 1000 гостей, остаток
  подбирает следующий.
- `record_consent_evidence(*, channel, consent_version, consent_at) -> None` — запись о
  согласии, данном вне привязки к Stay (consent-gate Telegram): комнаты и дат в ней
  нет. Канал зовёт её ДО отметки согласия на диалоге. Согласие при привязке (код,
  ссылка с листка) пишет сама привязка — отдельного вызова не нужно.

## События

- Публикует: `stay.checked_in`, `stay.checked_out` (payload: `stay_id`,
  `room_number`; кода в payload нет никогда). Потребляет: ничего.

## Таблицы

Миграции `0014` + `0019` + `0027` + `0051` + `0055` + `0082` + `0132` (все — тенантные, RLS-канон 0002;
PII — см. `docs/PII_REGISTRY.md`):

- `guests` — человек; `display_name` (PII, nullable).
- `guest_identities` — идентификатор в канале; UNIQUE
  `(tenant_id, kind, external_id)`; kinds: `telegram|whatsapp|web|phone|email|pms`
  (создаются `web`, `telegram` и `whatsapp`; у `whatsapp` `external_id` — ключ чата
  `wa-…`, а не номер телефона — spec 0102 §3).
- `stays` — проживание; partial UNIQUE «один активный Stay на комнату»
  (`uq_stays_tenant_room_checked_in`); `guests_count` (0019; кнопки «1–4» и
  поле «другое» кабинета, `--guests` CLI; потолок `MAX_GUESTS_PER_STAY` в
  `api.py`; вход квот #124). `source` (`manual` | `pms`), `pms_booking_ref` (ПД,
  partial UNIQUE среди активных Stay тенанта; CHECK: номер есть ровно у `pms`) и
  `pms_missed_snapshots` — 0051, spec 0058. `extended_at`, `extended_from` —
  последнее продление (0055, spec 0062 §3): даты проживания, как `check_out_at`.
- `stay_access_codes` — bcrypt-хэш кода; partial UNIQUE «один активный код
  на Stay».
- `stay_bind_links` — ссылки привязки (0027): SHA-256-хэш токена, UNIQUE
  `(tenant_id, token_hash)`, `revoked_at`; своего срока нет — его даёт Stay.
  Активных ссылок у Stay может быть несколько. `ask_room` (0132, spec 0101 §4) — строка
  ссылки заезда: новое устройство — только с номером комнаты.
- `pms_sync_state` — строка тенанта (0051): применённый `source_id` снимка, когда,
  придержанные выезды, расхождения (JSONB-массив, ПД), эпизод алерта «снимок устарел».
- `guest_sessions` — SHA-256-хэш токена, `consent_at`/`consent_version`
  (юраудит 22.07), `last_used_at` (обновляется лениво, раз в ~5 минут).
- `consent_records` — запись о согласии (0082, spec 0032 §6), только вставка: `channel`,
  `consent_at`, `consent_version`, `room_number`, `check_in_at`, `check_out_at` (снимок
  Stay в момент согласия; у согласия Telegram до ввода кода — `NULL`). Имени и
  идентификатора чата нет. Живёт `consent_record_retention_days` (3 года) и
  переживает Stay; согласия, данные до миграции, перенесены бэкфиллом.

Срок хранения: `stays` и `guests` со всем, что уходит за ними каскадом, удаляются
через `messages_retention_days` (90) после выезда — `stay_retention.py`.

## Зависимости

Внутренние: `hospitality.shared` (Base/UTCDateTime/utc_now, session_scope,
DomainEvent/publish, AppError, логирование, метрики; порт `PmsPort` и тракт алертов —
сверка, spec 0058; свободные номера того же порта — продление, spec 0059), `hospitality.platform.staff_actions`
(журнал изменений кабинета, spec 0041), `hospitality.platform.config` (запас
автовыезда и список тенантов для прогона, spec 0043). Внешние сверх общих: `bcrypt`
(хэш кода заселения — пространство 10⁶ мало́ для SHA-256, spec 0027 §1.2 /
0033 Ф-2).

## Типовые сценарии изменения

- Новый канал привязки → канал зовёт `start_guest_session` со своим
  `identity_kind`/`external_id` (так сделан Telegram, spec 0074); канал без
  токена опознаёт гостя `resolve_identity_session`; модуль не меняется.
- Слияние дубликатов Guest → перевешивание `guest_id` у `GuestIdentity`
  (модель готова; автоматика — отдельная задача, ADR-008).
- `expected`/`cancelled` статусы Stay → новые сервисные функции; жизненный цикл
  уже в `StayStatus`. Сверка PMS их не заводит (ADR-004 п. 8).
- Второй источник проживаний (другая PMS) → второй адаптер порта `PmsPort`; сверка
  не меняется.
- Новая PII-колонка → миграция + строка в `docs/PII_REGISTRY.md` в том же PR
  (§9).
