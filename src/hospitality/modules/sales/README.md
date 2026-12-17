# sales — «Продажи»: клиенты, запросы отделов номеров и залов, расчёт, отметки шагов

## Назначение

Рабочее место двух отделов продаж отеля — номеров (группы, агентства, корпоративные клиенты) и
банкетных залов ([spec 0098](../../../../docs/specs/0098-sales-core.md),
[ADR-030](../../../../docs/adr/ADR-030-sales-module-and-ports.md), issue #1512). Модуль владеет
**клиентами** (контакты, условия договора) и **запросами** «П-{n}»: статус, отметки шагов по виду,
строки расчёта, вехи оплаты, «одна группа — несколько заказчиков». Отдел — поле запроса, а не
отдельный модуль: клиенты и связь «зал + номера» общие.

**Источник правды не дублируется** (NG-2): брони и наличие — Opera, счета и оплаты — 1С; у запроса
ссылка (код блока, номер счёта) — значение отметки. **Решает человек** (P-9): программа считает и
подсказывает (вид по порогу, тариф из договора, бесплатные номера, похожие запросы), а отметку,
цену и отправку ставит сотрудник. Правила отдела — `TenantConfig.sales` (NG-7).

Раздел включается флагом `TenantConfig.sales_enabled` (умолчание `false`; на staging — через
`STAGING_ALL_FEATURES`); на копии отеля — после допсоглашения с новыми категориями данных (§9).
HTTP-маршрутов и экранов у модуля пока нет — раздел кабинета #1513; модель — #1517, почта — #1516.

## Состав

| Файл | Что даёт |
| --- | --- |
| `client_models.py` | `SalesClient`, `SalesContact`, `SalesAgreement` (миграция 0106), `SalesClientRequisites` (0113) — тенантные, RLS-канон; `ClientKind` (`company`, `agency`, `private`). «Что помнить» — шифртекст |
| `models.py` | `SalesInquiry` (роли сделки и ссылка на строку витрины — 0113), `SalesInquiryLine`, `SalesMilestone`, `SalesPayment` (0106); `SalesHandover`, `SalesAvailabilityCheck`, `SalesSubstitution` (0113); `InquiryKind`, `InquirySource`, `InquiryStatus`, `PaymentKind`. Номер — UNIQUE в отеле, причина отказа — ровно у `lost` (CHECK), одна строка витрины — один запрос |
| `steps.py` | Правила без базы: таблица переходов статуса, шаги по виду (`STEPS_BY_KIND`), надписи, обязательное значение, полномочие шага (`STEP_PERMISSIONS`), виды отдела, `next_step` |
| `schemas.py` | `SalesActor` (личность, отметка, менеджер отеля, полученные замещения), `InquiryCreate`/`Update`/`Read`, `StatusChange`, `MilestoneMark`/`Read`, строки и итог расчёта, вехи оплаты |
| `client_schemas.py` | Клиент, контакт, условия договора с тарифами по типам номеров, реквизиты (ИИК, БИК — формой) |
| `work_schemas.py` | «Без ответственного», журнал передач, замещение, карточка связи |
| `access.py` | Коды ERR-SALES-*, конфиг отеля с проверкой флага и отметки, `require` — полномочие в отделе (с замещением), `load_inquiry` — видимость и право правки |
| `service.py` | Запись запроса (номер «П-{n}» с повтором при гонке, вид по порогу, менеджер по группам, роли сделки, связь с запросом другого отдела, событие, метрика), карточка, список |
| `lifecycle.py` | Правка шапки (вид следует за числом номеров до первой отметки, роли сделки), смена статуса |
| `assignment.py` | Назначить и передать менеджера с запиской (журнал `sales_handovers`), «Взять», «Без ответственного», журнал передач |
| `substitution.py` | Замещение на даты: задать, снять, список; `load_sales_actor` — личность с действующими замещениями |
| `availability.py` | «Проверено в PMS»: отпечаток строк и дат, сброс при правке, отметка |
| `link_card.py` | Карточка связи — запрос другого отдела без сумм, тарифов, гостей и переписки |
| `requisites.py` | Реквизиты клиента: прочитать, задать, «Проверено» |
| `milestones.py` | Поставить и снять отметку по полномочию шага; «Цена утверждена» — `approve_price` (006); предложение группе без неё — 003, без текущей проверки наличия — 009 |
| `calculation.py` | Строки расчёта (замена целиком), сумма и разбивка ночей по месяцам, подсказки тарифа из договора и бесплатных номеров |
| `grouping.py` | «Передать в отдел бронирования» (заявка `requests` с id `uuid5` от запроса), «Оставить в отделе продаж», похожие запросы, «Это одна группа» / «Разные группы», доля отказов |
| `payments.py` | Вехи оплаты: срок не в прошлом (007), отметка «оплачено» с основанием — один раз, полномочие `confirm_payment` |
| `clients.py` | Клиенты (сегмент и источник — из списков отеля, иначе 008), контакты, условия договора |
| `events.py` | `SalesInquiryCreated`, `SalesInquiryStatusChanged`, `SalesMilestoneMarked` — без имён, сути и сумм |
| `api.py` | Публичный интерфейс (единственная точка входа извне) |
| `tests/` | Переходы статуса и 002; шаги по виду, значение, 003, 006 и 009; порог и передача (одна заявка, без контактов, повтор), «Оставить»; похожие ±1 день ±20 % и «одна группа» вне доли отказов; сумма и ночи через границу месяца, подсказки; видимость по отметке, связанный запрос — карточка связи, флаг выключен — 001; клиенты, шифртекст «Что помнить» и реквизиты; роли сделки и 011; назначение, «Взять», журнал передач; замещение — даты, границы, лог от имени; «Проверено в PMS» и сброс; оплаты и 007; чужой отель — 001 и своя нумерация |

## Публичный API

- **Запросы:** `create_inquiry`, `get_inquiry`, `list_inquiries`, `update_inquiry`,
  `change_inquiry_status`, `get_link_card`; `derive_kind`, `next_step`, таблицы
  `STATUS_TRANSITIONS`, `STEPS_BY_KIND`, `MILESTONE_LABELS`, `KINDS_BY_DEPARTMENT`.
- **Ответственный:** `assign_inquiry_manager` (с запиской), `take_inquiry`, `list_unassigned`,
  `list_handovers`.
- **Замещение:** `set_substitution`, `end_substitution`, `list_substitutions`, `load_sales_actor`.
- **Отметки:** `mark_milestone`, `unmark_milestone`, `mark_availability_checked`.
- **Расчёт:** `set_inquiry_lines`, `inquiry_total`, `compute_total`, `suggest_rate`, `comp_rooms_hint`.
- **Группа и передача:** `transfer_to_booking`, `keep_in_sales`, `transfer_summary`,
  `find_similar_inquiries`, `link_same_group`, `mark_different_groups`, `list_same_group`,
  `same_group_losses`, `counts_as_loss`.
- **Оплаты:** `add_payment`, `mark_payment_paid`, `list_payments`.
- **Клиенты:** `create_client`, `update_client`, `get_client`, `list_clients`, `add_contact`,
  `update_contact`, `list_contacts`, `add_agreement`, `list_agreements`,
  `get_client_requisites`, `set_client_requisites`, `verify_client_requisites`.

Каждая функция принимает `SalesActor` и работает в `tenant_context`. Кабинет строит его через
`load_sales_actor(staff)` — с действующими замещениями; `SalesActor.from_staff(staff)` — без них.
Коды: **001** (404) — нет, чужое, не видно по отметке или раздел выключен; **002** (409) —
недопустимый переход или состояние уже изменилось; **003** (409) — цена группы не утверждена;
**006** (403) — видит, но полномочия на действие нет; **007** (422) — срок в прошлом; **008**
(409) — настройка отдела не задана или ключ не из списка отеля; **009** (409) — предложение группе
без текущей отметки «Проверено в PMS»; **011** (422) — клиент роли сделки не найден в отеле.
Ошибка ввода — `ERR-PLATFORM-002` (422).

## Права

Отметка `TenantMembership.sales_access` (`platform/sales_access.py`; пишет
`platform/staff_sales_access.set_member_sales_access`, экран — #1513): по отделу `member` или
`head`, отдельно `viewer` и `accountant`, и поправки `+полномочие` / `-полномочие`
([spec 0108](../../../../docs/specs/0108-sales-access-retention.md) §3). Полномочия
(`SalesPermission`): `work`, `assign`, `approve_price`, `confirm_payment`, `transfer_accounting`,
`export_pd`, `finance`, `settings`. Сотрудник — `work`, `confirm_payment`, `transfer_accounting`;
руководитель — все; `viewer` — оба отдела на чтение и `finance`; `accountant` — оба отдела на
чтение, `confirm_payment`, `transfer_accounting`, `finance`. Поправка общая на человека; добавленное
полномочие действует только там, где у него есть уровень; `work` поправкой не меняется. Проверка —
`SalesActor.can(полномочие, отдел)`; кто видит, но не вправе, — 006.

Запрос другого отдела, связанный со своим, открывается **карточкой связи** (`get_link_card`):
номер, вид, статус, даты, число номеров и гостей, менеджер, отметки состояния брони или зала; полная карточка, сумма, оплаты и правка — 001.
«Что помнить» клиента и записку передачи видят только те, у кого есть `work`.

**Ответственный** (spec 0098 §4): назначить или передать чужой запрос — `assign`; со `work` —
взять ничей себе и передать свой. Передача пишет строку `sales_handovers` с запиской (шифртекст).
**Замещение** (spec 0108 §4): задаёт менеджер отеля или руководитель отдела с `assign` на даты
не длиннее `substitution_max_days`; полномочия — не шире отсутствующего, и при чтении они
пересекаются с его текущей отметкой. Действие замещающего пишется в лог от имени отсутствующего
(`on_behalf_of_user_id`). Уровень `StaffRole` и службы прав в разделе не дают, кроме права
менеджера отеля задавать замещение.

## Настройки

`TenantConfig.sales_enabled` и `TenantConfig.sales` (`platform/sales_config.py`, умолчания —
spec 0098 §10): `group_min_rooms` (10), `group_manager_ids`, `booking_category_key`, рабочее время,
норма первого ответа, сроки группы, `comp_rooms_per`, `group_uses_agreement_rate`,
`group_price_needs_approval`, `lost_reasons`, `client_segments`, `client_sources`,
`client_retention_days`, `substitution_max_days` (45). Повторный онбординг их переносит
(`tools/onboard_tenant.build_config`, класс #177).

## Таблицы

`sales_clients`, `sales_contacts`, `sales_agreements`, `sales_inquiries`, `sales_inquiry_lines`,
`sales_milestones`, `sales_payments` (миграция 0106); `sales_client_requisites`,
`sales_handovers`, `sales_availability_checks`, `sales_substitutions` (0113) — тенантные, RLS по
канону 0002; строки ПД — [PII_REGISTRY.md](../../../../docs/PII_REGISTRY.md). Срок клиентов
(`client_retention_days`) джобой пока не применяется — запись
[later](../../../../docs/later/2026-12-16-pr1512-sales-retention.md); срок замещений не назван —
[later](../../../../docs/later/2026-12-17-pr1624-sales-substitution-retention.md).

**«Проверено в PMS»** (spec 0098 §5) — строка `sales_availability_checks` с отпечатком строк расчёта
(тип, число номеров, даты; без них — дат и числа номеров шапки). Правка дат, числа номеров или
строк снимает отметку (`cleared_at`), карточка показывает «нужно проверить снова».

## Зависимости

`platform` (конфиг, отметка доступа, шифрование полей), `shared` (БД, события, метрики, логи);
`requests.api` — заявка при передаче в бронирование, как у `showroom`. Модуль не знает `ai/`,
`channels/` и `integrations/`.

## Наблюдаемость

Метрика `sales_inquiries_total{tenant_id, department, source}`. Логи `sales.*` — id, номер, отдел,
вид, статус, ключ отметки, `actor_user_id`, у действия по замещению — `on_behalf_of_user_id`;
без имён, сути запроса, контактов, реквизитов, записки передачи и сумм. Новые в Н-1:
`sales.inquiry_manager_assigned`, `sales.substitution_set` / `_ended`,
`sales.availability_checked` / `_check_cleared`, `sales.client_requisites_set` / `_verified`.

## Типовые сценарии изменения

- **Новый шаг вида** — ключ и надпись в `steps.py`, место в `STEPS_BY_KIND`; старые запросы его
  просто не отметили. Удалённый ключ из базы не читается (пропускается при чтении).
- **Новый статус** — `InquiryStatus`, строка в `STATUS_TRANSITIONS`, миграция значений не нужна
  (`native_enum=False`), но тест таблицы переходов обновить.
- **Новое правило отдела** — поле `SalesConfig` с умолчанием и перенос в `build_config`.
