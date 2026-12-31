# Runbook: обращения субъектов персональных данных (гостей)

> Пакет П1.6 (issue #126). Права субъекта по Закону № 94-V: доступ,
> исправление, блокирование, удаление, отзыв согласия, возражение против
> автоматизированной обработки (ст. 19-1). **Срок ответа — 3 рабочих дня**
> (консервативно применяем ко всем типам; для ст. 19-1 он прямо установлен —
> юраудит 22.07). Исполняет ответственное лицо (приказ —
> `docs/legal/responsible-person-order-template.md`).
>
> Фаза 0/пилот: ручная SQL-процедура на сервере. Staff-инструмент — Фаза 1+.

## 1. Приём и верификация

1. Каналы приёма: ресепшен отеля (передаёт платформе ≤ 1 рабочего дня — DPA
   N.5.3) или контакт оператора из политики конфиденциальности.
2. **Верификация — через отель**: гость обращается на ресепшен, отель
   подтверждает личность заселённого гостя (это его штатная компетенция) и
   передаёт: имя, номер комнаты, период проживания, канал (Telegram/веб/WhatsApp;
   для WhatsApp — номер телефона, с которого гость писал).
   Дистанционное обращение без подтверждения отеля не исполняется на
   удаление/выдачу (риск отдать чужую переписку) — только консультация.
3. Каждое обращение — строка в журнале обращений (файл у ответственного
   лица): дата, тип, субъект, чем закончилось, дата ответа.
4. Письмо гостя пришло на почту оператора — privacy@necturn.com или
   support@necturn.com (один ящик Zoho, ADR-006 §2; support@ открыт на
   necturn.com) — отвечать с того же адреса. Закрыв обращение, удалить
   переписку из ящика и адрес гостя из «Контактов» Zoho — и то и другое
   вместе с «Корзиной»: у «Контактов» она своя, удалённый контакт оттуда
   восстанавливается ещё до 30 дней. Политика (§2) обещает, что адрес и
   письмо удаляются после закрытия, и называет хвост: на серверах Zoho
   удалённое письмо лежит ещё 30 дней (первые 25 администратор ящика может
   вернуть его: Admin Console → Security & Compliance → Deleted Email
   Recovery — не возвращать). В «Контакты» адрес попадает сам — ответ
   добавляет туда получателя по умолчанию; один раз снять галочку
   «Automatically add recipients to Contacts» (Settings → Compose), и при
   закрытии останется только проверка.
   В журнале остаётся строка из п. 3, но **без адреса почты**: субъект — имя
   и комната от отеля, а без подтверждения отеля — пометка «по e-mail».
   К строке — версия политики на день письма: письмо и есть согласие гостя на
   передачу в США (политика §2, ADR-006 §2), и после его удаления
   доказательством согласия остаётся эта строка.

## 2. Найти данные гостя (общая часть)

Все команды — на прод-сервере (мультиплексированный SSH), от имени владельца
БД (RLS не препятствует; поэтому **каждый запрос обязан содержать явные
условия идентификации** — работаем в транзакции и проверяем счётчики перед
записью):

```bash
# sh -c в одинарных кавычках обязателен: POSTGRES_* живут внутри контейнера db,
# на хосте их нет — без экранирования psql получит пустые -U/-d (канон restore.md)
docker compose -f docker-compose.staging.yml --env-file .env \
  exec db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
```

Диалоги гостя — три пути:

```sql
-- Путь А: Telegram (гость знает свой чат / отель знает chat_id из заявки)
SELECT id, channel, external_id FROM conversations
WHERE channel = 'telegram' AND external_id = '<chat_id>';

-- Путь Б: веб-чат — через проживание (комната + период от отеля)
SELECT c.id, c.channel, g.display_name, s.room_number
FROM stays s
JOIN guests g            ON g.id = s.guest_id
JOIN guest_sessions gs   ON gs.stay_id = s.id
JOIN conversations c     ON c.guest_identity_id = gs.guest_identity_id
WHERE s.room_number = '<room>'
  AND s.check_in_at >= '<check_in_date>'::timestamptz - interval '1 day';

-- Путь В: WhatsApp — по номеру телефона, только цифры: '77011234567'
-- (путь Б диалог WhatsApp не находит: у него guest_identity_id пуст)
SELECT conversation_id FROM whatsapp_contacts WHERE wa_id = '<цифры номера>';
```

Номер есть в базе только у того, кто нажал согласие в WhatsApp. Строки нет — согласия
не было: от гостя в базе только наши экраны согласия и текст ЧП, без его текста и номера,
их уберёт ретеншн ([spec 0102](../specs/0102-whatsapp-channel.md) §3.3–3.4).

Найденные `conversations.id` — вход для процедур ниже (`<conv_ids>`).
Если найдено несколько диалогов — сверить с отелем, прежде чем продолжать.

## 3. Процедуры по типам обращений

### 3.1. Доступ / копия данных

`\copy` — метакоманда psql, и аргументом она берёт только остаток **своей**
строки: команда обязана стоять одной строкой, перенос даёт `\copy: parse
error at end of line`, и файл не создаётся. Строки ниже длинные — так и
задумано, копировать целиком:

```sql
\copy (SELECT direction, created_at, text FROM messages WHERE conversation_id IN (<conv_ids>) ORDER BY created_at) TO '/tmp/subject-export.csv' CSV HEADER
```

`\copy` пишет внутрь контейнера db — забрать на хост и подчистить оба места:

```bash
docker compose -f docker-compose.staging.yml exec -T db \
  cat /tmp/subject-export.csv > subject-export.csv
docker compose -f docker-compose.staging.yml exec db rm /tmp/subject-export.csv
```

Плюс вопросы, на которые бот не нашёл ответа в справочнике отеля (пересказ
вопроса моделью — тоже текст гостя, PII_REGISTRY; появились с issue #334),
тоже одной строкой:

```sql
\copy (SELECT created_at, question FROM unanswered_questions WHERE conversation_id IN (<conv_ids>) ORDER BY created_at) TO '/tmp/subject-export-questions.csv' CSV HEADER
```

Этот файл тоже лежит внутри контейнера db, и его не удалят ни ретеншн, ни
ротация бэкапов — забрать и подчистить так же:

```bash
docker compose -f docker-compose.staging.yml exec -T db \
  cat /tmp/subject-export-questions.csv > subject-export-questions.csv
docker compose -f docker-compose.staging.yml exec db rm /tmp/subject-export-questions.csv
```

Плюс реквизиты для АВР ([spec 0049](../specs/0049-act-requisites.md)), если гость
присылал их формой со скрепкой. Поля и текст гостя лежат шифртекстом, файлы — на
томе шифртекстом: psql их не прочитает. Копию даёт бухгалтерия отеля со страницы
«Документы для АВР» — строки этого номера и дат, файлы скачиваются оттуда же, черновики АВР
по этим строкам — ссылкой «Excel» под строкой ([spec 0086](../specs/0086-work-completion-act-draft.md)).
Есть ли что отдавать:

```sql
SELECT a.created_at, a.room_number, count(f.id) AS files
FROM act_requests a LEFT JOIN act_request_files f ON f.act_request_id = a.id
WHERE a.anonymized_at IS NULL
  AND a.guest_identity_id IN (SELECT guest_identity_id FROM conversations
                              WHERE id IN (<conv_ids>))
GROUP BY a.id ORDER BY a.created_at;
```

Плюс заявки гостя: `summary`, `details`, статус, даты. Их id — из двух мест:
`request_origins` (заявки, оформленные ботом) и `conversation_escalations.request_id`
(карточки эскалаций — ЧП, «ИИ не ответил»: в их `summary` дословная реплика
гостя, а к диалогу они не привязаны, spec 0039 §2.7):

```sql
SELECT id, summary, details, status, created_at FROM service_requests
WHERE id IN (SELECT request_id FROM request_origins WHERE conversation_id IN (<conv_ids>)
             UNION
             SELECT request_id FROM conversation_escalations
             WHERE conversation_id IN (<conv_ids>) AND request_id IS NOT NULL);
```

Плюс заказы в номер ([spec 0038](../specs/0038-room-service.md)): заявка заказа к
диалогу не привязана (`request_origins` её не знает) — её находят по идентичности
гостя. Заказ старше 90 дней ретеншн от гостя уже отвязал — его здесь нет:

```sql
SELECT o.created_at, o.catalog, COALESCE(l.names->>'ru', l.names->>'en') AS item,
       l.quantity, o.total_minor / 100 AS total_tenge, r.details AS wishes
FROM room_service_orders o
JOIN room_service_order_lines l ON l.order_id = o.id
JOIN service_requests r ON r.id = o.request_id
WHERE o.guest_identity_id IN (SELECT guest_identity_id FROM conversations
                              WHERE id IN (<conv_ids>))
ORDER BY o.created_at, l.position;
```

Плюс жалобы гостя ([spec 0119](../specs/0119-guest-complaints.md), таблица — с миграции 0166); старше
90 дней — уже без текста и без связи с гостем. Записанную сотрудником со слов гостя к диалогу не
привязывают — её по комнате и датам находит менеджер в разделе «Жалобы». Жалоба с формы без кода (#1940)
не связана ни с диалогом, ни с проживанием: её ищут по контакту, который гость назвал, — добавить
`OR (tenant_id = '<tenant_id>' AND contact ILIKE '%<телефон или почта>%')`; контакта гость не оставил — по
месту и дню в разделе «Жалобы». В чат гость не писал — вместо `<conv_ids>` стоит `NULL`:

```sql
SELECT number, created_at, text, contact, gist, translation_ru, measures, outcome, guest_answer FROM complaints
WHERE conversation_id IN (<conv_ids>)
   OR stay_id IN (SELECT gs.stay_id FROM guest_sessions gs
                  JOIN conversations c ON c.guest_identity_id = gs.guest_identity_id
                  WHERE c.id IN (<conv_ids>));
```

В словах гостя и мерах бывает имя сотрудника — перед передачей закрыть его.

Файл передать гостю через отель (печать/письмо), **копии на сервере и хосте
удалить сразу после передачи**.

### 3.2. Исправление

Единственные исправимые поля — `guests.display_name` (пишет персонал при
заселении) и связка комнаты: правится через отель (перезаселение в кабинете /
UPDATE по согласованию). Тексты сообщений не редактируются — только удаление.

### 3.3. Удаление (и отзыв согласия)

Отзыв согласия = прекращение обработки: выполняем блокирование (3.4) +
удаление по запросу.

Анкета до заезда к диалогу не привязана, и шаги ниже её не удаляют: она — в 3.10.

Сначала — файлы гостя с тома (форма реквизитов для АВР, spec 0049): SQL объект на
томе не удалит, а порядок тот же, что у ретеншна, — объект, потом строка (spec
0047 §6). Список — в psql:

```sql
SELECT id, storage_key FROM uploaded_files
WHERE guest_identity_id IN (SELECT guest_identity_id FROM conversations
                            WHERE id IN (<conv_ids>));
```

Фото с формы жалобы без кода (#1940) с гостем не связаны, и список их не покажет: у таких дел (номера — из
3.1) добавить `OR id IN (SELECT file_id FROM complaint_photos WHERE complaint_id IN (SELECT id FROM
complaints WHERE tenant_id = '<tenant_id>' AND number IN (<номера>)))`.

Пусто — шаг пропустить. Иначе удалить объекты (каждый `storage_key` из списка) и
записать `id` строк — `<file_ids>` для шага 3б:

```bash
docker compose -f docker-compose.staging.yml --env-file .env exec app \
  rm -f /var/lib/hospitality/files/<storage_key_1> /var/lib/hospitality/files/<storage_key_2>
```

Затем в транзакции:

```sql
BEGIN;
-- 0. Посмотреть объём (санити-чек: цифры совпадают с ожиданием?)
SELECT count(*) FROM messages WHERE conversation_id IN (<conv_ids>);
SELECT count(*) FROM unanswered_questions WHERE conversation_id IN (<conv_ids>);

-- 1. Переписка
DELETE FROM messages WHERE conversation_id IN (<conv_ids>);

-- 2. Свободный текст заявок этого гостя — обезличить (агрегаты и статусы
--    остаются: операционная история отеля, лиц не идентифицирует). Оба
--    источника id: карточки эскалаций (spec 0039) к диалогу не привязаны и
--    находятся только через conversation_escalations — ДО шага 4, который
--    обнуляет их conversation_id (ON DELETE SET NULL).
UPDATE service_requests SET
    summary = '[удалено по обращению субъекта]',
    details = NULL,
    resolution_note = NULL
WHERE id IN (SELECT request_id FROM request_origins
             WHERE conversation_id IN (<conv_ids>)
             UNION
             SELECT request_id FROM conversation_escalations
             WHERE conversation_id IN (<conv_ids>) AND request_id IS NOT NULL);

-- 2б. Заказы в номер (spec 0038): их заявки не в request_origins — по
--     идентичности гостя, тоже ДО шага 4. Текст заявки (состав, пожелания) —
--     обезличить, связь заказа с гостем — снять (состав и суммы остаются
--     отчётам отеля, как после ретеншна).
UPDATE service_requests SET
    summary = '[удалено по обращению субъекта]',
    details = NULL,
    resolution_note = NULL
WHERE id IN (SELECT request_id FROM room_service_orders
             WHERE guest_identity_id IN (SELECT guest_identity_id FROM conversations
                                         WHERE id IN (<conv_ids>)));
UPDATE room_service_orders SET stay_id = NULL, guest_identity_id = NULL
WHERE guest_identity_id IN (SELECT guest_identity_id FROM conversations
                            WHERE id IN (<conv_ids>));

-- 2в. Жалобы (spec 0119) — тоже ДО шага 4: тексты и связь с гостем стереть, как
--     это делает ретеншн; номер, причина и ответ остаются отчёту отеля. Дело без
--     диалога (палец вниз) находится по проживанию: если в номере жили двое,
--     сначала сверить список запросом из 3.1. Записанное сотрудником и формой без кода — добавить
--     по номеру дела: OR (tenant_id = '<tenant_id>' AND number IN (<номера>)).
--     База старше миграции 0166 таблицы не знает — шаг пропустить; старше 0169 — без contact.
UPDATE complaints SET
    text = NULL, gist = NULL, translation_ru = NULL, measures = NULL, outcome = NULL,
    contact = NULL, stay_id = NULL, conversation_id = NULL
WHERE conversation_id IN (<conv_ids>)
   OR stay_id IN (SELECT gs.stay_id FROM guest_sessions gs
                  JOIN conversations c ON c.guest_identity_id = gs.guest_identity_id
                  WHERE c.id IN (<conv_ids>));

-- 3. Имя гостя (если запрошено полное удаление; связка Stay остаётся
--    обезличенной записью проживания)
UPDATE guests SET display_name = NULL
WHERE id IN (SELECT s.guest_id FROM stays s
             JOIN guest_sessions gs ON gs.stay_id = s.id
             JOIN conversations c ON c.guest_identity_id = gs.guest_identity_id
             WHERE c.id IN (<conv_ids>));

-- 3б. Реквизиты для АВР (spec 0049): шифртексты и имя проверившего — стереть,
--     как это делает ретеншн (строка живёт: номер, даты, статус); строки
--     файлов, чьи объекты удалены выше (<file_ids>; не было — пропустить),
--     — удалить, связи act_request_files уйдут каскадом. Тоже ДО шага 4.
--     Черновики АВР этих запросов (spec 0086 Р-6) несут те же реквизиты снимком:
--     снимок и имя сформировавшего — стереть, номер, дата и сумма остаются.
UPDATE work_completion_acts SET
    content_ciphertext = NULL,
    created_by_display_name = NULL,
    anonymized_at = now()
WHERE act_request_id IN (SELECT id FROM act_requests
                         WHERE guest_identity_id IN (SELECT guest_identity_id FROM conversations
                                                     WHERE id IN (<conv_ids>)));
UPDATE act_requests SET
    guest_input_ciphertext = NULL,
    requisites_ciphertext = NULL,
    checked_by_display_name = NULL,
    anonymized_at = now()
WHERE guest_identity_id IN (SELECT guest_identity_id FROM conversations
                            WHERE id IN (<conv_ids>));
DELETE FROM uploaded_files WHERE id IN (<file_ids>);

-- 4. Сами диалоги — ПОСЛЕДНИМ шагом (шаги 2–3 ходят через эти строки):
--    conversations.external_id (chat_id / веб-идентификатор) — тоже ПД
--    («идентификатор», закон № 231-VIII); каскадом уйдут остатки
--    request_origins, messages, unanswered_questions и номер гостя
--    WhatsApp (whatsapp_contacts). Счётчик whatsapp_sent_messages ПД
--    не несёт (wamid в нём — хэшем) и не удаляется.
DELETE FROM conversations WHERE id IN (<conv_ids>);
COMMIT;
```

Хвосты передачи смены ([spec 0103](../specs/0103-shift-handover.md) §8), если отель ведёт их
в программе: открытый хвост номера гостя старший ресепшена или менеджер стирает сам — «Передача
смены» → «Хвосты» → «Изменить и история» → «Стереть текст по обращению гостя». Закрытые хвосты
на листе не видны — их суть и тексты истории стираются в psql (триггер истории пропускает ровно
это обнуление; номер и суммы остаются):

```sql
BEGIN;
-- RLS здесь не держит (§2): отель — явным условием, хвосты — сверить с отелем до UPDATE.
-- Даты — без времени; день выезда входит (поздний выезд и штраф пишут как раз тогда).
-- created_at — в UTC: хвост, записанный ночью, может стоять соседней датой — сверить и её.
SELECT t.id, t.rooms, t.created_at, t.outcome FROM shift_tails t
JOIN tenants n ON n.id = t.tenant_id
WHERE n.slug = '<код отеля>' AND t.rooms LIKE '%<номер>%'
  AND t.created_at >= '<заезд>'::date AND t.created_at < '<выезд>'::date + 1;
UPDATE shift_tail_events SET text_ciphertext = NULL WHERE tail_id IN (<tail_ids>);
UPDATE shift_tails SET text_ciphertext = NULL, text_erased_at = now() WHERE id IN (<tail_ids>);
COMMIT;
```

Записи о согласии — строки `consent_records` — **не удаляются**: доказательство
того, что обработка была законной; имени и идентификатора чата в них нет, срок —
3 года с даты согласия ([spec 0032](../specs/0032-guest-text-retention.md) §6).
Строки `guest_sessions`, `guest_identities` и само проживание эта процедура не
трогает: их удаляет ретеншн через 90 дней после выезда.

В ответе гостю указать: «Ваши сообщения и данные удалены из рабочей базы. Копии
текста ваших заявок ещё хранятся в служебных записях — до 30 дней в очереди доставки
и до 90 дней в журнале служебного чата персонала — и удаляются автоматически;
уведомления, которые персонал уже получил в рабочем чате Telegram, остаются в этом
чате. В зашифрованных резервных копиях данные исчезают по мере плановой ротации — не
позднее 14 дней; из копий базу восстанавливают только при аварии, и тогда удаление
повторяется». Сроки в ответе — пересказ владельцев: очередь доставки —
`outbox_events.payload` (`request.created`, `conversation.escalated`), строки удаляются
через `outbox_retention_days` (`shared/config.py`) после доставки, удалять их руками
нельзя — сломает недоставленные события; журнал служебного чата — исходящие `messages` диалога
staff-чата («Суть: …», «Гость написал: …») вне `<conv_ids>` гостя, ретеншн текстов —
[spec 0032](../specs/0032-guest-text-retention.md); резервные копии —
`BACKUP_RETENTION_DAYS`; восстановление воспроизводит удаление по журналу обращений (#1417).

### 3.4. Блокирование

Приостановить обработку без удаления — погасить доступ канала:

```sql
UPDATE guest_sessions SET revoked_at = now()
WHERE guest_identity_id IN
  (SELECT guest_identity_id FROM conversations WHERE id IN (<conv_ids>));
UPDATE stay_access_codes SET revoked_at = now()
WHERE stay_id IN (SELECT stay_id FROM guest_sessions gs
                  JOIN conversations c ON c.guest_identity_id = gs.guest_identity_id
                  WHERE c.id IN (<conv_ids>));
```

Для Telegram дополнительно: новые сообщения гостя остаются без LLM-обработки
после включения consent-gate (#127 — отозванное согласие закрывает gate);
до #127 — зафиксировать в журнале и исполнить удалением (3.3).

### 3.5. Возражение против автоматизированной обработки (ст. 19-1)

Гость вправе получать обслуживание без ИИ: ответ — «обслуживание через
ресепшен отеля» (телефон — в статическом ответе канала), диалог блокируется
по 3.4, открытые заявки гостя доводит персонал через staff-канал. Отдельный
режим «человек в чате» — Фаза 1+ (handoff), не обещать его в ответе.

### 3.6. Сотрудник отеля

Обращение сотрудника отеля, а не гостя, — отдельный рунбук
[subject-requests-staff.md](subject-requests-staff.md) (#311): «Наставник», служебные записки
и объяснительные, имя в истории работы — пока работает и после увольнения.

### 3.7. Посетители 3D-витрины: запросы групп и гостей

Обращение посетителя витрины — агента группы или будущего гостя, не проживающего
([spec 0069](../specs/0069-sales-showroom-3d.md) §2.4, §3; политика —
`docs/legal/showroom-privacy.md`). Его данные — только строки `showroom_requests`:
контакты, компания, даты, номера и пожелания; в тексте заявки контактов нет. Найти —
по почте или телефону, которые он назвал (подключение — как в §2):

```sql
SELECT id, request_id, kind, company, contact_name, phone, email, guests_count,
       check_in, check_out, room_numbers, wish_view_key, wish_type_key, wishes,
       language, consent_version, consent_at, created_at, anonymized_at
FROM showroom_requests
WHERE tenant_id = '<tenant_id>' AND (lower(email) = lower('<почта>') OR phone = '<телефон как записан>');
```

Это и есть копия данных (3.1). Удаление (3.3) — обезличить, а не удалять строку:
заявка отеля по запросу остаётся его историей, а у неё в тексте контактов нет.

```sql
BEGIN;
UPDATE showroom_requests
SET company = NULL, contact_name = NULL, phone = NULL, email = NULL, wishes = NULL,
    anonymized_at = now()
WHERE tenant_id = '<tenant_id>' AND id IN ('<id из выборки>');
-- проверить счётчик: столько же строк, сколько нашла выборка
COMMIT;
```

`tenant_id` в условии обязателен: один агент пишет в витрины разных отелей, а
владелец базы видит все (§2). Сам срок — 365 дней, его исполняет ретеншн (шаг 12).

### 3.8. «Продажи»: контактные лица и частные заказчики

Обращение человека, о котором ведёт записи отдел продаж отеля, — контактного лица компании или
агентства, частного заказчика, плательщика ([spec 0108](../specs/0108-sales-access-retention.md)
§5). Команда на сервере, внутри контейнера `app`, по коду отеля и тому, что человек назвал:

```bash
python -m hospitality.tools.sales_erase_person --tenant-slug <код> --email <почта>
# или --phone <телефон> (цифрами, «8…» = «+7…»), --name "<имя целиком>", --iin <ИИН>
```

Без `--confirm` команда только показывает найденное: контакты с клиентом, частных заказчиков,
поступления денег, где человек — плательщик (по ИИН или имени целиком), строки списков гостей
групп, где он гость (по имени целиком, «фамилия имя» в любом порядке), ручные задачи отдела,
в тексте которых он назван (почта, телефон, имя целиком, ИИН), письма с его адреса и на него (по названной почте и почте найденных контактов) и число запросов. Это и есть копия данных (3.1) — передать человеку по §4. Чужое (однофамилец,
общий ящик компании) — сузить запрос: убрать `--name` и искать по ИИН, почте или телефону.
Ключи складываются через «или», поэтому почта рядом с `--name` выдачу не сужает: чужое с тем же
именем остаётся в ней и уйдёт с `--confirm`. Удаление (3.3) — та же команда с
`--confirm <число найденного>` из первой выдачи: контакт удаляется; у частного заказчика имя
становится «Частный заказчик (обезличен)», ИИН, «Что помнить», реквизиты и контакты уходят, а
у его запросов — суть, заметки преемнику и комментарии версий; у поступлений — плательщик,
назначение платежа и причины; у строки списка гостей — «Гость (обезличен)», имя, сосед по
номеру и примечание уходят, и упоминание его соседом в других строках тоже; у писем — адреса, тема, текст и вложения (строка письма остаётся в ленте с пометкой «Письмо обезличено»); текст задач — найденных,
его запросов и его частного заказчика — становится «Обезличено по сроку хранения»; номер, даты
и суммы остаются отелю. Назвал человек ИИН — искать
и по нему: в выгрузке 1С имя плательщика часто записано иначе («ПЕТРОВ И.»). Число не совпало (ERR-SALES-002) — данные успели измениться, показать заново.

Текст писем шифрован и по нему не ищется: письмо, где человек назван в тексте, а не в адресах,
команда не увидит. Если человек назван внутри «Что помнить» чужой компании или в сути её запроса, команда этого не
увидит: попросить менеджера отеля поправить карточку руками. Сроки без обращения исполняет
ретеншн (шаг 18).

### 3.9. Письма до заезда: отказ гостя и его удаление

Гость не хочет писем перед заездом ([spec 0101](../specs/0101-self-checkin-ladder.md) §6). Сам он отказывается
ссылкой «Не присылать такие письма» в конце письма. Сказал на ресепшене или написал нам — записать отказ
командой на сервере, внутри контейнера `app`, без `-T`; адрес она спрашивает с клавиатуры:

```bash
python -m hospitality.tools.arrival_optout add <код-отеля>
python -m hospitality.tools.arrival_optout remove <код-отеля>   # гость просит удалить свой отказ
```

В базе только необратимый HMAC адреса, поэтому запросом SQL отказ не найти. Удалённый отказ значит, что
письма снова возможны, — сказать это гостю. Копия данных (3.1): что отказ записан, покажет ответ `add` —
«Отказ уже был записан». Сам e-mail из отчёта заездов отдельно стирать не нужно: он лежит шифртекстом не
дольше трёх дней до заезда и суток после последнего отчёта, а копия письма — в ящике ресепшена, её удаляет
отель.

### 3.10. Анкета до заезда

Гость отправил анкету по ссылке заезда ([spec 0104](../specs/0104-pre-arrival-form.md)) и просит её
удалить или показать. Личность подтверждает отель (§1), он же называет номер брони. Ошибся
в анкете — удалять не нужно: новая отправка по той же ссылке заменяет прежнюю. Ответы сами
стираются не позже конца дня после заезда; раньше — здесь (вход в psql — §2):

```sql
BEGIN;
-- Одна строка — та самая бронь; пусто — ответов уже нет, так гостю и ответить.
SELECT i.arrival_date, f.state, f.submissions, f.submitted_at
FROM pre_registrations f
JOIN arrival_invites i ON i.id = f.invite_id
JOIN tenants t ON t.id = i.tenant_id
WHERE t.slug = '<код отеля>' AND i.booking_ref = '<номер брони>' AND f.state = 'submitted';
DELETE FROM pre_registrations f USING arrival_invites i, tenants t
WHERE i.id = f.invite_id AND t.id = i.tenant_id
  AND t.slug = '<код отеля>' AND i.booking_ref = '<номер брони>';
COMMIT;
```

Удаляется только анкета: ссылка заезда работает, чат после заселения откроется. Копия ответов
(3.1) — у ресепшена на карточке анкеты («Заселение» → «Анкеты до заезда»): в базе они шифртекстом,
psql их не прочитает. Номер брони без ответов остаётся до своего срока у приглашения и в строках
журнала изменений «Показаны данные документа»: по ним отель отвечает, кто открывал данные.

## 4. Ответ субъекту

В течение 3 рабочих дней с момента обращения (в т.ч. промежуточный «приняли,
исполняем», если объём большой): что сделано, что осталось в обезличенном
виде и почему (операционная история отеля), судьба резервных копий; в ответе
на письмо — ещё и судьба самого письма (удаляется после закрытия, у почтового
сервиса стирается через 30 дней — политика §2). Ответ —
через тот канал, откуда пришло обращение (обычно отель). Копия — в журнал
обращений: только текст ответа, без адреса и без цитаты письма гостя (§1
п. 4).
