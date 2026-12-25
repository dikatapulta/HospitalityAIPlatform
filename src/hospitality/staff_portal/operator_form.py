"""Форма мастера «Подключить отель» и правки профиля (spec 0097 §4, §5).

Черновик живёт в форме браузера: каждая кнопка шага присылает все четыре шага целиком,
сервер ничего не хранит до «Подключить отель» / «Сохранить». Здесь — без запросов к БД:
чтение формы (`read_form`), проверка шага (`step_errors`), заполнение из конфига
(`form_from_config`) и сборка аргументов `onboard_tenant` (`onboarding_plan`) — та же
функция записи, что у команды (P-12). Занят ли код — запрос, его делает `operator_wizard`.

Чего форма не стирает. Поля, которых в ней нет, берёт `profile_from_config` и переносит
`build_config`. Пустые «что набрать в номере» и собственник данных `build_config` тоже
переносит из прежнего конфига — поэтому у подключённого отеля их нельзя очистить, только
заменить (отказ с текстом, а не тихий перенос). Номера и служба эскалаций передаются,
только если форма их изменила: так тип и сторона номеров и выбор «только Telegram» рядом
со службой переживают сохранение без правок.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from itertools import zip_longest
from typing import Final

from pydantic import BaseModel, Field
from starlette.datastructures import FormData

from hospitality.modules.requests.api import RequestCategoryRead
from hospitality.platform.config import (
    DEFAULT_REQUEST_REMINDER_MINUTES,
    MAX_CATEGORY_HINT_LENGTH,
    MAX_REMINDER_MINUTES,
    MIN_REMINDER_MINUTES,
    DataOwner,
    TenantConfig,
)
from hospitality.platform.config_values import CATEGORY_KEY_PATTERN
from hospitality.platform.hotel_rooms import HotelRoom
from hospitality.platform.operator_hotels import HOTEL_CODE_PATTERN, RESERVED_HOTEL_CODES
from hospitality.staff_portal.operator_form_values import (
    LANGUAGE_LABELS,
    RoomsError,
    country_timezones,
    format_rooms,
    parse_rooms,
)
from hospitality.tools.onboard_tenant import (
    ProfileCategory,
    TenantProfile,
    build_config,
    profile_from_config,
)

STEPS: Final = ("Отель", "Службы", "Номера", "Ресепшен")
# Шаг 5 — своя страница и своя форма (`operator_manager_page`): он пишет приглашение,
# а не конфиг, и открыт только подключённому отелю.
MANAGER_STEP: Final = "Менеджер"
TELEGRAM_ONLY: Final = "telegram"
# Пределы длины — колонок `tenants.name`, `request_categories.name` и полей схемы конфига.
_MAX_NAME: Final = 255
_MAX_CITY: Final = 100
_MAX_OWNER_NAME: Final = 300
_MAX_PHONE: Final = 32
_MAX_KEY: Final = 63

# Тексты отказов — founder-review 2026-12-16-pr1194-operator-panel («Отказы мастера»).
CODE_TAKEN: Final = "Этот код уже занят."
CODE_RESERVED: Final = "Этот код занят адресом сайта — выберите другой."
_CODE_FORMAT: Final = "Код — 3–30 знаков: строчные латинские буквы, цифры и дефис, первая — буква."
_KEY_FORMAT: Final = (
    "Ключ — строчные латинские буквы и цифры, слова через дефис: reception, room-service."
)
_NOT_CLEARED: Final = "После подключения это поле не очищается — впишите новое значение."
_MINUTES: Final = f"Минуты — целое число от {MIN_REMINDER_MINUTES} до {MAX_REMINDER_MINUTES}."


class ServiceRow(BaseModel):
    """Строка шага «Службы»; `connected` — служба уже есть у отеля (ставит сервер)."""

    key: str = ""
    name: str = ""
    reminder: str = ""
    hints: str = ""
    connected: bool = False


class HotelForm(BaseModel):
    """Все четыре шага мастера строками — как их прислал браузер."""

    name: str = ""
    slug: str = ""
    city: str = ""
    country_code: str = "KZ"
    timezone: str = "Asia/Almaty"
    default_language: str = "ru"
    owner_name: str = ""
    owner_bin: str = ""
    services: list[ServiceRow] = Field(default_factory=list)
    base_reminder: str = str(DEFAULT_REQUEST_REMINDER_MINUTES)
    rooms: str = ""
    reception_phone: str = ""
    room_dial: str = ""
    escalation: str = ""


class OnboardingPlan(BaseModel):
    """Аргументы `onboard_tenant` из формы — те же, что у команды."""

    profile: TenantProfile
    reception_phone: str
    reception_room_dial: str | None
    escalation_category_key: str | None
    escalation_telegram_only: bool


def _text(data: FormData, name: str) -> str:
    value = data.get(name, "")
    return value.strip() if isinstance(value, str) else ""


def _texts(data: FormData, name: str) -> list[str]:
    return [value.strip() if isinstance(value, str) else "" for value in data.getlist(name)]


def read_form(
    data: FormData, *, connected: Mapping[str, str], previous: TenantConfig | None = None
) -> HotelForm:
    """Форма из запроса. Ключ и название подключённой службы — из отеля, не из формы;
    подключённая служба, которой форма не прислала, возвращается строкой с прежними
    сроком и подсказкой: устаревшая страница не стирает её настроек."""
    rows: list[ServiceRow] = []
    columns = (_texts(data, f"service_{part}") for part in ("key", "name", "reminder", "hints"))
    for key, name, reminder, hints in zip_longest(*columns, fillvalue=""):
        row = ServiceRow(key=key.lower(), name=name, reminder=reminder, hints=hints)
        if row.key in connected:
            row = row.model_copy(update={"name": connected[row.key], "connected": True})
        if row.key or row.name or row.reminder or row.hints:
            rows.append(row)
    sent = {row.key for row in rows}
    rows.extend(
        _connected_row(key, name, previous) for key, name in connected.items() if key not in sent
    )
    return HotelForm(
        name=_text(data, "name"),
        slug=_text(data, "slug").lower(),
        city=_text(data, "city"),
        country_code=_text(data, "country_code").upper(),
        timezone=_text(data, "timezone"),
        default_language=_text(data, "default_language"),
        owner_name=_text(data, "owner_name"),
        owner_bin=_text(data, "owner_bin"),
        services=rows,
        base_reminder=_text(data, "base_reminder"),
        rooms=_text(data, "rooms"),
        reception_phone=_text(data, "reception_phone"),
        room_dial=_text(data, "room_dial"),
        escalation=_text(data, "escalation"),
    )


def _connected_row(key: str, name: str, config: TenantConfig | None) -> ServiceRow:
    reminder = config.request_reminder_minutes_by_category.get(key) if config else None
    return ServiceRow(
        key=key,
        name=name,
        reminder="" if reminder is None else str(reminder),
        hints=(config.category_hints.get(key) or "") if config else "",
        connected=True,
    )


def form_from_config(
    config: TenantConfig, categories: Sequence[RequestCategoryRead], *, name: str, slug: str
) -> HotelForm:
    """Форма правки профиля подключённого отеля — шаги 1–4 из его конфига."""
    owner = config.data_owner
    base = config.request_reminder_after_minutes
    return HotelForm(
        name=name,
        slug=slug,
        city=config.profile.city,
        country_code=config.profile.country_code,
        timezone=config.timezone,
        default_language=config.default_language,
        owner_name=owner.name if owner else "",
        owner_bin=owner.bin_iin if owner else "",
        services=[_connected_row(item.key, item.name, config) for item in categories],
        base_reminder="" if base is None else str(base),
        rooms=format_rooms([room.number for room in config.hotel_rooms]),
        reception_phone=config.reception_phone or "",
        room_dial=config.reception_room_dial or "",
        escalation=_previous_escalation(config),
    )


def _previous_escalation(config: TenantConfig | None) -> str:
    if config is None:
        return ""
    if config.escalation_category_key:
        return config.escalation_category_key
    return TELEGRAM_ONLY if config.escalation_telegram_only else ""


def hotel_code_problem(slug: str) -> str | None:
    """Формат кода и неизменяемые сегменты путей; занятость проверяет запрос."""
    if not HOTEL_CODE_PATTERN.fullmatch(slug):
        return _CODE_FORMAT
    if slug in RESERVED_HOTEL_CODES:
        return CODE_RESERVED
    return None


def step_errors(form: HotelForm, step: int, *, previous: TenantConfig | None) -> dict[str, str]:
    """Ошибки одного шага (1–4): ключ — `id` поля в шаблоне, значение — текст под ним."""
    if step == 1:
        return _hotel_errors(form, previous)
    if step == 2:
        return _service_errors(form)
    if step == 3:
        try:
            parse_rooms(form.rooms)
        except RoomsError as error:
            return {"rooms": str(error)}
        return {}
    return _reception_errors(form, previous)


def _hotel_errors(form: HotelForm, previous: TenantConfig | None) -> dict[str, str]:
    errors: dict[str, str] = {}
    if previous is None:
        if not form.name:
            errors["name"] = "Впишите название отеля."
        elif len(form.name) > _MAX_NAME:
            errors["name"] = f"Название — не длиннее {_MAX_NAME} знаков."
        problem = hotel_code_problem(form.slug)
        if problem:
            errors["slug"] = problem
    if not form.city:
        errors["city"] = "Впишите город."
    elif len(form.city) > _MAX_CITY:
        errors["city"] = f"Город — не длиннее {_MAX_CITY} знаков."
    zones = country_timezones(form.country_code)
    if not zones:
        errors["country_code"] = "Код страны — две латинские буквы, например KZ."
    elif form.timezone not in zones:
        errors["timezone"] = "Выберите часовой пояс из списка."
    if form.default_language not in LANGUAGE_LABELS:
        errors["default_language"] = "Выберите язык из списка."
    owner_error = _owner_error(form, previous)
    if owner_error:
        errors["owner_name"] = owner_error
    return errors


def _owner_error(form: HotelForm, previous: TenantConfig | None) -> str | None:
    if not form.owner_name and not form.owner_bin:
        return _NOT_CLEARED if previous is not None and previous.data_owner else None
    if not form.owner_name or not form.owner_bin:
        return "Впишите и наименование, и БИН или ИИН — или оставьте оба поля пустыми."
    if len(form.owner_name) > _MAX_OWNER_NAME:
        return f"Наименование — не длиннее {_MAX_OWNER_NAME} знаков."
    if not (len(form.owner_bin) == 12 and form.owner_bin.isdigit()):
        return "БИН или ИИН — 12 цифр."
    return None


def _service_errors(form: HotelForm) -> dict[str, str]:
    errors: dict[str, str] = {}
    if not form.services:
        errors["services"] = "Добавьте хотя бы одну службу."
    seen: set[str] = set()
    for index, row in enumerate(form.services):
        problem = _row_problem(row, seen)
        if problem:
            errors[f"service-{index}"] = problem
        seen.add(row.key)
    if form.base_reminder and _minutes(form.base_reminder) is None:
        errors["base_reminder"] = _MINUTES
    return errors


def _row_problem(row: ServiceRow, seen: set[str]) -> str | None:
    if not row.key or not CATEGORY_KEY_PATTERN.match(row.key) or len(row.key) > _MAX_KEY:
        return _KEY_FORMAT
    if row.key in seen:
        return "Этот ключ уже есть выше."
    if not row.name:
        return "Впишите название службы."
    if len(row.name) > _MAX_NAME:
        return f"Название — не длиннее {_MAX_NAME} знаков."
    if row.reminder and _minutes(row.reminder) is None:
        return _MINUTES
    if len(row.hints) > MAX_CATEGORY_HINT_LENGTH:
        return f"«Что делает служба» — не длиннее {MAX_CATEGORY_HINT_LENGTH} знаков."
    return None


def _minutes(text: str) -> int | None:
    if not text.isdigit():
        return None
    value = int(text)
    return value if MIN_REMINDER_MINUTES <= value <= MAX_REMINDER_MINUTES else None


def _reception_errors(form: HotelForm, previous: TenantConfig | None) -> dict[str, str]:
    errors: dict[str, str] = {}
    if not form.reception_phone:
        errors["reception_phone"] = (
            "Впишите телефон ресепшена: без него гость не увидит, куда звонить."
        )
    elif len(form.reception_phone) > _MAX_PHONE:
        errors["reception_phone"] = f"Телефон — не длиннее {_MAX_PHONE} знаков."
    if not form.room_dial:
        if previous is not None and previous.reception_room_dial:
            errors["room_dial"] = _NOT_CLEARED
    elif not (form.room_dial.isdigit() and len(form.room_dial) <= 6):
        errors["room_dial"] = "Только цифры, не больше шести — например 0."
    keys = {row.key for row in form.services}
    if form.escalation != TELEGRAM_ONLY and form.escalation not in keys:
        errors["escalation"] = "Выберите, куда идёт гость, которому нужен человек."
    return errors


def onboarding_plan(
    form: HotelForm, *, previous: TenantConfig | None, categories: Sequence[RequestCategoryRead]
) -> OnboardingPlan:
    """Аргументы `onboard_tenant` из проверенной формы (все шаги без ошибок).

    Основа подключённого отеля — `profile_from_config(previous, categories)` (§5): поля,
    которых в форме нет, приходят оттуда. Проверка конфигом — до первой записи
    (`build_config`, как `load_profile` у команды): `onboard_tenant` заводит отель и службы
    раньше, чем собирает конфиг. Отказ — `OnboardingError` с текстом для терминала;
    экран показывает свой."""
    base = profile_from_config(previous, categories).model_dump() if previous else {}
    owner = DataOwner(name=form.owner_name, bin_iin=form.owner_bin) if form.owner_name else None
    profile = TenantProfile.model_validate(
        base
        | {
            "city": form.city,
            "country_code": form.country_code,
            "timezone": form.timezone,
            "default_language": form.default_language,
            "request_reminder_after_minutes": _minutes(form.base_reminder),
            "categories": tuple(
                ProfileCategory(
                    key=row.key,
                    name=row.name,
                    reminder_after_minutes=_minutes(row.reminder),
                    hints=row.hints or None,
                )
                for row in form.services
            ),
            "hotel_rooms": _changed_rooms(parse_rooms(form.rooms), previous),
            "data_owner": owner,
        }
    )
    escalation_key, telegram_only = _changed_escalation(form.escalation, previous)
    plan = OnboardingPlan(
        profile=profile,
        reception_phone=form.reception_phone,
        reception_room_dial=form.room_dial or None,
        escalation_category_key=escalation_key,
        escalation_telegram_only=telegram_only,
    )
    build_config(
        plan.profile,
        reception_phone=plan.reception_phone,
        previous=previous,
        reception_room_dial=plan.reception_room_dial,
        escalation_category_key=plan.escalation_category_key,
        escalation_telegram_only=plan.escalation_telegram_only,
    )
    return plan


def _changed_rooms(
    numbers: tuple[str, ...], previous: TenantConfig | None
) -> tuple[HotelRoom, ...] | None:
    """Номера, если форма их изменила; тип и сторона оставшегося номера — из конфига."""
    if previous is None:
        return tuple(HotelRoom(number=number) for number in numbers)
    known = {room.number: room for room in previous.hotel_rooms}
    if numbers == tuple(known):
        return None
    return tuple(known.get(number) or HotelRoom(number=number) for number in numbers)


def _changed_escalation(choice: str, previous: TenantConfig | None) -> tuple[str | None, bool]:
    """Выбор формы, если он изменился; прежний — ни одного флага, `build_config` перенесёт."""
    if previous is not None and choice == _previous_escalation(previous):
        return None, False
    if choice == TELEGRAM_ONLY:
        return None, True
    return choice, False
