"""Метрики Prometheus-формата (Task 0018, FOUNDATION §10.7).

Единственное место объявления метрик платформы и роутер ``GET /metrics``.
Prometheus-сервера в Phase 0 нет (без Grafana-стека): формат стандартный,
потребители сегодня — алертер (``tools/alerter.py``) и curl, завтра — любой
managed-scraper.

- RED по эндпоинтам: ``record_http_request()`` вызывает
  ``CorrelationIdMiddleware`` — тот же ``finally``, что пишет ``http_request``.
  Лейбл ``route`` — шаблон маршрута (``/api/v1/requests/{request_id}``), не
  сырой путь: сырой путь взрывает кардинальность (UUID, сканеры); немэтчнутые
  запросы собираются под ``unmatched``. Статус — класс ``2xx/4xx/5xx``:
  алертеру нужен класс, точный код есть в логах ``http_request``.
- LLM: ``record_llm_call()`` вызывается из ``ai/gateway/service._log_call`` —
  единой точки всех исходов. Лейбл ``tenant_id`` — требование §10.7
  («по тенантам»); тенант берётся из контекста, как в ``events.publish`` (P-4).
- Дневной расход и лимит LLM по тенантам (``llm_daily_spend_usd`` /
  ``llm_daily_budget_usd``, issue #103) — снимок текущих UTC-суток, тот самый,
  по которому gateway отказывает на ERR-AI-002. Считает его владелец данных
  (``ai/gateway``) и кладёт сюда через ``set_llm_daily_budget()``: kernel
  импортировать ``ai/`` не вправе (R-5), поэтому зовётся он реестром
  обновляторов ниже, а подключается композиционным корнем.
- Отказы модели по тенантам (``llm_provider_failure_streak`` /
  ``llm_budget_rejection_streak``, issue #374) — тем же путём и по той же
  причине: считает ``ai/gateway`` по журналу ``llm_call_log``, кладёт сюда
  ``set_llm_call_outcomes()``. Не по ``llm_calls_total``: тот — счётчик
  процесса, и вызовы модели из воркера в ``/metrics`` приложения не попадают.
  Те же две серии «Наставника» — отдельными метриками ``llm_mentor_failure_streak``
  / ``llm_mentor_budget_rejection_streak`` (issue #911, ADR-024 §7): гостевые
  алерты их не читают, у наставника свои — ERR-OPS-018/019. Отказы хода сотруднику
  по любой причине — счётчик процесса ``mentor_turn_failures_total`` (issue #1050):
  ход идёт в процессе приложения, и серия по журналу не видит ни исключения кода,
  ни незаданной модели, ни неразобранной оценки (ERR-OPS-021).
- Время первого ответа отдела продаж (``sales_first_reply_seconds``, spec 0098 §9, #1514) — в
  рабочих секундах отдела; зовёт ``modules/sales`` при первом ответе. Возраст последнего прохода
  сроков и задач продаж (``sales_task_pass_age_seconds``) считается в момент scrape от отметки
  ``mark_sales_task_pass()``: в процессе, где прохода не было (приложение), — 0.
- Возраст старейшего текста гостя по тенантам (``guest_text_oldest_age_seconds``,
  issue #410) — сторож обещания политики «тексты — 90 дней»; тем же путём:
  считает ретеншн (``channels/common/retention.py``), кладёт сюда
  ``set_guest_text_oldest_ages()``.
- Просрочка нестёртых анкет до заезда по тенантам (``prearrival_form_overdue_seconds``,
  spec 0104 §4, ERR-PREARRIVAL-013) — тем же путём: считает ``modules/prearrival``, кладёт
  сюда ``set_prearrival_form_overdue()``.
- Возраст последней синхронизации отметок табеля по тенантам (``time_clock_sync_age_seconds``,
  spec 0096 §8) — тем же путём: считает ``modules/timesheet``, кладёт сюда
  ``set_time_clock_sync_ages()``.
- Возраст последнего чтения ящика отдела продаж по тенантам и отделам
  (``sales_mailbox_sync_age_seconds``, issue #1516) — тем же путём: считает
  ``modules/sales``, кладёт сюда ``set_sales_mailbox_sync_ages()``; рядом счётчики
  ``sales_mailbox_sync_total`` и ``sales_mail_sent_total`` (ERR-SALES-050/051/005).
- Возраст последних отчётов Opera для «Продаж» по тенантам и видам
  (``sales_pms_report_age_seconds``, spec 0100 §2, #1522) — тем же путём: отчёт читает
  ``modules/sales`` через порт PMS, кладёт сюда ``set_sales_pms_report_ages()`` (ERR-SALES-080).
- Новости города (``sales_news_feeds_total``, ``sales_news_ratings_total``, spec 0100 §7,
  #1524) — счётчики воркера: чтения лент зовёт ``modules/sales``, оценки — ``ai/sales``.
- Письма клиентов, обезличенные перед моделью (``sales_letters_anonymized_total``, spec 0100
  §10, #1530) — зовёт ``ai/sales/letter.py`` в приложении.
- Невзятые дольше срока команды заявки по тенантам (``service_requests_forgotten``,
  issue #1050, ERR-OPS-025) — тем же путём: сроки служб — в конфиге тенанта,
  считает ``staff_portal/unclaimed_watch.py``, кладёт сюда ``set_forgotten_requests()``.
- Глубина outbox, число похороненных событий и возраст пульса воркера
  (issue #136) считаются в момент scrape запросом к БД через
  ``platform_session_scope`` (outbox — кросс-тенантная таблица, как в
  ``deliver_pending_events``; пульс — нетенантная). Недоступная БД не роняет
  ``/metrics`` (алертер обязан продолжать читать счётчики 5xx): gauge = NaN
  + WARNING. Всё, что читается из БД, обновляется не чаще раза в 15 с
  (``_refresh_from_database``, #487).

``/metrics`` без токена — явное решение (§11), симметрично ``/health/*``:
PII и секретов в метриках нет; токен для алертера — лишняя связность Phase 0.
Но отвечает он только изнутри docker-сети: запрос со следами прокси (туннель)
получает 404 (#1447, ``clientip.came_through_proxy``).
"""

from __future__ import annotations

import math
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal

from fastapi import APIRouter, Request
from fastapi.responses import Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from sqlalchemy import func, select
from starlette.exceptions import HTTPException as StarletteHTTPException

from hospitality.shared.clientip import came_through_proxy
from hospitality.shared.db import platform_session_scope
from hospitality.shared.events import OutboxEvent
from hospitality.shared.heartbeat import read_heartbeat_age_seconds
from hospitality.shared.logging import get_logger
from hospitality.shared.tenancy import current_tenant_id_or_none

logger = get_logger(module=__name__)

# Лейбл route для запросов, не совпавших ни с одним маршрутом (404 сканеров):
# след сканирования виден, кардинальность ограничена одной константой.
UNMATCHED_ROUTE = "unmatched"

http_requests_total = Counter(
    "http_requests_total",
    "HTTP-запросы по маршрутам (RED, FOUNDATION §10.7)",
    labelnames=("method", "route", "status"),
)
http_request_duration_seconds = Histogram(
    "http_request_duration_seconds",
    "Длительность HTTP-запросов по маршрутам (RED, FOUNDATION §10.7)",
    labelnames=("method", "route"),
)
llm_calls_total = Counter(
    "llm_calls_total",
    "Вызовы LLM через ai/gateway по исходам (FOUNDATION §10.7)",
    labelnames=("tenant_id", "model", "status"),
)
llm_tokens_total = Counter(
    "llm_tokens_total",
    "Токены LLM по направлению input/output (FOUNDATION §10.7)",
    labelnames=("tenant_id", "model", "direction"),
)
llm_cost_usd_total = Counter(
    "llm_cost_usd_total",
    "Стоимость вызовов LLM в USD (FOUNDATION §10.7)",
    labelnames=("tenant_id", "model"),
)
guest_rate_limited_total = Counter(
    "guest_rate_limited_total",
    "Отклонённые rate-limit'ом сообщения гостевого чата (issue #41, spec 0023)",
    labelnames=("tenant_id", "scope"),
)
guest_web_sessions_total = Counter(
    "guest_web_sessions_total",
    "Привязки веб-чата (spec 0027/0033): started | rejected — по коду; "
    "bind_started | bind_rejected — по QR-ссылке (доля путей — метрика §9); "
    "arrival_started | arrival_rejected — по ссылке заезда (spec 0101)",
    labelnames=("tenant_id", "outcome"),
)
guest_consent_total = Counter(
    "guest_consent_total",
    "Consent-gate гостевого канала (spec 0029): prompted | granted",
    labelnames=("tenant_id", "outcome"),
)
emergency_intercepted_total = Counter(
    "emergency_intercepted_total",
    "ЧП-перехваты сообщений гостя без LLM (spec 0034 §1, issue #294): fire | medical | "
    "security — по ним настраивается список маркеров, смещённый к ложным срабатываниям",
    labelnames=("tenant_id", "kind"),
)
guest_reply_language_checks_total = Counter(
    "guest_reply_language_checks_total",
    "Алфавит ответа гостю против алфавита гостя (#1043, spec 0035 §8.2): match | mismatch | "
    "failed; ru и kk — оба кириллица, не различаются",
    labelnames=("tenant_id", "result"),
)
guest_reply_language_rewrites_total = Counter(
    "guest_reply_language_rewrites_total",
    "Рубеж языка: реплика не алфавитом гостя ушла на перевод (spec 0089, #1250): rewritten | "
    "unchanged (модель вернула тот же текст — ложная тревога) | failed (гостю — исходная)",
    labelnames=("tenant_id", "result"),
)
confirmation_gate_waived_total = Counter(
    "confirmation_gate_waived_total",
    "Вызовы инструмента, исполненные без гейта P-9 как срочные (ADR-018, spec 0034 §5, "
    "issue #294): доля от всех заявок растёт — модель метит срочным всё подряд",
    labelnames=("tenant_id", "tool"),
)
telegram_replies_undelivered_total = Counter(
    "telegram_replies_undelivered_total",
    "Реплики в чат Telegram, не ушедшие с первой попытки (issue #209, #294): queued — "
    "встала в очередь дожима | queue_failed — не встала, потеряна (ERR-TELEGRAM-006). "
    "Исходы дожима — в процессе воркера, сюда не попадают: их след — ERR-TELEGRAM-006",
    labelnames=("tenant_id", "outcome"),
)
staff_logins_total = Counter(
    "staff_logins_total",
    "Попытки входа в кабинет персонала (spec 0033 §9): ok | rejected | rate_limited",
    labelnames=("outcome",),
)
operator_logins_total = Counter(
    "operator_logins_total",
    "Попытки входа в панель оператора платформы (spec 0097 §2): ok | bad_code — пароль "
    "верный, код из приложения нет | rejected; линия алертера ERR-OPS-027",
    labelnames=("outcome",),
)
hash_busy_total = Counter(
    "hash_busy_total",
    "Отказы «занято»: дорогой хэш не дождался места (shared/hash_slots.py, #1765): argon2 | bcrypt",
    labelnames=("kind",),
)
staff_checkins_total = Counter(
    "staff_checkins_total",
    "Заселения со страницы кабинета (spec 0033 §9)",
    labelnames=("tenant_id",),
)
staff_manual_requests_total = Counter(
    "staff_manual_requests_total",
    "Заявки, принятые персоналом вручную через форму кабинета (spec 0035 §12)",
    labelnames=("tenant_id",),
)
escalation_requests_total = Counter(
    "escalation_requests_total",
    "Заявки из эскалаций (spec 0039 §8): created | deduplicated | disabled — служба "
    "эскалаций не задана | failed — задана, но заявка не завелась (причина — "
    "`escalation_request_skipped` в логе)",
    labelnames=("tenant_id", "outcome"),
)
escalations_unaddressed_total = Counter(
    "escalations_unaddressed_total",
    "Эскалации без адресата (issue #1050, ERR-OPS-024): ни карточки в кабинете, ни "
    "Telegram-чата персонала — гостю ответили «позвоните на ресепшен», отель о нём не "
    "знает; reason — причина эскалации (emergency — ЧП)",
    labelnames=("tenant_id", "reason"),
)
mentor_turn_failures_total = Counter(
    "mentor_turn_failures_total",
    "Отказы хода ИИ сотруднику в кабинете (issue #1050, ERR-OPS-021): «Наставник» и "
    "«Предложить идею» по `flow`; reason — exception | model_unset | provider | "
    "codex_missing | ungraded — оценка ответа не разобрана",
    labelnames=("tenant_id", "flow", "reason"),
)
daily_summary_sent_total = Counter(
    "daily_summary_sent_total",
    "Отправки утренней сводки дня (spec 0035 §12): sent | failed. Сводка отеля и "
    "копия в платформенный алерт-чат считаются раздельно — за утро успешного "
    "прогона счётчик растёт на две; кому именно не ушло, видно по `recipient` в логе",
    labelnames=("outcome",),
)
usage_quiet_alerts_total = Counter(
    "usage_quiet_alerts_total",
    "Сигнал «тихий день» основателю (spec 0035 §8.1, ERR-OPS-022): экзамен назначен, а к "
    "полудню отеля никого; outcome — sent | failed (проверка или отправка упала)",
    labelnames=("outcome",),
)
stays_auto_checked_out_total = Counter(
    "stays_auto_checked_out_total",
    "Проживания, закрытые автовыездом по сроку (spec 0043 §3): забытые выезды",
    labelnames=("tenant_id",),
)
pms_sync_actions_total = Counter(
    "pms_sync_actions_total",
    "Шаги сверки проживаний со снимком Opera (spec 0058 §2.6): check_in | link | move | "
    "extend | check_out",
    labelnames=("tenant_id", "action"),
)
pms_snapshot_age_seconds = Gauge(
    "pms_snapshot_age_seconds",
    "Секунд с последнего принятого снимка Opera у тенанта со сверкой (spec 0058 §2.6); "
    "тенанта без снимков в выдаче нет",
    labelnames=("tenant_id",),
)
pms_arrivals_snapshot_age_seconds = Gauge(
    "pms_arrivals_snapshot_age_seconds",
    "Секунд с последнего принятого отчёта заездов Opera у отеля с Opera (spec 0101 §7); "
    "отеля без отчётов в выдаче нет",
    labelnames=("tenant_id",),
)
prearrival_invites_total = Counter(
    "prearrival_invites_total",
    "Приглашения к заезду (spec 0101 §7): created — новая бронь отчёта заездов | expired — "
    "погасло (бронь пропала из двух отчётов или Stay не появился к концу дня arrival + 1)",
    labelnames=("result",),
)
prearrival_bindings_total = Counter(
    "prearrival_bindings_total",
    "Входы по ссылке заезда со дня заезда (spec 0101 §7): ok | wrong_room | locked — ссылка "
    "заперта или комната под лимитом | not_in_house — проживания брони нет | expired | "
    "refused — код проживания перевыпущен",
    labelnames=("result",),
)
prearrival_letters_total = Counter(
    "prearrival_letters_total",
    "Письма до заезда (spec 0101 §6): sent | failed — сервер отказал, будет повтор | unknown — "
    "могло уйти, повтора нет | dry_run — ушло бы | не пишем, один раз на бронь: no_address | "
    "opted_out | shared_address — адрес на трёх и более бронях",
    labelnames=("result",),
)
prearrival_optouts_total = Counter(
    "prearrival_optouts_total",
    "Отказы от писем до заезда со страницы и одношаговой отпиской (spec 0101 §6)",
)
prearrival_matched_ratio = Gauge(
    "prearrival_matched_ratio",
    "Доля броней вчерашнего заезда, чьё проживание сверка увидела в день заезда (spec 0101 "
    "§7, порог включения листков — 95 % за неделю); отеля без броней вчера в выдаче нет",
    labelnames=("tenant_id",),
)
prearrival_forms_total = Counter(
    "prearrival_forms_total",
    "Анкеты до заезда (spec 0104 §6): submitted — гость отправил (повтор — ещё раз) | "
    "transferred — внесена в Opera | discarded — не совпала с документом | expired — ответы "
    "стёрты по сроку",
    labelnames=("result",),
)
prearrival_form_overdue_seconds = Gauge(
    "prearrival_form_overdue_seconds",
    "Насколько самая старая нестёртая анкета до заезда пережила свой срок, секунд (spec 0104 "
    "§4, §6); 0 — просроченных нет. Больше суток — алерт ERR-PREARRIVAL-013",
    labelnames=("tenant_id",),
)
pms_report_uploads_total = Counter(
    "pms_report_uploads_total",
    "Файлы выгрузки Opera на маршруте загрузки (spec 0058 §2.4): accepted | duplicate — "
    "тот же файл в пределах минуты | rejected — не по контракту (ERR-PMS-001) | "
    "unauthorized | too_large | rate_limited | disabled — приём у отеля не включён",
    labelnames=("outcome",),
)
time_clock_sync_total = Counter(
    "time_clock_sync_total",
    "Синхронизации отметок табеля с источником у отеля (spec 0096 §8): ok | failed — источник "
    "или база не ответили (ERR-CLOCK-001)",
    labelnames=("outcome",),
)
time_clock_sync_age_seconds = Gauge(
    "time_clock_sync_age_seconds",
    "Секунд с последней удачной синхронизации отметок у отеля с табелем (spec 0096 §8); "
    "отеля без синхронизаций в выдаче нет",
    labelnames=("tenant_id",),
)
timesheet_punches_ingested_total = Counter(
    "timesheet_punches_ingested_total",
    "Новые отметки табеля, записанные в базу (spec 0096 §8); повторы не считаются. source — "
    "sync (синхронизация) | file (файл, загруженный ведущим)",
    labelnames=("source",),
)
pms_availability_uploads_total = Counter(
    "pms_availability_uploads_total",
    "Файлы свободных номеров Opera на маршруте загрузки (spec 0059 §2.1): исходы — "
    "те же, что у pms_report_uploads_total; счётчик частоты у файла свой",
    labelnames=("outcome",),
)
pms_arrivals_uploads_total = Counter(
    "pms_arrivals_uploads_total",
    "Отчёты заездов Opera на маршруте загрузки (spec 0101 §3): исходы — те же, что у "
    "pms_report_uploads_total; счётчик частоты у файла свой",
    labelnames=("outcome",),
)
file_operations_total = Counter(
    "file_operations_total",
    "Операции с файлами (spec 0047 §7, §8 правило 1): store | read | delete | copy | print × "
    "ok | rejected — файл не прошёл проверку (причина — `reason`, `infected` — антивирус, "
    "spec 0075) | error — сбой хранилища, ключа или антивируса (ERR-FILES-005/006/008)",
    labelnames=("operation", "outcome", "reason"),
)
act_requests_total = Counter(
    "act_requests_total",
    "Запросы реквизитов для АВР от гостя (spec 0049 §5): created | duplicate — повтор "
    "отправки тем же ключом | rejected — файл не принят узлом (ERR-FILES-001…003, 005…008)",
    labelnames=("tenant_id", "outcome"),
)
act_requisites_exports_total = Counter(
    "act_requisites_exports_total",
    "Выгрузки реквизитов для 1С со страницы «Документы для АВР» (spec 0052): exported | "
    "empty — строк «Проверено» за период нет | too_many — больше потолка, «сузьте даты»",
    labelnames=("tenant_id", "outcome"),
)
work_completion_acts_total = Counter(
    "work_completion_acts_total",
    "Черновики АВР по кнопке бухгалтера (spec 0086 Р-8): created — сформирован | "
    "rendered — файл собран для скачивания",
    labelnames=("tenant_id", "event"),
)
room_service_orders_total = Counter(
    "room_service_orders_total",
    "Заказы в номер с формы гостя (spec 0038 §6 п. 5): created | duplicate — повтор "
    "«Оформить» тем же ключом | not_accepting — каталог не принимает (ERR-ROOMSERVICE-003) | "
    "unavailable — товар закончился или скрыт (004) | total_changed — итог разошёлся (005) | "
    "limited — лимит заказов проживания (006) | cancelled_by_guest | шаги кабинета (PR 6): "
    "paid — «Оплачено», cancelled_by_staff — отмена с причиной",
    labelnames=("tenant_id", "catalog", "outcome"),
)
guest_photos_total = Counter(
    "guest_photos_total",
    "Фото гостя к заявке из веб-чата (spec 0081 §10): attached — приложено к открытой заявке | "
    "pending — ждёт текста гостя | awaiting_confirmation — ждёт его «да» на заявку | "
    "request_full — у заявки уже 5 фото",
    labelnames=("tenant_id", "outcome"),
)
table_bookings_total = Counter(
    "table_bookings_total",
    "Бронь столика с формы гостя (spec 0064 §4): requested — запрос ушёл в службу "
    "ресторана | confirmed, other_time, no_seats — ответ ресторана | cancelled_by_guest — "
    "гость отменил запрос или бронь | answer_withdrawn — ответ снят возвратом в работу (#998)",
    labelnames=("tenant_id", "outcome"),
)
showroom_requests_total = Counter(
    "showroom_requests_total",
    "Запросы посетителей 3D-витрины (spec 0069 §4): kind — group (в службу продаж) | "
    "booking (в службу бронирования)",
    labelnames=("tenant_id", "kind"),
)
sales_inquiries_total = Counter(
    "sales_inquiries_total",
    "Запросы отдела продаж (spec 0098 §9): department — rooms | events; source — mail | "
    "whatsapp | phone | booking_site | site | linkedin | news | other",
    labelnames=("tenant_id", "department", "source"),
)
sales_quote_transitions_total = Counter(
    "sales_quote_transitions_total",
    "Переходы версий коммерческого предложения (spec 0106 §4): status — draft | pending | "
    "approved | sent | accepted | declined | expired | replaced",
    labelnames=("tenant_id", "status"),
)
shift_handover_total = Counter(
    "shift_handover_total",
    "Передачи смены ресепшена (spec 0103 §9): frozen — редакция зафиксирована | "
    "signed_on_paper — закрыта «Подписано на бумаге» | passed_on_paper — смена отмечена "
    "«Передана на бумаге» | corrected_after_close — открыто исправление закрытой | "
    "pulled_from_pms — суммы Opera подтянуты отчётом оплат (§7) | signed_out, signed_in — "
    "подпись сдающего, принимающего | signed_in_program — закрыта подписями (#1564)",
    labelnames=("tenant_id", "outcome"),
)
budget_purchases_settled_total = Counter(
    "budget_purchases_settled_total",
    "Закупки, разошедшиеся со своей запиской и доведённые сверкой воркера (spec 0093 §4): "
    "approved | not_approved | memo_deleted; в норме — ноль",
    labelnames=("tenant_id", "outcome"),
)
shift_handover_unexplained_total = Counter(
    "shift_handover_unexplained_total",
    "Зафиксированные редакции передачи смены с остатком: проверка по карте или по наличным "
    "бланка «Не сходится» не ноль (spec 0103 §4)",
    labelnames=("tenant_id",),
)
shift_tails_open = Gauge(
    "shift_tails_open",
    "Открытые хвосты передачи смены отеля (spec 0103 §5, §9) — после каждого шага, меняющего "
    "их число; отеля без хвостов в выдаче нет",
    labelnames=("tenant_id",),
)
shift_tails_departed_open_total = Counter(
    "shift_tails_departed_open_total",
    "Хвосты, чей гость выехал, а хвост не закрыт (spec 0103 §5, «Выезд»): отметка подписчика "
    "выезда у отеля с чтением Opera",
    labelnames=("tenant_id",),
)
sales_first_reply_seconds = Histogram(
    "sales_first_reply_seconds",
    "Время первого ответа на запрос отдела продаж в рабочих секундах отдела (spec 0098 §8–§9): "
    "department — rooms | events",
    labelnames=("tenant_id", "department"),
    buckets=(900, 1800, 3600, 7200, 14400, 28800, 57600, 115200, 288000),
)
sales_task_pass_age_seconds = Gauge(
    "sales_task_pass_age_seconds",
    "Секунд с конца последнего прохода сроков и задач продаж (spec 0098 §8); 0 — в процессе "
    "прохода не было",
)
sales_mailbox_sync_total = Counter(
    "sales_mailbox_sync_total",
    "Чтения общего ящика отдела продаж (spec 0098 §9, spec 0100 §3): ok | failed — ящик или "
    "база не ответили (ERR-SALES-050)",
    labelnames=("outcome",),
)
sales_mailbox_sync_age_seconds = Gauge(
    "sales_mailbox_sync_age_seconds",
    "Секунд с последнего удачного чтения ящика отдела продаж (spec 0100 §3); ящика, который "
    "ещё не читали, в выдаче нет",
    labelnames=("tenant_id", "department"),
)
sales_mail_sent_total = Counter(
    "sales_mail_sent_total",
    "Отправки писем отдела продаж воркером (spec 0100 §3): sent | failed — сервер отказал | "
    "unknown — связь оборвалась, письма в «Отправленных» не нашли (ERR-SALES-005)",
    labelnames=("outcome",),
)
sales_pms_report_age_seconds = Gauge(
    "sales_pms_report_age_seconds",
    "Секунд с последнего принятого отчёта Opera для «Продаж» (spec 0100 §2): report — "
    "availability_by_type | blocks | production; отчёта, который ещё не приходил, в выдаче нет",
    labelnames=("tenant_id", "report"),
)
pms_sales_report_uploads_total = Counter(
    "pms_sales_report_uploads_total",
    "Отчёты Opera для «Продаж» на маршруте загрузки (spec 0100 §2): report — "
    "availability_by_type | blocks | production; исходы — те же, что у "
    "pms_report_uploads_total, disabled — ещё и раздел «Продажи» у отеля выключен",
    labelnames=("report", "outcome"),
)
sales_market_reports_total = Counter(
    "sales_market_reports_total",
    "Загрузки отчёта о рынке руководителем отдела продаж (spec 0100 §8): stored | "
    "unreadable — файл не разобран (ERR-SALES-060)",
    labelnames=("outcome",),
)
sales_news_feeds_total = Counter(
    "sales_news_feeds_total",
    "Чтения лент новостей города (spec 0100 §7): read | failed (ERR-SALES-100)",
    labelnames=("outcome",),
)
sales_letters_anonymized_total = Counter(
    "sales_letters_anonymized_total",
    "Письма клиентов перед моделью (spec 0100 §10): done — обезличено | failed — обезличиватель "
    "не ответил, модели ничего не ушло (ERR-ANONYMIZER-001)",
    labelnames=("outcome",),
)
sales_news_ratings_total = Counter(
    "sales_news_ratings_total",
    "Попытки оценить новость моделью (spec 0100 §7): useful | not_useful | unusable — ответ не "
    "по форме | budget — дневной бюджет исчерпан | failed — модель не ответила (ERR-SALES-101)",
    labelnames=("outcome",),
)
sales_payment_links_total = Counter(
    "sales_payment_links_total",
    "Ссылки на оплату вех «Продаж» (spec 0100 §6): issued — выпущена | refused — провайдер не "
    "выдал | revoked — отозвана | revoke_failed — отозвать не вышло | paid — оплата пришла "
    "поступлением | refunded — деньги вернул провайдер | refund_failed — провайдер не вернул",
    labelnames=("tenant_id", "outcome"),
)
sales_accounting_files_total = Counter(
    "sales_accounting_files_total",
    "Листы «Продаж» для 1С (spec 0100 §5): kind — invoice «Данные счёта» | sale_lines «Строки "
    "для акта»; outcome — exported | refused (ERR-SALES-090, 091)",
    labelnames=("kind", "outcome"),
)
sales_rooming_files_total = Counter(
    "sales_rooming_files_total",
    "Файлы списка гостей группы для импорта в PMS (spec 0100 §2): outcome — exported | "
    "refused (ERR-SALES-081)",
    labelnames=("outcome",),
)
staff_push_sends_total = Counter(
    "staff_push_sends_total",
    "Отправки веб-пуша на телефоны персонала (spec 0050 §9): delivered | gone — подписки "
    "больше нет | rejected — служба пуша отвергла (ERR-PUSH-002) | failed — служба пуша "
    "недоступна (ERR-PUSH-003)",
    labelnames=("outcome",),
)
staff_catalog_edits_total = Counter(
    "staff_catalog_edits_total",
    "Правки каталогов room service на панели «Товары и меню» (spec 0038 §6 PR 4): "
    "section_created | section_renamed | section_moved | item_created | item_updated | "
    "item_availability_set | item_hidden_set | item_moved | accepting_set",
    labelnames=("tenant_id", "action"),
)
showroom_navigations_total = Counter(
    "showroom_navigations_total",
    "Ходы помощника 3D-витрины (spec 0069 §2.3): rules — команда без модели | model — "
    "через шлюз | fallback — модель выключена, бюджет исчерпан или шлюз отказал",
    labelnames=("tenant_id", "source"),
)
staff_help_questions_total = Counter(
    "staff_help_questions_total",
    "Вопросы «Помощнику» кабинета персонала (spec 0094 §3): answered — ответ по справке | "
    "unanswered — в справке нет, вопрос записан в «Без ответа» | error — шлюз отказал или "
    "ответ модели не прошёл схему",
    labelnames=("tenant_id", "outcome"),
)
review_reply_drafts_total = Counter(
    "review_reply_drafts_total",
    "Черновики ответов на отзывы площадок (spec 0111 §4): platform — площадка; outcome — ok | "
    "error — шлюз отказал, ответ пустой или длиннее предела площадки",
    labelnames=("tenant_id", "platform", "outcome"),
)
staff_problem_reports_total = Counter(
    "staff_problem_reports_total",
    "Сообщения сотрудников «Сообщить о проблеме» в кабинете (spec 0097): записанные строки",
    labelnames=("tenant_id",),
)
concierge_source_calls_total = Counter(
    "concierge_source_calls_total",
    "Запросы адаптеров консьержа к открытым источникам (spec 0084 §3): source — weather | "
    "exchange_rates; outcome — ok | not_modified — копия ещё верна (304) | error — нет ответа, "
    "отказ или ответ не по формату (ERR-CONCIERGE-001/002)",
    labelnames=("source", "outcome"),
)
speech_calls_total = Counter(
    "speech_calls_total",
    "Вызовы порта речи «Наставника» (ADR-035): operation — transcribe | synthesize; outcome — "
    "ok | rejected — звук не принят (ERR-SPEECH-003) | busy — сервис занят (ERR-SPEECH-002) | "
    "unavailable — нет ответа (ERR-SPEECH-001) | error — дефект адаптера",
    labelnames=("backend", "operation", "outcome"),
)
speech_call_duration_seconds = Histogram(
    "speech_call_duration_seconds",
    "Время ответа порта речи с любым исходом (ADR-035 п. 10): успевает ли сервис речи",
    labelnames=("backend", "operation"),
    buckets=(0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 20.0, 30.0, 60.0),
)
outbox_pending_events = Gauge(
    "outbox_pending_events",
    "События outbox в очереди на доставку (не доставлены и не похоронены); NaN — БД недоступна",
)
outbox_dead_letter_events = Gauge(
    "outbox_dead_letter_events",
    "События outbox, исчерпавшие повторы доставки (dead_lettered_at IS NOT NULL, "
    "issue #133); NaN — БД недоступна",
)
worker_heartbeat_age_seconds = Gauge(
    "worker_heartbeat_age_seconds",
    "Секунд с последнего пульса воркера событий (issue #136); NaN — БД недоступна "
    "или строки пульса нет",
)
llm_daily_spend_usd = Gauge(
    "llm_daily_spend_usd",
    "Расход LLM тенанта за текущие UTC-сутки в USD — то, что сравнивает с лимитом "
    "бюджет gateway (issue #103)",
    labelnames=("tenant_id",),
)
llm_daily_budget_usd = Gauge(
    "llm_daily_budget_usd",
    "Дневной лимит LLM тенанта в USD, на котором вызовы начнут отвергаться "
    "(ERR-AI-002, issue #103)",
    labelnames=("tenant_id",),
)

guest_text_oldest_age_seconds = Gauge(
    "guest_text_oldest_age_seconds",
    "Возраст самого старого сообщения диалогов тенанта в секундах — то, что ретеншн "
    "обязан держать моложе MESSAGES_RETENTION_DAYS (ERR-OPS-017, issue #410); "
    "0 — сообщений нет",
    labelnames=("tenant_id",),
)
service_requests_forgotten = Gauge(
    "service_requests_forgotten",
    "Невзятые заявки тенанта дольше срока команды (issue #1050, ERR-OPS-025, spec 0018 "
    "§3 п. 8а): kind — urgent (срочная или эскалация) | regular",
    labelnames=("tenant_id", "kind"),
)
service_requests_forgotten_oldest_age_seconds = Gauge(
    "service_requests_forgotten_oldest_age_seconds",
    "Сколько ждёт самая старая из невзятых дольше срока команды заявок тенанта, секунды; "
    "0 — таких нет (ERR-OPS-025)",
    labelnames=("tenant_id",),
)

llm_provider_failure_streak = Gauge(
    "llm_provider_failure_streak",
    "Неуспешные вызовы провайдера LLM у тенанта с последнего успешного, по исходу "
    "error | timeout (ERR-OPS-009, issue #374); отказы по бюджету не входят",
    labelnames=("tenant_id", "status"),
)
llm_budget_rejection_streak = Gauge(
    "llm_budget_rejection_streak",
    "Вызовы LLM тенанта, отвергнутые дневным бюджетом подряд за текущие UTC-сутки: "
    "больше нуля — бот сейчас молчит (ERR-AI-002, алерт ERR-OPS-010, issue #374)",
    labelnames=("tenant_id",),
)
llm_mentor_failure_streak = Gauge(
    "llm_mentor_failure_streak",
    "Неуспешные вызовы провайдера у «Наставника» тенанта с последнего успешного — худшая "
    "из его моделей, по исходу error | timeout (ERR-OPS-018, issue #911)",
    labelnames=("tenant_id", "status"),
)
llm_mentor_budget_rejection_streak = Gauge(
    "llm_mentor_budget_rejection_streak",
    "Вызовы «Наставника» тенанта, отвергнутые его дневным потолком подряд за текущие "
    "UTC-сутки: больше нуля — сотрудники без ответа (ERR-OPS-019, issue #911)",
    labelnames=("tenant_id",),
)

router = APIRouter(tags=["metrics"])


@dataclass(frozen=True)
class LlmCallOutcomes:
    """Отказы модели одного тенанта на момент снимка (issue #374).

    ``provider_errors`` / ``provider_timeouts`` — неуспешные вызовы провайдера
    после последнего успешного; ``budget_rejections`` — отказы по бюджету подряд
    за текущие UTC-сутки. Ноль во всех трёх — модель отвечает.
    """

    provider_errors: int
    provider_timeouts: int
    budget_rejections: int


# Функции, которые `/metrics` зовёт перед выдачей, чтобы обновить свои метрики
# в момент scrape. Существуют потому, что расход тенанта живёт за границей слоя:
# `llm_call_log` принадлежит `ai/gateway`, а kernel импортировать его не вправе
# (R-5). Обратная зависимость вместо прямой: считает тот, кто владеет данными,
# а подключает композиционный корень (`app.py` — единственный, кому видны все
# слои). Ключ словаря — имя: `create_app()` в тестах зовётся многократно, и
# список копил бы один и тот же обновлятор.
ScrapeRefresher = Callable[[], Awaitable[None]]
_scrape_refreshers: dict[str, ScrapeRefresher] = {}


def register_scrape_refresher(name: str, refresher: ScrapeRefresher) -> None:
    """Подключить обновлятор метрик, вызываемый на scrape `/metrics` (не чаще раза в 15 с)."""
    _scrape_refreshers[name] = refresher


# Алертер опрашивает раз в 60 с: метрика из БД старше его опроса не бывает.
_SCRAPE_REFRESH_SECONDS = 15.0
_last_database_refresh: float | None = None


def record_http_request(
    *, method: str, route: str, status_code: int, duration_seconds: float
) -> None:
    """Учесть завершённый HTTP-запрос (зовёт CorrelationIdMiddleware)."""
    status_class = f"{status_code // 100}xx"
    http_requests_total.labels(method=method, route=route, status=status_class).inc()
    http_request_duration_seconds.labels(method=method, route=route).observe(duration_seconds)


def record_llm_call(
    *,
    model: str,
    status: str,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cost_usd: Decimal = Decimal(0),
) -> None:
    """Учесть вызов LLM любого исхода (зовёт ai/gateway/service._log_call).

    Тенант — из контекста (P-4, как ``events.publish``); вне контекста тенанта
    (недостижимо для боевого gateway) — лейбл ``none``, а не падение: метрики
    не имеют права ломать бизнес-путь.
    """
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    llm_calls_total.labels(tenant_id=tenant_label, model=model, status=status).inc()
    if input_tokens:
        llm_tokens_total.labels(tenant_id=tenant_label, model=model, direction="input").inc(
            input_tokens
        )
    if output_tokens:
        llm_tokens_total.labels(tenant_id=tenant_label, model=model, direction="output").inc(
            output_tokens
        )
    if cost_usd:
        llm_cost_usd_total.labels(tenant_id=tenant_label, model=model).inc(float(cost_usd))


def record_guest_rate_limited(scope: str) -> None:
    """Учесть отклонённое лимитом сообщение гостя (зовёт channels/…/guest.py).

    Тенант — из контекста (P-4, как ``record_llm_call``): канал ставит его до
    проверки лимита; ``none`` — оборонительный фолбэк, метрики не падают.
    """
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    guest_rate_limited_total.labels(tenant_id=tenant_label, scope=scope).inc()


def record_guest_web_session(outcome: str) -> None:
    """Учесть исход привязки веб-чата: started | rejected (код, spec 0027),
    bind_started | bind_rejected (QR-ссылка, spec 0033 §6), arrival_started |
    arrival_rejected (ссылка заезда, spec 0101 §4).

    Тенант — из контекста (P-4), как ``record_guest_rate_limited``.
    """
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    guest_web_sessions_total.labels(tenant_id=tenant_label, outcome=outcome).inc()


def record_guest_consent(outcome: str) -> None:
    """Учесть шаг consent-gate (spec 0029): prompted | granted.

    Пара «сколько экранов показали / сколько согласий получили» — она же
    метрика доли ботов-сканеров: они экран получают, кнопку не жмут.
    Тенант — из контекста (P-4), как ``record_guest_web_session``.
    """
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    guest_consent_total.labels(tenant_id=tenant_label, outcome=outcome).inc()


def record_emergency_intercepted(kind: str) -> None:
    """Учесть ЧП-перехват (зовёт channels/common/guest_turn, spec 0034 §1).

    Тенант — из контекста (P-4), как ``record_guest_rate_limited``.
    """
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    emergency_intercepted_total.labels(tenant_id=tenant_label, kind=kind).inc()


def record_guest_reply_language(result: str) -> None:
    """Учесть проверку алфавита ответа гостю (зовёт channels/common/reply_language, #1043).

    Тенант — из контекста (P-4), как ``record_emergency_intercepted``.
    """
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    guest_reply_language_checks_total.labels(tenant_id=tenant_label, result=result).inc()


def record_guest_reply_language_rewrite(result: str) -> None:
    """Учесть исход рубежа языка ответа (зовёт ai/reply_language_gate, spec 0089).

    Тенант — из контекста (P-4), как ``record_guest_reply_language``.
    """
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    guest_reply_language_rewrites_total.labels(tenant_id=tenant_label, result=result).inc()


def record_confirmation_gate_waived(tool: str) -> None:
    """Учесть исполнение без гейта P-9 (зовёт ai/confirmation_gate, ADR-018).

    Тенант — из контекста (P-4), как ``record_emergency_intercepted``.
    """
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    confirmation_gate_waived_total.labels(tenant_id=tenant_label, tool=tool).inc()


def record_telegram_reply_undelivered(outcome: str) -> None:
    """Учесть реплику, не ушедшую с первой попытки: queued | queue_failed (issue #209).

    Зовёт ``channels/telegram/redelivery.queue_undelivered_reply`` — в процессе
    приложения; дожим идёт в воркере, и его исходы этим счётчиком не считаются.
    Тенант — из контекста (P-4), как ``record_guest_consent``.
    """
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    telegram_replies_undelivered_total.labels(tenant_id=tenant_label, outcome=outcome).inc()


def record_hash_busy(kind: str) -> None:
    """Учесть отказ «занято» дорогого хэша (зовёт shared/hash_slots.py): без тенанта —
    место общее на процесс, отказ касается всех отелей разом."""
    hash_busy_total.labels(kind=kind).inc()


def record_staff_login(outcome: str) -> None:
    """Учесть попытку входа в кабинет (зовёт platform/staff_auth.login).

    Без лейбла тенанта: login — платформенная операция, тенант на этом шаге
    ещё неизвестен (сессия принадлежит User, ADR-008 §1). Метрика «персонал
    предпочитает кабинет» (spec 0033 §9) добирается счётчиками действий в
    PR D серии.
    """
    staff_logins_total.labels(outcome=outcome).inc()


def record_operator_login(outcome: str) -> None:
    """Учесть попытку входа оператора платформы (зовёт platform/operator_auth).

    Без лейбла тенанта: у входа оператора отеля нет. Уведомление основателю о входе
    оператора — линия алертера по этому счётчику (spec 0097 §2), а не outbox."""
    operator_logins_total.labels(outcome=outcome).inc()


def record_staff_checkin() -> None:
    """Учесть заселение из кабинета (зовёт staff_portal, spec 0033 §9).

    Тенант — из контекста (P-4), как ``record_guest_web_session``.
    """
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    staff_checkins_total.labels(tenant_id=tenant_label).inc()


def record_staff_manual_request() -> None:
    """Учесть заявку, принятую вручную через форму кабинета (spec 0035 §12).

    Прямое мерило доли ручного приёма (Ф-1), но не источник Exit-критерия:
    счётчик процесса обнуляется рестартом, доли считаются по колонке ``origin``
    в БД (§12). Тенант — из контекста (P-4), как ``record_staff_checkin``.
    """
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    staff_manual_requests_total.labels(tenant_id=tenant_label).inc()


def record_file_operation(operation: str, outcome: str, reason: str = "") -> None:
    """Учесть операцию с файлом (зовёт platform/files.py, spec 0047 §7).

    Без лейбла тенанта: сигнал этой метрики — «хранилище сломано» или «гости
    шлют не то», а не разбивка по отелям; тенант — в логе той же операции.
    """
    file_operations_total.labels(operation=operation, outcome=outcome, reason=reason).inc()


def record_act_request(outcome: str) -> None:
    """Учесть исход отправки запроса реквизитов (зовёт modules/documents, spec 0049 §5).

    Тенант — из контекста (P-4), как ``record_escalation_request``.
    """
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    act_requests_total.labels(tenant_id=tenant_label, outcome=outcome).inc()


def record_act_requisites_export(outcome: str) -> None:
    """Учесть выгрузку реквизитов для 1С (зовёт modules/documents, spec 0052).

    Тенант — из контекста (P-4), как ``record_act_request``.
    """
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    act_requisites_exports_total.labels(tenant_id=tenant_label, outcome=outcome).inc()


def record_work_completion_act(event: str) -> None:
    """Учесть событие черновика АВР (зовёт modules/documents, spec 0086 Р-8).

    Тенант — из контекста (P-4), как ``record_act_request``.
    """
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    work_completion_acts_total.labels(tenant_id=tenant_label, event=event).inc()


def record_room_service_order(catalog: str, outcome: str) -> None:
    """Учесть исход заказа в номер (зовёт modules/room_service, spec 0038 §6 п. 5–6).

    Тенант — из контекста (P-4), как ``record_act_request``.
    """
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    room_service_orders_total.labels(tenant_id=tenant_label, catalog=catalog, outcome=outcome).inc()


def record_guest_photo(outcome: str) -> None:
    """Учесть исход фото гостя (зовёт channels/common/guest_photo, spec 0081 §10).

    Тенант — из контекста (P-4), как ``record_room_service_order``.
    """
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    guest_photos_total.labels(tenant_id=tenant_label, outcome=outcome).inc()


def record_table_booking(outcome: str) -> None:
    """Учесть исход брони столика (зовёт modules/table_booking, spec 0064 §4).

    Тенант — из контекста (P-4), как ``record_room_service_order``.
    """
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    table_bookings_total.labels(tenant_id=tenant_label, outcome=outcome).inc()


def record_showroom_navigation(source: str) -> None:
    """Учесть ход помощника витрины (зовёт ai/showroom, spec 0069 §2.3).

    Тенант — из контекста (P-4), как ``record_table_booking``.
    """
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    showroom_navigations_total.labels(tenant_id=tenant_label, source=source).inc()


def record_staff_help_question(outcome: str) -> None:
    """Учесть вопрос «Помощнику» (зовёт ai/staff_help, spec 0094 §3).

    Тенант — из контекста (P-4), как ``record_showroom_navigation``.
    """
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    staff_help_questions_total.labels(tenant_id=tenant_label, outcome=outcome).inc()


def record_review_reply_draft(platform: str, outcome: str) -> None:
    """Учесть черновик ответа на отзыв (зовёт ai/review_reply, spec 0111 §4).

    Тенант — из контекста (P-4), как ``record_staff_help_question``.
    """
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    review_reply_drafts_total.labels(
        tenant_id=tenant_label, platform=platform, outcome=outcome
    ).inc()


def record_staff_problem_report() -> None:
    """Учесть сообщение «Сообщить о проблеме» (зовёт staff_portal/problem, spec 0097).

    Тенант — из контекста (P-4), как ``record_staff_help_question``.
    """
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    staff_problem_reports_total.labels(tenant_id=tenant_label).inc()


def record_showroom_request(kind: str) -> None:
    """Учесть запрос из 3D-витрины (зовёт modules/showroom, spec 0069 §4).

    Тенант — из контекста (P-4), как ``record_table_booking``.
    """
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    showroom_requests_total.labels(tenant_id=tenant_label, kind=kind).inc()


def record_sales_inquiry(department: str, source: str) -> None:
    """Учесть записанный запрос отдела продаж (зовёт modules/sales, spec 0098 §9).

    Тенант — из контекста (P-4), как ``record_showroom_request``.
    """
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    sales_inquiries_total.labels(tenant_id=tenant_label, department=department, source=source).inc()


def record_sales_quote_transition(status: str) -> None:
    """Учесть переход версии предложения в статус (зовёт modules/sales, spec 0106 §4)."""
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    sales_quote_transitions_total.labels(tenant_id=tenant_label, status=status).inc()


def record_sales_payment_link(outcome: str) -> None:
    """Учесть исход ссылки на оплату вехи (зовёт modules/sales, spec 0100 §6)."""
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    sales_payment_links_total.labels(tenant_id=tenant_label, outcome=outcome).inc()


def record_shift_handover(outcome: str) -> None:
    """Учесть шаг передачи смены (зовёт modules/shift_handover, spec 0103 §9)."""
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    shift_handover_total.labels(tenant_id=tenant_label, outcome=outcome).inc()


def record_shift_handover_unexplained() -> None:
    """Учесть зафиксированную редакцию с остатком в проверке (spec 0103 §4)."""
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    shift_handover_unexplained_total.labels(tenant_id=tenant_label).inc()


def record_budget_purchase_settled(outcome: str) -> None:
    """Учесть закупку, которую довела сверка воркера (зовёт staff_portal, spec 0093 §4)."""
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    budget_purchases_settled_total.labels(tenant_id=tenant_label, outcome=outcome).inc()


def set_shift_tails_open(count: int) -> None:
    """Число открытых хвостов отеля (зовёт modules/shift_handover, spec 0103 §9)."""
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    shift_tails_open.labels(tenant_id=tenant_label).set(count)


def record_shift_tails_departed_open(count: int = 1) -> None:
    """Учесть хвосты, оставшиеся открытыми при выезде гостя (spec 0103 §5)."""
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    shift_tails_departed_open_total.labels(tenant_id=tenant_label).inc(count)


def record_sales_first_reply(department: str, seconds: float) -> None:
    """Учесть первый ответ на запрос (зовёт modules/sales, spec 0098 §8): рабочие секунды."""
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    sales_first_reply_seconds.labels(tenant_id=tenant_label, department=department).observe(seconds)


def mark_sales_task_pass() -> None:
    """Проход сроков и задач продаж закончился (зовёт modules/sales в воркере): возраст
    считается в момент scrape, остановившийся проход растит его, а не замораживает."""
    finished = time.monotonic()
    sales_task_pass_age_seconds.set_function(lambda: time.monotonic() - finished)


def record_sales_mailbox_sync(outcome: str) -> None:
    """Учесть чтение одного ящика отдела продаж (spec 0100 §3): ok | failed.

    Без лейбла тенанта, как `record_time_clock_sync`: какой отель — в логе.
    """
    sales_mailbox_sync_total.labels(outcome=outcome).inc()


def record_sales_mail_sent(outcome: str) -> None:
    """Учесть исход отправки письма отдела продаж (spec 0100 §3): sent | failed | unknown."""
    sales_mail_sent_total.labels(outcome=outcome).inc()


def record_pms_sales_report_upload(report: str, outcome: str) -> None:
    """Учесть запрос на маршрут отчёта Opera для «Продаж» (spec 0100 §2); без тенанта."""
    pms_sales_report_uploads_total.labels(report=report, outcome=outcome).inc()


def set_sales_pms_report_ages(ages: Mapping[tuple[str, str], float]) -> None:
    """Заменить возраст отчётов Opera для «Продаж» целиком: (тенант, вид) → секунды.

    Отчёт читает `modules/sales` через порт PMS — kernel его не видит (R-5): зовётся
    обновлятором, подключённым композиционным корнем.
    """
    sales_pms_report_age_seconds.clear()
    for (tenant_label, report), age in ages.items():
        sales_pms_report_age_seconds.labels(tenant_id=tenant_label, report=report).set(age)


def record_sales_market_report(outcome: str) -> None:
    """Учесть загрузку отчёта о рынке (spec 0100 §8): stored | unreadable."""
    sales_market_reports_total.labels(outcome=outcome).inc()


def record_sales_letter_anonymized(outcome: str) -> None:
    """Учесть обезличивание письма клиента (spec 0100 §10): done | failed."""
    sales_letters_anonymized_total.labels(outcome=outcome).inc()


def record_sales_news_feed(outcome: str) -> None:
    """Учесть чтение ленты новостей (spec 0100 §7): read | failed."""
    sales_news_feeds_total.labels(outcome=outcome).inc()


def record_sales_news_rating(outcome: str) -> None:
    """Учесть попытку оценить новость (spec 0100 §7): useful | not_useful | unusable |
    budget | failed."""
    sales_news_ratings_total.labels(outcome=outcome).inc()


def record_sales_accounting_file(kind: str, outcome: str) -> None:
    """Учесть лист для 1С (spec 0100 §5): invoice | sale_lines; exported | refused."""
    sales_accounting_files_total.labels(kind=kind, outcome=outcome).inc()


def record_sales_rooming_file(outcome: str) -> None:
    """Учесть файл списка гостей для PMS (spec 0100 §2): exported | refused."""
    sales_rooming_files_total.labels(outcome=outcome).inc()


def set_sales_mailbox_sync_ages(ages: Mapping[tuple[str, str], float]) -> None:
    """Заменить возраст чтения ящиков целиком: (тенант, отдел) → секунды (spec 0100 §3).

    Состояние ящика — таблица `modules/sales`, kernel её не видит (R-5): зовётся обновлятором,
    подключённым композиционным корнем.
    """
    sales_mailbox_sync_age_seconds.clear()
    for (tenant_label, department), age in ages.items():
        sales_mailbox_sync_age_seconds.labels(tenant_id=tenant_label, department=department).set(
            age
        )


def record_staff_push_send(outcome: str) -> None:
    """Учесть отправку веб-пуша (зовёт platform/staff_push.py, spec 0050 §9).

    Без лейбла тенанта, как `record_file_operation`: сигнал — «службы пуша не
    принимают» или «ключ VAPID не тот», а не разбивка по отелям.
    """
    staff_push_sends_total.labels(outcome=outcome).inc()


def record_staff_catalog_edit(action: str) -> None:
    """Учесть правку каталога с панели кабинета (зовёт staff_portal, spec 0038 §6).

    Мерило «службы сами ведут меню» (Р-9). Тенант — из контекста (P-4), как
    ``record_staff_checkin``.
    """
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    staff_catalog_edits_total.labels(tenant_id=tenant_label, action=action).inc()


def record_concierge_source_call(source: str, outcome: str) -> None:
    """Учесть запрос к источнику погоды или курса (зовут адаптеры, spec 0084 §3).

    Без лейбла тенанта, как `record_staff_push_send`: источник один на контур, а
    ответ из кэша адаптера запросом не считается.
    """
    concierge_source_calls_total.labels(source=source, outcome=outcome).inc()


def record_speech_call(backend: str, operation: str, outcome: str, elapsed_seconds: float) -> None:
    """Учесть вызов порта речи (зовёт `integrations/speech/metered.py`, ADR-035).

    Без лейбла тенанта, как `record_concierge_source_call`: сервис речи один на контур.
    """
    speech_calls_total.labels(backend=backend, operation=operation, outcome=outcome).inc()
    speech_call_duration_seconds.labels(backend=backend, operation=operation).observe(
        elapsed_seconds
    )


def record_escalation_request(outcome: str) -> None:
    """Учесть исход заявки из эскалации (зовёт channels/common, spec 0039 §8).

    ``failed`` отделён от ``disabled`` намеренно: у отеля без бота эскалация,
    не ставшая карточкой, не видна никому, и это число обязано быть видно
    отдельно от «служба эскалаций у отеля не задана» — там это норма.
    Тенант — из контекста (P-4), как ``record_guest_consent``.
    """
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    escalation_requests_total.labels(tenant_id=tenant_label, outcome=outcome).inc()


def record_escalation_unaddressed(reason: str) -> None:
    """Учесть эскалацию, которую некому принять (зовёт channels/common, issue #1050).

    Отдельно от ``escalation_requests_total``: тот считает шаг карточки, а
    адресата нет только при сочетании «карточки нет» и «чата персонала нет», и
    ``disabled`` при заданном чате — норма. Тенант — из контекста (P-4).
    """
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    escalations_unaddressed_total.labels(tenant_id=tenant_label, reason=reason).inc()


def record_mentor_turn_failure(flow: str, reason: str) -> None:
    """Учесть отказ хода ИИ сотруднику (зовут кабинет и `ai/mentor`, issue #1050).

    Сотрудник видит «не отвечает» при ответе 200: ни 5xx, ни серии провайдера
    (ERR-OPS-018 гаснет на первом успехе) — счёт для линии ERR-OPS-021.
    Тенант — из контекста (P-4), как ``record_escalation_request``.
    """
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    mentor_turn_failures_total.labels(tenant_id=tenant_label, flow=flow, reason=reason).inc()


def record_daily_summary_sent(outcome: str) -> None:
    """Учесть одну отправку утренней сводки: ``sent`` | ``failed`` (spec 0035 §12).

    Без метки тенанта — в отличие от ``record_staff_manual_request``: сводку шлёт
    фоновая задача воркера, обходящая всех отелей одним прогоном, и вопрос к
    счётчику один — «утро прошло, сводки ушли?». Какому отелю не ушла, отвечает
    лог (``daily_summary_failed`` с ``tenant_id``), а доля Exit-критерия по этому
    счётчику не считается: рестарт процесса его обнуляет (§12).
    """
    daily_summary_sent_total.labels(outcome=outcome).inc()


def record_usage_quiet_alert(outcome: str) -> None:
    """Учесть сигнал «тихий день»: ``sent`` | ``failed`` (spec 0035 §8.1).

    Без метки тенанта, как ``record_daily_summary_sent``: шаг воркера обходит всех
    отелей одним прогоном, а какому не ушло — в логе (``tenant_id``).
    """
    usage_quiet_alerts_total.labels(outcome=outcome).inc()


def record_stays_auto_checked_out(count: int) -> None:
    """Учесть Stay, закрытые автовыездом (spec 0043 §3): число забытых выездов.

    Тенант — из контекста (P-4), как ``record_staff_checkin``: зовётся внутри
    ``tenant_context`` отеля, чьи Stay закрыты.
    """
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    stays_auto_checked_out_total.labels(tenant_id=tenant_label).inc(count)


def record_pms_sync_action(action: str, count: int) -> None:
    """Учесть шаги сверки PMS одного вида (spec 0058 §2.6); тенант — из контекста (P-4)."""
    tenant_id = current_tenant_id_or_none()
    tenant_label = str(tenant_id) if tenant_id is not None else "none"
    pms_sync_actions_total.labels(tenant_id=tenant_label, action=action).inc(count)


def record_time_clock_sync(outcome: str) -> None:
    """Учесть синхронизацию отметок одного отеля (spec 0096 §8): ok | failed.

    Без лейбла тенанта: вопрос к счётчику — «синхронизация идёт?»; какой отель — в логе.
    """
    time_clock_sync_total.labels(outcome=outcome).inc()


def record_timesheet_punches_ingested(source: str, count: int) -> None:
    """Учесть новые отметки табеля (spec 0096 §8); повторы пачки сюда не попадают."""
    timesheet_punches_ingested_total.labels(source=source).inc(count)


def record_pms_report_upload(outcome: str) -> None:
    """Учесть один запрос на маршрут загрузки Opera (spec 0058 §2.6).

    Без лейбла тенанта: неверный токен тенанта не знает, а вопрос к счётчику —
    «файлы доходят и принимаются?»; какой отель — в логе того же запроса.
    """
    pms_report_uploads_total.labels(outcome=outcome).inc()


def record_pms_availability_upload(outcome: str) -> None:
    """Учесть один запрос на маршрут свободных номеров Opera (spec 0059 §3); без тенанта."""
    pms_availability_uploads_total.labels(outcome=outcome).inc()


def record_pms_arrivals_upload(outcome: str) -> None:
    """Учесть один запрос на маршрут отчёта заездов Opera (spec 0101 §3); без тенанта."""
    pms_arrivals_uploads_total.labels(outcome=outcome).inc()


def set_pms_snapshot_ages(ages: Mapping[str, float]) -> None:
    """Заменить возраст снимков целиком: тенант → секунды (обновлятор scrape, spec 0058).

    Снимок считает `modules/guests` через порт PMS — kernel его не видит (R-5),
    поэтому зовётся обновлятором, подключённым композиционным корнем.
    """
    pms_snapshot_age_seconds.clear()
    for tenant_label, age in ages.items():
        pms_snapshot_age_seconds.labels(tenant_id=tenant_label).set(age)


def set_pms_arrivals_snapshot_ages(ages: Mapping[str, float]) -> None:
    """Заменить возраст отчётов заездов целиком: тенант → секунды (обновлятор scrape).

    Считает `modules/prearrival` через порт PMS (spec 0101 §7) — kernel его не видит (R-5).
    """
    pms_arrivals_snapshot_age_seconds.clear()
    for tenant_label, age in ages.items():
        pms_arrivals_snapshot_age_seconds.labels(tenant_id=tenant_label).set(age)


def record_prearrival_invites(result: str, count: int) -> None:
    """Учесть приглашения к заезду одного исхода (spec 0101 §7): created | expired."""
    if count:
        prearrival_invites_total.labels(result=result).inc(count)


def record_prearrival_letters(result: str, count: int) -> None:
    """Учесть письма до заезда одного исхода (spec 0101 §6–§7); отель — в логе."""
    prearrival_letters_total.labels(result=result).inc(count)


def record_prearrival_optout() -> None:
    """Учесть новый отказ от писем до заезда (spec 0101 §6)."""
    prearrival_optouts_total.inc()


def record_prearrival_binding(result: str) -> None:
    """Учесть вход по ссылке заезда (spec 0101 §7); без лейбла тенанта — отель в логе."""
    prearrival_bindings_total.labels(result=result).inc()


def record_prearrival_form(result: str) -> None:
    """Учесть анкету до заезда (spec 0104 §6); без лейбла тенанта — отель в логе."""
    prearrival_forms_total.labels(result=result).inc()


def set_prearrival_form_overdue(overdue: Mapping[str, float]) -> None:
    """Заменить просрочку анкет целиком: тенант → секунды (обновлятор scrape, spec 0104 §6).

    Считает `modules/prearrival` — kernel его не видит (R-5). Правило
    ``set_guest_text_oldest_ages``: пустой снимок стирает метрику — «не знаю».
    """
    prearrival_form_overdue_seconds.clear()
    for tenant_label, seconds in overdue.items():
        prearrival_form_overdue_seconds.labels(tenant_id=tenant_label).set(seconds)


def set_prearrival_matched_ratios(ratios: Mapping[str, float]) -> None:
    """Заменить долю совпадений заездов целиком: тенант → доля (прогон сверки заездов).

    Считает её `modules/prearrival` — kernel его не видит (R-5), поэтому зовёт сама сверка.
    """
    prearrival_matched_ratio.clear()
    for tenant_label, ratio in ratios.items():
        prearrival_matched_ratio.labels(tenant_id=tenant_label).set(ratio)


def set_time_clock_sync_ages(ages: Mapping[str, float]) -> None:
    """Заменить возраст синхронизации отметок целиком: тенант → секунды (spec 0096 §8).

    Состояние синхронизации — таблица `modules/timesheet`, kernel её не видит (R-5): зовётся
    обновлятором, подключённым композиционным корнем.
    """
    time_clock_sync_age_seconds.clear()
    for tenant_label, age in ages.items():
        time_clock_sync_age_seconds.labels(tenant_id=tenant_label).set(age)


def set_guest_text_oldest_ages(ages: Mapping[str, float]) -> None:
    """Заменить возраст старейшего текста целиком: тенант → секунды (issue #410).

    Считает ретеншн (`channels/common/retention.py`) — kernel не видит `messages`
    (R-5), поэтому зовётся обновлятором, подключённым композиционным корнем.
    Правило — как у ``set_llm_call_outcomes``: пустой снимок (посчитать не
    удалось) стирает метрику — для watchdog'а это «не знаю», и он молчит.
    """
    guest_text_oldest_age_seconds.clear()
    for tenant_label, age in ages.items():
        guest_text_oldest_age_seconds.labels(tenant_id=tenant_label).set(age)


@dataclass(frozen=True)
class ForgottenRequests:
    """Невзятые дольше срока команды заявки одного тенанта (issue #1050, ERR-OPS-025)."""

    urgent: int
    regular: int
    oldest_age_seconds: float


def set_forgotten_requests(snapshot: Mapping[str, ForgottenRequests]) -> None:
    """Заменить снимок забытых заявок целиком: тенант → числа (issue #1050).

    Считает `staff_portal/unclaimed_watch.py` — сроки служб живут в конфиге тенанта,
    а kernel не видит ни его служб, ни заявок (R-5): зовётся обновлятором,
    подключённым композиционным корнем. Правило ``set_guest_text_oldest_ages``:
    пустой снимок стирает метрики — «не знаю»; тенант без забытых — нулями, иначе
    ✅ после починки некому было бы погасить.
    """
    service_requests_forgotten.clear()
    service_requests_forgotten_oldest_age_seconds.clear()
    for tenant_label, forgotten in snapshot.items():
        service_requests_forgotten.labels(tenant_id=tenant_label, kind="urgent").set(
            forgotten.urgent
        )
        service_requests_forgotten.labels(tenant_id=tenant_label, kind="regular").set(
            forgotten.regular
        )
        service_requests_forgotten_oldest_age_seconds.labels(tenant_id=tenant_label).set(
            forgotten.oldest_age_seconds
        )


def set_llm_daily_budget(snapshot: Mapping[str, tuple[Decimal, Decimal]]) -> None:
    """Заменить снимок «расход/лимит за сутки» целиком: тенант → (расход, лимит).

    Именно ЗАМЕНИТЬ, а не дописать: снимок относится к текущим UTC-суткам, и
    прошлые значения после смены суток — вчерашние. Пустой снимок (расход
    посчитать не удалось) стирает обе метрики — для watchdog'а это «не знаю»,
    и он молчит, как на NaN у gauge без лейблов.

    Пара публикуется вместе, потому что вместе и читается: доля от лимита
    имеет смысл, только если оба числа из одного снимка.
    """
    llm_daily_spend_usd.clear()
    llm_daily_budget_usd.clear()
    for tenant_label, (spent_usd, budget_usd) in snapshot.items():
        llm_daily_spend_usd.labels(tenant_id=tenant_label).set(float(spent_usd))
        llm_daily_budget_usd.labels(tenant_id=tenant_label).set(float(budget_usd))


def set_llm_call_outcomes(snapshot: Mapping[str, LlmCallOutcomes]) -> None:
    """Заменить снимок отказов модели целиком: тенант → его отказы (issue #374).

    Правило то же, что у ``set_llm_daily_budget``: заменить, а не дописать, и
    пустой снимок (посчитать не удалось) стирает метрики — для watchdog'а это
    «не знаю». Тенант без отказов публикуется нулями: иначе алерт некому было
    бы погасить.
    """
    llm_provider_failure_streak.clear()
    llm_budget_rejection_streak.clear()
    for tenant_label, outcomes in snapshot.items():
        llm_provider_failure_streak.labels(tenant_id=tenant_label, status="error").set(
            outcomes.provider_errors
        )
        llm_provider_failure_streak.labels(tenant_id=tenant_label, status="timeout").set(
            outcomes.provider_timeouts
        )
        llm_budget_rejection_streak.labels(tenant_id=tenant_label).set(outcomes.budget_rejections)


def set_llm_mentor_outcomes(snapshot: Mapping[str, LlmCallOutcomes]) -> None:
    """Заменить снимок отказов «Наставника» целиком (issue #911).

    Правила ``set_llm_call_outcomes``: заменить, пустой снимок стирает, тенант без
    отказов — нулями. Метрики свои, а не лейбл назначения у гостевых: гостевые
    алерты ERR-OPS-009/010 читают их без фильтра (ADR-024 §7).
    """
    llm_mentor_failure_streak.clear()
    llm_mentor_budget_rejection_streak.clear()
    for tenant_label, outcomes in snapshot.items():
        llm_mentor_failure_streak.labels(tenant_id=tenant_label, status="error").set(
            outcomes.provider_errors
        )
        llm_mentor_failure_streak.labels(tenant_id=tenant_label, status="timeout").set(
            outcomes.provider_timeouts
        )
        llm_mentor_budget_rejection_streak.labels(tenant_id=tenant_label).set(
            outcomes.budget_rejections
        )


async def _refresh_outbox_depth() -> None:
    """Метрики outbox: очередь и dead-letter (issue #133) — двумя запросами (#257).

    Похороненное событие из очереди выбывает: считать его «недоставленным»
    вечно значило бы, что `outbox_pending_events` не вернётся к нулю никогда —
    метрика глубины перестала бы быть сигналом «воркер не успевает».

    Два запроса, а не один `count(*) FILTER`: у FILTER нет ограничивающего
    `WHERE`, и Postgres проходит таблицу целиком — а в ней месяц событий отеля
    (`outbox_retention_days`). С `WHERE` каждый запрос берёт свой индекс
    (`processed_at`, `dead_lettered_at`) и трогает только недоставленные
    и похороненные строки — единицы против всей таблицы.
    """
    try:
        async with platform_session_scope() as session:
            pending = (
                await session.execute(
                    select(func.count())
                    .select_from(OutboxEvent)
                    .where(
                        OutboxEvent.processed_at.is_(None),
                        OutboxEvent.dead_lettered_at.is_(None),
                    )
                )
            ).scalar_one()
            dead_lettered = (
                await session.execute(
                    select(func.count())
                    .select_from(OutboxEvent)
                    .where(OutboxEvent.dead_lettered_at.is_not(None))
                )
            ).scalar_one()
        outbox_pending_events.set(pending)
        outbox_dead_letter_events.set(dead_lettered)
    except Exception:  # диагностический путь: метрики живут, когда БД мертва
        logger.warning("outbox_depth_unavailable", exc_info=True)
        outbox_pending_events.set(math.nan)
        outbox_dead_letter_events.set(math.nan)


async def _refresh_worker_heartbeat_age() -> None:
    """Возраст пульса воркера (issue #136) — тем же приёмом, что глубина outbox.

    Считает НЕ приложение о себе: строку пишет процесс воркера
    (`shared/heartbeat.py`), а `/metrics` лишь показывает её возраст наружу —
    watchdog'у (`tools/alerter.py`), у которого нет доступа к БД. Отдельный
    запрос по первичному ключу, а не ещё одно условие к запросу глубины: у
    него другая таблица, а запрос без ограничивающего `WHERE` проходит таблицу
    целиком (issue #257).

    NaN — «не знаю» (БД недоступна или строки пульса нет): watchdog на нём
    молчит, а недоступная БД уже покрыта ERR-OPS-001.
    """
    try:
        age = await read_heartbeat_age_seconds()
    except Exception:  # диагностический путь: метрики живут, когда БД мертва
        logger.warning("worker_heartbeat_age_unavailable", exc_info=True)
        age = None
    worker_heartbeat_age_seconds.set(math.nan if age is None else age)


async def _refresh_from_database() -> None:
    """Метрики из БД — не чаще раза в ``_SCRAPE_REFRESH_SECONDS`` (#487).

    `/metrics` был открыт снаружи (с #1447 — только изнутри), а порция
    обновления — 6 + 6×N запросов (N — число тенантов): без предела цикл `curl`
    превращался в нагрузку на БД. Счётчики процесса (RED, LLM) от предела не зависят —
    `generate_latest()` отдаёт их живыми на каждый scrape. Отметка ставится
    до запросов: scrape, пришедший во время обновления, его не повторяет.
    """
    global _last_database_refresh
    now = time.monotonic()
    if (
        _last_database_refresh is not None
        and now - _last_database_refresh < _SCRAPE_REFRESH_SECONDS
    ):
        return
    _last_database_refresh = now
    await _refresh_outbox_depth()
    await _refresh_worker_heartbeat_age()
    for name, refresher in _scrape_refreshers.items():
        try:
            await refresher()
        except Exception:  # тот же принцип, что у обновляторов выше: /metrics живёт
            logger.warning("scrape_refresher_failed", refresher=name, exc_info=True)


@router.get("/metrics")
async def metrics_endpoint(request: Request) -> Response:
    """Выдача всех метрик процесса в текстовом формате Prometheus.

    Снаружи — 404, как у несуществующего пути (#1447): счётчики — сведения
    о работе отеля (п. 7.2 договора). Правило пути в туннеле — первая стена,
    эта — вторая, на случай нового туннеля без правила; алертер ходит
    по docker-сети без заголовков прокси.
    """
    if came_through_proxy(request):
        raise StarletteHTTPException(status_code=404)
    await _refresh_from_database()
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)
