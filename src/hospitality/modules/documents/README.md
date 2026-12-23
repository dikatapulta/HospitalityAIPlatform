# documents — реквизиты для закрывающих документов (АВР) от гостя

## Назначение

Гость присылает реквизиты своей компании — файлы (PDF, Word, фото) и текст, — бухгалтерия
отеля видит их строкой таблицы «Документы для АВР» с полями (БИН/ИИН, ИИК, БИК, банк,
адрес) и делает акт, как привыкла ([spec 0049](../../../../docs/specs/0049-act-requisites.md),
issue #493). Запрос — заявка в службе «Бухгалтерия» (`accounting`) плюс строка этого
модуля: статус, `#N`, очередь, лестница и «Готово» — у заявки, реквизиты — здесь (Р-1).

Поля из текста гостя и PDF/DOCX с текстовым слоем находит платформа без модели (§4), из
фото — модель черновиком, если она включена (Р-13, `scans.py`), из PDF-сканов — бухгалтер.
Каждая строка — «Проверить», пока
человек не нажал «Проверено» (NG-4, P-9). Реквизиты и текст гостя хранятся только
шифртекстом (FOUNDATION §11, Р-3).

Из строки «Проверено» бухгалтер кнопкой формирует черновик АВР по форме Р-1
([spec 0086](../../../../docs/specs/0086-work-completion-act-draft.md)): снимок
реквизитов, исполнитель из конфига тенанта, услуги и суммы, которые он вписал; файл —
PDF или Excel через порт (направление «документы» `AccountingPort`). Автоматического выпуска нет.

## Состав

| Файл | Что даёт |
| --- | --- |
| `models.py` | `ActRequest`, `ActRequestFile` (тенантные, RLS-канон, миграция 0042); `WorkCompletionAct` (миграция 0083); `ExtractionState`, `FileTextState` (`vision` — фото прочитала модель) |
| `service.py` | Приём (`submit_act_request`), таблица, правка, «Проверено», выдача файла; коды ошибок |
| `journal.py` | Снапшот заявки запроса для журнала изменений: `#N`, его день, служба, комната — без значений полей (Р-10) |
| `processing.py` | Разбор в воркере, обезличивание по сроку, уборка брошенных |
| `extraction.py` | Поля из текста по шаблонам §4, контрольные суммы БИН/ИИН и IBAN — чистые функции. Что не поле — не поле (#954): цифры кодов только ASCII, невидимые знаки (управляющие, смены направления письма, нулевой ширины) убираются из текста до разбора и из значения поля (`clean_value`) — одно правило разбору, правке бухгалтера и ответу модели |
| `scans.py` | Фото для модели (`scan_images`) и приём её ответа (`apply_scan_requisites`, `clean_scan_value`) — Р-13 |
| `codec.py` | Шифртексты строки и снимка акта (`ActSnapshot`) ↔ значения: формат JSON и AAD — только здесь |
| `export.py` | Выгрузка строк «Проверено» для 1С через порт `AccountingPort` ([spec 0052](../../../../docs/specs/0052-act-requisites-1c-export.md)) |
| `acts.py` | Черновик АВР: создание из проверенной строки, список под строкой, файл через порт, обезличивание вместе с запросом (spec 0086) |
| `schemas.py` | Схемы границ; `ActingUser` — реэкспорт `StaffActor` |
| `events.py` | `act_request.submitted` |
| `api.py` | Публичный интерфейс (единственная точка входа извне) |
| `erased_staff.py` | `clear_erased_staff_names(user_ids)` — «Проверено» запроса реквизитов и «сформировал» черновика АВР стёртых учёток → NULL ([spec 0105](../../../../docs/specs/0105-erased-staff-anonymization.md) §2.2; зовёт `channels/common/retention_staff.py`) |
| `tests/` | Шифртекст в БД и чужой AAD, без ключа — ничего не сохранено, изоляция тенантов, повтор и гонка `client_key`, лимиты, разбор PDF/DOCX/скана/DTD, правка человека против повторного разбора, обезличивание, брошенные; ошибка файла против ошибки среды (#511); ответ модели по фото — только в пустые поля, формат и контрольные суммы, чужой отель (`test_scans.py`); выгрузка для 1С — только «Проверено», без возвращённых и обезличенных, потолок; набор атак `attacks.py` — текст и файлы гостя с инструкциями для модели, чужими реквизитами, разметкой, цифрами другой графики, скрытым слоем PDF и DOCX, текстом по потолку — и его прогон по настоящему пути без модели (`test_attacks.py`, #954); черновик АВР (`test_acts.py`) — только у «Проверено», снимок не меняется правкой, округление, шифртекст, чужой отель, журнал, обезличивание |

## Публичный API

- `submit_act_request(ActRequestSubmit, files) -> ActRequestRead` — порядок spec 0038 Р-3:
  файлы в узел (`store_upload(guest_document)`) → строка с `request_id = uuid4()` и событие
  одной транзакцией → `requests.create_request(request_id=…, stay_id=…)` (`origin = guest_form`,
  проживание запроса — spec 0054,
  `summary` «Реквизиты для АВР», `details` «Файлов: N» — текста гостя в заявке нет) →
  отметка `request_created`. Повтор с тем же `client_key` возвращает тот же запрос и
  доводит заявку; гонку решает UNIQUE, проигравший удаляет свои файлы. Отказ одного файла
  удаляет уже принятые и приходит `ActRequestFileError` — код узла (`ERR-FILES-*`) и
  `position` файла с нуля: страница гостя называет файл по имени. Номер и даты — снимок
  `Stay` (`guests.api.get_active_stay`). Ответ `ActRequestRead` несёт `stay_id` и
  `guest_identity_id` — адрес сообщений гостю (Р-2). Выключатель контура
  `ENABLE_GUEST_DOCUMENTS` проверяет маршрут гостя (`channels/web/documents`, Р-7) —
  доменные модули окружения не читают; домен отвечает ERR-DOCUMENTS-005, если у отеля
  нет категории `accounting`.
- `accepts_act_requests() -> bool` — есть ли у отеля служба «Бухгалтерия» (скрепка в чате).
- `list_act_requests(*, created_from, created_before, status=None, limit=None) ->
  list[ActRequestRow]` — строки страницы с расшифрованными полями, подсказками
  (`checksum`, `ambiguous`) и файлами, новые сверху; `limit` — потолок страницы.
  Строку без заявки (брошенный запрос) отсекает страница кабинета: она и так
  читает заявки строк ради статуса и `#N`.
- `update_requisites(id, RequisitesUpdate, *, acting_user)` — формат строго (§4,
  ERR-DOCUMENTS-006), поле попадает в `edited_fields`, отметка «Проверено» снимается;
  без полей — ничего не меняет. Пишет журнал изменений `act_requisites_edited`
  (spec 0041) той же транзакцией, что правку; запрос без заявки — ERR-DOCUMENTS-004.
- `mark_requisites_checked(id, *, acting_user)` — журнал `act_requisites_checked` так же; `read_act_request_file(id, file_id)` —
  только файл этого запроса; `get_act_request_by_request(request_id)`;
  `list_stay_request_ids(stay_id)` — id заявок всех запросов проживания (поправка к
  «Готово» после возврата в работу, #998).
- `extract_requisites(id)` — разбор (Р-4), первый шаг подписчика `act_request.submitted`
  (`ai/act_requisites.py`): текст
  PDF и DOCX достаёт дочерний процесс песочницы (`platform/file_sandbox.extract_text_isolated`),
  поля ищет `extraction.py`, запись — под `FOR UPDATE`. Поля из `edited_fields` и строку
  «Проверено» разбор не трогает. Ошибка одного файла (битый, нет объекта, не
  расшифровывается, ребёнка убил лимит) — `failed` у файла и у строки, остальное
  разбирается; ошибка среды — исключение, outbox повторит, затем алерт: том и песочницу
  проверяет проба в момент ошибки, ключ — запись полей (issue #511).
- `scan_images(id) -> list[ScanImage]` — фото запроса в состоянии `image` (байты WebP из
  узла) для модели; строка «Проверено», обезличенная или чужая — пусто.
  `apply_scan_requisites(id, values, *, file_ids) -> int` — ответ модели (Р-13): каждое
  значение — `clean_scan_value` (формат §4; у ИИК и БИК кириллический двойник буквы — та же
  латинская; ИИК и БИН с несходящейся контрольной суммой — отказ, а не предупреждение), только в
  пустое, неправленое и не «несколько вариантов» поле; хоть одно легло — фото получают `vision`.
  «Проверено» не ставит и не снимает.
- `export_checked_requisites(*, created_from, created_before, period_from, period_to,
  zone, acting_user) -> RequisitesExport` — файл для 1С (spec 0052): строки «Проверено»
  за окно, без обезличенных и возвращённых гостю, новые сверху; даты — дни отеля (`zone`).
  Исход `ExportOutcome`: `exported` (с файлом), `empty`, `too_many` (больше
  `EXPORT_LIMIT`). Формат — адаптер порта, направление «документы» (`get_documents_accounting()`); журнал
  не пишется — выгрузка ничего не меняет, след — лог `act_requisites_exported` без значений.
- `create_work_completion_act(act_request_id, WorkCompletionActCreate, *, acting_user)
  -> WorkCompletionActRead` — черновик АВР (spec 0086 Р-2): строка «Проверено», не
  обезличенная, заявка не `cancelled` — иначе ERR-DOCUMENTS-007; нет `act_executor` в
  конфиге тенанта — ERR-DOCUMENTS-008; нет запроса или его заявки — 004. Снимок (реквизиты,
  кто проверил, исполнитель, номер, дата, договор, строки со стоимостью, «Итого») —
  шифртекстом `content_ciphertext`; журнал `work_completion_act_created` той же
  транзакцией. Правки акта нет. `list_work_completion_acts(act_request_ids)` — акты строк,
  новые сверху. `render_work_completion_act(act_id, ActFileFormat, *, acting_user) ->
  ExportFile` — файл адаптером порта из снимка; обезличенный или чужой — 004; журнал не
  пишется, след — лог `work_completion_act_rendered` и метрика.
- `anonymize_expired_act_requests(*, created_before)` — шифртексты и имя проверившего →
  NULL, строка живёт (spec 0032); акты этих запросов — тем же шагом (spec 0086 Р-6). `delete_abandoned_act_requests(*, created_before)` —
  запрос без заявки старше `ABANDONED_AFTER` (сутки) удаляется с файлами; заявка всё-таки
  есть (процесс упал до отметки) — ставится отметка. Обе зовёт `channels/common/retention.py`.

## События

- Публикует: `act_request.submitted` (`act_request_id`) — в транзакции строки; в payload
  ни реквизитов, ни текста.
- Потребляет — не сам: `act_request.submitted` слушает композиционный слой
  (`ai/act_requisites.py`, регистрирует `worker.py`) — разбор, затем фото моделью; событие в
  медленной полосе (`SLOW_LANE_EVENTS`): общий цикл воркера его не ждёт (#511).
  Сообщения гостю («Готово», «Вернули») — подписчик канала на `request.status_changed`
  (`channels/web/documents/messages.py`, Р-2); запрос он находит
  `get_act_request_by_request`.

## Таблицы

`act_requests` и `act_request_files` (миграция 0042, RLS-канон 0002);
`work_completion_acts` (миграция 0083): открыты номер, дата, сумма и кто сформировал,
снимок — шифртекстом с AAD `{tenant_id}/work_completion_acts/{id}/content_ciphertext`. Открыты: номер,
даты, язык, состояния, имена правленых полей (`edited_fields`). Шифртекстом:
`guest_input_ciphertext` (`bill_to`, `note`) и `requisites_ciphertext` (поля и список
«несколько вариантов») — AES-256-GCM ключом `FILE_ENCRYPTION_KEY`, AAD
`{tenant_id}/act_requests/{id}/{колонка}` (`platform/field_encryption.py`). Ключа нет —
ERR-FILES-005: ни строка, ни файлы не пишутся. `act_request_files.file_id` →
`uploaded_files` ON DELETE CASCADE. ПД — строки `docs/PII_REGISTRY.md`.

## Зависимости

Внутренние: `modules/requests` и `modules/guests` — только через `api.py`;
`platform/config` (исполнитель АВР — `act_executor`);
`platform/files` (узел файлов), `platform/staff_actions` (журнал изменений), `platform/file_sandbox` и `platform/field_encryption`,
`platform/staff_services` (`ACCOUNTING_SERVICE_KEY`), `shared` (в том числе порт
`shared/ports/accounting` — ядро и направление `documents`, ADR-029 п. 1). Внешняя — `pypdf` (только
в дочернем процессе песочницы).

## Типовые сценарии изменения

- Новое поле реквизитов → значение `RequisiteField`, поле `Requisites`/`RequisitesUpdate`,
  шаблон и проверка в `extraction.py`; миграция не нужна — поля живут в шифртексте.
- Новое правило приёма ответа модели → `clean_scan_value` в `scans.py`; что и как спросить
  у модели — `ai/act_requisites.py` и его промпт (версия в имени файла, офлайн-прогон
  `ai/evals/act_requisites_scan.py` — платный, по «да» основателя).
- Новый источник текста гостя или новый потребитель полей → случай в `tests/attacks.py`:
  свободные поля (название, банк, адрес) несут текст как он написан — это данные
  (FOUNDATION §7.6), обезвреживает их показ; модели их отдают только как данные.
- Карточка компании по БИН (`CompanyProfile`, Phase 3) рождается из проверенной строки,
  второй таблицы тех же реквизитов нет (Р-6).
