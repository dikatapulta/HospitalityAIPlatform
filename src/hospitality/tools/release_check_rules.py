"""Реестр проверки сервера после обновления (#1754): что включено и что этому нужно.

Второй пункт issue — противоречия настроек: выключатель включён, а того, без чего функция
не работает, нет — ключа, модели, живого адаптера или соседнего раздела. Каждая
потребность — функция `Need`: `None` — закрыта, строка — что не так и что сделать.

Реестр полный по построению: каждый выключатель `ENABLE_*`, каждый флаг отеля `*_enabled`,
каждая модель `LLM_MODEL*`, каждый порт `shared/ports/` и каждый сервис серверного compose
стоят здесь строкой, хотя бы пустой («внешнего не требует»). Новый без строки краснит
`tests/test_release_check.py` — так же, как новая операция без строки краснит
`tests/test_launch_profile.py`. Пустая строка — тоже решение: функция живёт на базе и Redis,
их проверяют строки «База данных» и «Redis».
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

from pydantic import BaseModel

from hospitality.ai.gateway.api import LlmPurpose
from hospitality.channels.whatsapp.service import missing_settings as whatsapp_missing
from hospitality.platform.config import TenantConfig
from hospitality.shared.config import Settings
from hospitality.tools.release_check_table import Line, fail

Need = Callable[[Settings], str | None]


def _files(settings: Settings) -> str | None:
    if settings.file_storage_backend != "local":
        return (
            "файлы держит Fake в памяти процесса и теряет при перезапуске — "
            "FILE_STORAGE_BACKEND=local"
        )
    if not settings.file_encryption_key.strip():
        return "нет ключа шифрования файлов — FILE_ENCRYPTION_KEY (secrets.md, раздел 2а)"
    return None


def _antivirus(settings: Settings) -> str | None:
    if settings.virus_scan_backend != "clamav":
        return (
            "антивирус — Fake, присланный файл не проверяется — VIRUS_SCAN_BACKEND=clamav "
            "и COMPOSE_PROFILES=antivirus в .env"
        )
    return None


def _model(setting: str) -> Need:
    def need(settings: Settings) -> str | None:
        return None if getattr(settings, setting) else f"модель не задана — {setting.upper()}"

    return need


def _together_with(flag: str) -> Need:
    def need(settings: Settings) -> str | None:
        return None if getattr(settings, flag) else f"работает только вместе с {flag.upper()}"

    return need


def _live_city_sources(settings: Settings) -> str | None:
    fake = [
        name
        for name, backend in (
            ("WEATHER_BACKEND", settings.weather_backend),
            ("EXCHANGE_RATES_BACKEND", settings.exchange_rates_backend),
        )
        if backend == "fake"
    ]
    if fake:
        return f"гость получит выдуманные погоду и курс — {', '.join(fake)}=fake"
    return None


def _whatsapp_keys(settings: Settings) -> str | None:
    missing = whatsapp_missing(settings)
    missing += [
        name
        for name, value in (
            ("WHATSAPP_APP_SECRET", settings.whatsapp_app_secret),
            ("WHATSAPP_VERIFY_TOKEN", settings.whatsapp_verify_token),
        )
        if not value
    ]
    return f"не заданы {', '.join(missing)} (secrets.md)" if missing else None


def _not_on_hotel(settings: Settings) -> str | None:
    if settings.sentry_environment == "pilot":
        return "демо на выдуманных данных — только staging, а это сервер отеля"
    return None


# Выключатели `ENABLE_*` (shared/config.py) → что им нужно. Пусто — внешнего не требует.
ENV_FLAG_NEEDS: Final[dict[str, tuple[Need, ...]]] = {
    "enable_service_requests": (),
    "enable_demo_handover": (_not_on_hotel,),
    "enable_handover_manual": (),
    "enable_demo_lost_found": (_not_on_hotel,),
    "enable_staff_problem_report": (),
    "enable_turnover_board": (),
    "enable_room_board": (_together_with("enable_turnover_board"),),
    "enable_housekeeping_floors": (),
    "enable_staff_stats": (),
    "enable_manager_report": (),
    "enable_billing_ledger": (),
    "enable_staff_conversations": (),
    "enable_unanswered_questions": (),
    # Документы гостя (spec 0049, 0075): PDF и DOCX — шифртекстом и через антивирус.
    "enable_guest_documents": (_files, _antivirus),
    # «Сформировать АВР» стоит на странице «Документы для АВР» (spec 0086 Р-9).
    "enable_work_completion_acts": (_together_with("enable_guest_documents"),),
    # Фото к заявке (spec 0081 §4): картинку пересобирает песочница, антивирус ей не нужен.
    "enable_guest_request_photos": (_files, _together_with("enable_service_requests")),
    "enable_concierge_city": (_live_city_sources,),
    "enable_whatsapp": (_whatsapp_keys,),
}


@dataclass(frozen=True)
class TenantRule:
    """Флаг отеля: что ему нужно и при каких ещё флагах отеля правило действует."""

    needs: tuple[Need, ...] = ()
    when: tuple[str, ...] = ()


_IN_MEMOS: Final = ("memos_enabled",)
_IN_SHOWROOM: Final = ("showroom.enabled",)

# Флаги конфига отеля (`TenantConfig`, вложенные — через точку) → что им нужно.
TENANT_FLAG_RULES: Final[dict[str, TenantRule]] = {
    "city_guide_enabled": TenantRule(),
    "mentor_enabled": TenantRule((_model("llm_model_mentor"),)),
    "ideas_enabled": TenantRule((_model("llm_model_ideas"),)),
    "guest_feedback_enabled": TenantRule(),
    "memos_enabled": TenantRule(),
    "memo_acknowledgements_enabled": TenantRule(when=_IN_MEMOS),
    # Вложения к служебным запискам: антивирус — предусловие (#1743).
    "memo_attachments_enabled": TenantRule((_files, _antivirus), when=_IN_MEMOS),
    "memo_archive_selection_enabled": TenantRule(when=_IN_MEMOS),
    "memo_deposit_refund_enabled": TenantRule(when=_IN_MEMOS),
    "memo_format_enabled": TenantRule((_model("llm_model_memos"),), when=_IN_MEMOS),
    "budgets_enabled": TenantRule(),
    "staff_help_enabled": TenantRule((_model("llm_model_staff_help"),)),
    "timesheet_enabled": TenantRule(),
    "sales_enabled": TenantRule(),
    # Фото блюд — файлы отеля (spec 0047, pilot-copy.md «Образ с хранилищем файлов»).
    "room_service.enabled": TenantRule((_files,)),
    "table_booking.enabled": TenantRule(),
    "showroom.enabled": TenantRule(),
    "showroom.public_enabled": TenantRule(when=_IN_SHOWROOM),
    "showroom.assistant_enabled": TenantRule((_model("llm_model_showroom"),), when=_IN_SHOWROOM),
}

# Назначение шлюза → настройка его модели (ai/gateway/purposes.py). Каждую заданную модель
# строка «Модель» проверяет одним вызовом (issue, п. 3).
PURPOSE_MODEL_SETTING: Final[dict[LlmPurpose, str]] = {
    "guest": "llm_model",
    "mentor": "llm_model_mentor",
    "documents": "llm_model_documents",
    "showroom": "llm_model_showroom",
    "ideas": "llm_model_ideas",
    "memos": "llm_model_memos",
    "staff_help": "llm_model_staff_help",
}


@dataclass(frozen=True)
class PortLine:
    """Порт интеграции: строка таблицы и настройка выбора адаптера (None — адаптер один)."""

    name: str
    backend_setting: str | None


# Порты `shared/ports/` → строка. Fake — «выключено», живой адаптер — делом или `check()`.
PORT_LINES: Final[dict[str, PortLine]] = {
    "file_storage": PortLine("Хранилище файлов", "file_storage_backend"),
    "virus_scan": PortLine("Антивирус", "virus_scan_backend"),
    "web_push": PortLine("Уведомления на телефон", "staff_push_backend"),
    "pms": PortLine("PMS", "pms_backend"),
    "time_clock": PortLine("Учёт времени", "time_clock_backend"),
    "mailbox": PortLine("Почта отдела", "mailbox_backend"),
    "weather": PortLine("Погода", "weather_backend"),
    "exchange_rates": PortLine("Курс валют", "exchange_rates_backend"),
    "speech": PortLine("Речь", None),
    "accounting": PortLine("Выгрузка в 1С", None),
}

# Сервисы серверного compose-файла → какая строка за ними смотрит.
SERVICE_LINES: Final[dict[str, str]] = {
    "db": "База данных",
    "redis": "Redis",
    "app": "вся часть без --alerter: она идёт в этом контейнере",
    "worker": "Пульс воркера",
    "clamav": "Антивирус",
    "alerter": "часть --alerter: идёт в его контейнере",
    "cloudflared": "не здесь: deploy.sh ждёт его healthcheck, снаружи — curl /health/ready",
}


def tenant_flag(config: TenantConfig, path: str) -> bool:
    """Значение флага по пути `раздел.флаг`; раздела нет — выключен."""
    node: BaseModel | None = config
    *sections, flag = path.split(".")
    for section in sections:
        node = getattr(node, section)
        if node is None:
            return False
    return bool(getattr(node, flag))


def settings_contradictions(settings: Settings) -> list[Line]:
    """Противоречия настроек сервера; пустой список — их нет."""
    lines = [
        fail(flag.upper(), problem)
        for flag, needs in ENV_FLAG_NEEDS.items()
        if getattr(settings, flag)
        for need in needs
        if (problem := need(settings)) is not None
    ]
    if settings.staging_all_features and settings.sentry_environment == "pilot":
        lines.append(
            fail("STAGING_ALL_FEATURES", "включает всё из main — только staging, а здесь отель")
        )
    return lines


def tenant_contradictions(slug: str, config: TenantConfig, settings: Settings) -> list[Line]:
    """Противоречия флагов одного отеля с настройками сервера."""
    lines = [
        fail(f"{slug}: {path}", problem)
        for path, rule in TENANT_FLAG_RULES.items()
        if tenant_flag(config, path) and all(tenant_flag(config, other) for other in rule.when)
        for need in rule.needs
        if (problem := need(settings)) is not None
    ]
    if config.pms_source == "opera_report" and settings.pms_backend != "opera_report":
        lines.append(
            fail(
                f"{slug}: pms_source",
                "отель ждёт выгрузку Opera, а сервер её не принимает — PMS_BACKEND=opera_report",
            )
        )
    return lines
