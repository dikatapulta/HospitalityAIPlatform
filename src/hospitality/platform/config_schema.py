"""Схема конфигурации тенанта `TenantConfig` (§6) — форма колонки `tenants.config`.

Чтение и запись, эволюция схемы и строгость к именам полей — `config.py`
(CANONICAL, P-12); снаружи схему берут оттуда же — он реэкспортирует. Здесь —
поля конфига и проверки, связывающие поля разных частей. Поля заявок и персонала
со своими правилами — `request_config.py` (`TenantConfig` их наследует), под-схемы —
в своих файлах рядом: `hotel_profile.py`, `hotel_facts.py`, `room_service_config.py`,
`memo_config.py` и другие. Новое поле без своего файла пишется сюда (#340).
"""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime, timedelta
from typing import Final, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import ConfigDict, Field, field_validator, model_validator

from hospitality.platform.accounting_config import AccountingSettings
from hospitality.platform.budget_config import BudgetSettings
from hospitality.platform.cabinet_mark import CabinetMark, CabinetPhoneBackground
from hospitality.platform.complaints_config import ComplaintsConfig
from hospitality.platform.config_values import LOCAL_TIME_PATTERN
from hospitality.platform.guest_chat_look import GuestChatLook
from hospitality.platform.hotel_facts import HotelFact, ensure_valid_hotel_facts
from hospitality.platform.hotel_facts import active_hotel_facts as _active_hotel_facts
from hospitality.platform.hotel_profile import ActExecutor, ConciergeCity, DataOwner, HotelProfile
from hospitality.platform.hotel_rooms import HotelRoom, ensure_valid_hotel_rooms
from hospitality.platform.memo_config import (
    DEFAULT_MEMO_DIGEST_LOCAL_TIME,
    DEFAULT_MEMO_RETENTION_DAYS,
    DEFAULT_MEMO_TEMPLATES,
    MAX_MEMO_APPROVERS,
    MAX_MEMO_RETENTION_DAYS,
    MIN_MEMO_RETENTION_DAYS,
    PURCHASE_TEMPLATE_KEY,
    MemoTemplate,
    ensure_valid_holidays,
    ensure_valid_memo_templates,
)
from hospitality.platform.memo_deposit_config import (
    DEPOSIT_REFUND_TEMPLATE_KEY,
    DepositRefundTemplate,
)
from hospitality.platform.memo_routes_config import (
    ExecutionChains,
    MemoBanquetSettings,
    MemoRoute,
    ensure_valid_memo_routes,
)
from hospitality.platform.prearrival_config import PrearrivalConfig
from hospitality.platform.request_config import RequestSettings
from hospitality.platform.review_replies_config import ReviewRepliesConfig
from hospitality.platform.room_service_config import RoomServiceCatalogConfig, RoomServiceConfig
from hospitality.platform.sales_config import SalesConfig
from hospitality.platform.service_quotas import ServiceQuota, ensure_unique_quota_keys
from hospitality.platform.shift_handover_config import ShiftHandoverConfig
from hospitality.platform.showroom_config import ShowroomConfig
from hospitality.platform.table_booking_config import TableBookingConfig
from hospitality.platform.timesheet_config import TimesheetConfig
from hospitality.platform.whatsapp_config import (
    WhatsAppTemplate,
    ensure_known_whatsapp_template_kinds,
)

# Версия структуры конфига (§6). Повышается только при несовместимом
# изменении схемы — вместе со скриптом миграции конфигов всех тенантов.
TENANT_CONFIG_SCHEMA_VERSION: Final = 1

# Запас автовыезда после расчётного часа по умолчанию (spec 0043 §2.1): к 14:00,
# обычному часу заезда, комната свободна для следующего гостя. Чат гостя гаснет
# ещё в расчётный час (ADR-008 Q8), поэтому длинный запас гостю ничего не даёт.
DEFAULT_STAY_AUTO_CHECKOUT_GRACE_HOURS: Final = 2
# Пределы запаса: трое суток — верхний (больше — опечатка, а не настройка отеля).
_MIN_STAY_AUTO_CHECKOUT_GRACE_HOURS: Final = 1
_MAX_STAY_AUTO_CHECKOUT_GRACE_HOURS: Final = 72

# Расчётный час по умолчанию, локальное время отеля (spec 0058 §3): кабинет, CLI
# `tools/checkin` и сверка с PMS ставят срок Stay на этот час дня выезда.
DEFAULT_STAY_CHECKOUT_HOUR: Final = 12
# Интервал выгрузки снимка PMS, минуты (spec 0058 §2.6): умолчание и пределы.
DEFAULT_PMS_SNAPSHOT_INTERVAL_MINUTES: Final = 5
_MIN_PMS_SNAPSHOT_INTERVAL_MINUTES: Final = 3
_MAX_PMS_SNAPSHOT_INTERVAL_MINUTES: Final = 10
# Экзамен «Наставника» (spec 0048 §12): вопросов в попытке и порог сдачи, %. Умолчание —
# просьба пилотного отеля 03.11 (10 вопросов, порог 70 %); предел вопросов — длина
# одной сдачи на смене, не бюджет: вопрос и проверка — доли цента (spec 0048 §8).
DEFAULT_MENTOR_EXAM_QUESTION_COUNT: Final = 10
_MAX_MENTOR_EXAM_QUESTION_COUNT: Final = 50
DEFAULT_MENTOR_EXAM_PASS_PERCENT: Final = 70
DEFAULT_MENTOR_WELCOME_PASS_PERCENT: Final = 80
# Срок отеля от стирания учётки до обезличивания (spec 0105 §2.1): меньше 30 дней отель не
# успеет назвать спор, больше года цели нет — спор держит удержание на заявке (§2.4).
DEFAULT_ERASED_STAFF_RETENTION_DAYS: Final = 90
MIN_ERASED_STAFF_RETENTION_DAYS: Final = 30
MAX_ERASED_STAFF_RETENTION_DAYS: Final = 365

PmsSource = Literal["manual", "opera_report"]

# Ключ раздела кабинета (spec 0087): `handover`, `model_3d_link`.
_SECTION_KEY_PATTERN: Final = re.compile(r"[a-z][a-z0-9_]{0,39}")


class TenantConfig(RequestSettings):
    """Схема конфигурации тенанта (§6): schema_version, профиль, пояс, язык.

    `extra="forbid"`: опечатка в имени поля — ошибка валидации, а не молча
    проигнорированная настройка. Это строгость записи: чтение из БД незнакомые
    поля пропускает (`_parse_config`, #387). `frozen=True`: конфиг — значение;
    менять — через `store_tenant_config` целиком. Поля заявок и персонала —
    унаследованные от `RequestSettings`: форма плоская, в JSONB все поля лежат на
    верхнем уровне.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = TENANT_CONFIG_SCHEMA_VERSION
    profile: HotelProfile
    # IANA-имя ("Asia/Almaty"): канон времени §9 — в БД UTC, локальное время
    # отеля вычисляется из этого пояса (свойство `tzinfo`).
    timezone: str
    # ISO 639-1 ("ru", "kk", "en"): язык ответов гостю по умолчанию.
    default_language: str = Field(pattern=r"^[a-z]{2}$")
    # Телефон ресепшена для статического auth-only ответа веб-чата (spec 0027
    # §3.1, ADR-008 Q7): показывается неавторизованному/выехавшему гостю.
    # Необязательное поле со значением по умолчанию → schema_version остаётся 1
    # (§6). Формат свободный (показывается как есть): «+7 727 …», добавочный и
    # т.п. — kernel не валидирует телефонные форматы мира.
    reception_phone: str | None = Field(default=None, max_length=32)
    # Что набрать на телефоне в номере, чтобы попасть на ресепшен («0»), — для
    # текста ЧП-перехвата (spec 0034 §3, #382). У каждого отеля своё, поэтому
    # в конфиге, а не в тексте (NG-7). Только цифры: строка встаёт в фразу
    # «наберите {…} с телефона в номере». Необязательное → schema_version 1 (§6).
    reception_room_dial: str | None = Field(default=None, pattern=r"^[0-9]{1,6}$")
    # Юрлицо отеля — собственник базы данных гостей (spec 0029 §11): страница
    # политики отеля называет его в §1. `None` — абзаца нет, и согласие гостя по
    # составу неполно (ст. 8 п. 4 пп. 1 Закона № 94-V). Источник — файл профиля;
    # нет ключа — прежнее значение. Аддитивно → версия 1 (§6).
    data_owner: DataOwner | None = None
    # Справочник отеля (spec 0036 §3, issue #211): «тема → ответ гостю», у
    # временных фактов — срок действия. Уходит блоком в системный промпт
    # каждого хода (§4), поэтому пределы (`hotel_facts.py`) — бюджетные, а не вкусовые.
    # СПИСОК, а не словарь «тема → ответ»: JSONB нормализует объекты и
    # переупорядочивает их ключи, а порядок здесь значим дважды — его
    # расставляет менеджер, и байт-в-байт одинаковый префикс промпта есть
    # условие окупаемости кэша (#138). Поле аддитивное → `schema_version`
    # остаётся 1 (§6): отель, который ничего не заполнил, ведёт себя как до
    # этой спеки — блока в промпте просто нет.
    hotel_facts: list[HotelFact] = Field(default_factory=list)
    # Справочник города в системном промпте гостя (spec 0085 §5, #952): `false` —
    # блока нет, промпт прежний байт в байт. Какой город — решает `profile`
    # (справочник для его города есть не всегда — тогда блока нет и при `true`).
    # Черновик: включают руками; на staging — сид под `STAGING_ALL_FEATURES`, на
    # копии отеля — по слову основателя. В профиле отеля поля нет — онбординг
    # переносит прежнее значение (класс #177). Аддитивно → версия 1 (§6).
    city_guide_enabled: bool = False
    # Автовыезд по сроку (spec 0043 §2.1, issue #225): Stay в `checked_in`
    # закрывается сам, когда с `check_out_at` (расчётный час уже внутри) прошло
    # столько часов. `None` — выключен (отель с выгрузкой из PMS, #122).
    # Источник — файл профиля отеля, как сроки напоминаний. Поле аддитивное →
    # `schema_version` остаётся 1 (§6).
    stay_auto_checkout_grace_hours: int | None = Field(
        default=DEFAULT_STAY_AUTO_CHECKOUT_GRACE_HOURS,
        ge=_MIN_STAY_AUTO_CHECKOUT_GRACE_HOURS,
        le=_MAX_STAY_AUTO_CHECKOUT_GRACE_HOURS,
    )
    # Room service — еда и магазин в номер (spec 0038 Р-10, #418). Источник —
    # файл профиля отеля: сбор — условие договора, числа пилота в репозиторий
    # не пишутся. `None` — у отеля room service не настроен. Поле аддитивное →
    # `schema_version` остаётся 1 (§6).
    room_service: RoomServiceConfig | None = None
    # Раздел кабинета «Наставник» (spec 0048 §2): `false` — пункта меню нет,
    # маршруты отвечают 404. Включают его руками у отеля, где кодекс загружен и
    # на деплойменте задана модель наставника (`LLM_MODEL_MENTOR`, ADR-024). В
    # профиле отеля его нет — онбординг переносит прежнее значение (класс #177).
    # Поле аддитивное → `schema_version` остаётся 1 (§6).
    mentor_enabled: bool = False
    # Экзамен «Наставника» (spec 0048 §12): вопросов в попытке и порог сдачи, %.
    # В профиле отеля их нет — онбординг переносит прежние значения (класс #177).
    # Поля аддитивные → `schema_version` остаётся 1 (§6).
    mentor_exam_question_count: int = Field(
        default=DEFAULT_MENTOR_EXAM_QUESTION_COUNT, ge=1, le=_MAX_MENTOR_EXAM_QUESTION_COUNT
    )
    mentor_exam_pass_percent: int = Field(default=DEFAULT_MENTOR_EXAM_PASS_PERCENT, ge=1, le=100)
    # Голос в «Тренировке» и «Кодексе» «Наставника» (spec 0110 §5): `false` — кнопок нет,
    # маршруты голоса отвечают 404. Без `mentor_enabled` не значит ничего. Включают руками
    # по слову основателя после подписанной строки Перечня и согласий работников (§8), когда
    # на сервере отеля работает сервис речи (`SPEECH_BACKEND`). В профиле отеля его нет —
    # онбординг переносит прежнее значение (класс #177). Аддитивно → версия 1 (§6).
    mentor_voice_enabled: bool = False
    # «Урок дня» «Наставника» (spec 0114 §2): `false` — вкладок и строки над ними нет,
    # маршруты урока отвечают 404. Без `mentor_enabled` не значит ничего. Включают руками после
    # уведомления работников о расписании повторений (§10). В профиле отеля его нет —
    # онбординг переносит прежнее значение (класс #177). Аддитивно → версия 1 (§6).
    mentor_lesson_enabled: bool = False
    # Казахский язык занятий «Наставника» (spec 0116 §2): `false` — вида «Перевод» и отметок
    # «Перевод проверен» нет, маршруты отвечают 404, кодекс показывается по-русски. Без
    # `mentor_enabled` не значит ничего. Включают руками (`docs/runbooks/mentor.md`, «Казахский
    # язык»). В профиле отеля его нет — онбординг переносит прежнее значение (класс #177).
    # Аддитивно → версия 1 (§6).
    mentor_kazakh_enabled: bool = False
    # Welcome-тренинг новичка (spec 0118): `false` — раздела нет, маршруты отвечают 404. Модели в
    # нём нет, поэтому флаг свой и от `mentor_enabled` не зависит. Порог теста, % — рядом. Включают
    # руками, когда курс отеля загружен и работники уведомлены (§9). В профиле отеля обоих нет —
    # онбординг переносит прежние значения (класс #177). Аддитивно → версия 1 (§6).
    mentor_welcome_enabled: bool = False
    mentor_welcome_pass_percent: int = Field(
        default=DEFAULT_MENTOR_WELCOME_PASS_PERCENT, ge=1, le=100
    )
    # Раздел кабинета «Предложить идею» (spec 0071 §2): `false` — пункта меню нет,
    # маршруты отвечают 404. Независим от `mentor_enabled` — кодекс не нужен.
    # Включают руками по подписанному допсоглашению и уведомлению сотрудников (§10) на
    # деплойменте с моделью `LLM_MODEL_IDEAS`. В профиле отеля его нет — онбординг
    # переносит прежнее значение (класс #177). Поле аддитивное → `schema_version` 1.
    ideas_enabled: bool = False
    # Гость оценивает выполненную заявку в веб-чате (spec 0076 §4.4): `false` —
    # виджета нет, маршруты отвечают 404 ERR-FEEDBACK-001. Палец вниз заводит
    # карточку в службе эскалаций — без неё «передадим сотрудникам» гостю было бы
    # неправдой, поэтому включить без `escalation_category_key` нельзя (валидатор
    # ниже). Включают руками по слову основателя (§7); в профиле отеля поля нет —
    # онбординг переносит прежнее значение (класс #177). Аддитивно → версия 1.
    guest_feedback_enabled: bool = False
    # Раздел кабинета «Служебные записки» (spec 0077 §2, #936): `false` — пункта меню нет.
    # Включают руками по подписанному допсоглашению, приказу и листам ознакомления (§10). Шаблоны,
    # срок хранения и праздники (§6–§8) — `memo_config.py`. В профиле отеля их нет —
    # онбординг переносит все четыре поля (класс #177). Аддитивно → версия 1.
    memos_enabled: bool = False
    memo_templates: tuple[MemoTemplate, ...] = DEFAULT_MEMO_TEMPLATES
    memo_retention_days: int = Field(
        default=DEFAULT_MEMO_RETENTION_DAYS, ge=MIN_MEMO_RETENTION_DAYS, le=MAX_MEMO_RETENTION_DAYS
    )
    holidays: tuple[date, ...] = ()
    # «На ознакомление» в служебных записках (spec 0077 §13.7, #1371): `false` — блока в
    # черновике нет и модуль ознакомляемых не принимает; выданные записки отмечаются и при
    # выключенном. Включают руками после подписанной строки Перечня. В профиле отеля поля
    # нет — онбординг переносит прежнее значение (класс #177). Аддитивно → версия 1.
    memo_acknowledgements_enabled: bool = False
    # Утреннее уведомление «Вас ждут N записок» (§14.3, #1381): "HH:MM" по поясу отеля, в рабочие
    # дни (пн–пт минус `holidays`). Онбординг переносит (класс #177). Аддитивно → версия 1.
    memo_digest_local_time: str = Field(
        default=DEFAULT_MEMO_DIGEST_LOCAL_TIME, pattern=LOCAL_TIME_PATTERN
    )
    # Приём вложений к служебным запискам (spec 0077 §5.2, #1369): `false` — в черновике нет
    # «Прикрепить файл», прикрепление отвечает как выключенный раздел. Держит только приём:
    # приложенные файлы видны, проверяются и уходят в архив и при снятом флаге. Включают
    # руками по слову основателя после подписанной строки 4 Перечня в новой редакции —
    # отдельно от `memos_enabled`. В профиле отеля поля нет — онбординг переносит прежнее
    # значение (класс #177). Аддитивно → версия 1.
    memo_attachments_enabled: bool = False
    # Архив записок по допсоглашению № 1 (spec 0088 §3, §3.1, #1396): «Выгрузка» за период
    # с отбором и до пяти хранителей вместо двух. `false` — выгрузки нет, предел — два. Включают
    # руками по слову основателя после подписанной новой редакции строки 4 Перечня. В профиле
    # отеля поля нет — онбординг переносит прежнее значение (класс #177). Аддитивно → версия 1.
    memo_archive_selection_enabled: bool = False
    # Шаблон «Возврат депозита за банкет» (spec 0095 §3, #1397): флаг и настройка — правила
    # удержания и люди на шагах (`memo_deposit_config.py`). Шаблон есть в черновике, когда флаг
    # включён, настройка задана и в ней есть хотя бы одно правило. Включают руками по слову
    # основателя после подписанной новой редакции положения и строки 4 Перечня. В профиле
    # отеля полей нет — онбординг переносит оба (класс #177). Аддитивно → версия 1.
    memo_deposit_refund_enabled: bool = False
    memo_deposit_refund: DepositRefundTemplate | None = None
    # «На доработку» у любой служебной записки (spec 0095 §5.2, #1957): `false` — новой редакцией
    # правится только «Возврат депозита», и только его текст с полями. `memo_approver_ids` — кто в
    # отеле утверждает записки: правку после своей подписи подтверждает ещё раз, пусто — никто.
    # Включают руками по слову основателя после подписанной новой редакции положения. В профиле
    # отеля полей нет — онбординг переносит оба (класс #177). Аддитивно → версия 1.
    memo_revisions_enabled: bool = False
    memo_approver_ids: tuple[uuid.UUID, ...] = Field(default=(), max_length=MAX_MEMO_APPROVERS)
    # Денежная записка «Наличные / Счёт на оплату» с шагом «Исполнено» (spec 0117 §3): порядок
    # подписи и цепочки исполнения — `memo_routes_config.py`. Действует, когда включён и приём
    # вложений `memo_attachments_enabled` (без него отметки «Денежная записка» в черновике нет), а
    # порядок и обе цепочки заданы. Включают руками по слову основателя после подписанных бумаг
    # отеля. В профиле полей нет — онбординг переносит все (класс #177). Аддитивно → версия 1.
    memo_routes_enabled: bool = False
    # Выплаты — экстра-выходы, бонусы, доплаты — и записки банкета (spec 0117 §3): те же порядки и
    # цепочки. Флаг свой: ждёт своих подписанных бумаг — о сведениях о заработке (§9). Банкету
    # нужны ещё обе цепочки способов оплаты: ими платят снабжение; кто его ведёт — `memo_banquets`.
    memo_payout_routes_enabled: bool = False
    memo_routes: tuple[MemoRoute, ...] = ()
    memo_execution_chains: ExecutionChains = ExecutionChains()
    memo_banquets: MemoBanquetSettings = MemoBanquetSettings()
    # Раздел кабинета «Бюджеты» (spec 0093 §2, #1317): `false` — раздела нет. Закупка идёт
    # служебной запиской, поэтому включить без `memos_enabled` нельзя (валидатор ниже).
    # Настройки — `budget_config.py`. Включают руками по слову основателя; в профиле отеля
    # полей нет — онбординг переносит оба (класс #177). Аддитивно → версия 1.
    budgets_enabled: bool = False
    budgets: BudgetSettings = BudgetSettings()
    # Логотип печатных бумаг отеля (spec 0077 §5.1): строка `uploaded_files` назначения
    # `document_logo`, грузит менеджер; `None` — нет. Гостю не виден — знак чата живёт в
    # `guest_chat_look`. Онбординг переносит (класс #177). Аддитивно → версия 1.
    document_logo_file_id: uuid.UUID | None = None
    # Знак отеля в шапке и на входе кабинета, фон и подпись иконки приложения (spec 0115) —
    # `cabinet_mark.py`, ставит менеджер. Онбординг переносит (класс #177). Аддитивно → версия 1.
    cabinet_mark: CabinetMark = CabinetMark()
    # Фон кабинета на телефоне (spec 0115 §8, #1793): «Узор» или рисунок «Алматы» — там же и так же.
    cabinet_phone_background: CabinetPhoneBackground = "pattern"
    # «Помощник» кабинета персонала (spec 0094 §2): `false` — кнопки нет, вопрос отвечает 404.
    # Ставит суперадмин на «Разделах отеля» (раздел включает Исполнитель по договору); в
    # профиле отеля поля нет — онбординг переносит (класс #177). Аддитивно → версия 1.
    staff_help_enabled: bool = False
    # Кнопка «Оформить» в черновике записки (spec 0077 §7, spec 0094 §2): `true` — кнопка там,
    # где задана модель `LLM_MODEL_MEMOS`, как до переключателя, и выкат её не выключает.
    # Ставит суперадмин на «Разделах отеля»; онбординг переносит (класс #177). Аддитивно → 1.
    memo_format_enabled: bool = True
    # Набор разделов кабинета (spec 0087, #1215): ключи разделов, которые отель показывает;
    # `None` — все. Правила — `cabinet_sections.py`, здесь только форма ключа: незнакомый
    # ключ чтение не роняет (#387). Пишет `tools/cabinet_sections`; в профиле отеля поля
    # нет — онбординг переносит прежнее значение (класс #177). Аддитивно → версия 1 (§6).
    cabinet_sections: tuple[str, ...] | None = None
    # Срок от «Стереть учётку» до обезличивания её имени и логина (spec 0105 §2.1, #964): время
    # отелю назвать спор с гостем. В профиле отеля поля нет — онбординг переносит прежнее
    # значение (класс #177). Аддитивно → версия 1 (§6).
    erased_staff_retention_days: int = Field(
        default=DEFAULT_ERASED_STAFF_RETENTION_DAYS,
        ge=MIN_ERASED_STAFF_RETENTION_DAYS,
        le=MAX_ERASED_STAFF_RETENTION_DAYS,
    )
    # Раздел «Табель» (spec 0096 §2): `false` — раздела нет, синхронизация отметок не идёт.
    # Включают руками по слову основателя после допсоглашения и приказа отеля (§8). Правила
    # расчёта — `timesheet_config.py`. В профиле отеля полей нет — онбординг переносит оба
    # (класс #177). Аддитивно → версия 1 (§6).
    timesheet_enabled: bool = False
    timesheet: TimesheetConfig = Field(default_factory=TimesheetConfig)
    # Этап обмена с 1С у каждого направления (ADR-029 п. 1–2), нет ключа — файл. В профиле
    # отеля поля нет — онбординг переносит прежнее значение (класс #177). Аддитивно → версия 1.
    accounting: AccountingSettings = Field(default_factory=AccountingSettings)
    # Раздел «Продажи» (spec 0098 §2, ADR-030): `false` — операции модуля `sales` отвечают 404
    # ERR-SALES-001. Включают руками после допсоглашения о новых категориях данных (§9); на
    # staging — сид под `STAGING_ALL_FEATURES`. Правила отдела — `sales` (`sales_config.py`,
    # умолчания §10). В профиле отеля полей нет — онбординг переносит оба (класс #177).
    # Аддитивно → версия 1 (§6).
    sales_enabled: bool = False
    sales: SalesConfig = Field(default_factory=SalesConfig)
    # Передача смены ресепшена (spec 0103 §2, §9, ADR-034): `enabled` — флаг раздела
    # («выключен» — прежний ручной бланк кабинета), смены, банки и номиналы бланка —
    # `shift_handover_config.py`. В профиле отеля полей нет — онбординг переносит блок
    # (класс #177). Аддитивно → версия 1 (§6).
    shift_handover: ShiftHandoverConfig = Field(default_factory=ShiftHandoverConfig)
    # «Ответы на отзывы» площадок (spec 0111 §4): `enabled` — флаг раздела, ставит суперадмин на
    # «Разделах отеля»; подпись, запреты, образцы и контакт — менеджер (`review_replies_config.py`).
    # В профиле отеля поля нет — онбординг переносит блок (класс #177). Аддитивно → версия 1 (§6).
    review_replies: ReviewRepliesConfig = Field(default_factory=ReviewRepliesConfig)
    # Жалобы гостей (spec 0119 §4): служба жалоб, входы гостя, места QR
    # (`complaints_config.py`). Включает команда `tools/complaints.py`; в профиле отеля поля
    # нет — онбординг переносит блок (класс #177). Аддитивно → версия 1 (§6).
    complaints: ComplaintsConfig = Field(default_factory=ComplaintsConfig)

    @field_validator("cabinet_sections")
    @classmethod
    def _cabinet_sections_must_be_keys(
        cls, value: tuple[str, ...] | None
    ) -> tuple[str, ...] | None:
        for key in value or ():
            if not _SECTION_KEY_PATTERN.fullmatch(key):
                raise ValueError(f"not a cabinet section key: {key!r}")
        return value

    @field_validator("memo_templates")
    @classmethod
    def _memo_templates_must_be_valid(
        cls, value: tuple[MemoTemplate, ...]
    ) -> tuple[MemoTemplate, ...]:
        return ensure_valid_memo_templates(value)

    @field_validator("holidays")
    @classmethod
    def _holidays_must_be_valid(cls, value: tuple[date, ...]) -> tuple[date, ...]:
        return ensure_valid_holidays(value)

    # Квоты бесплатного (spec 0056 §3, #124): норма на гостя в день и платное
    # сверх. Источник — файл профиля отеля; норма и цена пилота — только в
    # `*.local`. Пусто — квот нет, заявки как до spec 0056. Поле аддитивное →
    # `schema_version` остаётся 1 (§6).
    service_quotas: tuple[ServiceQuota, ...] = ()
    # Бронь столика (spec 0064 §2.6, #702): рестораны отеля и их часы. Источник —
    # файл профиля отеля; нет ключа в профиле — прежнее значение. `None` — у отеля
    # брони нет. Поле аддитивное → `schema_version` остаётся 1 (§6).
    table_booking: TableBookingConfig | None = None
    # 3D-витрина (spec 0069 §2.5, #799): режимы, службы запросов, код доступа. Источник —
    # файл профиля, кроме кода (его ставит команда `showroom_access_code`); нет ключа —
    # прежнее значение. `None` — витрины у отеля нет. Аддитивно → версия 1 (§6).
    showroom: ShowroomConfig | None = None
    # Расчётный час отеля, 0…23 по поясу отеля (spec 0058 §3): срок Stay — этот час
    # дня выезда. Источник — файл профиля; нет ключа — прежнее значение.
    stay_checkout_hour: int = Field(default=DEFAULT_STAY_CHECKOUT_HOUR, ge=0, le=23)
    # Откуда Stay (spec 0058 §2.1): `manual` — только кабинет и CLI; `opera_report` —
    # ещё и сверка со снимком Opera (PR 3 серии #122). Ставится по слову основателя
    # (spec 0058 §4); нет ключа в профиле — прежнее значение. Аддитивно → версия 1.
    pms_source: PmsSource = "manual"
    # Как часто отель шлёт снимок, минуты: три интервала без снимка — «устарел» (§2.6).
    pms_snapshot_interval_minutes: int = Field(
        default=DEFAULT_PMS_SNAPSHOT_INTERVAL_MINUTES,
        ge=_MIN_PMS_SNAPSHOT_INTERVAL_MINUTES,
        le=_MAX_PMS_SNAPSHOT_INTERVAL_MINUTES,
    )
    # Номера отеля для доски «Номера» (spec 0061 §2): порядок внутри этажа — порядок
    # списка (JSONB переупорядочил бы ключи объекта). Источник — файл профиля, номера
    # пилота — только в `*.local`; пусто — доска знает только номера с гостями и
    # уборкой. Аддитивно → версия 1.
    hotel_rooms: tuple[HotelRoom, ...] = ()
    # Самозаселение по этапам (spec 0101 §7): ссылки заезда, письма, анкета. Включают по слову
    # основателя, онбординг переносит прежнее значение. Аддитивно → версия 1 (§6).
    prearrival: PrearrivalConfig = Field(default_factory=PrearrivalConfig)

    @field_validator("hotel_rooms")
    @classmethod
    def _hotel_rooms_must_be_unique(cls, value: tuple[HotelRoom, ...]) -> tuple[HotelRoom, ...]:
        return ensure_valid_hotel_rooms(value)

    # Вид гостевого чата (spec 0066 §3, #761): выбирает менеджер в кабинете, в профиле
    # отеля его нет — онбординг переносит прежнее значение. Аддитивно → версия 1.
    guest_chat_look: GuestChatLook = Field(default_factory=GuestChatLook)
    # Исполнитель черновика АВР (spec 0086 Р-4): юрлицо отеля. Источник — файл профиля;
    # нет ключа — прежнее значение. `None` — акт не формируется (ERR-DOCUMENTS-008).
    # Аддитивно → версия 1 (§6).
    act_executor: ActExecutor | None = None
    # Город для погоды и курса в ходе гостя (spec 0084 §4). `None` — блока нет и при
    # включённом `ENABLE_CONCIERGE_CITY`. Источник — файл профиля; нет ключа —
    # прежнее значение. Аддитивно → версия 1.
    concierge_city: ConciergeCity | None = None
    # Шаблоны WhatsApp (spec 0102 §4.3): вид уведомления → одобренный Meta шаблон.
    # Вида нет — гостю, молчащему больше суток, оно не уходит, служба получает «⚠️».
    # Пишет основатель по docs/runbooks/whatsapp.md, шаг 5. Аддитивно → версия 1.
    whatsapp_templates: dict[str, WhatsAppTemplate] = Field(default_factory=dict)

    @field_validator("whatsapp_templates")
    @classmethod
    def _whatsapp_template_kinds_must_be_known(
        cls, value: dict[str, WhatsAppTemplate]
    ) -> dict[str, WhatsAppTemplate]:
        return ensure_known_whatsapp_template_kinds(value)

    @field_validator("service_quotas")
    @classmethod
    def _service_quota_keys_must_be_unique(
        cls, value: tuple[ServiceQuota, ...]
    ) -> tuple[ServiceQuota, ...]:
        return ensure_unique_quota_keys(value)

    @field_validator("hotel_facts")
    @classmethod
    def _hotel_facts_must_be_well_formed(cls, value: list[HotelFact]) -> list[HotelFact]:
        return ensure_valid_hotel_facts(value)

    @field_validator("timezone")
    @classmethod
    def _timezone_must_be_iana(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"not an IANA timezone name: {value!r}") from exc
        return value

    @model_validator(mode="after")
    def _guest_feedback_needs_escalation_category(self) -> TenantConfig:
        # spec 0076 §4.4: карточку пальца вниз заводить некуда — оценки не включить.
        if self.guest_feedback_enabled and self.escalation_category_key is None:
            raise ValueError("guest_feedback_enabled requires escalation_category_key")
        return self

    @model_validator(mode="after")
    def _budgets_need_memos(self) -> TenantConfig:
        # spec 0093 §2: закупку несёт на подпись служебная записка — без записок её не оформить.
        if self.budgets_enabled and not self.memos_enabled:
            raise ValueError("budgets_enabled requires memos_enabled")
        return self

    @model_validator(mode="after")
    def _memo_routes_must_be_valid(self) -> TenantConfig:
        # spec 0117 §3: ключ порядка ложится в `memos.template_key` рядом с ключами шаблонов.
        templates = (template.key for template in self.memo_templates)
        taken = (*templates, PURCHASE_TEMPLATE_KEY, DEPOSIT_REFUND_TEMPLATE_KEY)
        ensure_valid_memo_routes(self.memo_routes, taken)
        return self

    @model_validator(mode="after")
    def _prearrival_needs_opera(self) -> TenantConfig:
        # spec 0101 §2: ссылка заезда стоит на чтении Opera — без него проживание брони не придёт.
        if self.prearrival.links_enabled and self.pms_source != "opera_report":
            raise ValueError("prearrival.links_enabled requires pms_source = opera_report")
        return self

    @property
    def tzinfo(self) -> ZoneInfo:
        """Часовой пояс отеля для слоя представления (§9: в БД — только UTC)."""
        return ZoneInfo(self.timezone)

    def active_hotel_facts(self, *, now: datetime | None = None) -> tuple[HotelFact, ...]:
        """Факты, которые сегодня видит гость (spec 0036 §4) — в порядке хранения.

        Правило «просрочен» (последний день включительно, по поясу отеля) —
        `hotel_facts.active_hotel_facts`. `now` подставляют тесты.
        """
        return _active_hotel_facts(self.hotel_facts, self.tzinfo, now=now)

    def room_service_catalog(self, catalog: str) -> RoomServiceCatalogConfig | None:
        """Настройки каталога room service; None — room service выключен или каталога нет.

        Единственное место правила «каталог открыт» (P-12, spec 0038 Р-10): по
        нему модуль `room_service` отвечает ERR-ROOMSERVICE-002, а кабинет и чат
        гостя прячут пункт меню и кнопку.
        """
        if self.room_service is None or not self.room_service.enabled:
            return None
        for key, settings in self.room_service.catalogs.items():
            if key == catalog:
                return settings
        return None

    def stay_auto_checkout_grace(self) -> timedelta | None:
        """Запас автовыезда после `check_out_at`; None — автовыезд выключен (spec 0043)."""
        if self.stay_auto_checkout_grace_hours is None:
            return None
        return timedelta(hours=self.stay_auto_checkout_grace_hours)
