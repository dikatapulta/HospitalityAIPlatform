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
| `client_models.py` | `SalesClient`, `SalesContact`, `SalesAgreement` (миграция 0106) — тенантные, RLS-канон; `ClientKind` (`company`, `agency`, `private`). «Что помнить» — шифртекст |
| `models.py` | `SalesInquiry`, `SalesInquiryLine`, `SalesMilestone`, `SalesPayment` (миграция 0106); `InquiryKind`, `InquirySource`, `InquiryStatus`, `PaymentKind`. Номер — UNIQUE в отеле, причина отказа — ровно у `lost` (CHECK) |
| `steps.py` | Правила без базы: таблица переходов статуса, шаги по виду (`STEPS_BY_KIND`), надписи, обязательное значение, шаг только руководителя, виды отдела, `next_step` |
| `schemas.py` | `SalesActor` (личность + отметка), `InquiryCreate`/`Update`/`Read`, `StatusChange`, `MilestoneMark`/`Read`, строки и итог расчёта, вехи оплаты |
| `client_schemas.py` | Клиент, контакт, условия договора с тарифами по типам номеров |
| `access.py` | Коды ERR-SALES-*, конфиг отеля с проверкой флага и отметки, `load_inquiry` — видимость и право правки |
| `service.py` | Запись запроса (номер «П-{n}» с повтором при гонке, вид по порогу, менеджер по группам, связь с запросом другого отдела, событие, метрика), карточка, список |
| `lifecycle.py` | Правка шапки (вид следует за числом номеров до первой отметки), менеджер, смена статуса |
| `milestones.py` | Поставить и снять отметку; «Цена утверждена» — только руководитель (006); предложение группе без неё — 003 |
| `calculation.py` | Строки расчёта (замена целиком), сумма и разбивка ночей по месяцам, подсказки тарифа из договора и бесплатных номеров |
| `grouping.py` | «Передать в отдел бронирования» (заявка `requests` с id `uuid5` от запроса), «Оставить в отделе продаж», похожие запросы, «Это одна группа» / «Разные группы», доля отказов |
| `payments.py` | Вехи оплаты: срок не в прошлом (007), отметка «оплачено» с основанием — один раз |
| `clients.py` | Клиенты (сегмент и источник — из списков отеля, иначе 008), контакты, условия договора |
| `events.py` | `SalesInquiryCreated`, `SalesInquiryStatusChanged`, `SalesMilestoneMarked` — без имён, сути и сумм |
| `api.py` | Публичный интерфейс (единственная точка входа извне) |
| `tests/` | Переходы статуса и 002; шаги по виду, значение, 003 и 006; порог и передача (одна заявка, без контактов, повтор), «Оставить»; похожие ±1 день ±20 % и «одна группа» вне доли отказов; сумма и ночи через границу месяца, подсказки; видимость по отметке, связанный запрос на чтение, флаг выключен — 001; клиенты и шифртекст «Что помнить»; оплаты и 007; чужой отель — 001 и своя нумерация |

## Публичный API

- **Запросы:** `create_inquiry`, `get_inquiry`, `list_inquiries`, `update_inquiry`,
  `assign_inquiry_manager`, `change_inquiry_status`; `derive_kind`, `next_step`, таблицы
  `STATUS_TRANSITIONS`, `STEPS_BY_KIND`, `MILESTONE_LABELS`, `KINDS_BY_DEPARTMENT`.
- **Отметки:** `mark_milestone`, `unmark_milestone`.
- **Расчёт:** `set_inquiry_lines`, `inquiry_total`, `compute_total`, `suggest_rate`, `comp_rooms_hint`.
- **Группа и передача:** `transfer_to_booking`, `keep_in_sales`, `transfer_summary`,
  `find_similar_inquiries`, `link_same_group`, `mark_different_groups`, `list_same_group`,
  `same_group_losses`, `counts_as_loss`.
- **Оплаты:** `add_payment`, `mark_payment_paid`, `list_payments`.
- **Клиенты:** `create_client`, `update_client`, `get_client`, `list_clients`, `add_contact`,
  `update_contact`, `list_contacts`, `add_agreement`, `list_agreements`.

Каждая функция принимает `SalesActor` (`SalesActor.from_staff(staff)` в кабинете) и работает в
`tenant_context`. Коды: **001** (404) — нет, чужое, не видно по отметке или раздел выключен;
**002** (409) — недопустимый переход; **003** (409) — цена группы не утверждена; **006** (403) —
видит, но отметка не даёт действия; **007** (422) — срок в прошлом; **008** (409) — настройка
отдела не задана или ключ не из списка отеля. Ошибка ввода — `ERR-PLATFORM-002` (422).

## Права

Отметка `TenantMembership.sales_access` (`platform/sales_access.py`; пишет
`platform/staff_sales_access.set_member_sales_access`, экран — #1513): по отделу `member` или
`head`, отдельно `viewer`. Сотрудник ведёт все запросы своего отдела и общих клиентов; руководитель
ещё ставит «Цена утверждена»; `viewer` видит оба отдела и ничего не меняет. Чужой отдел видит только
связанный запрос, на чтение; создать запрос другому отделу можно из своей карточки (spec 0099 §4).
Уровень `StaffRole` и службы прав в разделе не дают.

## Настройки

`TenantConfig.sales_enabled` и `TenantConfig.sales` (`platform/sales_config.py`, умолчания —
spec 0098 §10): `group_min_rooms` (10), `group_manager_ids`, `booking_category_key`, рабочее время,
норма первого ответа, сроки группы, `comp_rooms_per`, `group_uses_agreement_rate`,
`group_price_needs_approval`, `lost_reasons`, `client_segments`, `client_sources`,
`client_retention_days`. Повторный онбординг их переносит (`tools/onboard_tenant.build_config`,
класс #177).

## Таблицы

`sales_clients`, `sales_contacts`, `sales_agreements`, `sales_inquiries`, `sales_inquiry_lines`,
`sales_milestones`, `sales_payments` (миграция 0106) — тенантные, RLS по канону 0002; строки ПД —
[PII_REGISTRY.md](../../../../docs/PII_REGISTRY.md). Срок клиентов (`client_retention_days`) джобой
пока не применяется — запись [later](../../../../docs/later/2026-12-16-pr1512-sales-retention.md).

## Зависимости

`platform` (конфиг, отметка доступа, шифрование полей), `shared` (БД, события, метрики, логи);
`requests.api` — заявка при передаче в бронирование, как у `showroom`. Модуль не знает `ai/`,
`channels/` и `integrations/`.

## Наблюдаемость

Метрика `sales_inquiries_total{tenant_id, department, source}`. Логи `sales.*` — id, номер, отдел,
вид, статус, ключ отметки, `actor_user_id`; без имён, сути запроса, контактов и сумм.

## Типовые сценарии изменения

- **Новый шаг вида** — ключ и надпись в `steps.py`, место в `STEPS_BY_KIND`; старые запросы его
  просто не отметили. Удалённый ключ из базы не читается (пропускается при чтении).
- **Новый статус** — `InquiryStatus`, строка в `STATUS_TRANSITIONS`, миграция значений не нужна
  (`native_enum=False`), но тест таблицы переходов обновить.
- **Новое правило отдела** — поле `SalesConfig` с умолчанием и перенос в `build_config`.
