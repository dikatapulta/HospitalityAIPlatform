# prearrival — будущий заезд до заселения

## Назначение

Будущий заезд по брони Opera — до того, как проживание появится в платформе
([spec 0101](../../../../docs/specs/0101-self-checkin-ladder.md) §3–§4,
[ADR-033](../../../../docs/adr/ADR-033-self-checkin-ladder.md)). При чтении Opera Stay заводится
через несколько минут после заселения — листок с QR в момент выдачи ключа напечатать не из чего.
Модуль даёт запись о будущем заезде — **приглашение к заезду** — и **ссылку заезда**, которая со
дня заезда после верного номера комнаты становится доступом гостя, а до него принимает **анкету до
заезда** ([spec 0104](../../../../docs/specs/0104-pre-arrival-form.md)). `Stay` до заселения не
заводится (статус `expected` остаётся без кода, ADR-004). Модели на пути нет.

Серия: ядро — этот модуль, порт `PmsPort.fetch_arrivals` и Fake (#1550) → приём отчёта заездов
адаптером Opera (#1551) → страница гостя и листок по брони (#1552) → письмо до заезда (#1553) →
анкета: форма, хранение и стирание (#1554) → её блок у ресепшена (#1555). Письмо до
заезда — одно на бронь из ящика ресепшена (§6).

## Состав

| Файл | Что даёт |
| --- | --- |
| `api.py` | Публичный интерфейс: единственная точка импорта извне (R-5) |
| `models.py` | `ArrivalInvite`, `ArrivalLink`, `ArrivalOptout`, `PrearrivalSyncState` — тенантные таблицы (канон RLS); `InviteState`, `MessageState`, `LinkDelivery` |
| `schemas.py` | `ArrivalLinkEntry` (вход гостя), `ArrivalLinkEntryResult`, `ArrivalEntryOutcome`; `ArrivalLinkView` и `ArrivalLinkState` (страница гостя); `ArrivalInviteRead`, `ArrivalSlip` (листки) |
| `sync.py` | `sync_arrivals_from_pms` — шаг воркера: отчёт заездов → приглашения, гашение, `prearrival_matched_ratio`, `pms_arrivals_snapshot_age_seconds`; ERR-PREARRIVAL-001 |
| `freshness.py` | Свежесть отчёта заездов: эпизод «устарел» (три интервала) — алерт ERR-PREARRIVAL-004; `arrivals_report_stale_since` — для полосы кабинета |
| `links.py` | `issue_arrival_link`, `enter_by_arrival_link`, `hash_arrival_token`; замок неверных номеров и лимит по комнате; ERR-PREARRIVAL-002, -003 |
| `view.py` | `view_arrival_link` — что показать при открытии ссылки; только чтение |
| `slips.py` | Листки по брони для ресепшена (§5): пачка на день, один листок, поиск брони, чем гость вошёл |
| `letters.py` | `send_arrival_invites` — шаг своей полосы воркера: режимы, потолок, «не больше одного раза», повторы; ERR-PREARRIVAL-005 |
| `letter_plan.py` | Кому писать: расписание, тихие часы, правила «не пишем», окно повторов |
| `letter_texts.py` | Текст письма kk/ru/en, с анкетой и без неё — единственный его владелец |
| `optouts.py` | Отказ от писем: HMAC адреса, отпечаток ключа, отказ по ссылке и по адресу |
| `alerts.py` | Алерты в канал команды и эпизод писем; ERR-PREARRIVAL-006…008 |
| `form_schemas.py` | `PrearrivalField` — закрытый перечень полей; `PrearrivalAnswers`, `GuestDocument` (вход), `PrearrivalForm` (что показать), `StoredAnswers` (содержимое шифртекста) |
| `form_models.py` | `PreRegistration`, `PreRegistrationReceipt` — тенантные таблицы анкеты |
| `forms.py` | `offered_form`, `submit_pre_registration`, `transfer_…` и `discard_pre_registration`, `close_form`; ERR-PREARRIVAL-010…012 |
| `form_desk.py` | Чтение анкет ресепшеном (§5): список на сегодня и завтра, карточка, показ документа со строкой журнала, «Просмотрено»; `transfer_subject` — предмет подтверждения |
| `form_erasure.py` | `erase_due_forms` — стирание по сроку; `refresh_form_overdue_metrics` — сторож над ним |
| `countries.py` | Коды стран ISO 3166-1 для «Гражданства» |
| `retention.py` | `delete_expired_invites` — срок данных о проживании (spec 0032) |

Тесты — на верхнем уровне (`tests/test_prearrival_*.py`, анкета —
`tests/test_prearrival_form*.py`, `tests/test_prearrival_desk.py`,
`tests/browser/test_arrival_form.py`, `tests/browser/test_prearrival_form.py`, `tests/test_arrival_page.py`,
`tests/test_arrival_slips.py`, помощник `tests/prearrival_hotel.py`):
им нужен Fake PMS из `integrations/`, а тесты модуля его импортировать не вправе (контракт 2).

## Публичный API

- `sync_arrivals_from_pms(*, alert_sender=None) -> int` — прогон по отелям с `pms_source:
  opera_report`; вернуть число новых приглашений. Идёт и без выключателя ссылок: этап «отчёт
  заездов без листков» меряет совпадение броней (§7). Отчёт старше трёх интервалов — алерт
  ERR-PREARRIVAL-004 в `alert_sender` (один на эпизод, ✅ на выходе). Новый отчёт (`source_id`
  не тот, что применён): строки с заездом в `[сегодня − 1, сегодня + days_ahead]` по поясу
  отеля — приглашения (новая бронь — новое, известная — новая дата, погашенная — снова живая
  с датой отчёта, без `stay_seen_at` и `attached_stay_id` прежнего проживания, прежние ссылки
  остаются погашенными), живые без строки — +1 пропуск; отчёт без строк в горизонте пропуском
  не считается. Каждый прогон: проживание брони в доме — `stay_seen_at`; нет, и брони нет
  в двух отчётах подряд — гаснет; нет, Stay так и не появился, а день `arrival + 1` кончился —
  гаснет. Гаснет — `expired`, все ссылки погашены. Тот же отчёт — ноль действий.
- `arrivals_report_stale_since() -> datetime | None` — для полосы «Заезды из Opera не
  обновлялись с …» (внутри `tenant_context`): момент приёма последнего применённого отчёта,
  пока идёт эпизод «устарел»; None — эпизода нет или у отеля нет ссылок заезда. Зовёт страница
  заселения (`staff_portal/checkin.py`, текст полосы — `staff_portal/opera.py`).
- `issue_arrival_link(invite_id, *, delivered_via) -> str` — токен ссылки заезда (256 бит, в БД
  SHA-256), РОВНО ОДИН РАЗ. Бумажная гасит прежнюю бумажную, письмо не трогает (§5). Ссылки
  выключены — ERR-PREARRIVAL-003 (404); приглашения нет или погасло — ERR-PREARRIVAL-002 (404).
- `enter_by_arrival_link(ArrivalLinkEntry) -> ArrivalLinkEntryResult` — вход гостя (внутри
  `tenant_context`): ссылки нет, погашена, приглашение погасло — `expired`; заперта —
  `locked`; до дня заезда — `too_early` с датой, без сессии и счёта; комната под лимитом по
  паре «отель, комната» — `locked`; попытка занимает место в пределе ссылки (`room_attempts`, 5)
  до ответа `guests` — резерв, как у входа в кабинет: параллельная пачка догадок упирается
  в предел на резерве; места нет — `locked`, занято попытками в пути — ждёт их исхода до 2 с;
  затем `guests_api.attach_arrival_link`: не та комната — `wrong_room`, резерв остаётся
  попыткой, +1 ступень комнаты, резерв на пределе запирает ссылку — `locked`; иной исход резерв
  возвращает: проживания брони нет — `not_in_house` (было и закрылось — `expired`); код
  перевыпущен — ссылка гаснет, `expired`; иначе `ok` и `GuestSessionGrant`. Ссылки выключены —
  ERR-PREARRIVAL-003.
- `view_arrival_link(token, *, current_session_token=None) -> ArrivalLinkView | None` — состояние
  ссылки для страницы гостя: `too_early` с датой, `open`, `locked`, `expired`; `room_known` — у
  браузера живая сессия проживания этой же брони, номер он не вводит; `form` — анкета, какой её
  включил отель, только у `too_early`. None — не ссылка заезда
  этого отеля, ссылки выключены или конфига нет. Ничего не меняет и не считает.
- `count_day_slips() -> int`, `issue_day_slips() -> list[ArrivalSlip]` — пачка на сегодня по поясу
  отеля: живые заезды дня без живой бумажной ссылки, чьё проживание сверка ещё не видела
  (заселённому листок печатают из карточки), по порядку номеров брони. Токен — один раз, в
  `ArrivalSlip`. Две печати разом не выпускают одной брони по листку: приглашения дня заперты.
- `find_arrival_invites(booking) -> list[ArrivalInviteRead]` — живые приглашения, чей номер
  кончается на `booking`, не больше `MAX_BOOKING_MATCHES`; полный номер, совпавший с концом
  другого, — тоже два совпадения. `issue_slip(invite_id) -> ArrivalSlip` — листок одной брони,
  прежний бумажный гаснет.
- `arrival_entries(stay_id) -> frozenset[LinkDelivery]` — какими ссылками гость вошёл в
  проживание (карточка: «Гость вошёл по листку брони»).
  Выпуск и поиск без ссылок у отеля — ERR-PREARRIVAL-003.
- `send_arrival_invites(*, alert_sender=None) -> int` — проход писем по отелям с `messages` не
  `off`; вернуть число ушедших. Накануне заезда с `send_hour`, позже пришедшей брони — сразу, не в
  тихие часы. Почту берёт отдельным чтением порта (`fetch_arrival_contacts`) и только когда писать
  пора; того же отчёта второй раз не открывает. Ссылка и «отправляется» — одной транзакцией, затем
  `MailboxPort.send_message` с ключом-id ссылки, затем исход: `failed` — ссылка гаснет, до трёх
  повторов за два часа с новой; `unknown` и упавший посреди письма процесс — без повтора.
  `dry_run` — отметка и счётчик, порт почты не зовётся. Больше `daily_cap` за день — не уходит ни
  одно; сменился ключ отказов — письма стоят. Повтор прохода — ноль писем.
- `letter_optout_status(token) -> LetterOptout`, `opt_out_of_letters(token) -> LetterOptout` —
  страница отказа и сам отказ (внутри `tenant_context`): `available` | `done` | `unknown` (ссылки нет
  или письма по брони не отправляли). Работает и у погашенной ссылки, саму ссылку не гасит.
  `OPTOUT_PATH` — хвост адреса ссылки заезда, где живёт страница.
- `add_letter_optout(address) -> bool`, `remove_letter_optout(address) -> bool` — отказ по
  обращению гостя (`tools/arrival_optout`); не адрес — `ValueError`, ключа нет — ERR-FILES-005.
- `submit_pre_registration(PreRegistrationSubmit) -> PreRegistrationResult` — анкета до заезда
  (внутри `tenant_context`): ссылка и приглашение живы, день заезда не наступил, прислано только
  включённое отелем — ответы становятся одним шифртекстом, согласие пишется первым
  (`guests_api.record_consent_evidence`, канал `prearrival`), строка анкеты заменяется. Иначе —
  `day_has_come`, `not_offered`, `locked`, `expired`, и ничего не записано. Прочитать ответы по
  ссылке нельзя: читает их только ресепшен, функциями ниже. Анкета
  выключена — ERR-PREARRIVAL-010; нет ключа шифрования — ERR-FILES-005.
- `transfer_pre_registration(invite_id, *, shown_sha256, actor_user_id, proof)`,
  `discard_pre_registration(invite_id, *, shown_sha256, actor_user_id)` — «Сверено и внесено» и «Не
  совпадает — удалить»: ответы стёрты, квитанция записана одной транзакцией. Права и само
  подтверждение (`platform/staff_confirm`, `record_id` — `invite_id`) — у зовущего. Ответов уже
  нет — ERR-PREARRIVAL-011; гость отправил анкету заново после показа — ERR-PREARRIVAL-012.
  Обе берут замок приглашения, потом анкеты, как приём; замок приглашения — `FOR NO KEY UPDATE`,
  чтобы не встать во взаимную блокировку со стиранием по сроку (докстринг `forms.py`).
- `list_submitted_forms() -> list[SubmittedForm]` — анкеты с заездом сегодня и завтра по поясу отеля,
  по времени приезда; `read_submitted_form(invite_id)` — одна, для карточки. О документе — только
  `has_document`; ответы не расшифровать — `arrival_time = None`, строка остаётся. Права — у зовущего:
  кабинет пускает только службу ресепшена.
- `show_form_document(invite_id, *, actor) -> ShownDocument` — данные документа и `content_sha256`
  показанного; строка журнала изменений (`prearrival_document_shown`, номер брони) — той же
  транзакцией. `require_shown_form(invite_id, shown_sha256)` — анкета та же, что показана, иначе
  ERR-PREARRIVAL-011 или -012; `transfer_subject(invite_id, shown_sha256)` — предмет подтверждения.
- `mark_form_reviewed(invite_id, *, shown_sha256, actor_user_id)` — «Просмотрено»: `reviewed_at`,
  ответы не стираются, новая отправка отметку снимает. У всех пяти анкета выключена —
  ERR-PREARRIVAL-010.
- `erase_due_forms(now=None) -> int` — для шага ретеншна `prearrival_forms`: стирает ответы, чей
  срок вышел (бронь пропала, кончился день `arrival + 1`, сутки после входа гостя).
- `refresh_form_overdue_metrics()` — обновлятор scrape: просрочка самой старой нестёртой анкеты
  отеля; больше суток — алерт ERR-PREARRIVAL-013 (`tools/alerter_prearrival.py`).
- `delete_expired_invites(cutoff) -> int` — для шага 19 ретеншна: приглашения с заездом раньше
  `cutoff`, у которых нет привязанного Stay или он уже удалён ретеншном `guests`.
- `hash_arrival_token(token) -> str` — SHA-256, тот же, что у ссылки привязки.

## Конфигурация

`TenantConfig.prearrival` (`platform/prearrival_config.py`): `links_enabled` (умолчание `false`,
только с `pms_source: opera_report`), `messages` (`off` | `dry_run` | `auto`, только со ссылками),
`mailbox` (ящик ресепшена; без него нет `auto`; серверы и пароль — `mailbox_accounts` адаптера),
`form_enabled` (только с `messages: auto`), `document_fields` (только с анкетой),
`request_options`, `days_ahead` (1, предел 3), `send_hour` (12), `quiet_hours` (21–9),
`daily_cap` (200), `room_attempts` (5), `arrivals_interval_minutes` (60, от 30 до 60 —
интервал отчёта заездов; «устарел» — три интервала). Включают по слову основателя; онбординг переносит
прежнее значение (`build_config`). Лимит по паре «отель, комната» — настройки ввода кода
(`GUEST_CODE_VERIFY_RATE_LIMIT_*`), своя ступень `prearrival_room`, тратит её только неверный номер.

## События

Не публикует и не потребляет: с `guests` модуль говорит через `guests_api`, в одну сторону.

## Таблицы

Миграции 0132, 0140, 0149, 0151 и 0152, RLS-канон 0002; FK в чужие модули нет (`attached_stay_id` — идентификатор).

- `arrival_invites` — `booking_ref` (UNIQUE `(tenant_id, booking_ref)`), `arrival_date`
  (индекс), `state`, `message_state` (`none` | `skipped` | `dry_run` | `sending` | `sent` | `failed` |
  `unknown`), `message_attempts`, `message_first_attempt_at`, `message_at`, `message_source_id`
  (отчёт, по которому не пишем), `email_hmac` (куда отправляли), `missed_snapshots`, `stay_seen_at`, `attached_stay_id`, `attached_at` (0151), `expired_at`, `created_at`, `updated_at`.
- `arrival_links` — `invite_id` (CASCADE), `token_hash` (UNIQUE `(tenant_id, token_hash)`),
  `delivered_via` (`paper` | `email`), `room_attempts`, `locked_at`, `revoked_at`, `created_at`.
- `pre_registrations` — ключ `invite_id` (CASCADE): `state`, `payload_ciphertext` (есть ровно у
  `submitted` — CHECK), `content_sha256` (с солью), `submissions`, `consent_version`,
  `submitted_at`, `reviewed_at` (0152), `closed_at`.
- `pre_registration_receipts` — `invite_id` (CASCADE), `outcome`, `expired_because`,
  `content_sha256`, `actor_user_id`, `proof_ciphertext`, `created_at`; только вставка — триггер.
- `arrival_optouts` — `email_hmac` (UNIQUE в отеле), `created_at`.
- `prearrival_sync_state` — строка отеля: `last_source_id`, `last_applied_at`, `last_taken_at`
  (момент приёма применённого отчёта), `stale_alerted_at` (эпизод «устарел», 0140),
  `letters_episode` (идущий алерт о письмах) и `letters_key_check` (отпечаток ключа отказов, 0149).

ПД — строки [PII_REGISTRY](../../../../docs/PII_REGISTRY.md): номер брони и дата заезда живут срок
данных о проживании; адреса почты в таблицах нет; ответы анкеты — шифртекстом и до своего срока.

## Зависимости

Внутренние: `hospitality.shared` (Base/UTCDateTime/utc_now, session_scope, AppError, логи,
метрики, `ratelimit`, `alerting`, порты `PmsPort` и `MailboxPort`), `hospitality.platform.config`
(конфиг и список отелей), `platform.models` (название и код отеля), `platform.field_encryption`
(HMAC писем, шифртекст анкеты), `platform.staff_confirm` и `platform.staff_actions` (анкета у ресепшена),
`hospitality.modules.guests.api` (брони в доме, привязка ссылки, живые Stay). Внешних нет.

## Метрики и логи

`prearrival_invites_total{result}` — `created` | `expired`; `prearrival_letters_total{result}` —
`sent` | `failed` | `unknown` | `dry_run` и причины «не пишем» `no_address` | `opted_out` |
`shared_address`; `prearrival_optouts_total`; `prearrival_bindings_total{result}` —
`ok` | `wrong_room` | `locked` | `not_in_house` | `expired` | `refused`;
`prearrival_matched_ratio{tenant_id}` — доля броней вчерашнего заезда, чьё проживание сверка
увидела в день заезда (порог включения листков — 95 % за неделю, §7);
`pms_arrivals_snapshot_age_seconds{tenant_id}` — возраст последнего отчёта заездов;
`prearrival_forms_total{result}` — `submitted` | `transferred` | `discarded` | `expired`;
`prearrival_form_overdue_seconds{tenant_id}`. Логи `pre_registration_submitted`, `…_refused`,
`…_document_shown`, `…_reviewed`, `…_closed`, `…_expired`,
`arrival_link_issued`, `arrival_day_slips_issued`, `arrival_link_entry`, `prearrival_sync_applied`,
`prearrival_report_stale`, `prearrival_report_without_rows`, `arrival_letter`, `arrival_letters_pass`
(с `backend` почты), `arrival_letters_skipped`, `arrival_letters_dry_run`, `arrival_letters_episode`,
`arrival_letters_opted_out` — с id приглашения и исходом, без брони, комнаты, адреса и токена.

## Типовые сценарии изменения

- Новое поле приглашения с данными гостя → миграция + строка PII_REGISTRY тем же PR.
- Новый исход входа → `ArrivalEntryOutcome`, метка `prearrival_bindings_total`, ответ гостю
  (`channels/web/arrival/entry.py`), этот README.
- Новое правило «не пишем» → `letter_plan.plan_letters`, метка `prearrival_letters_total`, §6 спеки.
- Новое поле анкеты → `PrearrivalField` и схема (`form_schemas.py`), подпись и элемент
  (`channels/web/arrival/form.py`), подпись и значение у ресепшена (`staff_portal/prearrival_forms.py`), политика гостя и PII_REGISTRY тем же PR; свободный текст и
  фото документа не добавляются (spec 0104 §2).
- Новый этап лестницы → поле `PrearrivalConfig` с проверкой, на чём оно стоит (§2).
