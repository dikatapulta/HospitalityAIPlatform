# feedback — оценка заявки и дело о жалобе

## Назначение

Две вещи о недовольстве гостя: оценка выполненной заявки (spec 0076) и дело о жалобе
([spec 0119](../../../../docs/specs/0119-guest-complaints.md)) — раздел «Дело о жалобе» ниже.

Гость ставит выполненной заявке палец вверх или вниз и, при пальце вниз, может дописать
«что не так» ([spec 0076](../../../../docs/specs/0076-guest-request-feedback.md), #899).
Палец вниз сразу заводит карточку в службе эскалаций отеля, пока гость в отеле;
комментарий дописывается в неё. Сводка дня считает оценки по службам. Модели на пути нет.

Серия из трёх PR (§9): домен (этот модуль, миграция 0068) — веб-чат (маршруты и виджет,
`channels/web`) — кабинет (плитка «Оценки гостей» в сводке дня, `staff_portal/summary.py`). Кнопки у
гостя — с PR 2 (#927), у отеля с включённым выключателем.

## Состав

| Файл | Что даёт |
| --- | --- |
| `api.py` | Публичный интерфейс: единственная точка импорта извне (R-5) |
| `models.py` | `RequestFeedback` — тенантная таблица `request_feedback` (канон RLS); `FeedbackRating` — `up` / `down` |
| `schemas.py` | `FeedbackRead` (итог вызова для ответа гостю), `FeedbackState` (виджет), `FeedbackCount` (сводка); `COMMENT_MAX_CHARS` = 500 |
| `service.py` | `rate_request`, `add_comment`, `feedback_states`, `count_feedback`, `clear_expired_comments`; коды ошибок |
| `cards.py` | Карточка пальца вниз и второй карточки — сборка текстов §8 и запись через `requests_api` |
| `rating_complaint.py` | Палец вниз и комментарий при включённых жалобах — дело вместо карточки |
| `complaints.py` | `open_complaint`: завести дело или дописать в открытое; номер, повтор, фото |
| `complaint_card.py` | Карточка дела: дозавести после сбоя, заменить срочной, закрыть |
| `complaint_work.py` | Сотрудник ведёт дело: взять, править, закрыть, отменить; ответ гостя; `link_request` |
| `complaint_read.py`, `complaint_report.py` | Дело, список и фото; дела по карточкам очереди; счёт для сводки дня; отчёт месяца |
| `complaint_photos.py` | Фото при деле: до трёх; открытое дело диалога для фото; какие файлы уже при делах |
| `complaint_dialog.py` | Диалоги, закрытые ресепшену; вопрос гостю после итога и где под ним нужны кнопки |
| `complaint_translation.py` | Что переводить для персонала и куда записать (модель зовёт `ai/`) |
| `complaint_access.py` | Кто читает дела; коды ошибок |
| `slots.py` | `feedback_slot()` — не больше двух записей дел и оценок разом на процесс (#1946): запись держит строку под блокировкой и внутри зовёт `requests_api`, то есть берёт до трёх соединений пула |
| `complaint_upkeep.py` | Срок текстов и контакта (90 дней) и имя стёртой учётки |
| `complaint_schemas.py`, `events.py`, `severity.py` | Схемы дела; события; тяжесть по причине и словам |
| `tests/` | Коды §4.5, двойное касание с принудительным чередованием (одна строка и одна карточка), карточка и её сбой, комментарий в карточку, вторая карточка и вторая попытка доставки, маскирование карты, состояние виджета, счёт по службам, срок комментария, RLS, валидатор выключателя. Дело: тяжесть по словам, повтор и сбой карточки, срочное сообщение поверх взятой, право чтения, ответ гостя, отчёт, сроки (`test_complaint*.py`, `test_severity.py`; чтения кабинета — `test_complaint_desk.py`; отель — `complaint_hotel.py`) |

## Публичный API

- `rate_request(request_id, *, stay_id, rating) -> FeedbackRead` — оценить заявку `done`,
  у которой `stay_id` — Stay сессии гостя (вызывающий берёт его только из сессии). Повтор той
  же оценки — прежняя без новой карточки (P-8), другая — ERR-FEEDBACK-003. У `down` —
  карточка: суть «Гость недоволен заявкой #N «{суть}» — {служба}» (суть обрезается с «…»),
  в подробностях «Закрыл: {имя}», служба — `escalation_category_key`, комната и Stay —
  оценённой заявки, `origin=feedback`, не срочная. Вставка оценки, карточка и
  `card_request_id` — одна транзакция с `INSERT … ON CONFLICT DO NOTHING RETURNING`: второе
  касание ждёт первое на уникальном индексе и карточку не заводит.
- `add_comment(request_id, *, stay_id, comment) -> FeedbackRead` — один комментарий к `down`
  (атомарный `UPDATE … WHERE rating='down' AND comment IS NULL AND comment_at IS NULL`),
  иначе ERR-FEEDBACK-004. Текст обрезается по краям, пустой или длиннее 500 — `ValueError`
  (маршрут отвечает 422 раньше). Номер карты маскируется до записи (NG-3). Карточка
  невзятая — строка «Гость написал: «…»» дописывается в неё; взятая, закрытая или полная —
  вторая карточка «Гость дописал к оценке заявки #N: «…»» (канон spec 0039 §2.5); карточки
  нет (сбой при оценке) — комментарий заводит её сам, с комментарием в подробностях.
- `feedback_states(request_ids, *, stay_id) -> dict[UUID, FeedbackState]` — для виджета:
  только заявки `done` этого Stay; оценки выключены — пусто. `passed_to_staff` — карточка
  по оценке есть: после перезагрузки страница не обещает гостю «передадим», если её нет.
- `count_feedback(*, start, end, category_ids=None) -> list[FeedbackCount]` — `up` и `down`
  по службам за `[start, end)` по времени оценки; `category_ids` — срез старшего.
- `clear_expired_comments(cutoff) -> int` — для джобы ретеншна: `comment` → NULL у
  комментариев старше `cutoff` по `comment_at`; оценка, служба и время остаются.

`FeedbackRead.passed_to_staff` — дошло ли это действие до сотрудников: у `down` — карточка
есть, у комментария — он записан в карточку. False — ответ гостю без «передадим» и
«передали» («Спасибо за оценку!»). Коды: ERR-FEEDBACK-001 выключено (404), -002 заявку нельзя
оценить (404), -003 оценена иначе (409), -004 комментарий неприменим (409), -005 — сбой
карточки (только лог), -006 занято: ничего не записано, повторить (503) — [errors.md](../../../../docs/runbooks/errors.md).

## Дело о жалобе (spec 0119)

Состояния своего у дела нет: оно у карточки-заявки `origin = complaint` в службе жалоб
(`TenantConfig.complaints.service_key`). Дело пишется раньше карточки и уже несёт её id, поэтому
сбой карточки слов гостя не теряет.

- `open_complaint(ComplaintCreate, *, acting_user=None) -> ComplaintRead` — дело и карточка.
  С формы без кода (`source = qr_form`) приходит ещё `contact`; срочных карточек с неё — не больше 5 за час
  (`MAX_URGENT_FORM_CARDS_PER_HOUR`), дальше карточка обычная, а тяжесть прежняя.
  Повтор `client_key` — то же дело (P-8), недостающая карточка при этом дозаводится; её всё ещё
  нет — ERR-COMPLAINT-006: вызывающий гостю «передал» не говорит. Второе сообщение того же
  `conversation_id` дописывается в открытое дело: у диалога оно одно; взятую карточку ещё и
  напоминает. Сообщение серьёзное или «позовите человека», а карточка взята или не срочная —
  новая срочная карточка, прежняя снимается с очереди. `acting_user` — только у `source = staff`.
- `take_complaint`, `update_complaint`, `resolve_complaint`, `cancel_complaint` — с `by:
  ComplaintStaff`. Без мер или итога дело не закрыть. Тяжесть человек меняет в обе стороны —
  строка журнала `complaint_severity_changed`; поднял — дело снова «новое» со срочной карточкой.
- `record_guest_answer(complaint_id, answer, *, stay_id | by)` — «не решено» открывает дело новой
  срочной карточкой.
- `get_complaint`, `list_complaints`, `read_complaint_photo`, `month_report` — с `by`; `link_request`,
  `clear_expired_texts`, `clear_erased_staff_names`, `count_open_complaints` — для кода платформы.
- `month_report(*, start, end, by)` — дела, заведённые за окно, без отменённых: пары «служба и причина» с делами
  (место, состояние, времена, ответ гостя — без слов), медианы и ответы. Границы месяца считает кабинет.
- `complaints_of_cards(card_ids, *, by)` — номер дела, «гость просит подойти» и id дела по карточкам
  очереди; право здесь не отказ: карточку видит и ресепшен, ему id — `None`. Новая срочная не завелась
  (сбой) — дело отвечает и по прежней карточке.
- `count_complaints(*, start, end)` — дела за окно без отменённых и сколько не закрыто сейчас: сводка
  считает дела, а у ставшего серьёзным карточек две.

- `hidden_conversation_ids(*, by)` — диалоги, которых сотрудник в «Диалогах» не видит: хоть одно
  сообщение дела — о сотруднике или о ресепшене (`hides_conversation`), либо такова его нынешняя
  причина или служба. Читателю дел — пусто.
- `question_after_outcome(complaint_id)` — вопрос «Сейчас всё хорошо?» или `None` (спрашивать поздно
  или некого); `questions_awaiting_answer(card_ids, *, stay_id)` — под какими сообщениями ещё нужны
  кнопки. Для каналов, без слов гостя.
- `complaint_for_photo(conversation_id, *, since)` — открытое дело диалога, о котором может быть фото;
  `add_complaint_photos(complaint_id, file_ids)`, `complaint_photo_ids(file_ids)` — фото при деле.
- `text_to_translate(complaint_id)`, `save_translation(complaint_id, *, source, translation)` — перевод
  для персонала; гость успел дописать — перевод не пишется.

`wants_person` — гость просит, чтобы к нему подошли: карточка срочная и говорит это в тексте; ставит
любое сообщение дела, снимает итог.

**Право** — `reads_complaints`: менеджер или сотрудник службы жалоб; ресепшен — нет. Отказ — 404
ERR-COMPLAINT-002, как у несуществующего дела. Чтения дела без `by` в API нет: новый
читатель обязан передать, кто он. Исключение — текст на перевод: его берёт код платформы. Право и работа с открытыми делами не зависят от `enabled`:
карточку жалобы очередь закрыть не может.

**Тяжесть** решает `severity.py`: причина или слово по границам слова («посуда» — не «суд»);
вызывающий может только повысить (`is_serious`).

Коды: ERR-COMPLAINT-001 выключено (404), -002 нет дела или права (404), -003 не к этому состоянию
(409), -006 карточка не создалась (503); -004 форма вне правил (422), -005 лимит (429) и -007 форма занята (503) поднимает форма
без кода (`channels/web/complaint`). ERR-FEEDBACK-006 — занято (503), и дело, и действие с ним.

## Конфигурация

`TenantConfig.complaints` (`platform/complaints_config.py`): `enabled`, `service_key`, входы гостя
`chat_enabled` (читает `ai/orchestrator.py`) и `form_enabled` (читает `channels/web/complaint/hotel.py`), `places`. Включает
`tools/complaints.py`. Выключены — палец вниз заводит прежнюю карточку.

`TenantConfig.guest_feedback_enabled` (умолчание `false`): выключено — маршруты 404, виджета
нет. Включить без `escalation_category_key` нельзя — валидатор конфига. Включают руками;
онбординг переносит прежнее значение (`build_config`).

## События

Оценка событий не публикует. Дело — `complaint.opened` (заведено или гость дописал: перевод
устарел — `ai/complaint_translation.py`) и `complaint.resolved` (пора спросить гостя —
`channels/telegram/complaint_question.py`), только id.
Карточка — заявка, её события публикует `requests`.

## Таблицы

Миграция 0068, RLS-канон 0002; FK в чужие модули нет.

- `request_feedback` — `request_id` (UNIQUE `(tenant_id, request_id)`), `category_id` (служба
  заявки на момент оценки), `rating` (VARCHAR(8)), `comment` (Text NULL), `comment_at`,
  `card_request_id` (NULL — карточки нет), `created_at` (индекс — окно сводки), `updated_at`.

Миграция 0166: `complaints` (номер сквозной в отеле, `UNIQUE (tenant_id, client_key)`;
`card_request_id` — нынешняя карточка, `card_created`, `replaced_card_id` — незаконченная смена),
`complaint_requests` — заявки при деле, `complaint_photos` — фото (узел файлов, `request_photo`).
Миграция 0167 — `complaints.wants_person`, 0168 — `complaints.hides_conversation`, 0169 — `complaints.contact`.

Миграцией 0068 — ещё `messages.request_id` (канал, `channels/common`): итог заявки, под
которым веб-чат ставит кнопки. ПД — строка [PII_REGISTRY](../../../../docs/PII_REGISTRY.md):
комментарий живёт срок текстов гостя (шаг 13 ретеншна).

## Зависимости

Внутренние: `hospitality.shared` (Base/UTCDateTime/utc_now, session_scope, AppError, события,
логирование, tenancy, маскирование карт), `hospitality.platform` (`config`, `complaints_config`,
`files`, `staff_actions`), `modules/requests` — через его `api.py`. Внешних нет.

## Метрики и логи

Метрик нет. Логи: `feedback_rated` (request_id, rating, category_id), `feedback_repeated`,
`feedback_commented` (outcome: `appended` / `new_card` / `failed`), `feedback_card_created`
(request_id, card_request_id), `feedback_card_failed` (ERROR, `error_code` ERR-FEEDBACK-005,
`cause`, `error_type`) — без текста гостя и текста исключения. Дело: `complaint_opened`,
`complaint_appended`, `complaint_taken`, `complaint_severity_changed`, `complaint_resolved`,
`complaint_cancelled`, `complaint_answered`, `complaint_form_urgent_capped` (WARNING, предел срочных с
формы), `complaint_card_failed` (ERROR, ERR-COMPLAINT-006) —
id, источник, причина, тяжесть; текста, комнаты и места нет. Общий — `feedback_slot_busy` (WARNING,
ERR-FEEDBACK-006).

## Типовые сценарии изменения

- Новая функция берёт дело или оценку под блокировку → `@feedback_slot()` над ней (`slots.py`); внутри
  своей сессии `requests_api` без места не звать. Для дела это проверяет `test_slots.py`.
- Тексты карточки → константы `cards.py` (§8 спеки; показ основателю до правки).
- Оценка в Telegram → маршрут канала поверх того же `rate_request` (запись в
  [later/](../../../../docs/later/2026-11-10-pr914-feedback-telegram.md)).
- Новая причина жалобы → `ComplaintCause` и `COMPLAINT_CAUSE_LABELS`; серьёзная — ещё
  `SERIOUS_CAUSES`. Новое серьёзное слово → `severity.py` с примером и антипримером в тесте.
- Звёзды вместо пальцев → новый `FeedbackRating`, VARCHAR(8) хватит; счёт сводки — по-новому.
