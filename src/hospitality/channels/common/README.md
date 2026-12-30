# channels/common — общее ядро гостевых каналов (spec 0027 §2)

## Назначение

Канал-агностичная часть гостевых каналов: единая персистенция диалога,
общий «ход гостя» и событие эскалации. Транспортные адаптеры
(`channels/telegram`, `channels/web`, `channels/whatsapp`) зовут это ядро —
инварианты spec 0022/0023/0025 живут в одном месте, а не в копиях. Вынесено
из `channels/telegram` с приходом второго канала (PR #113, поведение не
менялось). Композиционный слой (§5.1); ядро НЕ импортирует транспорты.

## Состав

| Файл | Что даёт |
| --- | --- |
| `models.py` | `Conversation`, `Message`, `RequestOrigin`, `ConversationEscalation`, `UnansweredQuestion`, `GuestReplyLanguageCheck` — тенантные таблицы диалога (§9, RLS-канон; миграции 0008/0009/0015/0026/0029/0039/0085). `Message.request_id` (0068, nullable, без FK) — заявка, итог которой сообщает исходящее: под ним веб-чат ставит кнопки оценки (spec 0076 §4.1); пишет только `notify_guest_on_request_closed` через `record_outbound_message(request_id=)`. `Message.file_id` (0084, nullable, FK на `uploaded_files` ON DELETE SET NULL) — файл входящего фото гостя, `content_kind = photo` (`MessageContentKind.PHOTO`, [spec 0081](../../../../docs/specs/0081-guest-request-photo.md) §6); пишет `guest_photo.insert_inbound_photo` (маршрут фото веб-чата), нормализация входящих фото не порождает |
| `store.py` | Идемпотентная запись диалога (P-8), гейт P-9, привязки заявок, окно истории `MAX_HISTORY_MESSAGES` (#74), выборка для страницы веб-чата, обратный поиск заявки по реплаю на сообщение бота (белый список ключей `staff:request_created`/`staff:request_unclaimed`/`staff:request_stalled`/`staff:note_prompt`/`staff:cancel_prompt`; `load_staff_prompt` — вид вопроса бота с ForceReply и заявка по его ключу, spec 0057 §2; `load_staff_pick` — ключ и текст ответа с кнопками-кандидатами `#N`, ключа нет в белом списке — заявок у ответа несколько, spec 0021 П-2 п.5; `load_staff_notification_target` — чат, сообщение и исходный текст уведомления о заявке, основа карточки в Telegram, #92; `load_staff_reminder_targets` — чат и сообщение каждого напоминания о заявке, их кнопки перерисовываются вместе с карточкой, #235; **в пределах диалога реплая**: `external_message_id` уникален только внутри чата, а чатов служб шесть — spec 0026, issue #206) |
| `guest_turn.py` | `run_guest_turn` — ход гостя: ЧП-перехват 0034 первым действием (без LLM и раньше лимита; его реплика уходит и при упавшей эскалации, #382; лог с маркером и счётчик `emergency_intercepted_total`, #294) → rate-limit и предел длины 0023 ДО оркестратора (`chat_limits.py`) → замок диалога (#91, ниже) → история/pending/снапшот 0025 → оркестратор с потолком хода `GUEST_TURN_DEADLINE_SECONDS` (spec 0055: дольше гость модель не ждёт, дальше — деградация §7.8) → pending (пакет действий — ключ `more`, только у пакета, spec 0078 §4) → привязка ADR-011 каждой заявки хода → ждущие фото гостя в заявки хода (`guest_photo.attach_pending_photos`, spec 0081 §3; сбой — WARNING) → эскалация 0022 (через `escalate`, в outbox ДО реплики; не дошла до человека — реплика-обещание заменяется текстом «позвоните на ресепшен», spec 0051) → реплика → строка «вопрос без ответа» 0036 §6 (последней: её сбой не отнимает у гостя реплику); транспорт — параметр `reply`, ключ лимита — параметр `rate_limit_key` (оба канала — stay_id привязки; Telegram — spec 0074), `verified_room_number` — комната из привязки, `verified_stay_id` — её Stay, уходит в заявки хода (spec 0054); возвращает id первой заявки, созданной ходом (иначе None) — web по нему подсказывает гостю, где ждать итог (#223) |
| `guest_photo.py` | Фото гостя к заявке ([spec 0081](../../../../docs/specs/0081-guest-request-photo.md) §3, §6): `insert_inbound_photo` / `find_inbound_photo` / `is_conversation_photo` — запись и чтение входящего фото (`content_kind = photo`, единственный писатель `messages.file_id`; не в `store.py` — тот за R-3); `receive_guest_photo` — правило при приходе: свежая (не старше `PHOTO_ATTACH_WINDOW`, 60 минут) открытая заявка диалога получает фото через `requests_api.attach_request_photos`, иначе фото ждёт текста или «да» гостя (гейт P-9 с `create_service_request`); ответ — статический текст на языке страницы (`reply_text`, kk/ru/en), записан исходящим, модель видит его своей репликой; `attach_pending_photos` — шаг хода сразу после привязки заявок: ждущие фото (моложе окна, ни к одной заявке не приложенные) — в каждую заявку хода, best-effort. Жалоба ([spec 0119](../../../../docs/specs/0119-guest-complaints.md) §5): фото до и после неё ложится к открытому делу и к заявке этого дела, к другим — нет: карточку заявки видят все; попросил после жалобы о другом — фото уже о той просьбе. Замка диалога у фото нет (§3) |
| `complaint_question.py` | Вопрос гостю после итога жалобы ([spec 0119](../../../../docs/specs/0119-guest-complaints.md) §5, §8): тексты, кнопки и ключ — одни на каналы; `answer_from_button` — нажатие в Telegram: записать ответ и вернуть текст гостю (чужое, позднее и второе нажатие — «ответ уже получен»; людей не позвали — «позвоните на ресепшен»). Отправляет подписчик `telegram/complaint_question.py` |
| `chat_limits.py` | Лимиты гостевого чата (spec 0023): `refuse_if_rate_limited` — ступени до оркестратора, от жёсткой к мягкой: денежная `guest_chat_spend` (peek; потолок — `GUEST_CHAT_DAILY_BUDGET_SHARE` × `LLM_TENANT_DAILY_BUDGET_USD` за UTC-сутки, §5, issue #404), `guest_chat_daily`, `guest_chat_window`; `refuse_if_too_long` — предел `MAX_GUEST_MESSAGE_CHARS` (1000); `record_chat_spend` — цена хода (`OrchestratorTurn.llm_cost_usd`) в счёт чата после хода. Тексты отказов и лог-код `ERR-CHANNEL-003` |
| `escalation_request.py` | `escalate` — единственный вход хода гостя в эскалацию (spec 0039 §2): у отеля с `TenantConfig.escalation_category_key` сначала заявка в этой службе (`origin=escalation`, шаблоны карточек §2.2 — здесь, ЧП срочная; «Гость просит сотрудника» — spec 0040), затем `publish_escalation` со ссылкой на неё; Stay веб-гостя (`verified_stay_id`) карточка пишет в заявку (spec 0054); возвращает, есть ли у эскалации адресат-человек — карточка в кабинете (новая или невзятая прежняя) или непустой `TELEGRAM_STAFF_CHAT_ID` (spec 0051 §2). Адресата нет — счётчик `escalations_unaddressed_total{reason}` до публикации, по нему алерт ERR-OPS-024 (#1050). Несрочная не заводит вторую карточку, пока у диалога есть невзятая (`new`) эскалационная, ЧП — пока есть невзятая срочная (#1288), а дописывает свою просьбу строкой в её подробности (`requests_api.append_request_details`; взятая или полная — новая карточка, §2.5, #863); шаг заявки — best-effort, никакое исключение не мешает эскалации и ответу гостю (§2.6). Привязки к диалогу у такой заявки нет (§2.7) |
| `consent.py` | **CANONICAL** согласие гостя (spec 0029): `CONSENT_VERSION`, тексты kk/ru/en (дословная копия `docs/legal/consent-text.md`, дрейф ловит `tests/test_legal.py`), выбор языка и правило `is_consent_current`. `consent_text(language, tenant_slug=…)` ставит ссылку на страницу политики отеля (spec 0029 §11) — гостевой канал передаёт адрес отеля всегда. Где ХРАНИТСЯ факт — забота канала: telegram — `conversations.consent_at/_version`, web — `guest_sessions` (§1 спеки) |
| `binding.py` | Привязка гостя кодом заселения и auth-only до неё (spec 0074 §2): разбор «<комната> <код>», лимиты попыток по чату, подсказки, ЧП без тревоги. Вид идентичности (`GuestIdentityKind`) — аргумент: общий для Telegram и WhatsApp (spec 0102 §3); переехал из `channels/telegram` с приходом второго мессенджера, поведение не менялось. `handle_unbound(emergency_reply=…)` — своя доставка текста ЧП: WhatsApp отвечает на ЧП чату не чаще окна (spec 0102 §4.6) |
| `greeting.py` | Первое касание: приветствие консьержа с именем отеля без LLM (issue #39), непривязанному — с подсказкой кода; общее для Telegram и WhatsApp |
| `guest_push.py` | Реестр доставки уведомления гостю по каналу диалога (spec 0102 §4.2): `GuestNotice` (вид, текст, суть заявки, язык), канал с push'ем регистрирует функцию (`register_guest_push`, воркер), подписчики зовут `push_to_guest`; исход — `GuestPushOutcome` с причиной недоставки `UndeliveredReason`. Канала нет в реестре (web) — `None`, исходящее ляжет под poll. Реестр, а не импорт: ядро не знает транспортов (контракт import-linter) |
| `undelivered.py` | Итог заявки, не ушедший гостю, — для плашки кабинета (spec 0102 §4.2, #1571): `record_undelivered` — строка `guest_undelivered_notices`, одна на ключ итога (повтор события — `False`); `list_unresolved` — неотмеченные, по одной (последней) на заявку; `resolve_request` — «Сообщили гостю» или дошедший до гостя следующий итог. `REASON_TEXTS` и `CHANNEL_LABELS` — одни слова причины у «⚠️» в чате службы (`telegram/guest_delivery.py`) и у плашки (`staff_portal/guest_undelivered_api.py`) |
| `unanswered_questions.py` | Вопрос гостя, не покрытый справочником отеля (spec 0036 §6): `record_unanswered_question` — одна строка `unanswered_questions` по полю исхода `OrchestratorTurn.unanswered_question`, только при выключателе `ENABLE_UNANSWERED_QUESTIONS` (`recording_enabled()`, #1161: выключен — строки нет, лог `unanswered_question_not_recorded`; той же проверкой кабинет прячет блок «Справочника» и строку «Отчёта»); `list_unanswered_questions(created_after=, limit=)` — новые сверху для раздела «Гости спрашивали, а ответа не было» страницы «Справочник отеля» (окно и предел задаёт страница — канон `count_escalations`). `count_unanswered_questions(created_after=, created_before=)` — их число за окно для листа «Отчёт» (spec 0083 §2.3); `first_unanswered_question_at()` — время самой ранней строки: прошлое окно до неё лист показывает «—», а не ложное «было 0» (#1171). Канон — сосед `events.py` (факт целиком в одном файле), но события здесь нет: человека звать не нужно, эскалацией это не является. В `store.py` не уехало по R-3 — тот файл уже на границе ~400 строк |
| `dialogue_count.py` | `count_guest_dialogues(created_after=, created_before=)` — сколько разных диалогов получили входящее сообщение гостя в окне: счётчик «Диалоги гостей» ведомости подписки ([spec 0097](../../../../docs/specs/0097-subscription-ledger.md) §2.1). Ответы бота диалога не делают. Отдельный файл: `store.py` за границей R-3 |
| `events.py` | Факт эскалации целиком: событие `ConversationEscalated`, `publish_escalation` (пишет строку `conversation_escalations` — со ссылкой `request_id` на заведённую заявку, если она есть, — в ТОЙ ЖЕ транзакции, что публикует событие — spec 0035 §6.1), `list_escalation_request_ids(conversation_id)` — заявки, заведённые эскалациями диалога (опора дедупликации spec 0039 §2.5), и `count_escalations(created_after=, created_before=)` — число «бот звал сотрудника» за окно, которое задаёт вызывающая сторона (канон `platform/events.py`) |
| `reply_language.py` | Язык ответа гостю (#1043, spec 0035 §8.2): `check_reply_language` — после реплики хода сверяет алфавит ответа с алфавитом гостя (`shared/alphabet.py`, пороги `MIN_LETTERS`/`MIN_SHARE` там же: у каждого — не меньше 10 букв и 80 % одним алфавитом, иначе ход не сверяется; реплика к этому моменту уже прошла рубеж перевода оркестратора, spec 0089, — счётчик считает то, что рубеж не исправил), пишет строку `guest_reply_language_checks` и счётчик `guest_reply_language_checks_total{result}`; ответ не блокирует, сбой записи — WARNING, ход идёт дальше. `count_reply_language(created_after=, created_before=)` — проверено и не совпало за окно для копии сводки основателю. Русский и казахский — оба кириллица, их подмену не видит |
| `retention.py` | Ретеншн гостевых текстов (issue #42, spec 0032): из цикла воркера раз в `worker_retention_interval_seconds` удаляет `messages` старше `messages_retention_days` (90 — обещание политики конфиденциальности), `unanswered_questions` того же возраста (гостевой текст, spec 0036 §6 — по СОБСТВЕННОМУ возрасту строки: у живого диалога каскада не будет никогда), опустевшие давно не обновлявшиеся `conversations` (каскадом — `request_origins`; согласие умирает с диалогом) обезличивает свободный текст заявок через `modules/requests.api` и удаляет строки журнала изменений кабинета того же возраста через `platform.staff_actions.delete_staff_actions_before` (spec 0041 §2.5 — своего срока у журнала нет; счётчик `staff_actions_deleted` в `guest_text_retention_completed`), обнуляет замечания хаускипинга о номере через `modules/housekeeping.api` (spec 0046 §8; счётчик `turnover_notes_cleared`), удаляет файлы гостя того же возраста (spec 0047 §6), обезличивает запросы реквизитов для АВР и удаляет брошенные — без заявки старше суток — через `modules/documents.api` (spec 0049 §3; счётчики `act_requests_anonymized`, `act_requests_abandoned_deleted`), удаляет реплики «Наставника» и обнуляет их резюме через `modules/mentor.api` (spec 0048 §4; счётчики `mentor_messages_deleted`, `mentor_summaries_cleared`), там же — черновики идей того же возраста и отправленные идеи по СВОЕМУ сроку — 365 дней от отправки (spec 0071 §8; счётчик `mentor_ideas_deleted`), и вопросы «Наставнику» без статьи того же возраста (spec 0110 §3.3; счётчик `mentor_unanswered_deleted`), и дни «Урока дня» по СВОЕМУ сроку — 30 дней (spec 0114 §10; счётчик `mentor_lesson_days_deleted`), обезличивает заказы в номер (обнуляет связь с проживанием и гостем, состав и суммы остаются) и удаляет брошенные — без заявки старше суток — через `modules/room_service.api` (spec 0038; счётчики `room_service_orders_detached`, `room_service_orders_abandoned_deleted`), так же обезличивает брони столика (ресторан, час и гости остаются) и удаляет брошенные через `modules/table_booking.api` (spec 0064 §3; счётчики `table_bookings_detached`, `table_bookings_abandoned_deleted`); обезличивает контакты запросов из 3D-витрины по СВОЕМУ сроку — 365 дней — и удаляет брошенные через `modules/showroom.api` (spec 0069 §3; счётчики `showroom_requests_anonymized`, `showroom_requests_abandoned_deleted`); обнуляет комментарии гостя к оценкам заявок того же возраста по времени комментария через `modules/feedback.api` (spec 0076 §4.5; счётчик `feedback_comments_cleared`); удаляет служебные записки через `modules/memos.api` — черновики того же возраста, отправленные по СВОЕМУ сроку отеля `memo_retention_days` от отправки (spec 0077 §8; счётчик `memos_deleted`); вопросы «Помощнику» без ответа того же возраста через `ai/staff_help/unanswered.py` (spec 0094 §6; счётчик `staff_help_unanswered_deleted`), сообщения «Сообщить о проблеме» того же возраста через `platform/staff_problem_reports.py` (spec 0097 §4; счётчик `staff_problem_reports_deleted`); последним шагом удаляет данные о проживании через `modules/guests.api` — Stay, чей выезд старше того же срока, и гостей без Stay — и обнуляет `conversations.guest_identity_id` удалённых идентичностей, не трогая `updated_at`; записи о согласии живут СВОЙ срок, `consent_record_retention_days` (spec 0032 §6; счётчики `stays_deleted`, `guests_deleted`, `consent_records_deleted`). Обход ВСЕХ тенантов (`list_tenant_ids`) под `tenant_context` каждого (P-4); шаги одного тенанта — `retention_steps.py`, сбой шага или тенанта — `ERR-CHANNEL-004`, остальные обходятся, число упавших — `tenants_failed` и `steps_failed` в `guest_text_retention_completed`; прогон без сбоев ставит пульс `guest-text-retention` в `worker_heartbeats`. Сторож обещания (issue #410): `refresh_guest_text_age_metrics()` — обновлятор scrape (подключает `app.py`), отдаёт в `/metrics` возраст самого старого сообщения каждого тенанта (`guest_text_oldest_age_seconds`, без сообщений — 0); старше срока с запасом — алерт ERR-OPS-017 |
| `retention_steps.py` | Шаги ретеншна одного тенанта (#1053 п. 5): каждый — в своём `try`; сбой шага — ERROR `guest_text_retention_failed` (`ERR-CHANNEL-004`) с полем `step`, следующие шаги идут, тенант считается упавшим (`tenants_failed`, пульса нет). Данные о проживании удаляются, только если в этом прогоне прошли шаги `requests`, `room_service_orders`, `table_bookings` и `complaints` (снимают ссылки на Stay; FK между модулями нет), иначе — WARNING `guest_text_retention_stay_data_postponed` и следующий прогон. Предпоследний шаг — `prearrival_forms`: ответы анкет до заезда по своему сроку (spec 0104 §4, счётчик `prearrival_forms_erased`). Здесь же `RetentionRunStats` и код `ERR_CHANNEL_RETENTION_FAILED` (`retention.py` их переэкспортирует) |
| `retention_staff.py` | Обезличивание стёртых учёток ([spec 0105](../../../../docs/specs/0105-erased-staff-anonymization.md), #964): `due_erased_staff` — учётки отеля, стёртые раньше его срока `erased_staff_retention_days` (конфиг не читается — пусто); `snapshot_steps` — шаги `erased_staff:<таблица>` прохода, по владельцу таблицы через его `api.py`; `anonymize_erased_accounts` — после обхода отелей: «Бывший сотрудник» и логин вне формата у учёток, которые не держат активное членство, срок любого их отеля и записка (`memos_api.staff_held_by_memos`). Счётчики `erased_staff_records_cleared`, `erased_accounts_anonymized` — в `guest_text_retention_completed` |

Текст в `messages.text` приходит уже с замаскированными платёжными картами —
это контракт нормализации (`channels/base.py`, валидатор `NormalizedMessage`
поверх `shared/pii.py`, spec 0031, NG-3); у `kind=CALLBACK` текст — машинные
callback-данные и не маскируется. Ядро и хранилище сырой PAN не видят: `store.py`
берёт `message.text`, а не `message.raw_text` (оригинал для разбора команд
персонала, spec 0031 §2).

Статические тексты (UNSUPPORTED/DEGRADED и «звать некому» `no_staff_reply` —
`guest_turn.py`, отказы лимитов и лог-код `ERR-CHANNEL-003` — `chat_limits.py`)
трёхъязычны (kk, ru, en с новой строки, порядок канона согласия; #224) и
канал-нейтральны; `no_staff_reply` берёт телефон и цифру ресепшена
из конфига тенанта, как текст ЧП.
`refuse_if_rate_limited` публична: consent-gate обязан считать те же ступени,
что и ход гостя (одно место правила, P-12). Входящие длиннее предела
сохраняются в `messages`, но в историю модели не попадают (`load_dialog_history`).
Отказ лимита уходит репликой один раз на окно; канал, передавший в ход `pause`,
на остальных сообщениях окна получает текст той же ступени статусом, а не
репликой — web так не молчит (#222); Telegram `pause` не передаёт.

**Страховка хода (issue #43).** Ключ идемпотентности входящего отмечает
«получено», а не «обработано», поэтому `run_guest_turn` сам не отдаёт каналу
исключение, если гость ещё не получил ни одной реплики: ход, упавший любой
ошибкой до первой попытки `reply`, кончается как деградация §7.8 — эскалация
`llm_unavailable` и `DEGRADED_REPLY` (адресата нет или эскалация упала —
`no_staff_reply`), ERROR `ERR-CHANNEL-006`. Упал после попытки — исключение
летит дальше, как раньше: вторая реплика «не могу ответить» соврала бы.
Телефон ресепшена для `no_staff_reply` и текста ЧП читается с перехватом любого
сбоя: без конфига текст действует и так. Модель отказала на ходе «да» — эскалация
несёт суть ждущего предложения (`action_summary`), а само ожидание снимается: «да»
после восстановления его второй раз не исполнит (безопасная сторона P-9, #1694).

**Ходы одного диалога — по очереди (issue #91).** Telegram доставляет апдейты
параллельно, веб-чат не запирает строку ввода: без замка второй ход грузил
историю до ответа первому, перетирал его ожидание подтверждения (P-9), а
реплики уходили вперемешку. Ход берёт замок диалога
(`shared/redis_lock.py`, ключ `guest_turn` + тенант + диалог) после
ЧП-перехвата и лимитов и держит его до последней записи хода: «пожар» и отказ
лимита не ждут чужого ответа модели. Потолок модели (spec 0055) отсчитывается
после замка. TTL замка `TURN_LOCK_TTL_SECONDS` (60 с) страхует от упавшего
процесса; ждущий ход ждёт не дольше `TURN_LOCK_WAIT_SECONDS` (30 с), дальше —
без замка, как и при недоступном Redis (fail-open, WARNING `redis_lock_*`):
гость получает ответ не позже ≈ 30 + 25 с. Порядок ждущих не FIFO: третье
сообщение может обогнать второе; склейка подряд пришедших сообщений —
Phase 1 (`docs/later/2026-11-02-pr694-merge-burst.md`).

## События

Публикует: `conversation.escalated` (spec 0022); у отеля со службой эскалаций
та же эскалация заводит заявку через `modules/requests` — `request.created`
публикует уже модуль заявок (spec 0039 §2). Потребляет: ничего
(подписчики уведомлений — `channels/telegram/notifications.py`, staff живёт в
Telegram; гостевые уведомления там канал-осознанны: telegram — push, WhatsApp —
push через `guest_push.py`, web — запись исходящего под poll).

## Таблицы

`conversations` / `messages` / `request_origins` — описание и колонки в
`channels/telegram/README.md` (исторически) и в докстрингах `models.py`;
`conversations.guest_identity_id` (0015) — аддитивная связь с
`modules/guests`, без FK (граница модулей);
`conversations.consent_at`/`consent_version` (0016) — доказательная запись
согласия telegram-гостя (spec 0029, строка в `docs/PII_REGISTRY.md`). Диалог
уходит с ретеншном, поэтому `store.record_consent` сначала пишет запись о
согласии модуля guests (`guests_api.record_consent_evidence`, spec 0032 §6) и
только потом ставит отметку на диалог: согласия без доказательства не бывает.

`conversation_escalations` (0026, spec 0035 §6.1) — durable-счёт эскалаций:
`tenant_id`, `conversation_id` (FK, **ON DELETE SET NULL**, NULLABLE), `reason`
(VARCHAR(32) — значение `EscalationReason` строкой), `created_at` (индекс —
по нему фильтрует счёт за сутки; дедупликация spec 0039 ищет по индексу
`conversation_id`). Строка пишется в единственном месте
публикации события (`publish_escalation`) и в той же транзакции. `SET NULL`, а
не `CASCADE`: ретеншн гостевых текстов через 90 дней сносит диалог, а факт
«бот позвал человека» текста гостя не содержит и переживать ретеншн вправе —
иначе число «бот звал сотрудника» молча обнулялось бы задним числом каждые три
месяца. Персональных данных таблица не содержит (spec 0035 §12), в ретеншн
гостевых текстов не входит.

`unanswered_questions` (0039, spec 0036 §6) — вопросы гостей, на которые в
справочнике отеля не нашлось факта; источник его пополнения и предмет страницы
«Справочник отеля» (окно 7 дней). Колонки: `tenant_id`, `conversation_id` (FK,
**ON DELETE CASCADE**, NOT NULL), `question` (VARCHAR(200) — предел один на схему
инструмента, разбор сигнала и колонку), `created_at` (индекс — оба чтения
фильтруют по возрасту). Ни статуса, ни «скрыть»: окно страницы стирает список
само. `CASCADE`, а не `SET NULL` соседней таблицы, — потому что содержимое
другое: `question` есть пересказ вопроса гостя, то есть гостевой текст (строка в
`docs/PII_REGISTRY.md`), и переживать ретеншн он не вправе. Сам ретеншн сносит
строку по её собственному возрасту (90 дней, spec 0032), каскад — второй рубеж.

`guest_reply_language_checks` (0085, spec 0035 §8.2) — сверки алфавита ответа гостю:
`tenant_id`, `guest_alphabet`, `reply_alphabet` (VARCHAR(16) — значения
`shared.alphabet.Alphabet`), `created_at` (индекс — читается окном суток).
Несовпадение — `guest_alphabet <> reply_alphabet`. Ни текста гостя, ни ссылки на
диалог: носителем ПД таблица не является, в ретеншн гостевых текстов не входит;
диалог несовпадения находится по логу `guest_reply_language_mismatch`.

`guest_undelivered_notices` (0115, spec 0102 §4.2, #1571) — итоги заявок, не ушедшие
гостю у отеля без чата службы в Telegram: `tenant_id`, `request_id` (UUID **без FK**,
довод `request_origins.request_id`; индекс — снятие по заявке), `channel`, `notice_kind`
(`GuestNoticeKind`), `reason` (`UndeliveredReason`), `idempotency_key` (уникален с
`tenant_id` — одна строка на итог), `created_at`, `resolved_at` (NULL — плашка висит).
Текста гостю нет — суть и комнату кабинет берёт из заявки: носителем ПД таблица не
является, в ретеншн гостевых текстов не входит.

`conversation_escalations.request_id` (0029, spec 0039 §2.5) — UUID NULL **без
FK**: заявка, которую эскалация завела (непрозрачная ссылка на таблицу чужого
модуля, довод `request_origins.request_id`). NULL — заявки нет: служба
эскалаций не задана, создание не удалось, эскалацию поглотила дедупликация или
строка старше миграции. Значит, «эскалаций за день» (`count_escalations`) может
быть больше, чем заявок с `origin=escalation`, — и это честно. Индекса нет:
поиск идёт по `conversation_id`.

## Наблюдаемость (spec 0039 §8)

Журнал: `escalation_request_created` (`request_id`, `reason`, `is_urgent`),
`escalation_request_deduplicated` (`request_id` невзятой карточки — новая
просьба дописана в её подробности, spec 0039 §2.5, #863),
`escalation_request_not_deduplicated` (дописать не вышло: карточку взяли или
подробности полны — заведена новая),
`escalation_request_skipped` (`cause`: `no_category_key` — служба не задана,
норма; `category_missing` + `ERR-REQUESTS-001`; код `AppError`; `unexpected` —
только `error_type`, без текста исключения: в тексте `IntegrityError`
параметры SQL, то есть реплика гостя). Отказы — уровнем WARNING, не ERROR:
ERROR-лог уходит событием в Sentry вместе с телом запроса гостя (#433). Метрика
`escalation_requests_total{outcome}`: `created` | `deduplicated` | `disabled` |
`failed`; прирост `failed` алертер шлёт в канал команды — ERR-OPS-015 (#434). `escalation_without_staff` (`reason`, INFO) — эскалации некому принять,
гость получил «позвоните на ресепшен» (spec 0051); ЧП-перехват этой строки не пишет, но
счётчик `escalations_unaddressed_total{reason}` растёт у любой причины — алерт ERR-OPS-024 в
канал команды, ЧП без паузы (#1050, spec 0018 §3, п. 5д). Язык ответа (spec 0035 §8.2):
`guest_reply_language_mismatch` (INFO: `conversation_id`, `guest_alphabet`,
`reply_alphabet`), `guest_reply_language_record_failed` (WARNING с трейсбеком), метрика
`guest_reply_language_checks_total{result}`: `match` | `mismatch` | `failed`; алерта нет —
число за сутки идёт строкой копии сводки основателю. Текста гостя в журнале нет.
Неушедший итог у отеля без чата службы (#1571): `cabinet_warned_guest_unreachable`
(INFO: `request_id`, `channel`, `kind`, `reason`) — плашка записана; рядом WARNING
`telegram_staff_chat_not_configured` и `ERR-WHATSAPP-004` канала.

Фото гостя (spec 0081 §10): `guest_photo_received` (`outcome`: `attached` |
`pending` | `awaiting_confirmation` | `request_full` | `complaint` | `complaint_full`,
`request_id`) и метрика
`guest_photos_total{outcome}`; `guest_photos_attached` (заявок хода, ждущих фото,
приложено) и `guest_photo_attach_failed` (WARNING — шаг хода не удался, реплика ушла).

## Зависимости

Kernel (`shared`, `platform.config` — телефон ресепшена и служба эскалаций),
домен `modules/requests` (api), композиционный `ai`
(оркестратор/gateway/tools) и `channels/base`. Транспорты (`telegram`, `web`,
`whatsapp`) импортируют ядро; обратное запрещено (контракт import-linter «common не
импортирует транспорты»).

## Типовые сценарии изменения

- **Новый гостевой канал** — транспортный пакет `channels/<name>`, зовущий
  `ensure_conversation`/`insert_inbound_message`/`run_guest_turn` со своим
  `reply`; ядро не меняется (карта канонов CLAUDE.md).
- **Новый инвариант хода** (лимит, политика, квота) — здесь, один раз; каналы
  получают его бесплатно.
- **Правка текстов отказов** — `guest_turn.py` (kk, ru, en, без LLM; три языка
  держит `tests/test_guest_static_texts.py`).
- **Новая причина эскалации** (`EscalationReason`, например «позовите
  сотрудника» #101) — строка в `_CARD_TEMPLATES` (`escalation_request.py`):
  без неё падает тест полноты, механизм не меняется (spec 0039 §6).
- **Правка текста и маркеров ЧП** — `ai/urgency.py` (spec 0034): здесь
  только вызов перехвата и чтение телефона ресепшена и цифры «из номера»
  (`reception_room_dial`) из конфига тенанта.
- **Правка текста согласия** — сначала `docs/legal/consent-text.md` (источник
  истины), затем копия в `consent.py` и `CONSENT_VERSION` — в одном PR: гости с
  прежней версией пройдут гейт заново (spec 0029 §6).
