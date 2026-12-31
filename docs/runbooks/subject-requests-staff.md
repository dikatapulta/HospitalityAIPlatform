# Runbook: обращения сотрудников отеля о своих персональных данных

> #311. Сотрудник отеля — субъект ПД по Закону № 94-V, как гость (гостей и посетителей
> витрины ведёт [subject-requests.md](subject-requests.md)). Срок ответа — тот же, 3 рабочих
> дня (там же, шапка); исправление — 1 рабочий день (ст. 25 п. 2 пп. 8). Исполняет ответственное
> лицо. Решение окна о том, что удаляется, а что нет, — запись
> [founder-review](../founder-review/2026-11-10-pr961-staff-subject-requests.md).

## 1. Приём и что положено

Отель — собственник базы с данными своих работников, платформа — оператор
([DPA](../legal/dpa-hotel-template.md) N.1 п. 4); обращение работника исполняется в порядке
и срок гостевого (DPA N.7).

- **Приём и верификация — через менеджера отеля:** работодатель знает работника, как ресепшен —
  заселённого гостя. Письмо сотрудника на privacy@ — ответить, что обращение передано
  работодателю, в тот же день передать его менеджеру и исполнять по его письменному указанию.
- **Журнал обращений** — тот же, что у гостей (subject-requests §1 п. 3).

| Просьба | Сотрудник работает | Уволен, учётка стёрта |
|---|---|---|
| Копия данных | §3 | §3 |
| Исправить имя | §4 | §4 |
| Удалить, отозвать согласие | «Наставник» и черновики записок — §5, §8; остальное — отказ с причиной (§6) | то же и обезличить историю (§7) |

Почему так (Закон № 94-V — редакция 14.09.2026, Цифровой кодекс № 255-VIII — редакция
23.07.2026, обе — zakon.uchet.kz):
- Удаления или обезличивания субъект вправе требовать «независимо от основания», кроме случаев,
  установленных законами (Цифровой кодекс, ст. 41 п. 1). Пока сотрудник работает, такой случай
  есть: согласие нельзя отозвать «при наличии неисполненного обязательства» (Закон № 94-V, ст. 8
  п. 2, ст. 24 п. 1 пп. 5) — трудовой договор исполняется, а без имени в «взял / закрыл /
  оплатил» работа в кабинете не идёт.
- После увольнения правоотношения прекращены, и данные подлежат удалению (ст. 18 пп. 2).
  Исключение — сохранение нужно для защиты прав третьих лиц (Цифровой кодекс, ст. 41 п. 4 пп. 1):
  заявка, по которой отель назвал открытый спор с гостем, и отправленная служебная записка или
  объяснительная в сроке хранения — в ней подписи и решения других работников.
- Обязанность действует и без обращения (ст. 18 пп. 2): учётку, стёртую суперадмином, проход
  ретеншна обезличивает сам через срок отеля ([spec 0105](../specs/0105-erased-staff-anonymization.md)).
  Отель сообщил об увольнении (его шаг — [mentor.md](mentor.md), «Уволили сотрудника») — §7.

## 2. Найти сотрудника

Подключение и правила запросов — subject-requests §2. Логин в базе записан с id отеля:

```sql
SELECT u.id, u.display_name, u.status FROM users u
JOIN user_identities i ON i.user_id = u.id AND i.kind = 'password'
WHERE i.external_id = '<tenant_id>:<ЛОГИН>';                      -- id — это <user_id>
SELECT tenant_id, role_key, status FROM tenant_memberships WHERE user_id = '<user_id>';
SELECT tenant_id, job_title FROM tenant_memberships WHERE user_id = '<user_id>';  -- с миграции 0087
```

Учётка без логина — по имени среди сотрудников отеля; найдено несколько — сверить с менеджером:

```sql
SELECT u.id, u.display_name, u.status FROM users u
JOIN tenant_memberships m ON m.user_id = u.id
WHERE m.tenant_id = '<tenant_id>' AND u.display_name ILIKE '%<фамилия>%';
```

`tenant_id` в условиях ниже обязателен: сотрудник может работать в двух отелях, а владелец базы
видит все.

## 3. Копия данных

Сотруднику — что хранится, зачем и сколько (ст. 24 п. 1 пп. 1): цели и сроки — его строки
в [PII_REGISTRY.md](../PII_REGISTRY.md), объём — выборкой ниже. Вывод — в файл: `\o
/tmp/staff-export.txt` перед запросами, `\o` после; забрать с контейнера и подчистить, как
в subject-requests §3.1. Эта же выборка — счётчики перед §7.

```sql
SELECT 'взял заявку' AS what, count(*), min(created_at), max(created_at) FROM service_requests
  WHERE tenant_id = '<tenant_id>' AND claimed_by_user_id = '<user_id>'
UNION ALL SELECT 'закрыл заявку', count(*), min(created_at), max(created_at) FROM service_requests
  WHERE tenant_id = '<tenant_id>' AND closed_by_user_id = '<user_id>'
UNION ALL SELECT 'отметил «Оплачено»', count(*), min(created_at), max(created_at) FROM service_requests
  WHERE tenant_id = '<tenant_id>' AND paid_by_user_id = '<user_id>'
UNION ALL SELECT 'заявка направлена ему', count(*), min(created_at), max(created_at) FROM service_requests
  WHERE tenant_id = '<tenant_id>' AND directed_to_user_id = '<user_id>'
UNION ALL SELECT 'шаг пути номера', count(*), min(created_at), max(created_at) FROM room_turnovers
  WHERE tenant_id = '<tenant_id>' AND '<user_id>' IN (reported_by_user_id, inspected_by_user_id,
    cleaning_started_by_user_id, cleaned_by_user_id, accepted_by_user_id, cancelled_by_user_id)
UNION ALL SELECT 'ответ на бронь столика', count(*), min(created_at), max(created_at) FROM table_bookings
  WHERE tenant_id = '<tenant_id>' AND answered_by_user_id = '<user_id>'
UNION ALL SELECT 'проверил реквизиты АВР', count(*), min(created_at), max(created_at) FROM act_requests
  WHERE tenant_id = '<tenant_id>' AND checked_by_user_id = '<user_id>'
UNION ALL SELECT 'сформировал АВР', count(*), min(created_at), max(created_at) FROM work_completion_acts
  WHERE tenant_id = '<tenant_id>' AND created_by_user_id = '<user_id>'
UNION ALL SELECT 'строка журнала изменений', count(*), min(occurred_at), max(occurred_at) FROM staff_action_log
  WHERE tenant_id = '<tenant_id>' AND actor_user_id = '<user_id>'
UNION ALL SELECT 'этаж хаускипинга', count(*), min(assigned_at), max(assigned_at) FROM housekeeping_floor_assignments
  WHERE tenant_id = '<tenant_id>' AND user_id = '<user_id>'
UNION ALL SELECT 'приглашение', count(*), min(created_at), max(created_at) FROM staff_invites
  WHERE tenant_id = '<tenant_id>' AND accepted_user_id = '<user_id>'
UNION ALL SELECT 'устройство для подписи', count(*), min(created_at), max(created_at) FROM staff_passkeys
  WHERE user_id = '<user_id>'
UNION ALL SELECT 'телефон для уведомлений', count(*), min(created_at), max(created_at) FROM staff_push_subscriptions
  WHERE tenant_id = '<tenant_id>' AND user_id = '<user_id>';
```

И жалобы гостей ([spec 0119](../specs/0119-guest-complaints.md), таблица — с миграции 0166): сколько
сотрудник записал сам — запросом; жалобы на него самого система по имени не найдёт, их ищет менеджер в
разделе «Жалобы» по причине «Сотрудник» и словам гостя (старше 90 дней — уже без текста). Имя и комнату
гостя перед передачей закрыть.

```sql
SELECT count(*), min(created_at), max(created_at) FROM complaints
WHERE tenant_id = '<tenant_id>' AND created_by_user_id = '<user_id>';
```

Плюс «Наставник» — тексты целиком:

```sql
SELECT c.mode, m.role, m.text, m.created_at FROM mentor_messages m
JOIN mentor_conversations c ON c.id = m.conversation_id
WHERE c.user_id = '<user_id>' AND c.tenant_id = '<tenant_id>' ORDER BY m.created_at;
SELECT mode, summary, closed_at FROM mentor_conversations
WHERE user_id = '<user_id>' AND tenant_id = '<tenant_id>';
SELECT kind, summary, mark, mark_note, sent_at FROM mentor_ideas
WHERE user_id = '<user_id>' AND tenant_id = '<tenant_id>' ORDER BY created_at;
SELECT article_number, chapter_title, grade, created_at FROM mentor_quiz_answers
WHERE user_id = '<user_id>' AND tenant_id = '<tenant_id>' ORDER BY created_at;
SELECT chapter_title, question_count, pass_percent, correct_count, partial_count,
       wrong_count, started_at, finished_at, percent, passed FROM mentor_exam_attempts
WHERE user_id = '<user_id>' AND tenant_id = '<tenant_id>' ORDER BY started_at;
SELECT article_number, created_at FROM mentor_article_flags
WHERE user_id = '<user_id>' AND tenant_id = '<tenant_id>' ORDER BY created_at;
```

И «Урок дня» — расписание повторений и уроки за 30 дней (таблицы — с миграции 0150):

```sql
SELECT article_number, step, correct_streak, due_on, last_grade, last_shown_on FROM mentor_lesson_items
WHERE user_id = '<user_id>' AND tenant_id = '<tenant_id>' ORDER BY article_number;
SELECT lesson_on, articles FROM mentor_lesson_days
WHERE user_id = '<user_id>' AND tenant_id = '<tenant_id>' ORDER BY lesson_on;
```

И язык занятий, который выбрал сотрудник (таблица — с миграции 0159; строки нет — не выбирал,
занятия по-русски):

```sql
SELECT language, updated_at FROM mentor_learner_settings
WHERE user_id = '<user_id>' AND tenant_id = '<tenant_id>';
```

И Welcome-тренинг: курс, шаги, тест и дела первой недели (таблицы — с миграции 0160):

```sql
SELECT assigned, tracks, started_at, passed_at FROM mentor_welcome_learners
WHERE user_id = '<user_id>' AND tenant_id = '<tenant_id>';
SELECT step_key, card, completed_at FROM mentor_welcome_steps
WHERE user_id = '<user_id>' AND tenant_id = '<tenant_id>' ORDER BY step_key;
SELECT choices, pass_percent, percent, passed, started_at, finished_at FROM mentor_welcome_attempts
WHERE user_id = '<user_id>' AND tenant_id = '<tenant_id>' ORDER BY started_at;
SELECT task_key, done_at, confirmed_at FROM mentor_welcome_tasks
WHERE user_id = '<user_id>' AND tenant_id = '<tenant_id>' ORDER BY done_at;
```

И входы в кабинет с временем последнего действия (`last_acted_at` — с миграции 0154, пусто — вход
старше неё):

```sql
SELECT created_at, last_used_at, last_acted_at FROM staff_sessions
WHERE user_id = '<user_id>' ORDER BY created_at;
```

## 4. Исправление имени

Сотрудник работает — менеджер: «Сотрудники» → «Изменить» → «Имя» (#1335), строка «Изменено имя» ляжет
в журнал изменений. Учётка отключена — руками:

```sql
UPDATE users SET display_name = '<верное имя>' WHERE id = '<user_id>';
```

Отметки в прошлых заявках, путях номеров, бронях и документах — снимок имени на момент действия;
по просьбе исправить и их (число строк каждого `UPDATE` — не больше, чем в §3):

```sql
BEGIN;
UPDATE service_requests SET claimed_by_display_name = '<верное имя>' WHERE tenant_id = '<tenant_id>' AND claimed_by_user_id = '<user_id>' AND claimed_by_display_name IS NOT NULL;
UPDATE service_requests SET closed_by_display_name = '<верное имя>' WHERE tenant_id = '<tenant_id>' AND closed_by_user_id = '<user_id>' AND closed_by_display_name IS NOT NULL;
UPDATE service_requests SET paid_by_display_name = '<верное имя>' WHERE tenant_id = '<tenant_id>' AND paid_by_user_id = '<user_id>' AND paid_by_display_name IS NOT NULL;
UPDATE service_requests SET directed_to_display_name = '<верное имя>' WHERE tenant_id = '<tenant_id>' AND directed_to_user_id = '<user_id>' AND directed_to_display_name IS NOT NULL;
UPDATE room_turnovers SET reported_by_display_name = '<верное имя>' WHERE tenant_id = '<tenant_id>' AND reported_by_user_id = '<user_id>' AND reported_by_display_name IS NOT NULL;
UPDATE room_turnovers SET inspected_by_display_name = '<верное имя>' WHERE tenant_id = '<tenant_id>' AND inspected_by_user_id = '<user_id>' AND inspected_by_display_name IS NOT NULL;
UPDATE room_turnovers SET cleaning_started_by_display_name = '<верное имя>' WHERE tenant_id = '<tenant_id>' AND cleaning_started_by_user_id = '<user_id>' AND cleaning_started_by_display_name IS NOT NULL;
UPDATE room_turnovers SET cleaned_by_display_name = '<верное имя>' WHERE tenant_id = '<tenant_id>' AND cleaned_by_user_id = '<user_id>' AND cleaned_by_display_name IS NOT NULL;
UPDATE room_turnovers SET accepted_by_display_name = '<верное имя>' WHERE tenant_id = '<tenant_id>' AND accepted_by_user_id = '<user_id>' AND accepted_by_display_name IS NOT NULL;
UPDATE room_turnovers SET cancelled_by_display_name = '<верное имя>' WHERE tenant_id = '<tenant_id>' AND cancelled_by_user_id = '<user_id>' AND cancelled_by_display_name IS NOT NULL;
UPDATE table_bookings SET answered_by_display_name = '<верное имя>' WHERE tenant_id = '<tenant_id>' AND answered_by_user_id = '<user_id>' AND answered_by_display_name IS NOT NULL;
UPDATE act_requests SET checked_by_display_name = '<верное имя>' WHERE tenant_id = '<tenant_id>' AND checked_by_user_id = '<user_id>' AND checked_by_display_name IS NOT NULL;
UPDATE work_completion_acts SET created_by_display_name = '<верное имя>' WHERE tenant_id = '<tenant_id>' AND created_by_user_id = '<user_id>' AND created_by_display_name IS NOT NULL;
COMMIT;
```

Записанные им жалобы (таблица — с миграции 0166):

```sql
UPDATE complaints SET created_by_display_name = '<верное имя>'
WHERE tenant_id = '<tenant_id>' AND created_by_user_id = '<user_id>' AND created_by_display_name IS NOT NULL;
```

`IS NOT NULL` — обезличенное проходом (§7) имя не возвращается.
Подписи служебных записок, отметки исполнения и изменения банкетов — тоже снимок
([spec 0077](../specs/0077-staff-memos.md) §5.1); в хэш содержимого он не входит, исправление
доказательств не ломает. Другие колонки этих строк база править не даёт (миграция 0165):

```sql
UPDATE memo_signatures SET signer_name = '<верное имя>'
WHERE tenant_id = '<tenant_id>' AND user_id = '<user_id>' AND signer_name IS NOT NULL;
UPDATE memo_executions SET signer_name = '<верное имя>'
WHERE tenant_id = '<tenant_id>' AND user_id = '<user_id>';
UPDATE memo_banquet_changes SET signer_name = '<верное имя>'
WHERE tenant_id = '<tenant_id>' AND user_id = '<user_id>';
```
Логин не меняется ([spec 0037](../specs/0037-staff-hotel-login.md) §2). Должность (`job_title`, выборка §2)
правит и убирает менеджер: «Сотрудники» → «Изменить».

## 5. «Наставник» — удаляется всегда

Согласие на ИИ-разделы даётся и отзывается по частям — пункт 2 бланка («Наставник», OpenAI),
пункт 3 («Предложить идею» и «Оформить», Anthropic), пункт 4 («Помощник», Anthropic), пункт 5
(«Голос в „Наставнике“», [spec 0110](../specs/0110-mentor-voice.md) §8) и пункт 6 («Предложить ответ»
в «Продажах», Anthropic: черновики Сервис не хранит, удалять нечего) и пункт 8 («Ответы на отзывы»,
[spec 0111](../specs/0111-review-replies.md), Anthropic: тоже ничего не хранится)
([staff-notice.md](../legal/staff-notice.md)). Удалять — блок той части, которую отозвали или о
которой просят; все — все блоки. Отзыв согласия
менеджер отеля отмечает сам, сняв галочку в «Сотрудниках» ([spec 0082](../specs/0082-staff-ai-consent.md)
§2.4): раздел закрывается сразу, а данные этим не удаляются — их удаляет этот параграф по его
письменному указанию (§1). Сверить счётчики с §3.

«Наставник»: диалоги «Спросить», «Тренировки» и «Урока дня», оценки «Тренировки», экзамены
([spec 0048](../specs/0048-mentor.md) §12) и отметки «Неточность в статье»
([spec 0072](../specs/0072-mentor-exam-rollout.md) §6):

```sql
BEGIN;
DELETE FROM mentor_conversations WHERE user_id = '<user_id>' AND tenant_id = '<tenant_id>'
  AND mode IN ('ask', 'quiz', 'lesson');
DELETE FROM mentor_quiz_answers WHERE user_id = '<user_id>' AND tenant_id = '<tenant_id>';
DELETE FROM mentor_exam_attempts WHERE user_id = '<user_id>' AND tenant_id = '<tenant_id>';
DELETE FROM mentor_article_flags WHERE user_id = '<user_id>' AND tenant_id = '<tenant_id>';
COMMIT;
```

Расписание повторений и дни «Урока дня» ([spec 0114](../specs/0114-mentor-daily-lesson.md) §10) —
отдельным блоком: таблицы есть с миграции 0150, и на более ранней версии ошибка «relation does not
exist» откатила бы удаление выше:

```sql
BEGIN;
DELETE FROM mentor_lesson_items WHERE user_id = '<user_id>' AND tenant_id = '<tenant_id>';
DELETE FROM mentor_lesson_days WHERE user_id = '<user_id>' AND tenant_id = '<tenant_id>';
COMMIT;
```

Выбранный язык занятий ([spec 0116](../specs/0116-mentor-kazakh.md) §5) — тоже отдельно, таблица есть с
миграции 0159; после удаления занятия идут по-русски, пока сотрудник не выберет язык снова:

```sql
DELETE FROM mentor_learner_settings WHERE user_id = '<user_id>' AND tenant_id = '<tenant_id>';
```

Прогресс Welcome-тренинга ([spec 0118](../specs/0118-mentor-welcome.md) §9) — тоже отдельно, таблицы есть с
миграции 0160:

```sql
BEGIN;
DELETE FROM mentor_welcome_learners WHERE user_id = '<user_id>' AND tenant_id = '<tenant_id>';
DELETE FROM mentor_welcome_steps WHERE user_id = '<user_id>' AND tenant_id = '<tenant_id>';
DELETE FROM mentor_welcome_attempts WHERE user_id = '<user_id>' AND tenant_id = '<tenant_id>';
DELETE FROM mentor_welcome_tasks WHERE user_id = '<user_id>' AND tenant_id = '<tenant_id>';
COMMIT;
```

Имя и фото человека на карточке «Люди» с учёткой не связаны, и удаление учётки их не трогает: их убирает
менеджер отеля в кабинете — «Welcome-тренинг» → «Новички и курс» → «Люди» → «Изменить» → «Убрать имя и
фото»; файл фото удаляется вместе с ними. То же — когда работник отозвал согласие на карточку (пункт 7 бланка).

Вопрос «Спросить» без статьи («Без ответа», [spec 0110](../specs/0110-mentor-voice.md) §3.3) лежит без
имени и без `user_id` — тем же порядком, что вопрос «Помощнику» ниже: по тексту, который сотрудник
назовёт сам; не назвал — связанных с ним вопросов у Сервиса нет, они уйдут сами через 90 дней.

```sql
SELECT id, created_at, question FROM mentor_unanswered
  WHERE tenant_id = '<tenant_id>' AND question ILIKE '%<слова из вопроса>%';
DELETE FROM mentor_unanswered WHERE tenant_id = '<tenant_id>' AND id IN ('<id>', …);
```

«Голос в „Наставнике“»: удалять нечего — звук не хранится, он стёрт вместе с запросом. Менеджер
снимает галочку «Голос в „Наставнике“», и кнопки голоса пропадают со следующей страницы; «Наставник»
текстом остаётся. Тексты голосовых ответов лежат обычными ответами «Тренировки» — блок «Наставник»
выше, если сотрудник просит удалить и их. На запрос «что обо мне хранится» — тот же ответ.

«Предложить идею»: разговоры об идее и интервью — карточки идей и итоги интервью уходят с ними
каскадом ([spec 0071](../specs/0071-staff-ideas.md) §8):

```sql
DELETE FROM mentor_conversations WHERE user_id = '<user_id>' AND tenant_id = '<tenant_id>'
  AND mode IN ('idea', 'interview');
```

«Помощник» ([spec 0094](../specs/0094-staff-help-assistant.md) §6): разговор на сервере не
хранится, а вопрос без ответа лежит без имени и без `user_id` — связать его с сотрудником
нельзя. Удалить можно только вопрос, текст которого сотрудник назовёт сам: найти по тексту,
показать найденное менеджеру и удалить по его указанию. Не назвал — ответить, что связанных с
ним данных «Помощника» у Сервиса нет; вопросы без ответа уйдут сами через 90 дней.

```sql
SELECT id, created_at, question FROM staff_help_unanswered
  WHERE tenant_id = '<tenant_id>' AND question ILIKE '%<слова из вопроса>%';
DELETE FROM staff_help_unanswered WHERE tenant_id = '<tenant_id>' AND id IN ('<id>', …);
```

«Сообщить о проблеме» ([spec 0097](../specs/0097-staff-problem-report.md)): сообщение тоже лежит без
имени и без `user_id` — тем же порядком, по тексту, который сотрудник назовёт сам; не назвал —
связанных с ним сообщений у Сервиса нет, они уйдут сами через 90 дней.

```sql
SELECT id, created_at, page, text FROM staff_problem_reports
  WHERE tenant_id = '<tenant_id>' AND text ILIKE '%<слова из сообщения>%';
DELETE FROM staff_problem_reports WHERE tenant_id = '<tenant_id>' AND id IN ('<id>', …);
```

## 6. Сотрудник работает: отказ в остальном

Имя и логин в учётке, отметки «взял / закрыл / оплатил / направлена», шаги пути номера, ответы
на брони, проверка реквизитов, журнал изменений и этажи — не удаляются. Мотивированный ответ
(ст. 25 п. 2 пп. 7) — §9.

## 7. Уволен: обезличить историю

Обезличивает проход ретеншна сам, раз в час ([spec 0105](../specs/0105-erased-staff-anonymization.md)):
через срок отеля после «Стереть учётку» (`erased_staff_retention_days` конфига, умолчание 90
дней) — снимки имени в заявках, путях номеров, бронях и документах, логин и имена в журнале
изменений и приглашении, этажи и «Наставник» (§5, без идей); учётка становится «Бывший
сотрудник», а её логин — строкой вне формата, когда её не держит ни один отель: нет активного
членства, срок истёк в каждом её отеле, нет отправленных записок и требований объяснения с её
участием (§8 — подписавший назван в листе снимком, а адресат и участники требования — из учётки).
Записка уйдёт своим сроком, и следующий проход обезличит учётку. Руками остаётся:

1. **Стереть учётку** — суперадмин, «Стереть учётку» в кабинете
   ([spec 0044](../specs/0044-superadmin.md) §5): гасит входы, членство, ключи подписи и
   подписки телефонов, стирает должность, ставит `users.status = 'erased'` и `users.erased_at`.
   Не стёртую учётку проход не видит.
2. **Спор с гостем** — менеджер письменно назвал заявку (номер `#N` и день) и дату, до которой
   держать имена (не назвал — год от сегодня). Ставится до шага 3 и до истечения срока; держит
   имена только этой заявки:

   ```sql
   UPDATE service_requests SET staff_names_hold_until = '<ДО ГГГГ-ММ-ДД>'
   WHERE tenant_id = '<tenant_id>' AND service_day = '<ГГГГ-ММ-ДД>' AND daily_number = <N>;
   ```

   Ровно одна строка. Спор закрыт раньше — тот же `UPDATE` со значением `NULL`.
3. **Раньше срока** — сотрудник просит удалить (§1, ответ в 3 рабочих дня), а срок отеля не
   истёк: сдвинуть дату стирания за самый длинный допустимый срок (365 дней) — ближайший проход
   сделает всё, что выше, во всех отелях учётки (она у них общая, а «Стереть учётку» отозвала
   членства везде):

   ```sql
   UPDATE users SET erased_at = now() - interval '366 days'
   WHERE id = '<user_id>' AND status = 'erased';
   ```

   Через час — счётчики §3 (ноль, кроме заявок с удержанием) и учётка:

   ```sql
   SELECT u.display_name, i.external_id FROM users u
   LEFT JOIN user_identities i ON i.user_id = u.id AND i.kind = 'password'
   WHERE u.id = '<user_id>';
   ```

   Осталось имя — учётку держит записка (§8): в ответ сотруднику — дата, когда истечёт последняя
   (запрос в конце §8), учётка обезличится сама.

Образец подписи руками не гасят: действующий образец отключённой или стёртой учётки гасит ближайший
проход ретеншна (раз в час), погашенный живёт, пока на него ссылается лист хранимой записки (§8).

Логин заменён строкой `<tenant_id>:~<user_id>`, которую нельзя набрать во входе (знак `~` вне
формата логина, spec 0037 §2): учётка показывается «без логина», логин освобождается — в истории
его больше нет, и к новому человеку она не перейдёт. Ключи подписи (`staff_passkeys`) остаются
погашенными: их открытым ключом проверяются подписи прошлых записок, а имени в них нет.

## 8. Служебные записки и объяснительные

[spec 0077](../specs/0077-staff-memos.md) §8. Тексты, замечания, имена вложений и образец подписи
лежат шифртекстом, файлы вложений (§5.2) шифрует канон файлов — psql их не прочитает. Копию текстов
сотрудник берёт сам в кабинете: «Служебные записки» → «Все» → запись → «Печать / сохранить в PDF»;
вложения — там же, с карточки записи. Образец подписи — линии, нарисованные пальцем, или снимок его
подписи на бумаге ([spec 0077](../specs/0077-staff-memos.md) §4.1): действующий он видит сам в «Моей подписи», прежний — на листах своих
записок; исходного фото у нас нет — оно осталось на его устройстве. В ответ на обращение — перечень записей, где он участник:

```sql
SELECT m.kind, m.number, m.status, s.role, s.response, s.method, s.signed_at, m.sent_at
FROM memo_signatures s JOIN memos m ON m.id = s.memo_id
WHERE s.user_id = '<user_id>' AND s.tenant_id = '<tenant_id>'
UNION ALL
SELECT kind, number, status, 'addressee', NULL, NULL, decided_at, sent_at FROM memos
WHERE addressee_id = '<user_id>' AND tenant_id = '<tenant_id>' AND status <> 'draft'
  AND decided_at IS NULL  -- решённые — уже строкой листа выше
UNION ALL  -- требования объяснения: он потребовал или у него потребовали
SELECT 'demand', NULL, CASE WHEN received_at IS NULL THEN 'not_received' ELSE 'received' END,
       CASE WHEN demanded_by_id = '<user_id>' THEN 'demanded_by' ELSE 'employee' END,
       NULL, NULL, received_at, created_at
FROM memo_demands
WHERE '<user_id>' IN (demanded_by_id, employee_id) AND tenant_id = '<tenant_id>'
UNION ALL  -- «На ознакомление»: кому направили, отметка (spec 0077 §13)
SELECT m.kind, m.number, m.status, 'acknowledger', NULL, a.method, a.acknowledged_at, m.sent_at
FROM memo_acknowledgements a JOIN memos m ON m.id = a.memo_id
WHERE a.user_id = '<user_id>' AND a.tenant_id = '<tenant_id>'
UNION ALL  -- подтвердил правку, сделанную после его подписи (spec 0095 §5.2)
SELECT m.kind, m.number, m.status, 'approver of revision ' || p.revision, NULL, p.method, p.signed_at, m.sent_at
FROM memo_revision_approvals p JOIN memos m ON m.id = p.memo_id
WHERE p.user_id = '<user_id>' AND p.tenant_id = '<tenant_id>'
UNION ALL  -- редакции записки: правил он (spec 0095 §5)
SELECT m.kind, m.number, m.status, 'revision ' || r.number, NULL, r.method, r.created_at, m.sent_at
FROM memo_revisions r JOIN memos m ON m.id = r.memo_id
WHERE r.editor_id = '<user_id>' AND r.tenant_id = '<tenant_id>'
UNION ALL  -- исполнение денежной записки и выплаты: отметки, исправления и снятия (spec 0117 §5)
SELECT m.kind, m.number, m.status, 'execution ' || x.step_key, x.kind, x.method, x.marked_at, m.sent_at
FROM memo_executions x JOIN memos m ON m.id = x.memo_id
WHERE x.user_id = '<user_id>' AND x.tenant_id = '<tenant_id>'
UNION ALL  -- доработка: поручили ему или поручил он
SELECT m.kind, m.number, m.status,
       CASE WHEN d.user_id = '<user_id>' THEN 'revision_assignee' ELSE 'revision_assigned_by' END,
       NULL, NULL, d.assigned_at, m.sent_at
FROM memo_revision_assignees d JOIN memos m ON m.id = d.memo_id
WHERE '<user_id>' IN (d.user_id, d.assigned_by_id) AND d.tenant_id = '<tenant_id>'
ORDER BY sent_at;
SELECT count(*) AS revision_notes FROM memo_revision_notes
WHERE author_id = '<user_id>' AND tenant_id = '<tenant_id>';
SELECT count(*) AS views FROM memo_views WHERE user_id = '<user_id>' AND tenant_id = '<tenant_id>';
-- хранитель архива: какие месяцы скачал
SELECT month, exported_at, memo_count FROM memo_archive_exports
WHERE user_id = '<user_id>' AND tenant_id = '<tenant_id>' ORDER BY exported_at;
-- стандарт банкета: предложил или утвердил версию (spec 0117 §6)
SELECT kind, version, proposed_by_id = '<user_id>' AS proposed, proposed_at,
       approved_by_id = '<user_id>' AS approved, approved_at, approver_job_title, method
FROM memo_banquet_standards
WHERE '<user_id>' IN (proposed_by_id, approved_by_id) AND tenant_id = '<tenant_id>' ORDER BY proposed_at;
-- мероприятие банкета: изменил или отменил; причина отмены — шифртекст, видна на карточке записки (там же)
SELECT kind, version, changed_at, method, signer_name, signer_job_title FROM memo_banquet_changes
WHERE user_id = '<user_id>' AND tenant_id = '<tenant_id>' ORDER BY changed_at;
```

Завершённая записка могла войти в архив месяца, который скачал хранитель отеля или суперадмин ([spec 0088](../specs/0088-memo-archive.md) §3):
кто и когда — строкой на её карточке, сам файл — у отеля (суперадмин передаёт его отелю и у себя не держит — [superadmin.md](superadmin.md)). В файле и доказательства его подписей: открытый
ключ, название и дата привязки устройства (§4.1 той же спеки; лица и отпечатка в них нет). В ответ на
обращение это называется;
копию в архиве хранит отель по своим правилам, и срок кабинета её не стирает — с просьбой о ней
сотрудник идёт к отелю.

Фото требования сотрудник смотрит сам — на странице требования в кабинете.

Записки об экстра-выходах, бонусах и доплатах ([spec 0117](../specs/0117-memo-routes.md) §9) могут называть
сотрудника, который в них не участник: фамилия и сумма стоят в шифртексте, запросом выше такая запись не находится.
В ответе это называется, а сами сведения о его выплатах даёт отель: автор и отдел кадров находят записку у себя
во «Всех». По обращению названного её не удалять — это документ отеля с подписями других работников.

Версию стандарта банкета ([spec 0117](../specs/0117-memo-routes.md) §6) по обращению того, кто её предложил или утвердил, не
удалять: по ней посчитаны суммы отправленных записок. Имени в ней нет — учётка и должность на день утверждения, поэтому
после обезличивания учётки (§7) имя пропадает и там.

Удаление по обращению — только его черновики (с вложениями) и образец подписи, в любой момент:
`UPDATE memos SET updated_at = now() - interval '10 years' WHERE author_id = '<user_id>' AND
tenant_id = '<tenant_id>' AND sent_at IS NULL;`
и `UPDATE memo_signature_samples SET revoked_at = now() WHERE user_id = '<user_id>' AND
tenant_id = '<tenant_id>' AND revoked_at IS NULL;` — ближайший проход ретеншна (раз в час) удалит
черновики вместе с файлами вложений — сначала файл, потом строка — и погашенный образец без ссылок;
на который ссылается лист записи, живёт сроком записи. `DELETE FROM memos` руками не делать:
каскад сотрёт строки вложений, а их файлы останутся на томе без строки навсегда. Отправленную
записку с вложениями или объяснительную, как и требование объяснения с его фото, по обращению одного участника не
удалять и после увольнения: в ней подписи и решения других работников, это документ Отеля
(Цифровой кодекс, ст. 41 п. 4 пп. 1); уходит по сроку хранения. Раньше — только по письменному указанию Отеля (оператор, DPA N.1).
Имя и должность подписавшего в листе — снимок на день подписи (`memo_signatures.signer_name`,
`signer_job_title`), отметившего ознакомление — на день отметки (`memo_acknowledgements`, те же
колонки), отметившего исполнение — на день отметки (`memo_executions`, те же колонки), изменившего или отменившего банкет — на день изменения
(`memo_banquet_changes`, те же колонки), подтвердившего правку записки — на день подтверждения
(`memo_revision_approvals`, те же колонки), правившего записку — на день правки (`memo_revisions.editor_name`,
`editor_job_title`): обезличивание учётки (§7) их не трогает, они уходят вместе с записью. Тексты
редакций, «Что исправить» и примечания к доработке — шифртекст, копию сотрудник берёт с карточки
записи; по обращению одного участника их не удалять — это ход записки других работников. Строку листа
ознакомления по обращению одного работника не удалять — по ней автор и Отель видят, кому записка
доведена.

Последняя отправленная запись или требование объяснения с его участием — до неё проход держит
учётку (§7); дата — для ответа сотруднику (пусто — записей нет; срок — `memo_retention_days`
отеля от этой даты):

```sql
SELECT greatest(
  (SELECT max(m.sent_at) FROM memos m
   WHERE m.tenant_id = '<tenant_id>' AND m.sent_at IS NOT NULL
     AND ('<user_id>' IN (m.author_id, m.addressee_id)
          OR m.id IN (SELECT memo_id FROM memo_signatures WHERE user_id = '<user_id>')
          OR m.id IN (SELECT memo_id FROM memo_acknowledgements WHERE user_id = '<user_id>')
          OR m.id IN (SELECT memo_id FROM memo_executions WHERE user_id = '<user_id>')
          OR m.id IN (SELECT memo_id FROM memo_revision_assignees
                      WHERE '<user_id>' IN (user_id, assigned_by_id)))),
  (SELECT max(d.created_at) FROM memo_demands d
   WHERE d.tenant_id = '<tenant_id>' AND '<user_id>' IN (d.demanded_by_id, d.employee_id)));
```

## 9. Ответ сотруднику

В течение 3 рабочих дней, через менеджера: что сделано; что осталось и почему — пока работает,
отметки о работе нужны для исполнения трудового договора (ст. 8 п. 2), после увольнения —
только спорные заявки и записки в сроке, с датой, когда и они уйдут; в резервных копиях данные
исчезают по мере ротации — не позднее 14 дней (`BACKUP_RETENTION_DAYS`); тексты «Наставника»
провайдер модели держит в журналах злоупотреблений до 30 дней (spec 0048 §9). Копия — в журнал
обращений.
