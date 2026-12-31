# platform — тенанты, пользователи, staff-идентичность, конфигурация (kernel)

<!-- CANONICAL: первый полный паспорт модуля (R-4, Task 0011). Новые модули
копируют СТРУКТУРУ этого файла: назначение → состав → публичный API →
события → таблицы → зависимости → типовые сценарии изменения. -->

## Назначение

Корневой модуль платформы: реестр тенантов и их конфигурация; пользователи
(staff-идентичность ADR-008 §1: User/членства/сессии/инвайты — spec 0033,
серия #48); в следующих задачах — RBAC v1, аудит, фиче-флаги, лимиты на
тенанта (FOUNDATION §5.1, ADR-003). Слой kernel: доменные модули (`modules/`)
опираются на `platform`, обратное запрещено.

## Состав

| Файл | Что даёт | Задача |
| --- | --- | --- |
| `models.py` | `Tenant` — единица изоляции данных и конфигурации (GLOSSARY); `TenantIsolationCanary` — канонический образец тенантной таблицы | 0008/0009 |
| `events.py` | CANONICAL: `CanaryCreated` + `echo_canary_created` — образец доменного события и идемпотентного подписчика (P-6, P-8) | 0010 |
| `config.py` | CANONICAL: конфигурация тенанта — вход и путь чтения-записи: `load_tenant_config`/`store_tenant_config`/`mutate_tenant_config`, коды ERR-PLATFORM-004…006; реэкспорт схемы `TenantConfig`, её под-схем и констант — снаружи всё берут отсюда (#340) | 0011, #340 |
| `config_schema.py` | Схема `TenantConfig` со `schema_version` (§6): поля конфига, проверки, связывающие поля разных частей (`guest_feedback_enabled` требует службу эскалаций, `budgets_enabled` — `memos_enabled`), `tzinfo`, `active_hotel_facts`, `room_service_catalog`, `stay_auto_checkout_grace`. Новое поле без своего файла — сюда | #340 |
| `request_config.py` | Поля конфига о заявках и персонале с их проверками и правилами — `RequestSettings`, которую наследует `TenantConfig` (форма плоская, в JSONB поля на верхнем уровне): чаты служб (spec 0026), служба эскалаций (spec 0039 §2.3), сроки напоминаний и «долго в работе» (spec 0028), подъём по напоминанию гостя (spec 0070 §6), подсказки служб (#123), утренняя сводка (spec 0035 §8); `staff_chat_for`, `staff_chat_ids`, `reminder_delay_for`, `stalled_delay_for`, `escalation_choice_missing`, `daily_summary_at` | #340 |
| `hotel_profile.py` | Кто и где отель, из файла профиля: `HotelProfile` (город, страна), `DataOwner` — юрлицо, собственник данных гостей, публикуется страницей политики отеля (spec 0029 §11), `ActExecutor` — исполнитель в АВР (spec 0086 Р-4), `ConciergeCity` — город погоды консьержа (spec 0084) | #340, #948 |
| `hotel_facts.py` | Справочник отеля ([spec 0036](../../../docs/specs/0036-hotel-knowledge-v0.md) §3, §4): `HotelFact`, пределы (30 фактов, тема 40, ответ 300, всего 3000 знаков), `HOTEL_FACT_LINE_BREAK`, `hotel_facts_total_chars`, `ensure_valid_hotel_facts`, правило «просрочен» `active_hotel_facts` — по поясу отеля, последний день включительно | #211, #341, #340 |
| `room_service_config.py` | Room service ([spec 0038](../../../docs/specs/0038-room-service.md) Р-10): `RoomServiceConfig` (флаг, валюта, языки, каталоги), `RoomServiceCatalogConfig` (служба, сбор до 30 %, заметка о доставке), `RoomServiceCatalogKey` | #418, #340 |
| `config_cache.py` | Кэш чтения конфига тенанта (#168): словарь колонки `tenants.config` в памяти процесса, срок жизни `TENANT_CONFIG_CACHE_TTL_SECONDS` (5 с), ключ — `tenant_id`. Пользуется только `config.py`; тестам — `clear_tenant_config_cache()` после правки колонки мимо канона | #168 |
| `config_values.py` | Кирпичи конфига, общие для его схем в своих файлах: `LocalizedText` (spec 0038 Р-6), формат ключа службы `CATEGORY_KEY_PATTERN` и времени дня «HH:MM» `LOCAL_TIME_PATTERN`. Отдельно, чтобы такие файлы не импортировали `config.py` по кругу; снаружи их берут из `config.py` | #418, #124, #340 |
| `service_quotas.py` | Квоты бесплатного ([spec 0056](../../../docs/specs/0056-service-quotas.md) §3): `ServiceQuota` (ключ, `names`, служба, `per_guest_per_day` 1–20, `paid`), `ServiceQuotaPaid` (служба платного, цена штуки — целые тенге ≤ 1 000 000 ₸ или `None`) | #124 |
| `hotel_rooms.py` | Список номеров отеля для доски «Номера» ([spec 0061](../../../docs/specs/0061-room-board.md) §2): `HotelRoom` (номер 1–20 знаков без крайних пробелов, `room_type` — код типа Opera до 12 знаков или `None`, `side` — сторона коридора до 40 знаков или `None`: ключ ряда этажа, на доске не пишется, #674, #905), `ensure_valid_hotel_rooms` — номера не повторяются, не больше `MAX_HOTEL_ROOMS` = 2000; этажа нет — его выводит `housekeeping.api.floor_of_room` | #666, #674, #905 |
| `guest_chat_look.py` | Вид гостевого чата ([spec 0066](../../../docs/specs/0066-guest-chat-look.md) §3): `GuestChatLook` — вариант подложки, узор, `logo_file_id`; ключи `GuestChatPalette` / `GuestChatPattern` — поле `TenantConfig.guest_chat_look` (цвета — `channels/web/look.py`) | #761 |
| `table_booking_config.py` | Бронь столика ([spec 0064](../../../docs/specs/0064-table-booking.md) §2.6): `TableBookingConfig` (флаг, до 10 ресторанов, ключи уникальны, `is_open`), `RestaurantConfig` (ключ, `names`/`note`, служба, часы посадки — местные, тот же день, `max_party` 1–30) — поле `TenantConfig.table_booking` | #702 |
| `memo_config.py` | Служебные записки ([spec 0077](../../../docs/specs/0077-staff-memos.md) §6–§8): `MemoTemplate` (ключ, название до 80, текст до 2000; до 10, ключи уникальны), набор по умолчанию «О закупке» / «О неисправности» / «О замене смены», срок хранения 365–3650 дней (умолчание 1095), праздники — даты, до 120, час утреннего уведомления «09:00» (§14.3) — поля `TenantConfig.memo_templates`, `memo_retention_days`, `holidays`, `memo_digest_local_time` | #936, #1381 |
| `memo_routes_config.py` | Порядки записок — денежной, выплат и банкета — и цепочки исполнения ([spec 0117](../../../docs/specs/0117-memo-routes.md) §3, [ADR-038](../../../docs/adr/ADR-038-memo-routes.md), #1883, #1894, #1897): `MemoRoute` (вид, 1–8 шагов «название, люди», до 15 человек, каждый один раз; у выплаты — ещё заголовок, заготовка и кто подаёт, у записок банкета — заголовок и заготовка), `MemoBanquetSettings` — кто ведёт банкеты, кто утверждает стандарт, каким службам виден график и показывать ли в нём несогласованные; `ExecutionChains` — «Наличные», «Счёт на оплату» и выплата (`payroll`) по 1–4 шага, документ ровно у одного; закрытые наборы `MemoRouteKind`, `PaymentMethod`, `ExecutionDocument`. Условий, формул и сроков в схеме нет намеренно — ADR-038 |
| `budget_config.py` | Бюджеты подразделений ([spec 0093](../../../docs/specs/0093-department-budgets.md) §9): `BudgetSettings` — период `BudgetPeriod` (месяц, квартал, год), перенос остатка внутри года, пороги предупреждений 1–3 по возрастанию в 1–200 %, режим превышения `BudgetOverrun` (`warn` / `controller`) — поле `TenantConfig.budgets` | #1317 |
| `timesheet_config.py` | Табель ([spec 0096](../../../docs/specs/0096-timesheet.md) §9): `TimesheetConfig` — учёт по графику или по факту, допуски, склейка повторов, сессии и перерыв, округление, коды табеля `TimesheetCodes` (буквы Т-13, различаются), причины исправления (обязательна «Другое»), пробный месяц, срок хранения 1825–7300 дней, молчание терминала, предел ведущих 1–20 (умолчание 5) — поле `TenantConfig.timesheet` рядом с флагом `timesheet_enabled` | #1475 |
| `showroom_config.py` | 3D-витрина ([spec 0069](../../../docs/specs/0069-sales-showroom-3d.md) §2.5): `ShowroomConfig` — режимы (`enabled`, код доступа: bcrypt-хэш и версия, `public_enabled`), службы запросов `sales_category_key` / `booking_category_key`, `booking_max_guests` 1–30, `assistant_enabled`, `contact_note` — поле `TenantConfig.showroom`; код ставит только команда `showroom_access_code`, онбординг его переносит | #803 |
| `sales_config.py` | Правила отдела продаж ([spec 0098](../../../docs/specs/0098-sales-core.md) §10): `SalesConfig` — порог группы (10), менеджеры по группам, служба бронирования для передачи, рабочее время (`SalesWorkingHours`, пн–пт 10:00–19:00), норма первого ответа, сроки группы в днях до заезда (не заданы), `comp_rooms_per`, цена группы (утверждает руководитель, договорной тариф не подставляется), списки отеля `SalesListItem` — причины отказа (7 умолчаний, `LOST_REASON_SAME_GROUP` вне доли отказов), сегменты, источники; срок клиентов 1095 дней. Поле `TenantConfig.sales` рядом с флагом `sales_enabled` | #1512 |
| `whatsapp_config.py` | Шаблоны WhatsApp ([spec 0102](../../../docs/specs/0102-whatsapp-channel.md) §4.3): `WhatsAppTemplate` (имя, языки — первый запасной), виды уведомлений `WHATSAPP_TEMPLATE_KINDS` и проверка ключей — поле `TenantConfig.whatsapp_templates` | #1192 |
| `seed.py` | Идемпотентный сид демо-тенанта «Demo Hotel» (`make seed`; выполняется на каждом деплое staging) | 0011 |
| `auth.py` | Аутентификация HTTP (§11): звенья `TenantResolver` — сервисный токен (0013) и staff-сессия + slug кабинета (#48 PR C, ADR-008 §6) + FastAPI-зависимость канонического эндпоинта | 0013, #48 |
| `staff_auth.py` | Аутентификация персонала (spec 0033 §3, spec 0037 §3, ADR-008 §1): отель по коду (`find_hotel`), login/logout по логину отеля, сессии кабинета, `require_role` (в т.ч. fail-closed сверка RLS-контекста), деактивация (гасит и ключи подписи) | #48 PR B, #368 |
| `staff_credentials.py` | Креденшелы персонала (выделено из `staff_auth.py`, R-3, ревью #153): формат логина отеля и сборка/разбор `external_id` (spec 0037 §2, §6), argon2id-пароли (hash/verify — через места `shared/hash_slots.py`, не больше двух разом, #1765), rate-limit входа по паре «отель + логин» и IP или по паре «знакомое устройство + учётка»; у оператора платформы ключ учётки — логин платформы (`reserve_operator_login_attempt`, spec 0097 §2); пароль коллеги на общем экране — своим бюджетом (`reserve_colleague_attempt`) | #48 PR D, #368, #486, #402, #1765, #1194, #1565 |
| `staff_password_policy.py` | Политика пароля персонала (выделено из `staff_credentials.py`, R-3): длина и «не угадывается первыми попытками» — частые пароли (`common_passwords.txt`, и с цифрами вместо похожих букв), ряды (и ряд с краем до трёх букв или с частым паролем), повторы, пароль без букв, логин и имя, слова отеля и местности (`load_hotel_words`: название, код, город, страна) в любой записи — кириллица, транслитерация, чужая раскладка (spec 0037 §4) | #486, #967, #1181 |
| `staff_devices.py` | Знакомое устройство входа (spec 0033 §3.3): модель `StaffKnownDevice`, `known_device_key` — знаком ли браузер логину отеля (ключ бюджета `staff_login_device` — id учётки, #1134), `remember_device` — успешный вход делает браузер знакомым и отдаёт токен для cookie; `KNOWN_DEVICE_TTL_DAYS` | #402 |
| `staff_passkeys.py` | Ключ подписи сотрудника ([ADR-008](../../../docs/adr/ADR-008-identity-and-access.md) §8, [spec 0077](../../../docs/specs/0077-staff-memos.md) §4): модель `StaffPasskey` (гасится пометкой `revoked_at`), список и отвязка ключей, повторный ввод пароля под бюджетами входа (`require_password`), идентификатор сайта из `PUBLIC_BASE_URL`, одноразовое состояние церемоний в Redis; `ERR-AUTH-017` | #936 |
| `staff_passkey_binding.py` | Привязка устройства подписи (ADR-008 §8): `begin_binding` → `navigator.credentials.create` → `finish_binding`; только в запомненной сессии или с телефона (`binding_refusal` — одно условие для действий и страницы, #1350), не суперадмину и с паролем, встроенный аутентификатор с проверкой владельца (просьба, без аттестации), до 5 на учётку; название устройства — из User-Agent по закрытому словарю (`device_label`); `ERR-AUTH-018` | #936, #1350 |
| `staff_passkey_notice.py` | Уведомление владельцу о привязке (ADR-008 §8): пуш на все подписки учётки, плашка «привязано устройство» для других сессий владельца, «Это я» / «Это не я» (с паролем, пока плашка открыта; гасит ключ и все сессии учётки, кроме текущей) | #936 |
| `staff_confirm.py` | Подтверждение действия сотрудника (spec 0077 §4): `ConfirmationSubject` (отель, запись, действие, SHA-256 содержимого), окно подтверждения, ключом устройства или паролем → `ConfirmationProof`; `verify_proof` — сходится ли сохранённое доказательство с нынешним содержимым (`DISOWNED` — сходится, но ключ отвергнут «Это не я») | #936 |
| `staff_confirm_colleague.py` | Подтверждение коллеги ([ADR-008](../../../docs/adr/ADR-008-identity-and-access.md) §8): паролем другого сотрудника отеля на общем экране, не меняя вошедшего; только действиям с `ConfirmationSubject.shared_screen`; пуш подписанту | #1565 |
| `staff_account_push.py` | Пуш владельцу учётки о ней самой — на все телефоны во всех отелях его членств; потребители — привязка устройства и подтверждение коллеги | #1565 |
| `staff_passkey_history.py` | Что лист подписей говорит о ключе (spec 0077 §4, §9): `passkey_history(ids)` — погашен ли ключ новым паролем по ссылке и был ли сброс пароля по ссылке до его привязки | #936 |
| `staff_passkey_records.py` | Открытый ключ устройства для проверки подписи без программы (spec 0088 §4.1): `passkey_records(ids)` — и погашенные; SubjectPublicKeyInfo и алгоритм COSE, название, когда привязан и погашен; нечитаемый ключ в ответ не попадает (WARNING `staff.passkey_unreadable`) | #1240 |
| `staff_invites.py` | Приглашения сотрудников (spec 0033 §3.4, spec 0037 §4): выпуск с логином (формат и занятость в отеле) / отзыв / принятие одноразовой ссылки — всегда новый User, список ожидающих и описание ссылки для страницы принятия; потолок ожидающих приглашений «Менеджер» (`ensure_manager_invite_room`, `ERR-AUTH-020`) и гашение приглашений «Менеджер»/«Старший» и с местом в записках любого уровня (`carries_seat`: должность или этап, sec#44) при отключении и стирании выпустившего и при снятии его с «Менеджера» — только этого отеля (`revoke_issued_invites`, sec#20); должность и этап подписи записок из приглашения переходят в членство при принятии, должность в приглашении стирается (#1328); приглашение ниже «Менеджера» — строка журнала `seat_invite_issued` с местом, `staff_invite_issued` без него; первый отзыв — `invite_revoked` (sec#44) | #48 PR B/F, #368, #970, #1328, #1579 |
| `staff_invite_reissue.py` | «Новая ссылка» у приглашения и истёкшие в списке ([spec 0037](../../../docs/specs/0037-staff-hotel-login.md) §4): `reissue_invite` меняет токен и срок в той же строке, `list_expired_invites` — истёкшие за 14 дней, старше — не перевыпускаются (`ERR-AUTH-004`, sec#44); `reissue_needs_password` — пароль у «Менеджера» и с местом в записках; строка журнала `seat_invite_reissued`, без места — `staff_invite_reissued`; выделено из `staff_invites.py` (R-3) | #944, #1579 |
| `staff_invite_batch.py` | Приглашения списком ([spec 0072](../../../docs/specs/0072-mentor-exam-rollout.md) §4): до 100 строк «имя — логин» с одними уровнем и службами — весь список или ни одного (`ERR-AUTH-012` с номерами строк в `details`), одной транзакцией; выделено из `staff_invites.py` (R-3) | #898 |
| `staff_invite_limit.py` | Лимит выпуска приглашений по (tenant, менеджер), общий для трёх дверей выпуска — по одному, списком и «Новая ссылка» (`ERR-AUTH-019`, 429): проверка до записи, учёт только выпущенного | #163 |
| `staff_logins.py` | Входы персонала отеля в кабинет за окно (`count_staff_logins` → `StaffLogins(logins, people)`): новые сессии по членству, без суперадмина — число «пульса пользы» копии сводки основателю ([spec 0035](../../../docs/specs/0035-pilot-measurability.md) §8.1); действующие учётки отеля (`count_active_staff_accounts`) — счётчик ведомости подписки ([spec 0097](../../../docs/specs/0097-subscription-ledger.md) §2.1); кто с заданного времени сам был в кабинете (`staff_acted_since`) — напоминание об «Уроке дня» ([spec 0114](../../../docs/specs/0114-mentor-daily-lesson.md) §8) | #1050, #1195, #1617 |
| `staff_problem_reports.py` | «Сообщить о проблеме» ([spec 0097](../../../docs/specs/0097-staff-problem-report.md)): модель `StaffProblemReport` — сообщение сотрудника о сбое кабинета без имени и `user_id`, запись, список суперадмина, счёт копии утренней сводки основателю и удаление ретеншном | #1055 |
| `staff_team.py` | Состав команды тенанта (spec 0033 §7): список членств с логином, службами и активностью, смена уровня и служб (строка журнала `member_access_changed`, sec#44), отметки согласия на ИИ-разделы (`set_member_ai_consents`, spec 0082; строка `member_ai_consents_changed`, sec#44), отключение сотрудника из этого отеля (`staff_removal`, #162), «Сбросить подпись» (`reset_member_passkeys`, spec 0077 §4; строка журнала `member_signature_reset`, sec#44); службы, у которых есть активный сотрудник (`staffed_service_keys` — лестница spec 0045 §4), и активные сотрудники одной службы (`active_service_member_ids` — этажи spec 0053); выделено из `staff_auth.py` (R-3) | #48 PR F, #368, #472 |
| `staff_services.py` | Службы сотрудника ([spec 0045](../../../docs/specs/0045-services-and-levels.md) §2, §3, §6): ключи служб ресепшена, уборки (spec 0046 §3) и бухгалтерии (spec 0049 Р-1), `has_reception`, `has_housekeeping`, `sees_all_services` (ресепшен и менеджер — заявки всех служб), приведение списка служб к записи по категориям отеля (`normalize_service_keys`, `ERR-AUTH-015`) | #472, #476 |
| `staff_memo_stages.py` | Этап подписи записок у сотрудника ([spec 0077](../../../docs/specs/0077-staff-memos.md) §3.0): `set_member_memo_stage` — номер 1…`MAX_MEMO_STAGE` (9, `models.py` — его читает и приглашение) или None и «обязательный» (без номера снимается); членство этого отеля, и себе; суперадмину — `ERR-AUTH-013`, чужому — `ERR-AUTH-008`. Уровня не даёт, но «обязательный» читает и решает записки авторов ниже (sec#44): кабинет спрашивает пароль, смена — строка журнала `member_memo_stage_changed` от `actor` с «было → стало» (`stage_label`) в сессии отеля; читается `list_tenant_members` (`TenantMemberView.memo_stage`, `memo_stage_required`). Там же отметка «Руководство» (`leadership`, None — не менять; `memo_leadership`): у старшего она сужает, кто может требовать у него объяснение (`memos.access.demand_refusal`, #1394) | #1278, #1394, #1579 |
| `sales_access.py`, `staff_sales_access.py` | Отметка доступа к «Продажам» ([spec 0098](../../../docs/specs/0098-sales-core.md) §9): `SalesAccess` — уровень по отделу (`SalesDepartment` `rooms`/`events`, `SalesLevel` `member`/`head`) и `viewer`; строки колонки `rooms:member`, `events:head`, `viewer`, незнакомая пропускается. `StaffContext.sales_access` читает её при входе. `set_member_sales_access` — запись целиком (суперадмину — `ERR-AUTH-013`, чужому — `ERR-AUTH-008`), `load_member_sales_access` — отметка действующего сотрудника (модуль `sales` проверяет менеджера запроса). Уровень `StaffRole` прав в разделе не даёт | #1512 |
| `staff_job_titles.py` | Должность сотрудника для печатного листа записки ([spec 0077](../../../docs/specs/0077-staff-memos.md) §5.1): `set_member_job_title` — членство этого отеля, и себе; суперадмину — `ERR-AUTH-013`, чужому — `ERR-AUTH-008`. Прав не даёт, но называет подписавшего на листе (sec#44): кабинет спрашивает пароль, смена — строка журнала `member_job_title_changed` от `actor` с «было → стало» в сессии отеля; читается `list_tenant_members` (`TenantMemberView.job_title`), стирает «Стереть учётку». `signer_identity(session, user_id, tenant_id)` — имя и должность снимком в строку листа записки в сессии подписи (#1335) | #1225, #1335, #1579 |
| `staff_display_names.py` | «Изменить имя» в «Сотрудниках» (#1335): `rename_member(user_id, tenant_id, display_name, *, actor)` — действующая учётка только этого отеля, и себе; суперадмину — `ERR-AUTH-013`, иначе — `ERR-AUTH-008`. Строка журнала `member_renamed` с «было → стало» той же транзакцией; то же имя — не действие (False). Уведомления основателю нет | #1335 |
| `staff_superadmin.py` | Суперадмин ([spec 0044](../../../docs/specs/0044-superadmin.md)): вход с кодом из приложения (`superadmin_login`), зависимость `require_superadmin`, ссылка нового пароля (`issue_password_reset` — суперадмином и менеджером отеля сотруднику и старшему, кроме хранителя архива, #944), стирание учётки (`erase_member`); каждое действие — событие `SuperadminActed` в той же транзакции | #377, #944 |
| `operator_auth.py` | Оператор платформы ([spec 0097](../../../docs/specs/0097-operator-panel.md) §2): учётка с флагом без членств и способом входа `UserIdentity(kind=operator)`; вход логин + пароль + код (`operator_login`, один ERR-AUTH-001, бюджет — `reserve_operator_login_attempt`, сессия `staff_sessions` на `STAFF_SUPERADMIN_SESSION_TTL_MINUTES`), проверка на каждом запросе `resolve_operator` / `require_operator` (сессия, учётка активна, флаг, вид `operator`), выход `operator_logout`; cookie `operator_session` с `path=/operator`; счётчик `operator_logins_total` — линия алертера ERR-OPS-027 вместо outbox | #1194 |
| `operator_hotels.py` | Панель оператора: список отелей платформы (`list_hotels`, spec 0097 §3) и отель по коду (`hotel_by_code`) — только `tenants`: название, код, дата подключения по поясу отеля, без конфига — подключение не завершено; число активных людей по службам отеля для чек-листа (`staff_by_service`, §6) — из `tenant_memberships`, без имён; формат кода нового отеля `HOTEL_CODE_PATTERN`, сегменты путей `RESERVED_HOTEL_CODES` (с `new` панели) и код отказа ERR-PLATFORM-016 (§4) | #1194 |
| `operator_manager.py` | Панель оператора: первый менеджер отеля (spec 0097 §4 п. 5) — `has_active_manager` (членство `manager` `active` у активной учётки, суперадмин — тоже), ожидающие и недавно истёкшие приглашения менеджера (`manager_invites`), выпуск `invite_first_manager` и «Новая ссылка» `reissue_manager_invite` через `staff_invites.create_invite` / `staff_invite_reissue.reissue_invite` (лимиты ERR-AUTH-019/020, уведомление `manager_invite_issued`, без строки журнала); менеджер есть — ERR-AUTH-024 | #1194 |
| `staff_password_reset.py` | Анонимная дверь ссылки нового пароля (spec 0044 §4): показ (`describe_password_reset`) и принятие (`accept_password_reset`, в сессии отеля) — новый хэш той же идентичности, сессии и ключи подписи сотрудника погашены, подписки пуша в отеле удалены (#1136); `password_set_by_link_at` — когда нынешний пароль задан по ссылке (для подписи паролем, #944) | #377, #944 |
| `totp.py` | Коды из приложения (TOTP, RFC 6238) на stdlib: секрет, код шага, проверка с окном ±1 шаг и отсечкой повтора, адрес `otpauth://` для QR (spec 0044 §9) | #377 |
| `staff_manager_grants.py` | След нового менеджера отеля: приглашение уровня «Менеджер» (по одному, списком, «Новая ссылка») и подъём уровня до него — строка журнала изменений от `StaffActor` и `SuperadminActed` основателю в транзакции действия (`record_manager_grant`); пароль того, кто действует, до выпуска (`require_grant_password`) | #970 |
| `staff_memo_archive.py` | Хранитель архива служебных записок ([spec 0088](../../../docs/specs/0088-memo-archive.md) §3): отметка на членстве, ставит и снимает только суперадмин (`set_memo_archive_keeper`), не больше двух действующих на отель, с флагом допсоглашения `memo_archive_selection_enabled` — пяти (`ERR-AUTH-021`, #1396); строка журнала изменений и `SuperadminActed` в транзакции действия; проверка права по базе (`memo_archive_access`): суперадмин отеля — хранитель по умолчанию, без отметки и вне предела | #1214, #1358, #1396 |
| `staff_budget_access.py` | Отметка доступа к бюджетам на членстве ([spec 0093](../../../docs/specs/0093-department-budgets.md) §6): `budget_access` — `controller` / `viewer` действующего сотрудника с действующей учёткой, иначе None; `active_member_ids`, `active_controller_ids` — кто из списка действующий член и контролёр отеля; `set_budget_access` — ставит, меняет и снимает отметку суперадмин (канон `staff_timesheet_access`, контролёров до трёх — ERR-AUTH-023) | #1317 |
| `review_replies_config.py`, `staff_reviews_access.py` | «Ответы на отзывы» ([spec 0111](../../../docs/specs/0111-review-replies.md) §4). Настройка `TenantConfig.review_replies` — `ReviewRepliesConfig`: `enabled` (ставит суперадмин на «Разделах отеля») поверх `ReviewReplySettings` менеджера — подпись на трёх языках, до 10 запретов, до 5 образцов, строка «как связаться». Отметка `reviews_access` на членстве — `set_member_reviews_access`: ставит менеджер отеля, строка журнала `reviews_access_set` / `reviews_access_removed` той же транзакцией; суперадмину — ERR-AUTH-013, не из этого отеля — ERR-AUTH-008 |
| `complaints_config.py` | Жалобы гостей ([spec 0119](../../../docs/specs/0119-guest-complaints.md) §4): `TenantConfig.complaints` — `ComplaintsConfig` (`enabled`, `chat_enabled`, `form_enabled` — все `false`; `service_key` — служба жалоб, не ресепшен, без неё не включить; `places` — места QR). Включает `tools/complaints.py` |
| `timesheet_access.py`, `staff_timesheet_access.py` | Доступ к табелю ([spec 0096](../../../docs/specs/0096-timesheet.md) §8): отметка `timesheet_access` на членстве — `keeper` «ведёт табель», `viewer` «смотрит и скачивает»; значение `TimesheetAccess` — отдельным файлом без базы (канон `sales_access.py`): его читает `StaffContext.timesheet_access` при каждом запросе (у суперадмина — всегда None) и `TenantMemberView.timesheet_access` списка «Сотрудников»; ставит и снимает только суперадмин (`set_timesheet_access`), ведущих не больше `timesheet.max_keepers` (`ERR-AUTH-022`), смотрящие вне предела; строка журнала и `SuperadminActed` в транзакции; проверка по базе (`timesheet_access`): суперадмину доступа по умолчанию нет | #1475, #1477 |
| `superadmin_alerts.py` | Подписчик `SuperadminActed`: текст уведомления основателю (отель, время, роль — без логинов и имён) → алерт-бот `TELEGRAM_ALERT_*` (spec 0044 §6); тем же путём — сброс пароля менеджером (#944), новый менеджер (#970) и оператор платформы над отелем (spec 0097 §5) | #377 |
| `staff_actions.py` | Журнал изменений кабинета ([spec 0041](../../../docs/specs/0041-staff-changes-log.md)): `StaffActor` (личность действия), запись строки в сессии действия, чтение дня для страницы, строки заявок для итогов по сотруднику ([spec 0065](../../../docs/specs/0065-staff-stats.md)), удаление по сроку для ретеншна | #370, #704 |
| `staff_removal.py` | Убрать из одного отеля (ADR-008 §1, ревизия 23.12.2026, #162): «Отключить» и «Стереть учётку» отзывают членство и логин этого отеля, не трогая другие отели учётки; последнее членство — отключение учётки целиком (`staff_auth.deactivate_user_in`); решение — под FOR UPDATE строки `users` | #162 |
| `staff_erasure.py` | Обезличивание стёртой учётки — доля ядра ([spec 0105](../../../docs/specs/0105-erased-staff-anonymization.md)): `FORMER_STAFF_NAME`, `erased_members(tenant_id, *, erased_before)`, `clear_erased_staff_records(user_ids)` — журнал изменений и приглашения отеля под `tenant_context`, `release_hotel_logins(user_ids)` — логин отеля у стёртых только в нём (#162), `pending_accounts()`, `anonymize_accounts(user_ids)` — имя «Бывший сотрудник», логины `staff_credentials.released_password_external_id`. Порядок и сроки — `channels/common/retention_staff.py`; срок — `TenantConfig.erased_staff_retention_days` (30–365, умолчание 90), отсчёт — `users.erased_at` (ставит `staff_superadmin.erase_member`), у стёртых в одном отеле — `tenant_memberships.erased_at` |
| `tenant_offboarding.py`, `offboarding_inventory.py` | Оффбординг отеля — доля ядра ([spec 0113](../../../docs/specs/0113-tenant-offboarding.md)): `find_hotel(slug)`, `count_hotel_data(tenant_id)` — строки отеля по каждой таблице перечня, файлы по описи, учётки к удалению и остающиеся; `erase_hotel(tenant_id)` — файлы `FileStoragePort.delete_tenant`, затем одной транзакцией строка `tenants` (каскад) и учётки, все членства которых — в этом отеле, затем проверка: осталось хоть что-то — `ERR-PLATFORM-014`. Перечень (`HOTEL_TABLE_GROUPS`, `PLATFORM_TABLES`, `FILE_PURPOSES`) называет каждую таблицу схемы и каждое назначение файла; сверку с каталогом базы держит `tests/test_tenant_offboarding_inventory.py`. Команда — `tools/offboard_tenant.py` |
| `files.py` | Файлы тенанта ([spec 0047](../../../docs/specs/0047-file-storage.md), ADR-022) — единственная дверь модулей к хранилищу: модель `UploadedFile`, `store_upload`, `read_file`, `copy_file` (те же байты под новым ключом — «на основе» записки, spec 0077 §5.2), `store_icons` (иконки приложения из знака отеля, spec 0115 §3), `delete_file`, ретеншн `delete_expired_files`, HTTP-выдача `file_response`; коды `ERR-FILES-004…006` | #491, #1369 |
| `file_rejections.py` | Отказ в приёме файла: коды `ERR-FILES-001…003` и тексты по назначению — у вложения записки свои (spec 0077 §9) | #1369 |
| `file_antivirus.py` | Антивирус на пути приёма ([spec 0075](../../../docs/specs/0075-guest-file-antivirus.md)): `scan_for_viruses` — PDF и DOCX через порт `VirusScanPort` до шифрования; заражён — `ERR-FILES-007`, антивирус не ответил — `ERR-FILES-008` (файл не принят) | #502 |
| `staff_push.py` | Уведомления на телефон ([spec 0050](../../../docs/specs/0050-staff-web-push.md)) — единственная дверь к порту `WebPushPort`: модель `StaffPushSubscription`, запись подписки телефона за сотрудником (`save_subscription`, upsert по адресу, не больше 5 на сотрудника), удаление при выходе и при стирании учётки, проверочное уведомление (через 4 с, #1744), `subscribed_members` — у кого в этом отеле есть подписка (отметка в «Сотрудниках», граница — RLS, #1362), `member_subscription_count` — сколько телефонов сотрудника подписано в этом отеле (снимок «Помощника», spec 0094 §2), `deliver` — отправка и её последствия (`gone`/`rejected` удаляют подписку); коды `ERR-PUSH-001…003` | #477, #1362, #1365, #1744 |
| `staff_push_journal.py` | Данные рассылки пуша (spec 0050 §6): модель `StaffPushAnnouncement` — журнал «о чём сотруднику уже сообщили», подписанные сотрудники отеля с живым членством (подписки остальных удаляются), отметка первого включения | #477 |
| `file_sandbox.py` | Изоляция обработки (FOUNDATION §11, spec 0047 §4): `prepare_upload_isolated` — проверка файла в дочернем процессе с пустым окружением, лимитами памяти и CPU, таймаутом, не больше двух одновременно; ответ ребёнка перепроверяется; `extract_text_isolated` — текст PDF/DOCX тем же ребёнком (spec 0049 Р-4); `read_table_isolated` — строки CSV/XLSX тем же ребёнком, ответ проверяется по потолкам `file_table` (spec 0096 §3); `render_icons_isolated` — иконки из знака отеля (spec 0115 §3); `rebuild_signature_isolated` — снимок подписи (spec 0077 §4.1); `render_pages_isolated` — страницы PDF картинками, по одному файлу (spec 0077 §5.2); `unpack_archive_isolated` — файлы zip-архива курса (spec 0118 §3); `read_office_isolated` — содержимое Word или Excel для окна просмотра, по одному файлу с `render_pages_isolated` (spec 0077 §5.2); `check_sandbox` — проба «жива ли песочница» | #491, #493, #511, #1479, #1787, #1879, #1881, #1886, #1911 |
| `file_pages.py` | Страницы PDF картинками для печати записки с приложениями и окна просмотра её файлов ([spec 0077](../../../docs/specs/0077-staff-memos.md) §5.2 — там же пределы): `render_pages` — PDFium (`pypdfium2`), все страницы WebP или `PagesError` с причиной (`PagesProblem`): файл, который напечатался бы с пропусками, не отдаётся; только в дочернем процессе песочницы, там же грузится и сам PDFium; `split_pages` — сверка его ответа | #1879 |
| `office_view.py` | Упрощённый вид Word и Excel ([spec 0077](../../../docs/specs/0077-staff-memos.md) §5.2 — там же пределы): модели содержимого (`OfficeDocument`: абзацы, таблицы, листы) и `OfficeGap` — чего в нём нет; `read_office` — содержимое и картинки WebP или `OfficeError` с причиной (`OfficeProblem`); `write_answer` — ответ ребёнка не больше потолка, `read_answer` — его сверка родителем. Разбор — только в дочернем процессе песочницы, модуль подключается там лениво: остальным операциям pydantic не нужен | #1911 |
| `office_word.py`, `office_styles.py` | Документ Word для просмотра: абзацы, таблицы, выделения, картинки, колонтитулы, сноски, правки; стили и номера списков по `numbering.xml`. Незнакомый элемент разбирается насквозь, непоказанное — в `Gaps`; рисунок новым способом без запасной картинки — фигурой | #1911, #1926 |
| `office_pictures.py` | Картинки Word и Excel для просмотра: `Pictures` — каждая часть-картинка собрана заново WebP один раз, сверх потолков `office_view` — `TooBigError` | #1926 |
| `office_excel.py`, `office_grid.py`, `office_numbers.py`, `office_fractions.py`, `office_rich.py` | Книга Excel для просмотра: ячейки листа потоком; объединения, скрытое и сжатие пустого; картинки листа под таблицей с ячейкой угла, колонтитулы — в `Gaps`; число по коду формата, как пишет русский Excel (`show_number`, дроби — `show_fraction`, неизвестный код — `None`); куски текста ячейки разного вида (`RichText`, `set_text`) — зачёркнутая часть остаётся зачёркнутой. Загрузка данных из первого листа — другой модуль, `file_table.py` | #1911, #1926 |
| `office_parts.py` | Чтение пакета DOCX и XLSX: части, связи, XML без DTD с пределами суммы, числа и глубины элементов; короткие имена (`w:p`, `x:c`) для обоих наборов пространств имён. Проверка пакета при приёме — `office_package.py` | #1911 |
| `file_signature.py` | Снимок подписи сотрудника ([spec 0077](../../../docs/specs/0077-staff-memos.md) §4.1): `rebuild_signature` — из присланного PNG берёт одну прозрачность и собирает рисунок заново одним цветом чернил, без метаданных, до 1000×400; `SignatureProblem` — чем не годится; `read_rebuilt` — сверка ответа. Только в дочернем процессе песочницы | #1881 |
| `file_icons.py` | Иконки приложения из знака отеля ([spec 0115](../../../docs/specs/0115-cabinet-hotel-mark.md) §3): `render_icons` — четыре PNG (`ICON_SPECS`), только в дочернем процессе песочницы; `split_icons` — сверка его ответа | #1787 |
| `cabinet_mark.py` | Знак отеля в кабинете, фон и подпись иконки — форма `TenantConfig.cabinet_mark` и цвета фона (spec 0115 §3); `CabinetPhoneBackground` — фон кабинета на телефоне, поле `cabinet_phone_background` (§8) | #1787, #1793 |
| `file_archive.py` | Zip-архив из загруженного файла ([spec 0118](../../../docs/specs/0118-mentor-welcome.md) §3): `unpack_archive` — имена и содержимое, без мусора систем, русские имена Windows и macOS; до 30 МБ, 200 файлов, 40 МБ распакованного; пароль и битый — отказ `ArchiveError`. Только в дочернем процессе песочницы; `split_files` — сверка его ответа | #1886 |
| `file_table.py` | Таблица из загруженного файла ([spec 0096](../../../docs/specs/0096-timesheet.md) §3): CSV (UTF-8, UTF-16, Windows-1251; `;`, `,` или табуляция) и первый лист XLSX (`zipfile` + expat, DTD — отказ, часть больше 64 МБ — бомба) в строки ячеек текстом с номером строки файла; число с форматом даты — ISO 8601 без пояса. Потолки: 100 000 строк, 64 столбца (форма ручного табеля отеля, #1597), 100 знаков в ячейке, 500 000 ячеек и 8 млн знаков на таблицу — они держат память процесса кабинета, получающего таблицу (sec#53); пустые ячейки в конце строки отбрасываются. Исполняется только в дочернем процессе песочницы | #1479 |
| `file_text.py` | Текст документа гостя для разбора реквизитов ([spec 0049](../../../docs/specs/0049-act-requisites.md) Р-4): PDF — `pypdf`, ≤ 20 страниц; DOCX — `zipfile` + expat, документ с DTD — отказ; ≤ 100 000 знаков. Исполняется только в дочернем процессе песочницы | #493 |
| `cabinet_sections.py` | Набор разделов кабинета отеля ([spec 0087](../../../docs/specs/0087-hotel-section-set.md)): `CabinetSection` — ключи, `open_sections` / `is_open` / `has_set` — что открыто, `required_sections` — что скрыть нельзя, пока включена функция, `with_sections` и `store_sections` — сохранение с отказом `ERR-PLATFORM-013` и событием `cabinet_sections_updated` | #1215 |
| `field_encryption.py` | Шифрование полей БД (FOUNDATION §11, spec 0049 Р-3; маркер CANONICAL): `encrypt_field`, `decrypt_field`, `field_aad` — тот же ключ и формат, что у файлов, AAD — адрес значения; ключа нет — `ERR-FILES-005` | #493 |
| `file_content.py` | Содержимое загружаемого файла (spec 0047 §4): назначения `FilePurpose` и их правила, тип по байтам, перекодирование картинки в WebP без метаданных (поворот — по тегу ориентации), отказ DOCX и XLSX с макросами, встроенными объектами и внешними связями (`office_package.py`) и битого документа, потолок назначения (`memo_attachment` — 10 МБ на любой файл), AES-256-GCM объекта | #491, #493, #1369, #1743 |
| `office_package.py` | Пакет DOCX и XLSX (spec 0047 §4, sec#62): `[Content_Types].xml` и все `*.rels` — expat без DTD и сущностей, с потолками размера части, числа частей и суммы прочитанного; отказ — `vbaProject` по типу, ActiveX, OLE, внешние книги и данные, подключённый шаблон, фрагмент `altChunk` (sec#63), связь вне пакета кроме гиперссылки `http`/`https`/`mailto`, поле Word, которое тянет внешнее (`DDE`, `INCLUDEPICTURE`, `INCLUDETEXT`, `LINK`, `DATABASE`…; код поля собирается из кусков, как у Word; имя из вложенного поля — отказ) в частях с текстом документа — потоком, в той же сумме прочитанного (sec#63); встроенная книга диаграммы — тем же разбором на уровень вглубь. Вердикт переводит `file_content` | #1743 |
| `upload_form.py` | Тело формы с файлами из HTTP-запроса (маркер CANONICAL, spec 0049 Р-8): потолок до разбора, файлы в памяти, без временных файлов на диске; поднимает общий предел тела до потолка формы | #493, #968 |
| `legal.py` | Публикация политики конфиденциальности: публичная страница `GET /legal/privacy` из `docs/legal/privacy-policy.md` + `privacy_policy_url()` для текста согласия гостя; страница отеля `GET /legal/privacy/{slug}` — тот же текст с абзацем о собственнике (наименование и БИН/ИИН из `TenantConfig.data_owner`; нет значения, конфига или отеля — общий текст, без ошибки; spec 0029 §11); политика 3D-витрины `GET /legal/showroom-privacy` из `docs/legal/showroom-privacy.md` — тот же рендер (spec 0069 §2.6) | spec 0029, spec 0069 |

## Публичный API

Публичное — то, что перечислено здесь; остальное — приватные детали модуля.

- `models.Tenant` — ORM-модель реестра тенантов (читают миграции, сиды,
  будущий онбординг; `tenants.config` напрямую не трогать — см. ниже).
- `config.TenantConfig`, `config.HotelProfile` — схема конфигурации тенанта:
  `schema_version`, профиль отеля, часовой пояс (`.tzinfo` — для показа
  локального времени, §9), язык по умолчанию, маршрутизация уведомлений по
  службам `staff_chats_by_category` (spec 0026), сроки напоминаний о невзятых
  заявках `request_reminder_after_minutes` / `…_minutes_by_category` (spec 0028),
  адресат и время утренней сводки `daily_summary_chat_id` /
  `daily_summary_local_time` (spec 0035 §8), справочник отеля `hotel_facts`
  (spec 0036 §3), флаг справочника города `city_guide_enabled` (spec 0085 §5; умолчание
  `false`, город — из `profile`, онбординг переносит прежнее значение), контакты ресепшена для гостя `reception_phone` (spec 0027
  §3.1) и `reception_room_dial` — что набрать на телефоне в номере, только
  цифры (spec 0034 §3), служба эскалаций `escalation_category_key` — ключ
  категории, в которой ЧП и сбои бота заводят заявку (spec 0039 §2.3; задаёт
  онбординг `--escalation-category`), и `escalation_telegram_only` — явный выбор
  «только эскалация в Telegram, без заявки» (`--escalation-telegram-only`, #786);
  ни того ни другого — свойство `escalation_choice_missing`: онбординг отказывает,
  главная кабинета показывает плашку менеджеру,
  флаг раздела «Наставник» `mentor_enabled` (spec 0048 §2; умолчание `false`,
  онбординг переносит прежнее значение) и голоса в нём `mentor_voice_enabled`
  ([spec 0110](../../../docs/specs/0110-mentor-voice.md) §5; так же), «Урока дня» `mentor_lesson_enabled`
  ([spec 0114](../../../docs/specs/0114-mentor-daily-lesson.md) §2; так же), Welcome-тренинг — флаг
  `mentor_welcome_enabled`, от `mentor_enabled` не зависит, и порог теста `mentor_welcome_pass_percent` (умолчание 80;
  [spec 0118](../../../docs/specs/0118-mentor-welcome.md) §5, §7; так же — оба), флаг раздела «Предложить идею» `ideas_enabled`
  (spec 0071 §2; так же), выключатель оценок гостя `guest_feedback_enabled`
  (spec 0076 §4.4; так же; включить без `escalation_category_key` не даёт
  валидатор схемы), служебные записки — флаг `memos_enabled`, шаблоны `memo_templates`,
  срок хранения `memo_retention_days`, праздники `holidays` и час утреннего уведомления
  `memo_digest_local_time` (spec 0077 §6–§8, §14.3; так же — все пять, `memo_config.py`), порядки записок —
  `memo_routes_enabled`, `memo_payout_routes_enabled` (умолчание обоих — `false`), `memo_routes`,
  `memo_execution_chains`, `memo_banquets` (spec 0117 §3; так же, `memo_routes_config.py`), доработка любой
  записки `memo_revisions_enabled` (умолчание `false`) и кто утверждает `memo_approver_ids` (spec 0095 §5.2; так
  же), табель —
  флаг `timesheet_enabled` и правила `timesheet` ([spec 0096](../../../docs/specs/0096-timesheet.md)
  §5, §9; так же — оба, `timesheet_config.py`), срок до обезличивания стёртой учётки
  `erased_staff_retention_days` (spec 0105 §2.1; 30–365, умолчание 90, онбординг переносит), флаг
  «На ознакомление» `memo_acknowledgements_enabled` (§13.7 там же; умолчание `false`, онбординг
  переносит), бюджеты подразделений — флаг `budgets_enabled` и настройки `budgets`
  (spec 0093 §9; умолчание `false`, без `memos_enabled` не включить, онбординг переносит оба,
  `budget_config.py`), логотип печатных бумаг `document_logo_file_id` (§5.1 там же;
  менеджер в кабинете, онбординг переносит), вид гостевого чата `guest_chat_look`
  (spec 0066 §3; правит менеджер в кабинете, онбординг переносит прежнее значение), знак отеля
  в кабинете и иконка приложения `cabinet_mark` (spec 0115 §3; так же), фон кабинета на телефоне
  `cabinet_phone_background` (spec 0115 §8; так же),
  набор разделов кабинета `cabinet_sections` (spec 0087; `null` — все; задают экран суперадмина
  и `python -m hospitality.tools.cabinet_sections`, онбординг переносит прежнее значение).
- `TenantConfig.staff_chat_for(category_key, default=...)` — чат службы для
  категории заявки, фолбэк — дефолтный чат; `TenantConfig.staff_chat_ids(
  default=...)` — множество ВСЕХ чатов персонала тенанта (граница «кто
  персонал» в `channels/telegram/service.py`): дефолтный, чаты служб и чат
  утренней сводки — в группе руководства сидит тот же бот, и её реплай на
  сводку обязан быть командой персонала, а не репликой гостя (spec 0026 §4).
  Оба — чистые функции конфига,
  единственное место правила фолбэка (P-12). Задаёт маппинг
  `python -m hospitality.tools.staff_routing` (docs/runbooks/telegram.md).
- `TenantConfig.reminder_delay_for(category_key) -> timedelta | None` /
  `TenantConfig.min_reminder_delay() -> timedelta | None` — срок, после которого
  невзятая заявка подсвечивается напоминанием в чат службы (spec 0028, issue
  #57): пер-категорийный `request_reminder_minutes_by_category` перекрывает
  базовый `request_reminder_after_minutes` (по умолчанию 30 мин; `null` =
  напоминания выключены). Задаёт срок
  `python -m hospitality.tools.request_reminders`.
- `TenantConfig.guest_reminder_raise_after: int | None` — с какого напоминания гостя
  о заявке она поднимается к ресепшену и менеджеру (spec 0070 §6; 1–10, по
  умолчанию 2, `null` — подъёма нет, метка на карточке остаётся). Задаёт
  `python -m hospitality.tools.request_reminders --guest-raise-after N|off`;
  онбординг переносит прежнее значение.
- `TenantConfig.daily_summary_chat_id` / `daily_summary_local_time` +
  `TenantConfig.daily_summary_at -> time` — утреннее сообщение со сводкой дня
  (issue #301, spec 0035 §8): чат менеджера (`null` = отелю не слать, страница
  кабинета работает; пустая строка запрещена) и время рассылки «HH:MM» по
  времени отеля (по умолчанию `09:00`). Свойство `daily_summary_at` — единственное
  место разбора строки в `time`, как `tzinfo` для пояса. Задаёт
  `python -m hospitality.tools.daily_summary`; онбординг оба поля переносит из
  прежнего конфига и сам не задаёт (id чата узнают, добавив бота в группу).
- `TenantConfig.category_hints` — типовые предметы службы (`key` категории →
  короткий список, до `MAX_CATEGORY_HINT_LENGTH` символов, issue #123). Читает
  AI-слой: список уходит в описание enum'а `create_service_request`, домен о
  подсказках не знает. Предмет, который выдают две службы («кофе в пакетиках» у
  housekeeping, сваренный — у fnb), намеренно называется у обеих: так модель
  видит неоднозначность и спрашивает гостя вместо угадывания. Задаёт
  `python -m hospitality.tools.onboard_tenant`
  (docs/runbooks/tenant-onboarding.md).
- `TenantConfig.hotel_facts: list[HotelFact]` + `config.HotelFact` — справочник
  отеля (spec 0036 §3, issue #211): «тема → ответ гостю», у временных фактов —
  `valid_until`. Уходит блоком в системный промпт КАЖДОГО хода, поэтому пределы
  бюджетные, а не вкусовые: `MAX_HOTEL_FACTS` = 30, `MAX_HOTEL_FACT_TOPIC_LENGTH`
  = 40, `MAX_HOTEL_FACT_ANSWER_LENGTH` = 300, `MAX_HOTEL_FACTS_TOTAL_CHARS` = 3000
  (арифметика занятого — `config.hotel_facts_total_chars(facts)`, одна на схему
  и на счётчик страницы кабинета). Список, а не словарь: JSONB переупорядочивает
  ключи объекта, а порядок здесь расставил отель. Идентичность факта — тема
  (уникальна без учёта регистра и крайних пробелов; «/» в теме запрещён).
  Перенос строки в теме и ответе схема схлопывает в пробел, а не отвергает (#341):
  факт — одна строка блока промпта, а отказ сделал бы нечитаемым конфиг, сохранённый
  формой до запрета; разрыв — `config.HOTEL_FACT_LINE_BREAK`, им же отказывает
  страница кабинета. Дата
  в прошлом схемой НЕ отвергается намеренно — просроченный факт остаётся в
  конфиге, и схема, отвергающая прошлое, роняла бы весь конфиг отеля через день
  после срока; опечатку в годе ловит страница кабинета при сохранении.
- `TenantConfig.room_service: RoomServiceConfig | None` + `config.RoomServiceConfig`,
  `config.RoomServiceCatalogConfig` — room service отеля (spec 0038 Р-10): флаг
  `enabled`, валюта `KZT`, языки (`en` первый), у каталогов `restaurant` / `shop`
  (`RoomServiceCatalogKey`) служба `category_key`, сбор `service_charge_percent`
  (0–`MAX_ROOM_SERVICE_CHARGE_PERCENT`, до сотых) и `delivery_note`. Источник — файл
  профиля (`tools/onboard_tenant`; профиль без ключа прежнее значение переносит).
  `TenantConfig.room_service_catalog(catalog)` — единственное место правила «каталог
  открыт» (включён и есть в конфиге), по нему модуль `room_service` отвечает 404.
- `TenantConfig.service_quotas: tuple[ServiceQuota, ...]` — квоты бесплатного
  (spec 0056 §3): норма на гостя в день, служба бесплатного и платное сверх нормы;
  ключи уникальны. Пусто — квот нет. Источник — файл профиля (`tools/onboard_tenant`;
  профиль без ключа прежние квоты переносит, `[]` — убирает; обе службы обязаны
  быть категориями профиля). Норма и цена пилота — только в `*.local`. Счёт «уже
  заказано» — `requests.api.check_quota`.
- `TenantConfig.stay_checkout_hour` (0…23, умолчание `DEFAULT_STAY_CHECKOUT_HOUR` = 12) —
  расчётный час отеля по его поясу: срок Stay из кабинета, CLI `tools/checkin` и сверки
  с PMS; `pms_source` (`manual` | `opera_report`, умолчание `manual`) и
  `pms_snapshot_interval_minutes` (3…10, умолчание 5) — источник проживаний и интервал
  снимка ([spec 0058](../../../docs/specs/0058-pms-stay-sync.md) §3). Источник — файл
  профиля; профиль без ключа переносит прежнее значение.
- `TenantConfig.hotel_rooms: tuple[HotelRoom, ...]` — номера отеля для доски «Номера»
  ([spec 0061](../../../docs/specs/0061-room-board.md) §2): порядок внутри этажа — порядок
  списка, `side` делит этаж на ряды сторон коридора (#674). Пусто — доска знает только номера с гостями и уборкой. Источник — файл профиля
  (`tools/onboard_tenant`; без ключа — прежний список, `[]` — очистить); номера пилота —
  только в `*.local`.
- `TenantConfig.concierge_city: ConciergeCity | None` — город погоды и курса в ходе гостя
  ([spec 0084](../../../docs/specs/0084-concierge-weather-and-rates.md) §4): имя и
  координаты (широта −90…90, долгота −180…180). `None` — блока нет и при
  `ENABLE_CONCIERGE_CITY`. Источник — файл профиля; профиль без ключа переносит прежнее
  значение; демо-отелю сид ставит Алматы.
- `TenantConfig.whatsapp_templates: dict[str, WhatsAppTemplate]` — вид уведомления гостю
  (`WHATSAPP_TEMPLATE_KINDS`) → одобренный Meta шаблон: имя и языки, первый — запасной
  ([spec 0102](../../../docs/specs/0102-whatsapp-channel.md) §4.3). Вида нет — гостю,
  молчащему больше суток, уведомление не уходит. Пишется по рунбуку канала, онбординг
  переносит прежнее значение.
- `config.LocalizedText` — текст, который отель пишет сам на языках гостя (spec 0038
  Р-6): `en` обязателен, `ru` / `kk` — по желанию, пробельный перевод = нет перевода,
  чужой язык — ошибка; `text_for(language)` с откатом на английский, `as_json()` — форма
  JSONB. Берут конфиг (заметка о доставке) и модуль `room_service` (названия, описания).
- `TenantConfig.active_hotel_facts(now=None) -> tuple[HotelFact, ...]` — факты,
  которые сегодня видит гость, в порядке хранения: единственное место правила
  «просрочен» (P-12). Граница — по часовому поясу отеля, последний день
  включительно. Читает AI-слой (блок системного промпта) и страница кабинета
  (пометка «срок истёк — гости этого не видят»).
- `config.mutate_tenant_config(session, tenant_id, mutate) -> TenantConfig` —
  единственный примитив АТОМАРНОЙ правки конфига (spec 0036 §7): `SELECT … FOR
  UPDATE` на строку тенанта, применение функции «конфиг → конфиг», запись.
  Пара `load` + `store` для правки не годится — конфиг пишется целиком, и две
  одновременные правки затирают друг друга молча. Проверки, которым нужно
  актуальное состояние («тема уже есть», «места нет»), делаются внутри `mutate`:
  только там видно то же состояние, что и записи. Блокировка живёт до конца
  транзакции вызывающей стороны.
- `config.list_configured_tenant_ids(session) -> list[uuid.UUID]` — тенанты с
  завершённым онбордингом (конфиг задан). Опора фоновых задач: у них нет
  входящего запроса, тенантов они обходят сами и работают под `tenant_context`
  каждого (P-4). Сессия — платформенная.
- `config.load_tenant_config(session, tenant_id) -> TenantConfig` /
  `config.store_tenant_config(session, tenant_id, config)` — единственный
  путь чтения/записи конфига (P-12): только на нём гарантирована валидация
  схемой. Ошибки — `AppError` с кодами ERR-PLATFORM-004…006
  (docs/runbooks/errors.md; `message` английский — разработчику, #47). Строгость к именам полей — на записи (#387):
  поле, которого код не знает (его записал образ новее — откат), чтение
  пропускает с WARNING `tenant_config_unknown_fields_ignored` (`fields` — пути
  полей), а `store_tenant_config` и `mutate_tenant_config` сохраняют такие поля
  верхнего уровня; внутри раздела (`profile`, `room_service`, факт справочника)
  незнакомое поле при записи теряется — раздел пишется целиком. Конфиг, который
  схему не проходит и без незнакомых полей (ERR-PLATFORM-006), чтение называет
  WARNING `tenant_config_invalid` (`errors` — путь поля и тип нарушения, без
  значений, #23) — на любом пути вызова, не только HTTP.
  Чтение идёт через кэш процесса (`config_cache.py`, #168): запись этого процесса
  (`store_tenant_config`, `mutate_tenant_config`) видна следующему чтению сразу —
  строка кэша сбрасывается при записи и ещё раз после commit, а сессия, записавшая
  конфиг, читает мимо кэша; запись другого процесса (воркер, CLI `tools/*`, `psql`)
  видна не позже чем через 5 с. `tenants` без RLS, ключ кэша — тот же id, что у
  чтения из базы: кэш не отдаёт ничего сверх того, что отдала бы база.
- `config.load_tenant_name(session, tenant_id) -> str` — отображаемое имя отеля
  (`tenants.name` — единственный источник). Нужно поверхностям, которые говорят
  с гостем от лица отеля: приветствие консьержа (issue #39). Сессия —
  платформенная.
- `legal.privacy_policy_url(*, tenant_slug=None) -> str` — абсолютный URL политики
  (`PUBLIC_BASE_URL` + `/legal/privacy`); её требует обязательная строка текста
  согласия гостя (spec 0029 §2). С `tenant_slug` — страница отеля
  `/legal/privacy/{slug}`: она называет собственника базы данных из
  `TenantConfig.data_owner` (spec 0029 §11); гостевые каналы ссылаются на неё.
  `legal.router` подключает composition root:
  страница публичная и вне контекста тенанта — явное решение §11, как `/health`
  (оператор обработки один на инсталляцию, политика у него одна). Документ не
  найден → `ERR-PLATFORM-008`.
- `config.TENANT_CONFIG_SCHEMA_VERSION` — текущая версия структуры конфига;
  повышается только при несовместимом изменении вместе со скриптом миграции
  конфигов всех тенантов (§6).
- `seed.seed_demo_tenant() -> uuid.UUID` — создать/дозаполнить демо-тенанта
  (идемпотентно); `seed.DEMO_TENANT_SLUG = "demo-hotel"`.
- `auth.resolve_tenant_from_service_token` — звено `TenantResolver` по
  `Authorization: Bearer <SERVICE_TOKEN>` для `TenantContextMiddleware`
  (цепочку `chain_resolvers` собирает composition root); невалидный токен
  неотличим от отсутствующего.
- `auth.resolve_tenant_from_staff_session` — звено `TenantResolver` кабинета
  (ADR-008 §6, spec 0033 §3.3): staff-cookie + slug из `/staff/{tenant_slug}/…`
  → активное членство → tenant_id, иначе None. Роль не проверяет (это
  `require_role` на странице); `/api/v1/*` со staff-cookie не резолвит.
  Служебные сегменты пути кабинета — `_STAFF_RESERVED_SEGMENTS` (новый
  сегмент не-slug под `/staff/` добавлять туда же). Запертую короткую сессию
  пропускает только к `_LOCKED_READ_PATTERN` (`auth.is_locked_read`, #969):
  новый опрос экрана стойки — новый путь туда же, иначе запертый компьютер
  стойки его не обновит.
- `auth.require_authenticated_tenant` — FastAPI-зависимость канонического
  эндпоинта (§11: «эндпоинт рождается аутентифицированным»): без контекста
  тенанта — 401 `ERR-PLATFORM-007`; заодно объявляет bearer-схему в OpenAPI.
- Staff-идентичность (spec 0033 §3, ADR-008 §1; потребители — страницы
  кабинета `staff_portal/` и звено резолвера в `auth.py`, PR C серии #48):
  - `models.User`, `models.StaffRole` (уровень: `staff|senior|manager`) и
    статусы — словарь staff-мира; уровень живёт на членстве, один на членство,
    рядом — службы `TenantMembership.service_keys` (ключи категорий заявок,
    spec 0045 §2; у менеджера пусто) и отметки согласия на ИИ-разделы
    `TenantMembership.ai_consents` — значения `models.AiRecipient` (`openai`,
    `anthropic`, `anthropic_help`, `voice`; `AiRecipient.known(values)` пропускает незнакомое), spec 0082.
  - `staff_services.HOUSEKEEPING_SERVICE_KEY` (`housekeeping`), `has_housekeeping(keys)` —
    служба уборки ведёт путь номера после выезда (spec 0046 §4);
    `staff_services.ACCOUNTING_SERVICE_KEY` (`accounting`) — служба «Бухгалтерия»,
    ей уходит запрос реквизитов для АВР (spec 0049 Р-1).
  - `staff_services.RECEPTION_SERVICE_KEY` (`reception`), `has_reception(keys)`,
    `sees_all_services(role, keys)` — менеджер или служба ресепшена видит и
    ведёт заявки всех служб (spec 0045 §3), остальные — своих,
    `normalize_service_keys(role, keys, *, known_service_keys) -> list[str]` —
    правила про список служб: менеджеру пусто, сотруднику и старшему хотя бы
    одна служба отеля, без повторов, по алфавиту (`ERR-AUTH-015`, 422). Ключи
    категорий передаёт вызывающий — ядро модуль requests не импортирует.
  - `staff_auth.find_hotel(slug) -> StaffHotel | None` — отель по slug (он же
    «код отеля» на входе, spec 0037 §3); сравнение точное, введённый руками
    код к slug приводит страница.
  - `staff_auth.login(tenant_id, staff_login, password, *, client_ip,
    remember=False, device_token=None) -> StaffSessionGrant` — вход по
    логину отеля (spec 0037 §3); `remember` — галочка «Запомнить меня»
    ([spec 0073](../../../docs/specs/0073-shared-computer-session-lock.md)),
    без неё сессия короткая — запирается после простоя. Формат логина
    до поиска (`ERR-AUTH-012`, бюджет не тратит), argon2id-проверка,
    rate-limit по паре «отель + логин» и двум ключам IP (канон 0023,
    `ERR-AUTH-001/-005/-006`); токен показывается один раз, в БД — SHA-256.
    Место argon2 (`shared/hash_slots.hash_slot`) дверь занимает до резерва
    попытки и до транзакции — так же вход суперадмина и повторный ввод пароля
    (#1765): не дождался — `ERR-PLATFORM-015`, пароль не проверялся, бюджет цел,
    соединение базы ожиданием не занято.
    Бюджет попыток тратят только отказы ERR-AUTH-001 (issue #207):
    `staff_credentials.reserve_login_attempt` занимает попытку до проверки
    пароля, дверь сообщает исход — `LoginAttempt.failed(known_login=)` оставляет
    списание, `proved()` возвращает (issue #1133: параллельная пачка упирается в
    лимит на резерве). Отказ по выдуманному логину не тратит IP-ключ настоящих учёток
    (`staff_login_ip`), только просторный `staff_login_ip_flood` — issue #486:
    гость из Wi-Fi отеля не запирает вход персоналу за тем же адресом; проверка
    до пароля одна для любого логина, ответ его существования не выдаёт
    (spec 0033 §3.3). `device_token` — cookie знакомого устройства: знакомый
    этому логину браузер идёт мимо ключей учётки и IP со своим ключом
    `staff_login_device` — один на учётку (`staff_devices`, issue #402, #1134);
    так же — дверь суперадмина. Успешный вход делает
    браузер знакомым и кладёт токен в `StaffSessionGrant.device_token` — его
    вызывающий ставит cookie. Адрес клиента
    вызывающий берёт каноном `shared/clientip.py`, а не из `request.client`.
  - `staff_auth.resolve_staff_session(token, *, background=False) ->
    ActiveStaffUser | None` — валидность сессии на каждом запросе
    (idle/absolute TTL из настроек); на нём построено звено
    `resolve_tenant_from_staff_session`. Короткая сессия (spec 0073 §2) после
    `STAFF_SESSION_SHORT_IDLE_MINUTES` без действий человека заперта:
    `background=True` (фоновое чтение — правило `auth.is_background_read`:
    `GET`/`HEAD` с `Sec-Fetch-Mode` не `navigate`) получает её с `locked=True`
    и не продлевает, остальные — None; через `STAFF_SESSION_LOCKED_TTL_HOURS`
    после запирания она истекает (#969). Звено резолвера пропускает запертую
    только к опросам экрана стойки — `auth.is_locked_read`: сигнал, фрагменты
    очереди, «Выездов и уборки» и доски номеров, фото в карточке заявки.
    `ActiveStaffUser` и `StaffContext`
    несут `locked`/`locks_at` (`session_locked`/`session_locks_at`).
  - `staff_auth.list_memberships(user_id) -> list[StaffMembership]` —
    активные членства для экрана выбора отеля (`/staff/`, spec 0033 §3.3).
  - `staff_auth.require_role(*roles, or_reception=False)` — фабрика
    FastAPI-зависимости страницы и JSON-действия кабинета (§11): cookie
    `STAFF_SESSION_COOKIE` → сессия (401 `ERR-AUTH-002`) → членство с уровнем
    из `roles` или, при `or_reception=True`, со службой ресепшена любого уровня
    по slug из пути (403 `ERR-AUTH-003`)
    → fail-closed сверка RLS-контекста запроса с тенантом действия (403,
    лог `staff.tenant_context_mismatch`; ревью #153). Возвращает
    `StaffContext` (actor для логов и `acting_user` доменных операций —
    `StaffContext.actor() -> StaffActor`, со службами членства — снимок у
    заявки, созданной формой, spec 0063 §2; `login` — логин отеля этого
    тенанта, его читает `load_staff_context`, spec 0041 §2.3; `service_keys`,
    `is_reception`, `is_housekeeping` и `sees_all_services` — службы членства,
    spec 0045, spec 0046; `ai_consents` и `has_ai_consent(recipient)` — отметки
    согласия этого отеля, суперадмину — всегда `True`, spec 0082 §2.3; `joined_at` —
    начало членства, по нему Welcome-тренинг узнаёт новичка, spec 0118 §5).
    Готовый контекст берёт из `scope["state"]` (ключ
    `STAFF_CONTEXT_STATE_KEY`) — его кладёт звено резолвера того же запроса
    (`staff_auth.load_staff_context`), поэтому сессия и членство не
    перечитываются повторно; фолбэк с полными запросами — для вызовов вне
    HTTP-конвейера.
  - `staff_auth.logout(token)`; `staff_auth.deactivate_user(user_id, *,
    actor_user_id)` — одна транзакция: статус, сессии, членства, ключи подписи
    (DoD #48, ADR-008 §8); `deactivate_user_in(session, user_id)` — то же в
    транзакции вызывающего (счётчики — для `log_user_deactivated` после коммита);
    `staff_credentials.hash_password(password, *, personal, hotel)`/`verify_password`/
    `normalize_login`/`require_login_format`/`password_external_id`/
    `parse_password_external_id`/`reserve_login_attempt` — канон паролей и
    логина отеля (их же используют бутстрап, инвайты и «Сотрудники»;
    `ERR-AUTH-006/-012` живут там же). Политика пароля (#486, #967) —
    `staff_password_policy.ensure_password_policy(password, *, personal, hotel)`,
    её зовёт `hash_password` до argon2 (`ERR-AUTH-007/-016`): не короче 8 и не
    угадывается первыми попытками — частый пароль (`common_passwords.txt`, источник
    и лицензия в шапке; и с цифрами и знаками вместо похожих букв), ряд клавиатуры
    (и ряд с краем до трёх букв или с частым паролем), повтор, пароль без букв, логин или имя из
    обязательного `personal`, слова отеля из обязательного `hotel` — его даёт
    `load_hotel_words(tenant_slug)` (название, код, город, страна) — и слова любого
    отеля; кириллицей, латиницей в любой ходовой записи или в чужой раскладке. Формат
    `external_id` = `<tenant_id>:<LOGIN>` собирает и разбирает только эта пара
    функций.
  - `staff_invites.create_invite(tenant_id, role, name, staff_login, *,
    invited_by, service_keys=(), job_title=None, memo_stage=None,
    memo_stage_required=False, actor=None)/revoke_invite/accept_invite(token, *,
    password)` — одноразовая ссылка-приглашение (TTL из настроек,
    `ERR-AUTH-004`). Службы приходят уже приведёнными `normalize_service_keys`
    и при принятии переходят в членство как есть; должность и этап подписи
    записок (#1328, этап 1…`MAX_MEMO_STAGE`, «обязательный» без этапа снимается) —
    тоже, с теми же событиями лога, что у ручной установки, а должность в
    приглашении стирается. Логин
    проверяется при выпуске: формат (`ERR-AUTH-012`, 422) и свобода в отеле
    среди учёток и ожидающих приглашений (`ERR-AUTH-012`, 409) — одно правило
    `taken_logins(session, tenant_id, staff_logins) -> set[str]` (для одного —
    `is_login_taken`, его зовёт CLI бутстрапа); строку и токен собирает
    `new_invite` — общая для выпуска по одному и списком. Принятие всегда создаёт нового User + identity + membership;
    логин, занятый между выпуском и принятием, ловит UNIQUE → `ERR-AUTH-004`,
    и приглашение гасится. Приглашение без
    логина (до миграции 0028 или от старого образа) мертво, как истёкшее.
    `staff_invites.list_pending_invites(tenant_id)` — ожидающие ссылки для
    страницы «Сотрудники» (без токенов: в БД хэши; строку собирает `pending_view`,
    общая с истёкшими);
    `staff_invites.describe_invite(token)` — куда и кем зовёт ссылка (или None
    на все невалидные исходы). Отзыв тенантно-скоупный: `revoke_invite(id, *,
    tenant_id, actor_user_id, actor=None)` — чужой инвайт неотличим от несуществующего;
    пишет `revoked_at` (миграция `0072`), отзывает и истёкшее («Убрать»); первый отзыв —
    строка журнала «Отозвано приглашение» от `actor` в сессии отеля (sec#44).
  - `staff_invite_reissue.reissue_invite(invite_id, *, tenant_id,
    actor_user_id) -> StaffInviteGrant` — новая ссылка взамен прежней, данные
    те же, срок заново, `invited_by` — тот, кто выдал (sec#20); принятое, отозванное,
    чужое — `ERR-AUTH-004`; логин
    истёкшего, ушедший другому, — `ERR-AUTH-012` (409).
    `list_expired_invites(tenant_id)` — истёкшие, не отозванные, за
    `EXPIRED_INVITE_SHOWN_DAYS` (14) дней; старше — не перевыпускаются и по id
    (`ERR-AUTH-004`, sec#44). `reissue_needs_password(invite_id, tenant_id) -> bool` —
    пароль до «Новой ссылки»: у «Менеджера» (#970) и с местом в записках
    (`staff_invites.carries_seat`, sec#44).
  - `staff_manager_grants.require_grant_password(staff, password, *, client_ip,
    device_token)` — пароль того, кто выпускает менеджера (#970): кабинет зовёт её
    до приглашения уровня «Менеджер» по одному и списком, «Новой ссылки» у такого
    приглашения и смены уровня на «Менеджер», а также перед ссылкой нового пароля, отключением и снятием с «Менеджера» (sec#30) и рычагами маршрута записок — имя, должность, этап, сброс подписи, приглашение с местом в записках и шаблон «Возврат депозита» (sec#44). Пусто или не подошёл — `ERR-AUTH-017`
    (`password`; пустой бюджет не тратит), исчерпан бюджет входа — `ERR-AUTH-006`.
  - `staff_invite_batch.create_invites(tenant_id, role, rows, *, invited_by,
    service_keys=())` — приглашения списком (spec 0072 §4): `rows` —
    `InviteRow(invited_name, login)`, 1…`MAX_BATCH_INVITES` (100). Плохая строка —
    формат, повтор в списке, занят — не выпускает ни одной: `ERR-AUTH-012` (422),
    `details` — `[{"row": N, "reason": "format" | "duplicate" | "taken"}]`, номер
    с 1. Иначе гранты в порядке строк, одной транзакцией; лог
    `staff.invite_batch_created` — id и число, без имён, логинов и токенов; строка журнала
    на каждое — «Приглашение менеджера» или «Приглашение сотрудника» (#970, sec#44).
  - `staff_logins.count_staff_logins(tenant_id, *, created_after, created_before)
    -> StaffLogins(logins, people)` — новые сессии кабинета сотрудников отеля в
    полуоткрытом окне (spec 0035 §8.1); суперадмин не в счёте.
  - `staff_logins.count_active_staff_accounts(tenant_id) -> int` — действующие членства
    отеля с действующей личностью, без суперадмина, на момент вызова (spec 0097 §2.1).
  - `staff_logins.staff_acted_since(user_ids, since) -> set[UUID]` — кто из них с `since` сам
    входил или действовал в кабинете (`staff_sessions.last_acted_at`): опрос открытой вкладки не
    в счёт, закрытая сессия — в счёт (spec 0114 §8).
  - `staff_problem_reports` (spec 0097, под `tenant_context`): `record_report(text, page)`,
    `list_reports(*, created_after, limit) -> list[ProblemReportRow]`,
    `count_reports(*, created_after, created_before) -> int` (окно полуоткрытое) и
    `delete_reports_before(cutoff) -> int` — шаг ретеншна. Текст в лог не пишется.
  - `staff_invite_limit.ensure_invite_budget(tenant_id, actor_user_id, *,
    amount=1)` / `record_invites_issued(...)` — лимит выпуска по (tenant,
    менеджер), `STAFF_INVITE_ISSUE_RATE_LIMIT_*` (умолчания — `shared/config.py`):
    три двери выше зовут проверку до записи (весь список целиком;
    не влезает — `ERR-AUTH-019`, 429, лог `staff.invite_rate_limited`) и учёт
    после. Бюджет тратит только выпущенное; Redis недоступен — fail-open.
  - `staff_team.list_tenant_members(tenant_id)` / `change_member_access(user_id,
    tenant_id, role, *, service_keys, actor_user_id, actor=None,
    password_confirmed=False, access_label=…)` / `deactivate_member(user_id, tenant_id, *,
    actor_user_id, actor=None)` — состав отеля для страницы «Сотрудники»
    (`TenantMemberView.invite_accepted_at` — когда принято приглашение учётки,
    `staff_invites.accepted_at_by_user`, #1135; `joined_at` — начало членства, как в `StaffContext`,
    spec 0118 §5). Снятие с «Менеджера» гасит его
    непринятые приглашения «Менеджер», «Старший» и с местом в записках (sec#44) этого отеля (`revoke_issued_invites(…,
    tenant_id=…)`, #970, sec#20) и без `password_confirmed` отказывает `ERR-AUTH-017`
    (sec#30). Снятие и отключение пишут строку журнала от `actor` — «Снят менеджер»,
    «Отключён сотрудник»; отключение — одной транзакцией в сессии отеля. Смена ниже
    «Менеджера» — строка «Изменены уровень и службы», было и стало — `access_label`
    (`AccessLabel`: подписи уровня и служб даёт кабинет, без неё — ключи; sec#44).
    Отключение убирает из этого отеля (`staff_removal.remove_from_hotel`, #162): у
    учётки, которую держит другой отель, — членство, логин и приглашения этого отеля,
    последний отель — учётку целиком (`deactivate_user_in`); лог — `staff.member_removed`
    или прежний `staff.user_deactivated` (`staff_removal.log_hotel_removal`).
    `staff_team.staffed_service_keys(tenant_id) -> frozenset[str]` — службы
    с хотя бы одним активным сотрудником (живое членство, не отключённая
    учётка): заявку службы без сотрудников лестница spec 0045 §4 сразу
    поднимает к ресепшену и менеджеру. `staff_team.active_service_member_ids(
    tenant_id, service_key) -> frozenset[UUID]` — те же активные сотрудники одной
    службы поимённо: раздача этажей действует только для них (spec 0053 §4).
    Все три тенантно-скоупные: цель обязана иметь активное членство В ЭТОМ
    отеле (`ERR-AUTH-008`), а свою учётку актор не трогает (`ERR-AUTH-011` —
    защита от самоблокировки последнего менеджера; принятие приглашения роль
    не меняет — оно всегда заводит новую учётку). Логин в строке — из
    идентичности этого отеля, учётка без него — `login=None`. Матрица прав —
    `docs/RBAC.md`. `staff_team.reset_member_passkeys(user_id, tenant_id, *,
    actor_user_id, actor=None) -> int` — «Сбросить подпись»: гасит ключи подписи учётки
    (spec 0077 §4), та же граница отеля и суперадмина; себе — нет (ERR-AUTH-011, sec#35);
    строка журнала «Сброшена подпись» от `actor` в сессии отеля (sec#44, пароль — у кабинета).
    `staff_team.set_member_ai_consents(user_id, tenant_id, recipients, *,
    actor_user_id, kept=(), actor=None, consents_label=…)` — отметки согласия на ИИ-разделы полным набором (spec 0082
    §2.2), прежние отметки получателей из `kept` (их галочек у отеля нет) не снимаются:
    та же граница отеля и суперадмина, себе — можно; лог
    `staff.member_ai_consents_changed`, данные разделов не трогает; смена — строка журнала
    «Изменены согласия на ИИ» от `actor` в сессии отеля (`ConsentsLabel`, sec#44).
    Хранитель архива служебных записок (spec 0088 §3) —
    `staff_memo_archive.set_memo_archive_keeper(user_id, tenant_id, *, keeper, actor)`:
    только суперадмин (`ERR-AUTH-003`), не себе (`ERR-AUTH-011`) и не суперадмину
    (`ERR-AUTH-013`), сверх предела действующих (`keepers_limit`: два, с флагом отеля
    `memo_archive_selection_enabled` — пять, #1396) — `ERR-AUTH-021`; снять можно и с отключённого;
    False — ничего не изменилось. Назначение гасит живые ссылки нового пароля
    (`staff_superadmin.expire_member_resets`).
    `staff_memo_archive.memo_archive_access(user_id, tenant_id) -> MemoArchiveAccess | None` —
    право на архив по базе: `KEEPER` — действующий сотрудник с отметкой, `SUPERADMIN` —
    действующий суперадмин с действующим членством (хранитель по умолчанию, #1358; отметка ему
    ничего не меняет), иначе None. `superadmin_ids(user_ids) -> frozenset` — кто из учёток
    суперадмин (подпись его выгрузки). Строка списка несёт отметку
    (`TenantMemberView.memo_archive_keeper`).
    Доступ к табелю (spec 0096 §8) —
    `staff_timesheet_access.set_timesheet_access(user_id, tenant_id, *, access, actor)`:
    `TimesheetAccess.KEEPER`, `VIEWER` или None (снять); те же отказы, что у хранителя архива,
    сверх `timesheet.max_keepers` ведущих (конфига нет — 5) — `ERR-AUTH-022`; выдача гасит живые
    ссылки нового пароля, новую такому сотруднику выдаёт только суперадмин, как хранителю архива.
    `staff_timesheet_access.timesheet_access(user_id, tenant_id) -> TimesheetAccess | None` —
    доступ по базе: действующие учётка и членство, не суперадмин; незнакомое значение — None.
    Строка списка несёт отметку (`TenantMemberView.timesheet_access`), запрос кабинета — её же
    (`StaffContext.timesheet_access`); `TimesheetAccess` — из `platform/timesheet_access`.
    Доступ к бюджетам (spec 0093 §6) —
    `staff_budget_access.set_budget_access(user_id, tenant_id, *, access, actor)`:
    `BudgetAccess.CONTROLLER`, `VIEWER` или None; те же отказы и гашение ссылок нового пароля,
    что у табеля, контролёров сверх трёх — `ERR-AUTH-023`. Строка списка несёт отметку
    (`TenantMemberView.budget_access`); в `StaffContext` её нет — раздел спрашивает модуль.
- Подпись сотрудника — ключ устройства (passkey) и подтверждение действия
  ([ADR-008](../../../docs/adr/ADR-008-identity-and-access.md) §8,
  [spec 0077](../../../docs/specs/0077-staff-memos.md) §4; потребители — кабинет
  и модуль `memos`, PR 3–5 серии #936). Принимают `StaffContext` запроса:
  - `staff_passkey_binding.begin_binding(staff, password, *, client_ip,
    device_token, user_agent) -> str` — параметры `navigator.credentials.create`
    (JSON); `finish_binding(staff, credential_json, *, user_agent, notice_url) ->
    PasskeyInfo` — ответ браузера проверен, ключ записан, владельцу — пуш;
    название устройства сервер выводит из `user_agent` сам (`device_label`).
    Алгоритмы ключа — свой список `SUPPORTED_KEY_ALGORITHMS`, а не умолчание
    `webauthn`: только те, что знает проверка архива записок (spec 0088 §4.1).
    Только в запомненной сессии («Запомнить меня») или с телефона (`iPhone`,
    `Android` с `Mobile`) и не суперадмину; отказы — `ERR-AUTH-018` с причиной
    в `details`, пароль — `ERR-AUTH-017`/`ERR-AUTH-006`.
    `binding_refusal(staff, user_agent) -> str | None` — та же причина без
    исключения: страница «Моя подпись» объясняет отказ до ввода пароля.
  - `staff_passkeys.list_passkeys(user_id)`, `revoke_own_passkey(staff,
    passkey_id, password, *, client_ip, device_token) -> bool`,
    `revoke_user_passkeys(session, user_id, reason) -> int` (в транзакции
    деактивации, стирания, «Сбросить подпись» и нового пароля по ссылке),
    `require_password(staff, password, *,
    client_ip, device_token)` — повторный пароль: вторая дверь, где доказывается
    пароль, бюджеты — те же, что у входа. `prove_password(user_id, tenant_id, login,
    password, reserve) -> bool` — сама сверка под бюджетом `reserve`, общая с
    `staff_confirm_colleague`.
  - `staff_passkey_notice.unseen_bindings(staff)`, `acknowledge_binding(staff,
    passkey_id) -> bool`, `disown_binding(staff, passkey_id, password, *,
    client_ip, device_token) -> bool` — плашка о привязке; сессия, привязавшая
    ключ, её не видит и не закрывает. «Это не я» — с паролем и только пока плашка
    открыта: гасит ключ и все сессии учётки, кроме текущей.
  - `staff_confirm.begin_confirmation(staff, subject) -> ConfirmationRequest`
    (`options_json` для `navigator.credentials.get` или None — ключей нет,
    только пароль); `confirm_with_passkey(staff, subject, *, challenge_id,
    credential_json)` / `confirm_with_password(staff, subject, *, challenge_id,
    password, client_ip, device_token) -> ConfirmationProof`; отказ —
    `ERR-AUTH-017`. Вызов — 5 минут, одноразовый, только для начавшей сессии
    и того же `subject`. `content_sha256(*parts)` — хэш содержимого записи.
  - `staff_confirm_colleague.begin_colleague_confirmation(staff, subject,
    signer_user_id)` / `confirm_with_colleague_password(staff, subject, *,
    signer_user_id, challenge_id, password) -> ConfirmationProof` — пароль коллеги
    в сессии `staff`: сессия прежняя, в доказательстве `session_user_id`. Отказы
    ERR-AUTH-017: `shared_screen` — действие не объявлено допускающим общий экран
    (`ConfirmationSubject.shared_screen`, умолчание — нет), `signer` — этот человек
    здесь подтвердить не может. Попытки — по подписанту и по сессии
    (`staff_colleague_account`, `staff_colleague_session`), бюджетов входа не
    касаются. Вызов гасится до сверки пароля: ошибся — новый `begin`. Неверный
    пароль — и в `staff_logins_total{outcome="rejected"}`. Записал действие — `announce_colleague_confirmation(tenant_id,
    signer_user_id, what, *, url, recorded=True)`: пуш подписанту, `what` — без имён и сумм.
    Пароль подошёл, а действие не записалось — тот же вызов с `recorded=False` («Введён ваш
    пароль … Действие не записано»), до ответа.
  - `staff_confirm.verify_proof(subject, proof, *, signer_user_id) ->
    ProofStatus` — `verified` / `mismatch` / `password_only` (у пароля
    проверять криптографически нечего) / `disowned` (сходится, но ключ
    отвергнут «Это не я»). Погашенный ключ прошлые подписи проверяет. Модуль
    хранит `ConfirmationProof` JSON-ом рядом с записью; у пароля в нём
    `password_reset_at` — когда пароль задан по ссылке нового пароля (её
    выдаёт и менеджер, #944), лист подписей показывает это время.
  - `staff_passkey_history.passkey_history(passkey_ids) -> {id: PasskeyHistory}`
    — у подписи ключом то же для листа: `reset_revoked_at` (ключ погашен новым
    паролем по ссылке — его мог привязать знавший старый пароль) и
    `bound_after_reset_at` (последний сброс пароля по ссылке до привязки).
  - `staff_passkey_records.passkey_records(passkey_ids) -> {id: PasskeyRecord}`
    — открытый ключ и запись о привязке для проверки без программы (spec 0088
    §4.1), погашенные тоже; чей ключ, сверяет вызывающий.
  - `staff_actions.record_staff_action(session, actor, record)` — строка
    журнала изменений в сессии ДЕЙСТВИЯ (только `session.add`, своей
    транзакции нет: откат действия откатывает строку). Зовут `requests`,
    `guests`, `documents` (правка реквизитов и «Проверено», spec 0049 Р-10)
    `prearrival` (показ данных документа, `booking_ref`, spec 0104 §5),
    `staff_manager_grants` (новый менеджер, #970) и `staff_memo_archive` (хранитель архива), только с личностью (`StaffActor`); путь без личности не пишет.
    Исключение — `record_automatic_action(session, record)` для действий
    системы (`AUTOMATIC_ACTIONS`: автовыезд по сроку, spec 0043 §2.3, и пять
    действий сверки со снимком Opera `stay_pms_*`, spec 0058 §2.5),
    `actor_*` = NULL, на странице — «автоматически».
    `list_staff_actions(*, day_start, day_end, actor_login, actions, limit,
    offset, category_ids=None)` и `list_staff_action_logins(*, category_ids=None)`
    — страница «Журнал изменений»; `category_ids` — граница старшего: строки, где
    служба «откуда» или «куда» из набора (spec 0045 §3);
    `count_staff_actions(*, windows, actor_login, actions, category_ids=None) -> list[int]` —
    числа плашек дней той же страницы (#1684): одним запросом по индексу
    `(tenant_id, occurred_at)`, с теми же фильтрами;
    `list_request_events(*, since, until, category_ids) -> list[RequestEventRead]` —
    строки `REQUEST_EVENT_ACTIONS` (взятие, «Готово», возврат, передача, возврат
    выполненной в работу `request_reopened` — spec 0080 §2.4) заявок,
    у которых в периоде есть взятие или «Готово» в службах `category_ids`; все
    строки этих заявок, и раньше `since`, по `(request_id, occurred_at)` — опора
    `requests.staff_stats` (страница «Статистика», spec 0065 §3);
    `delete_staff_actions_before(cutoff) -> int` — джоба ретеншна
    `channels/common`. `StaffAction` (значения колонки) реэкспортируется
    отсюда; подписи — у страницы.
  - Бутстрап первого менеджера — CLI `python -m
    hospitality.tools.staff_bootstrap <ЛОГИН> --name "Имя" --tenant-slug <код>`
    (пароль — getpass; дальше только приглашения из кабинета).
- Файлы ([spec 0047](../../../docs/specs/0047-file-storage.md); потребители —
  room service #418, документы #493, ретеншн `channels/common`). Всё — в
  контексте тенанта:
  - `files.store_upload(purpose, data, original_name, *, uploaded_by_user_id=None,
    guest_identity_id=None) -> UploadedFileRead` — проверка содержимого,
    антивирус для PDF и DOCX (spec 0075), шифрование, `put` в хранилище через
    порт, строка `uploaded_files`; отказ — `ERR-FILES-001…003`, вирус — `007`,
    нет ключа — `005`, хранилище упало — `006`, антивирус не ответил — `008`.
  - `files.read_file(file_id) -> StoredFile` (метаданные + байты),
    `files.copy_file(file_id) -> UploadedFileRead` (те же байты и сумма под новым ключом и
    строкой, без песочницы — spec 0077 §5.2), `files.store_icons(sign_file_id, background)
    -> dict[str, UUID]` (иконки из знака отеля, spec 0115 §3; отказ песочницы — `006`) и `files.delete_file(file_id)`; нет или чужой —
    `ERR-FILES-004`. `files.clean_original_name(name, extension)` — имя без пути и
    управляющих символов с расширением проверенного содержимого.
  - `files.file_response(stored)` — HTTP-ответ: `nosniff`, `CSP: sandbox`,
    PDF/DOCX/XLSX вложением, файлы гостя, фото требования и вложения записок без кэша. Маршрут выдачи с проверкой права
    пишет потребитель.
  - `files.attachment_disposition(filename)` — заголовок «скачать как» с
    ASCII-запасным и UTF-8 именем (RFC 6266); его же берёт выгрузка для 1С
    (spec 0052).
  - `files.delete_expired_files(purpose, *, created_before) -> int` — ретеншн.
  - `FilePurpose` (`menu_photo`, `guest_document`, `request_photo`, `hotel_logo` —
    знак отеля, spec 0066 §4, `document_logo` — логотип печатных бумаг, spec 0077 §5.1, `cabinet_mark` — знак отеля в кабинете и иконки приложения, spec 0115, `memo_demand` — фото требования объяснения, spec 0077 §6, `memo_attachment` — вложение записки, spec 0077 §5.2, `welcome_photo` — фото Welcome-тренинга, spec 0118 §9) —
    реэкспорт из `file_content`. Порт хранилища и адаптеры потребитель не видит.
  - `file_sandbox.extract_text_isolated(data) -> ExtractedText` — текст PDF/DOCX
    в дочернем процессе (spec 0049 Р-4; потребитель — воркер модуля documents):
    `text` / `no_text` (скан) / `failed` (битый файл, DTD, таймаут); ребёнок умер —
    `SandboxFailedError`. `file_sandbox.check_sandbox()` — проба на пустом входе:
    молчит, если песочница жива, иначе `SandboxFailedError` — так потребитель
    отличает файл, убивший ребёнка лимитом, от сломанной среды (#511). От stderr
    ребёнка родитель держит только хвост.
  - `file_sandbox.read_table_isolated(data) -> tuple[TableRow, ...]` — строки CSV или
    XLSX в дочернем процессе (spec 0096 §3; потребители — адаптер `punch_file` и итоги
    ручного табеля модуля `timesheet`): `TableRow(line, cells)`, ячейки — текст. Не
    читается — `TableError` с классом (`format` | `size`) и номером строки; файл больше
    10 МБ, таймаут и ребёнок, убитый лимитом на этом файле, — `size`. Песочница мертва
    и на пустом входе или ребёнок ответил не таблицей (ответ длиннее
    `TABLE_ANSWER_MAX_BYTES`, сверх потолков ячеек и знаков) — `SandboxFailedError`
    (sec#53).
  - `file_sandbox.render_pages_isolated(data) -> tuple[bytes, ...]` — страницы PDF (WebP) в
    дочернем процессе (spec 0077 §5.2; потребитель — печать записки кабинета). Не показать целиком —
    `PagesError` (`password` | `broken` | `too_many` с числом страниц | `too_heavy` | `incomplete`);
    таймаут и ребёнок, убитый лимитом на этом файле, — `too_heavy`; песочница мертва —
    `SandboxFailedError`.
  - `file_sandbox.read_office_isolated(data) -> OfficeFile` — содержимое DOCX или XLSX в
    дочернем процессе (spec 0077 §5.2; потребитель — окно просмотра вложений записки): документ
    данными, без разметки, и картинки WebP. Не показать — `OfficeError` (`password` | `broken` |
    `old_format` | `too_big`); таймаут и ребёнок, убитый лимитом на этом файле, — `too_big`;
    песочница мертва — `SandboxFailedError`.
  - `file_sandbox.rebuild_signature_isolated(data) -> RebuiltSignature` — снимок подписи
    в дочернем процессе (spec 0077 §4.1; потребитель — модуль `memos`): PNG и его размеры.
    Не подпись, таймаут и ребёнок, убитый на этой картинке, — `SignatureRejectedError`
    с `SignatureProblem`; песочница мертва и на пустом входе — `SandboxFailedError`.
  - `file_sandbox.unpack_archive_isolated(data) -> list[tuple[str, bytes]]` — файлы
    zip-архива в дочернем процессе (spec 0118 §3; потребитель — загрузка курса модуля
    `mentor`): не читается — `ArchiveError` с классом (`format` | `size`), таймаут и ребёнок,
    убитый лимитом на этом архиве, — `size`; песочница мертва — `SandboxFailedError`.
  - `upload_form.read_upload_form(request, *, max_body_bytes, max_files) -> UploadForm`
    (маркер CANONICAL) — тело формы с файлами: потолок до разбора (`Content-Length`
    и счёт байтов потока), файлы только в памяти — не `request.form()`, который
    кладёт файл больше 1 МиБ открытым текстом в `/tmp` (ревью #495, Н-2). Общий предел
    тела приложения (`shared/body_limit.py`, 1 МиБ) поднимает до потолка формы сама —
    поэтому маршрут зовёт её после входа и прав (#968). Отказы —
    `UploadBodyTooLargeError` (и отказ общего предела), `UploadTooManyFilesError`,
    `UploadFormMalformedError`; код ошибки выбирает маршрут.
- Шифрование полей БД (`field_encryption`, spec 0049 Р-3; первый потребитель —
  модуль documents): `encrypt_field(plaintext, aad) -> bytes`,
  `decrypt_field(blob, aad) -> str`, `field_aad(tenant_id, table, row_id, column)`.
  Ключ — `FILE_ENCRYPTION_KEY`; нет или не тот, шифртекст из чужой строки —
  `ERR-FILES-005` (503). `field_hmac(value, tenant_id, purpose) -> str` — отпечаток, по которому
  значение узнают, но не прочтут: ключ производный (HKDF), свой у отеля и назначения; первый
  потребитель — отказ от писем до заезда (`modules/prearrival`, spec 0101 §4).
- Уведомления на телефон ([spec 0050](../../../docs/specs/0050-staff-web-push.md);
  потребители — `staff_portal/push_api.py` и рассылка `staff_portal/push_sweep.py`).
  Всё — в контексте тенанта, порт `WebPushPort` потребитель не видит:
  - `staff_push.save_subscription(user_id, endpoint, p256dh, auth)` — upsert по
    `(tenant_id, endpoint)`, сверх 5 на сотрудника — вытесняется давняя; адрес не
    службы пуша или ключи не той формы — 422 `ERR-PUSH-001`.
  - `staff_push.delete_subscription(user_id, endpoint) -> bool` — «Выйти».
  - `staff_push.send_test(user_id, endpoint, *, url) -> PushOutcome | None` —
    проверочное уведомление на свой телефон через `TEST_DELAY_SECONDS` (4 с, #1744):
    пауза без транзакции, подписка читается после неё, отмена обработчика
    отправку не прерывает; `None` — такой подписки нет.
  - `staff_push.deliver(subscription, message, *, ttl_seconds, log_failure=True)
    -> PushDelivery` — одна отправка: `gone`/`rejected` (и адрес, который
    нынешняя проверка не пропускает) удаляют подписку (`ERR-PUSH-002`), `failed`
    — `ERR-PUSH-003` (у рассылки — одной строкой на проход), `delivered` ставит
    `last_delivered_at`. Сеть — вне транзакций (ADR-016). `PushMessage` —
    `{title, body, url, tag}` без текста гостя.
  - `staff_push.delete_member_subscriptions(session, user_id) -> int` — в
    транзакции «Стереть учётку» (`staff_superadmin.erase_member`).
  - `staff_push_journal.list_push_tenants()`, `load_recipients() ->
    (list[PushRecipient], удалено)`, `load_announced()`, `save_announced(previous,
    current)`, `mark_primed(ids)` — данные прохода рассылки; `PushRecipient` —
    сотрудник, его `StaffAudience`, телефоны и отметки согласия на ИИ-разделы.
- `staff_auth.StaffAudience` — кого зовёт сигнал кабинета: отель, уровень,
  службы (база `StaffContext`, хэшируется — ключ группы рассылки, spec 0050 §6).
- Суперадмин ([spec 0044](../../../docs/specs/0044-superadmin.md); потребители —
  `staff_portal/` и CLI `tools/superadmin`):
  - `staff_superadmin.superadmin_login(tenant_id, login, password, code, *,
    client_ip) -> SuperadminSessionGrant` — своя дверь: логин отеля + пароль +
    код из приложения одним ответом `ERR-AUTH-001`, бюджет попыток общий с
    `staff_auth.login`, сессия на `STAFF_SUPERADMIN_SESSION_TTL_MINUTES`.
    `staff_auth.login` учётку с `is_platform_admin` не пускает.
  - `staff_superadmin.require_superadmin` — FastAPI-зависимость: `require_role
    (manager)` + флаг (иначе 403 `ERR-AUTH-003`); флаг перепроверяется в
    транзакции действия.
  - `staff_superadmin.issue_password_reset(user_id, tenant_id, *,
    actor_user_id, actor=None) -> PasswordResetGrant` (строка журнала «Выдана ссылка
    нового пароля» от `actor`, sec#30) / `erase_member(user_id, tenant_id,
    *, actor_user_id)` (учётку, которую держит другой отель, — только в этом:
    `staff_removal.erase_in_hotel`, `tenant_memberships.erased_at`, #162) — цель обязана
    иметь членство в отеле, не стёртое ни целиком, ни в нём (`ERR-AUTH-008`),
    не своя (`ERR-AUTH-011`), не суперадмин (`ERR-AUTH-013`). Ссылку выдаёт и
    менеджер отеля — только сотруднику и старшему (`MANAGER_RESETTABLE_ROLES`) без
    отметки хранителя архива записок ни в одном отеле (spec 0088 §3), иначе `ERR-AUTH-003`; членство актора перепроверяется в транзакции); событие —
    `MANAGER_PASSWORD_RESET_ISSUED`, лог — с `by_superadmin` (#944).
  - `staff_password_reset.describe_password_reset(token)` /
    `accept_password_reset(token, *, password)` — анонимная дверь ссылки;
    невалидная — `ERR-AUTH-014`; в том числе ссылка, которую выдавший больше не вправе
    выдать (`staff_superadmin.reset_issuer_entitled`, sec#21).
  - `staff_team` не даёт менеджеру сменить роль или отключить суперадмина
    (`ERR-AUTH-013`) и не показывает стёртых (`TenantMemberView.
    is_platform_admin` — пометка строки).
  - `totp.generate_secret / code_at / matching_step / provisioning_uri` —
    TOTP; `superadmin_alerts.build_superadmin_alert_handler(alert_sender)` —
    подписчик, регистрирует воркер.

## События

- Публикует: `canary.created` (`CanaryCreated`) — демонстрационное событие
  канона; публикуется тестами и `hospitality/tools/publish_demo_event.py`
  (сквозная проверка конвейера на staging). `staff.superadmin_acted`
  (`SuperadminActed`) — вход и действия суперадмина, в той же транзакции, что
  действие (spec 0044 §6); нагрузка без логинов и имён. Тем же событием —
  сброс пароля менеджером (#944), новый менеджер отеля (#970, `count` — число
  приглашений списком), подключение отеля оператором и правка его профиля (spec 0097
  §5, публикует `tools/onboard_tenant` в транзакции записи конфига).
- Потребляет: `canary.created` — подписчик `echo_canary_created`;
  `staff.superadmin_acted` — `superadmin_alerts` (уведомление основателю).
  Оба регистрирует composition root воркера (`hospitality/worker.py`).

## Таблицы

- `tenants` (миграции `0001`, `0005`) — реестр тенантов: `id` (UUID), `slug`
  (уникальный человекочитаемый идентификатор), `name` (отображаемое имя —
  единственный источник, в конфиг не дублируется), `config` (JSONB, форма —
  `TenantConfig`; NULL = онбординг не завершён), `created_at`, `updated_at`.
  Таблица НЕ тенантная (это сам реестр), поэтому без `tenant_id`/RLS;
  RLS-канон для тенантных таблиц — Task 0009.
- `tenant_isolation_canary` (миграция `0002`) — канонический образец тенантной
  таблицы, якорь обязательного теста изоляции; в проде пуста.
- Staff-идентичность (миграция `0017`, spec 0033 §3.1) — платформенный мир
  ВНЕ RLS (ADR-008 §6; whitelist-исключения P-4 — docstring миграции):
  `users` (личность, без tenant_id), `user_identities` (способы входа;
  `secret_hash` — argon2id), `tenant_memberships` (уровень и службы живут здесь,
  `service_keys VARCHAR(63)[]` — миграция `0033`; должность `job_title` — миграция `0087`; хранитель архива записок — `memo_archive_keeper`, миграция `0088`; этап подписи записок — `memo_stage`, `memo_stage_required`, миграция `0089`; доступ к «Ответам на отзывы» — `reviews_access`, миграция `0164`; отметка «Руководство» — `memo_leadership`, миграция `0096`; отметка доступа к «Продажам» — `sales_access VARCHAR(16)[]`, миграция `0106`; доступ к табелю — `timesheet_access`, миграция `0104`; отметка бюджетов — `budget_access` (`controller` / `viewer`), миграция `0107`; UNIQUE user+tenant), `staff_sessions` (opaque-токен, в БД SHA-256; idle/absolute
  TTL; `remembered` — «Запомнить меня», миграция `0066`, умолчание `false`; `last_acted_at` — вход и действия человека без фоновых опросов, миграция `0154`, spec 0114 §8), `staff_invites` (одноразовые приглашения, в БД SHA-256 токена; логин
  сотрудника — колонка `login`, миграция `0028`; службы — `service_keys`,
  миграция `0033`; отзыв — `revoked_at`, миграция `0072`). У `kind=password`
  `external_id` = `<tenant_id>:<LOGIN>` (spec 0037 §6): уникальность логина в
  отеле даёт UNIQUE `(kind, external_id)`; email-идентичности миграция `0028`
  удалила. PII: `users.display_name`, `user_identities.external_id` (логин),
  `staff_invites.invited_name`, `staff_invites.login` — docs/PII_REGISTRY.md.
- Суперадмин (миграция `0032`, spec 0044 §7) — тоже платформенный мир без
  RLS и без `tenant_id`: `staff_second_factors` (секрет кода из приложения —
  открытым, хэшировать нельзя; шаг последнего принятого кода),
  `staff_password_resets` (ссылки нового пароля: идентичность, SHA-256 токена,
  кто выдал, срок, `used_at`). `users.status = 'erased'` — стёрт суперадмином
  (VARCHAR без CHECK, схема не менялась).
- `staff_known_devices` (миграция `0065`, spec 0033 §3.3, issue #402) — знакомые
  устройства входа, платформенный мир без RLS: пара «SHA-256 токена cookie
  `staff_device` + `user_id`» (FK CASCADE, UNIQUE пары), `created_at`,
  `last_used_at` — последний вход по ней; знакомой пара остаётся
  `KNOWN_DEVICE_TTL_DAYS` дней от него. Ретеншн не нужен: строк — по одной
  на браузер и логин.
- `staff_passkeys` (миграция `0070`, ADR-008 §8, spec 0077 §4) — ключи подписи
  сотрудников, платформенный мир без RLS: `user_id` (FK CASCADE), `credential_id`
  (UNIQUE), открытый ключ COSE, `sign_count` (BIGINT — счётчик WebAuthn uint32),
  `device_label`, `bound_session_id` (без FK), `created_at`, `last_used_at`,
  `owner_seen_at` (плашка о привязке закрыта), `revoked_at` + `revoked_reason`.
  Строки не удаляются: погашенный ключ проверяет прошлые подписи. PII:
  `device_label`, `credential_id` — docs/PII_REGISTRY.md.
- `staff_action_log` (миграции `0030`, `0031`, `0034` и `0091`, spec 0041, 0042 и 0045) — журнал изменений кабинета,
  тенантная таблица по канону `TenantIsolationCanary` с RLS-блоком 0002. Кто
  (`actor_user_id` FK SET NULL + снапшот `actor_login`), когда, что
  (`action`), над чем — снапшоты `#N`/дня/службы/комнаты, `request_id`/
  `stay_id` без FK. Пары «откуда/куда»: комнаты переселения
  (`room_number`/`room_number_to`) и службы передачи заявки
  (`category_name`/`category_name_to`, spec 0042) и их id `category_id`/`category_id_to`
  без FK — граница старшего (spec 0045 §3; строки до `0034` — NULL). Текстов гостя нет по построению; имена
  сотрудника — только у «Изменено имя» (`subject_user_id` FK SET NULL, `subject_name`/`subject_name_to`,
  миграция `0091`, #1335); та же пара — должность, этап подписи, уровень и службы, согласия на ИИ
  «было → стало» (sec#44), место в порядках записок (#1917). Индекс
  `(tenant_id, occurred_at DESC)`. Срок — как у текстов гостей (spec 0032),
  удаляет джоба ретеншна. PII: `actor_login`.

- `uploaded_files` (миграция `0036`, spec 0047) — метаданные файлов в
  хранилище, тенантная таблица по канону `TenantIsolationCanary` с RLS-блоком
  0002: назначение, `storage_key` (`{tenant}/{purpose}/{uuid}.{ext}`,
  UNIQUE), тип, размер, sha256, `original_name` (PII), `uploaded_by_user_id`
  FK SET NULL, `guest_identity_id` без FK. Сам файл — шифртекст на томе.
  Индекс `(tenant_id, purpose, created_at)` — ретеншн.

- `staff_push_subscriptions` (миграция `0038`, spec 0050 §4) — подписки телефонов
  персонала на веб-пуш, тенантная таблица по канону `TenantIsolationCanary` с
  RLS-блоком 0002: `user_id` (FK CASCADE; «Стереть учётку» строку `users` не
  удаляет — подписки удаляет сама), `endpoint` (адрес службы пуша, PII —
  идентификатор телефона), ключи браузера `p256dh`/`auth` (base64url),
  `last_delivered_at`, `primed_at` (первое включение пройдено, миграция `0045`).
  UNIQUE `(tenant_id, endpoint)` — телефон под другим логином переходит к новому
  сотруднику (и снова проходит первое включение); индекс `(tenant_id, user_id)`.
- `staff_push_announcements` (миграция `0045`, spec 0050 §6) — журнал рассылки
  пуша, тенантная таблица с RLS-блоком 0002: первичный ключ `(tenant_id, user_id,
  call_key)`, ключ — `new:<заявка>:<служба>`, `overdue:…`, `raised:…`,
  `call:<номер доски>:<шаг>`, `lesson:<день>`, без текста гостя. Проход оставляет в нём только то,
  что зовёт сейчас — ретеншн не нужен.
- `staff_problem_reports` (миграция `0101`, spec 0097) — «Сообщить о проблеме»,
  тенантная таблица с RLS-блоком 0002: `text` (≤ 1000), `page` (имя шаблона экрана,
  пусто — неизвестен), `created_at` (индекс); без `user_id` и имени. Текст —
  слова сотрудника (PII_REGISTRY), 90 дней — шаг ретеншна 15а.

## Зависимости

Внутренние: `hospitality.shared` (канон БД — `Base`, `UTCDateTime`, `utc_now`,
`platform_session_scope`; канон событий — `DomainEvent`, `publish`; канон
ошибок — `AppError`; канон rate-limit — `consume_rate_limit`; метрики —
`record_staff_login`).
Направление kernel: `platform` → `shared`, обратное запрещено (import-linter).
Внешние сверх общих для проекта: `argon2-cffi` (хэш пароля сотрудника,
spec 0033 §3.1); `webauthn` (проверка ответов WebAuthn ключа подписи, ADR-008 §8 —
своей криптографии нет); `pillow` и `cryptography` (проверка и перекодирование
картинки, AES-256-GCM файлов — spec 0047). Хранилище файлов — через порт
`shared/ports/file_storage.py`; адаптер кладёт composition root. TOTP суперадмина — stdlib (`hmac`, `hashlib`), без
зависимости (spec 0044 §9).

## Типовые сценарии изменения

- Новое НЕобязательное поле конфига тенанта → поле со значением по умолчанию
  в `TenantConfig` (`config_schema.py`; поле заявок и персонала — в `RequestSettings`,
  `request_config.py`) или `HotelProfile` + тест валидации; `schema_version` не
  меняется. Новое имя, нужное снаружи, — ещё и реэкспорт в `config.py`. Строки в таблице отката `deploy.md` (часть C) поле не требует:
  образ с правкой #387 незнакомое поле читает (абзац «Поле конфига тенанта» там же).
- Несовместимое изменение конфига → повышение `TENANT_CONFIG_SCHEMA_VERSION`
  + скрипт миграции конфигов всех тенантов (§6; дисциплина как у Alembic) +
  обновить статью ERR-PLATFORM-006.
- Изменение демо-тенанта → `demo_tenant_config()` в `seed.py`; уже засеянные
  среды сид не перезапишет — на staging поправить конфиг руками через
  `store_tenant_config` или пересоздать тенанта.
- Новая колонка `tenants` → `models.py` + `alembic revision --rev-id NNNN
  --autogenerate` + этот README (раздел «Таблицы»).
- Новая тенантная таблица модуля → копия канона `TenantIsolationCanary`
  (модель) + RLS-блок в миграции по образцу `0002` + строка в группе её смысла в
  `offboarding_inventory.py` (spec 0113 §3; без неё краснеет
  `tests/test_tenant_offboarding_inventory.py`). То же — новая таблица без `tenant_id`
  (`PLATFORM_TABLES`) и новое назначение файла (`FILE_PURPOSES`).
