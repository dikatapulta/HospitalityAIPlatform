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
from hospitality.shared.staging_features import staging_contour_refusals
from hospitality.tools.release_check_table import Line, fail, off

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


def _operator_panel_not_on_hotel(settings: Settings) -> str | None:
    if settings.sentry_environment == "pilot":
        return "панель оператора на сервере отеля не включается (spec 0097 §7) — убрать из .env"
    return None


def _fake_is_training(settings: Settings) -> bool:
    """Fake — учебный режим только в dev и на staging по всем трём его признакам.

    Мерка та же, что у обезличивателя (`build_text_anonymizer`), а не метка `pilot`: её строку
    в `.env` сервера отеля могли забыть (#389).
    """
    return settings.sentry_environment == "dev" or not staging_contour_refusals(settings)


def _live(backend_setting: str, value: str, harm: str, also: str = "") -> Need:
    """Живой адаптер вместо Fake; `harm` — что Fake сделает на сервере отеля."""

    def need(settings: Settings) -> str | None:
        if getattr(settings, backend_setting) != "fake" or _fake_is_training(settings):
            return None
        return f"{harm} — {backend_setting.upper()}={value}{also}"

    return need


def _no_live_yet(flag: str, harm: str) -> Need:
    """Живого адаптера у функции ещё нет: включать её вне dev и staging нечем."""

    def need(settings: Settings) -> str | None:
        if _fake_is_training(settings):
            return None
        return f"{harm} — живого адаптера ещё нет, {flag.upper()}=false"

    return need


_live_news = _live("news_feed_backend", "rss", "отдел увидит выдуманные новости")
_live_mailbox = _live(
    "mailbox_backend", "imap_smtp", "письма считаются ушедшими, а адресат их не получает"
)
_live_speech = _live(
    "speech_backend",
    "local_http",
    "вместо ответа сотрудника — заготовленный текст, вместо голоса — гудки",
    " и профиль speech в COMPOSE_PROFILES (ops/speech/README.md)",
)


def _opera_reports(settings: Settings) -> str | None:
    if settings.pms_backend != "opera_report":
        return (
            "заезды берутся из отчёта Opera, а сервер его не принимает — PMS_BACKEND=opera_report"
        )
    return None


def _field_key(settings: Settings) -> str | None:
    if not settings.file_encryption_key.strip():
        return "анкету нечем зашифровать, приём откажет — FILE_ENCRYPTION_KEY (secrets.md, 2а)"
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
    "enable_operator_panel": (_operator_panel_not_on_hotel,),
    # Онлайн-оплата (spec 0112, ADR-037): с меткой `pilot` Fake не поднимается, без неё
    # «принимает» оплату без денег.
    "enable_online_payments": (
        _no_live_yet("enable_online_payments", "провайдер — Fake, настоящих денег он не берёт"),
    ),
    # «Продажи» (spec 0098, 0100). Лента календаря — своя страница этого же сервера.
    "enable_sales_calendar": (),
    "enable_sales_draft": (_model("llm_model_sales"),),
    "enable_sales_draft_from_letter": (
        _together_with("enable_sales_draft"),
        _no_live_yet(
            "enable_sales_draft_from_letter",
            "обезличиватель — Fake: незнакомые имена он пропускает, и письма модели не идут",
        ),
    ),
    # Без модели новости не оценены (pilot-copy.md называет её условием включения).
    "enable_sales_news": (_live_news, _model("llm_model_sales")),
    "enable_sales_market_report": (
        _no_live_yet("enable_sales_market_report", "настоящий отчёт STR не примется"),
    ),
    "enable_sales_payment_links": (_together_with("enable_online_payments"),),
}


@dataclass(frozen=True)
class TenantRule:
    """Флаг отеля: что ему нужно, при каких ещё флагах отеля правило действует и без каких из них
    он молча ничего не включает (`flags`).

    `off_without` — модель флага, включённого по умолчанию: его никто не включал руками, и пустая
    модель значит «выключено», а не «забыли ключ» (#1898)."""

    needs: tuple[Need, ...] = ()
    when: tuple[str, ...] = ()
    flags: tuple[str, ...] = ()
    off_without: str | None = None


_IN_MEMOS: Final = ("memos_enabled",)
_IN_SHOWROOM: Final = ("showroom.enabled",)
_IN_MENTOR: Final = ("mentor_enabled",)
_IN_HANDOVER: Final = ("shift_handover.enabled",)
_IN_COMPLAINTS: Final = ("complaints.enabled",)

# Флаги конфига отеля (`TenantConfig`, вложенные — через точку) → что им нужно.
TENANT_FLAG_RULES: Final[dict[str, TenantRule]] = {
    "city_guide_enabled": TenantRule(),
    "mentor_enabled": TenantRule((_model("llm_model_mentor"),)),
    # Урок и казахский ведёт та же модель; голос — сервис речи (spec 0110 §5, 0114, 0116).
    "mentor_lesson_enabled": TenantRule((_model("llm_model_mentor"),), when=_IN_MENTOR),
    "mentor_kazakh_enabled": TenantRule((_model("llm_model_mentor"),), when=_IN_MENTOR),
    "mentor_voice_enabled": TenantRule((_live_speech,), when=_IN_MENTOR),
    # Welcome-тренинг (spec 0118) — без модели и без `mentor_enabled`; фото курса — файлы отеля.
    "mentor_welcome_enabled": TenantRule((_files,)),
    "ideas_enabled": TenantRule((_model("llm_model_ideas"),)),
    "guest_feedback_enabled": TenantRule(),
    # Жалобы (spec 0119 §4): службу требует схема конфига; входы гостя без `enabled` пусты.
    "complaints.enabled": TenantRule(),
    "complaints.chat_enabled": TenantRule(when=_IN_COMPLAINTS),
    "complaints.form_enabled": TenantRule(when=_IN_COMPLAINTS),
    "memos_enabled": TenantRule(),
    "memo_acknowledgements_enabled": TenantRule(when=_IN_MEMOS),
    # Вложения к служебным запискам: антивирус — предусловие (#1743).
    "memo_attachments_enabled": TenantRule((_files, _antivirus), when=_IN_MEMOS),
    "memo_archive_selection_enabled": TenantRule(when=_IN_MEMOS),
    "memo_deposit_refund_enabled": TenantRule(when=_IN_MEMOS),
    "memo_revisions_enabled": TenantRule(when=_IN_MEMOS),
    # Отметка «Денежная записка» есть в черновике только с приёмом вложений (spec 0117 §3).
    "memo_routes_enabled": TenantRule(when=_IN_MEMOS, flags=("memo_attachments_enabled",)),
    "memo_payout_routes_enabled": TenantRule(when=_IN_MEMOS),
    "memo_format_enabled": TenantRule(when=_IN_MEMOS, off_without="llm_model_memos"),
    "budgets_enabled": TenantRule(),
    "staff_help_enabled": TenantRule((_model("llm_model_staff_help"),)),
    "timesheet_enabled": TenantRule(),
    "sales_enabled": TenantRule(),
    # «Ответы на отзывы» (spec 0111 §4): без модели черновик не пишется.
    "review_replies.enabled": TenantRule((_model("llm_model_reviews"),)),
    # Фото блюд — файлы отеля (spec 0047, pilot-copy.md «Образ с хранилищем файлов»).
    "room_service.enabled": TenantRule((_files,)),
    "table_booking.enabled": TenantRule(),
    "showroom.enabled": TenantRule(),
    "showroom.public_enabled": TenantRule(when=_IN_SHOWROOM),
    "showroom.assistant_enabled": TenantRule(when=_IN_SHOWROOM, off_without="llm_model_showroom"),
    # Самозаселение (spec 0101 §7, 0104): ссылки — из отчёта заездов, анкета — письмом
    # до заезда, ответы гостя — шифртекстом.
    "prearrival.links_enabled": TenantRule((_opera_reports,)),
    "prearrival.form_enabled": TenantRule((_live_mailbox, _field_key)),
    # Касса смены (spec 0103): своя база; банки требует схема конфига, суммы Opera — по кнопке.
    "shift_handover.enabled": TenantRule(),
    "shift_handover.signatures_enabled": TenantRule(when=_IN_HANDOVER),
    "shift_handover.colleague_confirm_enabled": TenantRule(when=_IN_HANDOVER),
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
    "sales": "llm_model_sales",
    "reviews": "llm_model_reviews",
    "complaints": "llm_model_complaints",
}


@dataclass(frozen=True)
class PortLine:
    """Порт интеграции: строка таблицы и настройка выбора адаптера (None — адаптер один).

    `answers` — что значит `check()` живого адаптера.
    """

    name: str
    backend_setting: str | None
    answers: str = "адаптер отвечает"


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
    "speech": PortLine("Речь", "speech_backend"),
    "accounting": PortLine("Выгрузка в 1С", None),
    "payments": PortLine("Онлайн-оплата", "payment_backend"),
    # Общего сервера у лент нет, `check()` всегда `True`: отказ ленты виден только на вкладке.
    "news_feed": PortLine(
        "Новости города",
        "news_feed_backend",
        "адаптер поднят, сами ленты не спрашивались — отказ пишет вкладка «Новости города»",
    ),
    "market_report": PortLine("Отчёт о рынке", None),
    "text_anonymizer": PortLine("Обезличивание писем", None),
}

# Файлы `shared/ports/` без своего порта: типы методов другого порта → чья строка за ними смотрит.
PORT_TYPE_FILES: Final[dict[str, str]] = {"pms_sales": "pms", "pms_rooming": "pms"}

# Сервисы серверного compose-файла → какая строка за ними смотрит.
SERVICE_LINES: Final[dict[str, str]] = {
    "db": "База данных",
    "redis": "Redis",
    "app": "вся часть без --alerter: она идёт в этом контейнере",
    "worker": "Пульс воркера",
    "clamav": "Антивирус",
    "speech": "Речь",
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


def _acts(config: TenantConfig, path: str) -> bool:
    """Флаг включён, и включены флаги, при которых его правило действует."""
    return all(tenant_flag(config, flag) for flag in (path, *TENANT_FLAG_RULES[path].when))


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
        if _acts(config, path)
        for need in rule.needs
        if (problem := need(settings)) is not None
    ]
    lines += [
        fail(f"{slug}: {path}", f"без флага отеля {other} ничего не включает")
        for path, rule in TENANT_FLAG_RULES.items()
        if _acts(config, path)
        for other in rule.flags
        if not tenant_flag(config, other)
    ]
    if config.pms_source == "opera_report" and settings.pms_backend != "opera_report":
        lines.append(
            fail(
                f"{slug}: pms_source",
                "отель ждёт выгрузку Opera, а сервер её не принимает — PMS_BACKEND=opera_report",
            )
        )
    # Ящики и письма до заезда — не флаги `*_enabled`, а молча не уходящая почта та же.
    mail = {
        "sales.mailboxes": config.sales_enabled and bool(config.sales.mailboxes),
        "prearrival.messages": config.prearrival.messages == "auto",
    }
    lines += [
        fail(f"{slug}: {path}", problem)
        for path, used in mail.items()
        if used and (problem := _live_mailbox(settings)) is not None
    ]
    return lines


def tenant_switched_off(slug: str, config: TenantConfig, settings: Settings) -> list[Line]:
    """Включённое по умолчанию, но без модели: строка «выключено», а не противоречие."""
    return [
        off(f"{slug}: {path}", f"{rule.off_without.upper()} пуст")
        for path, rule in TENANT_FLAG_RULES.items()
        if rule.off_without and _acts(config, path) and not getattr(settings, rule.off_without)
    ]
