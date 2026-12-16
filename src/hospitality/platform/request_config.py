"""Поля конфига тенанта о заявках и персонале — с их проверками и правилами (#340).

Куда уходят уведомления служб и эскалации, когда напомнить о невзятой и
застрявшей заявке, подсказки служб для модели, утренняя сводка дня. Это не раздел
конфига, а часть его плоской формы: `TenantConfig` (`config_schema.py`) наследует
поля `RequestSettings`, и в JSONB они лежат на верхнем уровне рядом с остальными —
форма колонки та же, что до выноса. Отдельный файл — потому что схема целиком за
границей R-3. Снаружи константы берут из `config.py` — он реэкспортирует.
"""

from __future__ import annotations

from datetime import time, timedelta
from typing import Final

from pydantic import BaseModel, ConfigDict, Field, field_validator

from hospitality.platform.config_values import CATEGORY_KEY_PATTERN, LOCAL_TIME_PATTERN

# Границы срока напоминания о невзятой заявке (spec 0028): минута — нижний
# осмысленный предел (0 означал бы «мгновенно», то есть шум вместо сигнала),
# неделя — верхний (всё, что больше, — опечатка, а не настройка отеля).
_MIN_REMINDER_MINUTES: Final = 1
_MAX_REMINDER_MINUTES: Final = 7 * 24 * 60

# Платформенный срок напоминания по умолчанию (spec 0028): отель, который
# ничего не настроил, обязан получать защиту — сегодняшняя тишина и есть
# дефект, ради которого заведена issue #57. Выключение — явный `null`.
DEFAULT_REQUEST_REMINDER_MINUTES: Final = 30

# С какого напоминания гостя заявка поднимается к ресепшену и менеджеру
# (spec 0070 §6): со второго — первое бывает простым вопросом «как там?».
DEFAULT_GUEST_REMINDER_RAISE_AFTER: Final = 2
MAX_GUEST_REMINDER_RAISE_AFTER: Final = 10

# Время утренней рассылки сводки дня по умолчанию (spec 0035 §8, решение
# основателя от 21.08.2026): 09:00 по часовому поясу отеля — менеджер читает её
# в начале смены. Переставляется полем конфига, без кода.
DEFAULT_DAILY_SUMMARY_LOCAL_TIME: Final = "09:00"

# Предел длины подсказки категории (issue #123): подсказка уходит в описание
# инструмента КАЖДЫМ ходом диалога, то есть оплачивается токенами постоянно.
# Это короткий список типовых предметов, а не должностная инструкция службы.
MAX_CATEGORY_HINT_LENGTH: Final = 300


class RequestSettings(BaseModel):
    """Поля `TenantConfig` о заявках и персонале (#340) — часть его плоской формы.

    Сама по себе не создаётся и в конфиге отдельным разделом не лежит: конфиг
    тенанта — только `TenantConfig`, правила записи и чтения — его (`config.py`).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    # Маршрутизация уведомлений по службам (spec 0026, issue #80):
    # `key` категории заявок → внешний id staff-чата канала уведомлений
    # (Phase 0 — Telegram `chat.id` строкой, как `Conversation.external_id`).
    # Пусто = всё в дефолтный чат инсталляции (`TELEGRAM_STAFF_CHAT_ID`) —
    # поведение до этой спеки. Поле аддитивное → `schema_version` остаётся 1 (§6).
    # `frozen=True` защищает поля модели, а не содержимое словаря; подмены
    # между чтениями это не даёт: `load_tenant_config` каждый раз валидирует
    # конфиг из JSONB (или его копии в кэше, #168) заново, то есть отдаёт новый словарь.
    staff_chats_by_category: dict[str, str] = Field(default_factory=dict)
    # Служба, в которой эскалация («гостю нужен человек»: ЧП, ИИ не ответил,
    # бот не смог оформить) заводит заявку (spec 0039 §2.3, #292). Одна на все
    # причины: «позовите человека» у отеля принимает одна служба. `None` —
    # только эскалация, без заявки: законно лишь при `escalation_telegram_only`
    # (#786). Ключ, а не id: тот же ключ, что у чатов служб.
    # Необязательное → schema_version 1 (§6).
    escalation_category_key: str | None = Field(
        default=None, pattern=CATEGORY_KEY_PATTERN.pattern, max_length=63
    )
    # Отель выбрал явно «эскалации — только в Telegram, без заявки» (spec 0039
    # §2.3, #786). `None` у ключа без этого выбора — дыра: кабинет показывает её
    # менеджеру плашкой, а онбординг такой конфиг не пишет. При заданном ключе
    # не действует. Пишет только онбординг (`--escalation-telegram-only`).
    escalation_telegram_only: bool = False
    # Срок, после которого невзятая заявка подсвечивается напоминанием в чат
    # службы (spec 0028, issue #57). Минуты, а не часы: одним полем выражаются
    # и «15 минут» для прорыва трубы, и «4 часа» для смены белья. `None` —
    # напоминания у этого отеля выключены. Пер-категорийный словарь ниже
    # переопределяет базовый срок для своих категорий (уборка ≠ прорыв трубы).
    # Оба поля необязательные → `schema_version` остаётся 1 (§6).
    request_reminder_after_minutes: int | None = Field(
        default=DEFAULT_REQUEST_REMINDER_MINUTES,
        ge=_MIN_REMINDER_MINUTES,
        le=_MAX_REMINDER_MINUTES,
    )
    request_reminder_minutes_by_category: dict[str, int] = Field(default_factory=dict)
    # Срок, после которого ВЗЯТАЯ и не закрытая заявка зовёт службу ещё раз
    # (spec 0028 §8, issue #120): отсчёт от взятия в работу. Та же пара полей
    # и те же границы, что у невзятой, но по умолчанию выключено (решение
    # основателя 27.07): долгая работа бывает нормой — починка кондиционера
    # идёт часами. Пишет только `tools/request_reminders --stalled`.
    request_stalled_after_minutes: int | None = Field(
        default=None, ge=_MIN_REMINDER_MINUTES, le=_MAX_REMINDER_MINUTES
    )
    request_stalled_minutes_by_category: dict[str, int] = Field(default_factory=dict)
    # С какого напоминания гостя о заявке она поднимается к ресепшену и менеджеру
    # (spec 0070 §6); просроченная — с первого. `None` — подъёма нет, счёт и метка
    # на карточке остаются. Пишет только `tools/request_reminders --guest-raise-after`.
    # Аддитивно → `schema_version` остаётся 1 (§6).
    guest_reminder_raise_after: int | None = Field(
        default=DEFAULT_GUEST_REMINDER_RAISE_AFTER, ge=1, le=MAX_GUEST_REMINDER_RAISE_AFTER
    )
    # Типовые предметы службы: `key` категории → короткий список («кофе в
    # пакетиках, чайник, вода, полотенца»). Уходит в описание enum'а
    # `create_service_request` (issue #123, живой случай 31.07: «2 пачки кофе»).
    # Зачем данные тенанта, а не колонка `request_categories`: адрес доставки
    # определяет не предмет, а его вид — кофе в пакетиках выдаёт housekeeping,
    # сваренный F&B, — и этот раздел у каждого отеля свой. Здесь же лежат
    # остальные пер-категорийные настройки тенанта (чаты, сроки) — одно место
    # правки (P-12), без миграции и без доменного смысла: подсказку читает
    # только AI-слой, домен о ней не знает. Один и тот же предмет НАМЕРЕННО
    # называется у двух служб: так модель видит неоднозначность сама и по
    # канону промпта спрашивает гостя, вместо того чтобы угадывать.
    # Поле аддитивное → `schema_version` остаётся 1 (§6).
    category_hints: dict[str, str] = Field(default_factory=dict)
    # Утреннее сообщение со сводкой дня (spec 0035 §8, issue #301): чат, куда
    # оно уходит, и локальное время рассылки. Оба поля необязательные со
    # значением по умолчанию → `schema_version` остаётся 1 (§6).
    # `None` = сводка этому отелю не уходит (страница кабинета при этом
    # работает). Пустая строка запрещена валидатором ниже — тем же правилом,
    # что у чатов служб: «выключено» выражают отсутствием значения, иначе
    # настройка выглядит заданной, а сообщение молча уходит в никуда.
    daily_summary_chat_id: str | None = Field(default=None, max_length=64)
    # "HH:MM" по поясу отеля. Строкой, а не `datetime.time`: конфиг лежит в
    # JSONB, и время в нём обязано читаться глазами того, кто открыл строку в
    # psql. Разбор в `time` — один раз, свойством `daily_summary_at`.
    daily_summary_local_time: str = Field(
        default=DEFAULT_DAILY_SUMMARY_LOCAL_TIME, pattern=LOCAL_TIME_PATTERN
    )

    @field_validator("daily_summary_chat_id")
    @classmethod
    def _daily_summary_chat_must_not_be_blank(cls, value: str | None) -> str | None:
        # Пробельная строка прошла бы `max_length`, выглядела бы заданной
        # настройкой и давала бы `sendMessage` в несуществующий чат каждое утро.
        if value is not None and not value.strip():
            raise ValueError(
                "daily_summary_chat_id пуст: выключение — это null, а не пустая строка"
            )
        return value

    @field_validator("category_hints")
    @classmethod
    def _category_hints_must_be_well_formed(cls, value: dict[str, str]) -> dict[str, str]:
        for category_key, hint in value.items():
            if not CATEGORY_KEY_PATTERN.match(category_key):
                raise ValueError(f"not a category key: {category_key!r}")
            # Пустая подсказка — это «подсказки у службы нет», и выражается она
            # отсутствием ключа: иначе в описании инструмента появится пустая
            # строка, которую модель прочтёт как «сюда ничего не относится».
            if not hint.strip():
                raise ValueError(f"empty hint for category {category_key!r}")
            if len(hint) > MAX_CATEGORY_HINT_LENGTH:
                raise ValueError(
                    f"hint for category {category_key!r} is longer than "
                    f"{MAX_CATEGORY_HINT_LENGTH} characters: {len(hint)}"
                )
        return value

    @field_validator("request_reminder_minutes_by_category", "request_stalled_minutes_by_category")
    @classmethod
    def _reminder_minutes_must_be_well_formed(cls, value: dict[str, int]) -> dict[str, int]:
        for category_key, minutes in value.items():
            if not CATEGORY_KEY_PATTERN.match(category_key):
                raise ValueError(f"not a category key: {category_key!r}")
            # Те же границы, что у базового поля: правило одно, мест два —
            # словарь Pydantic сам не валидирует по границам ключа-значения.
            if not _MIN_REMINDER_MINUTES <= minutes <= _MAX_REMINDER_MINUTES:
                raise ValueError(
                    f"reminder minutes for category {category_key!r} must be "
                    f"between {_MIN_REMINDER_MINUTES} and {_MAX_REMINDER_MINUTES}: {minutes}"
                )
        return value

    @field_validator("staff_chats_by_category")
    @classmethod
    def _staff_chats_must_be_well_formed(cls, value: dict[str, str]) -> dict[str, str]:
        for category_key, chat_id in value.items():
            if not CATEGORY_KEY_PATTERN.match(category_key):
                raise ValueError(f"not a category key: {category_key!r}")
            # Пустой адрес — это «уведомления службы выключены» молча; такую
            # настройку выражают удалением ключа, а не пустой строкой.
            if not chat_id.strip():
                raise ValueError(f"empty staff chat id for category {category_key!r}")
        return value

    @property
    def escalation_choice_missing(self) -> bool:
        """Служба эскалаций не выбрана и «только Telegram» не выбрано явно (#786).

        Одно правило на онбординг (отказ) и кабинет (плашка менеджеру):
        гость, которому нужен человек, тогда виден только в Telegram.
        """
        return self.escalation_category_key is None and not self.escalation_telegram_only

    @property
    def daily_summary_at(self) -> time:
        """Локальное время утренней сводки (spec 0035 §8) — разбор "HH:MM" один раз.

        Формат гарантирован паттерном поля, поэтому разбор здесь без защиты:
        конфиг с иным значением не проходит схему и до этого места не доживает.
        """
        hour, _, minute = self.daily_summary_local_time.partition(":")
        return time(hour=int(hour), minute=int(minute))

    def staff_chat_for(self, category_key: str | None, *, default: str) -> str:
        """Чат службы для категории; нет маппинга (или категории) — `default`.

        Единственное место правила фолбэка (P-12, spec 0026): им пользуются и
        подписчики-уведомления, и всё, что появится за ними (SLA Phase 1).
        """
        if category_key is None:
            return default
        return self.staff_chats_by_category.get(category_key, default)

    def staff_chat_ids(self, *, default: str) -> frozenset[str]:
        """Все чаты персонала тенанта: дефолтный, чаты служб, чат сводки (spec 0026).

        Граница «кто персонал» (`channels/telegram/service.py`): входящее из
        этих чатов — команды сотрудника, любое другое — реплика гостя. Поэтому
        множество строк со СТРОГИМ равенством, а не сравнение с одной строкой:
        подстрочные совпадения id тут недопустимы. Пустые значения отсеиваются —
        ненастроенный дефолт не делает персоналом чат с пустым id.

        `daily_summary_chat_id` — тоже персонал, хотя уведомлений о заявках в
        него никто не шлёт: чтобы отправить туда утреннюю сводку, бота заводят в
        группу руководства (docs/runbooks/tenant-onboarding.md), а Telegram в
        privacy mode доставляет боту реплаи на его собственные сообщения. Реплай
        менеджера на сводку — ожидаемый ход, и без этой строки он попадал бы в
        гостевую ветку: экран согласия гостя в группе руководства и разговор с
        консьержем, с оплатой токенов за каждый ход (ревью PR #329).
        """
        chats = {default, *self.staff_chats_by_category.values()}
        if self.daily_summary_chat_id is not None:
            chats.add(self.daily_summary_chat_id)
        return frozenset(chat_id for chat_id in chats if chat_id)

    def reminder_delay_for(self, category_key: str | None) -> timedelta | None:
        """Срок ожидания до напоминания для категории; None — напоминаний нет.

        Единственное место правила (P-12, spec 0028), как `staff_chat_for`:
        пер-категорийный срок переопределяет базовый, его отсутствие — базовый.
        Заявка с незнакомой категорией (`None`) получает базовый срок: она
        реальна, даже если категория не резолвится.
        """
        return _delay_for(
            category_key,
            self.request_reminder_after_minutes,
            self.request_reminder_minutes_by_category,
        )

    def min_reminder_delay(self) -> timedelta | None:
        """Самый ранний срок напоминания тенанта; None — напоминания выключены.

        Граница выборки кандидатов одним запросом (spec 0028 §4): заявки моложе
        неё не просрочены ни по одному сроку этого отеля. Точный срок каждой —
        уже `reminder_delay_for` по её категории.
        """
        return _min_delay(
            self.request_reminder_after_minutes, self.request_reminder_minutes_by_category
        )

    def stalled_delay_for(self, category_key: str | None) -> timedelta | None:
        """Сколько взятая заявка может быть в работе до сигнала; None — сигнала нет.

        То же правило, что `reminder_delay_for` (spec 0028 §8): срок категории
        переопределяет базовый.
        """
        return _delay_for(
            category_key,
            self.request_stalled_after_minutes,
            self.request_stalled_minutes_by_category,
        )

    def min_stalled_delay(self) -> timedelta | None:
        """Самый ранний срок «долго в работе» тенанта; None — выключено у всех служб."""
        return _min_delay(
            self.request_stalled_after_minutes, self.request_stalled_minutes_by_category
        )


def _delay_for(
    category_key: str | None, base_minutes: int | None, minutes_by_category: dict[str, int]
) -> timedelta | None:
    """Срок категории, иначе базовый; None — выключено.

    Заявка с незнакомой категорией (`None`) получает базовый срок: она реальна,
    даже если категория не резолвится. Срок категории работает и при выключенном
    базовом: «зовём только про инженерию» — валидная настройка.
    """
    if category_key is not None:
        minutes = minutes_by_category.get(category_key)
        if minutes is not None:
            return timedelta(minutes=minutes)
    return None if base_minutes is None else timedelta(minutes=base_minutes)


def _min_delay(base_minutes: int | None, minutes_by_category: dict[str, int]) -> timedelta | None:
    """Самый короткий из заданных сроков; None — не задан ни один."""
    candidates = list(minutes_by_category.values())
    if base_minutes is not None:
        candidates.append(base_minutes)
    return timedelta(minutes=min(candidates)) if candidates else None
