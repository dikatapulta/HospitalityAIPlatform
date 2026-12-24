"""Канонический логгер платформы (Task 0007, FOUNDATION §10.1–10.2, P-10, P-12).

Единственный способ логировать в проекте:

    from hospitality.shared.logging import get_logger

    logger = get_logger(module=__name__)
    logger.info("guest_checked_in", guest_id=guest_id)

Каждая запись — одна строка JSON в stdout с обязательными полями §10.1:
``timestamp``, ``level``, ``tenant_id``, ``correlation_id``, ``trace_id``,
``module``, ``event`` плюс произвольный контекст. ``correlation_id`` попадает
в записи автоматически из contextvars, привязанных CorrelationIdMiddleware;
``tenant_id`` — из контекста тенанта (``tenant_context`` /
``TenantContextMiddleware``, см. ``shared/tenancy.py``); вне контекста тенанта
поле равно null. ``trace_id`` заполнит трассировка OpenTelemetry (§10.3) —
до тех пор null: схема записи зафиксирована сразу, чтобы не менять формат
задним числом.

``configure_logging()`` перенастраивает и стандартный ``logging``, поэтому логи
uvicorn и сторонних библиотек выходят тем же JSON через тот же обработчик.
Access-log uvicorn выключен: канонический след запроса — событие
``http_request`` из CorrelationIdMiddleware (в нём есть correlation id,
у uvicorn — нет).
"""

from __future__ import annotations

import logging
import re
import sys
from typing import Any, Final

import structlog
from structlog.typing import EventDict, WrappedLogger

# Поля §10.1, обязанные присутствовать в каждой записи — в том числе вне
# HTTP-контекста (старт приложения, фоновая задача, тест), где contextvars пусты.
_REQUIRED_CONTEXT_FIELDS = ("tenant_id", "correlation_id", "trace_id", "module")

# Секреты, живущие в пути URL (§11). Путь запроса пишет access-log
# (`http_request`) и кладёт в событие Sentry-интеграция Starlette, поэтому
# креденшел в пути утекает в оба места — тот же мотив, что у глушения httpx
# ниже (токен Telegram-бота — часть пути к Bot API, issue #63). Маршрут в логе
# обязан остаться читаемым: маскируется ровно секретный сегмент, не весь путь.
# Новый секрет в пути — новая строка здесь и тест рядом.
_SECRET_PATH_PATTERNS: Final = (
    # Токен bind-ссылки с листка гостю: /w/{slug}/b/{token}[/session] (spec 0033 §6).
    # Токен — многоразовый пропуск в чат гостя до выезда, а не идентификатор.
    re.compile(r"(/w/[^/]+/b/)[^/?#]+"),
    # Токен ссылки-приглашения сотрудника: /staff/invite/{token} (spec 0033 §3.4).
    # Живёт 72 часа и заводит учётку с ролью — секрет более ценный, чем гостевой.
    re.compile(r"(/staff/invite/)[^/?#]+"),
    # Токен ссылки нового пароля: /staff/reset/{token} (spec 0044 §4). Сутки
    # даёт задать пароль готовой учётке — секрет того же класса, что инвайт.
    re.compile(r"(/staff/reset/)[^/?#]+"),
    # Токен ленты календаря «Продаж»: /staff/{slug}/sales/calendar/{token}.ics (spec 0100 §9).
    # Бессрочный пропуск к срокам сотрудника, пока он не отозвал ссылку.
    re.compile(r"(/staff/[^/?#]+/sales/calendar/)[^/?#]+"),
    # Токен Telegram-бота в адресе Bot API: …/bot<id>:<секрет>/<метод> (#433).
    # Путь ИСХОДЯЩИЙ: в Sentry и JSON-лог он приезжает текстом исключения httpx
    # и строкой лога (`error=str(error)`), а не путём запроса. Форма `<цифры>:` — у любого
    # токена Bot API; без неё маска задевала бы обычные `/bot…` в тексте.
    re.compile(r"(/bot)\d+:[^/?#\s'\"]+"),
)

# Чем заменяется секретный сегмент: видно, что он был, но не какой.
SECRET_PLACEHOLDER: Final = "***"  # noqa: S105 — маска, не секрет


def redact_secrets_in_path(path: str) -> str:
    """Замаскировать секретные сегменты в пути (или полном URL) перед логированием.

    Зовут точки, где путь запроса покидает процесс: access-log
    (`CorrelationIdMiddleware`), `before_send` Sentry — там путь приходит
    сразу несколькими полями события (их перечень — в `sentry.py`) — и каждое
    строковое поле JSON-лога (`_redact_secrets_in_values`, #485). Путь без
    секретов возвращается как есть, поэтому вызов безопасно ставить на всякий
    путь.
    """
    for pattern in _SECRET_PATH_PATTERNS:
        # Замена функцией, а не шаблоном: плейсхолдер — обычная строка, и
        # обратный слэш в нём не должен однажды молча стать ссылкой на группу.
        path = pattern.sub(lambda match: match.group(1) + SECRET_PLACEHOLDER, path)
    return path


def _redact_secrets_in_values(
    _logger: WrappedLogger, _method_name: str, event_dict: EventDict
) -> EventDict:
    """Страховка: секрет в пути — в любом строковом поле записи, не только в ``path``.

    Токен Telegram-бота закрыт у источника — отправители Bot API не кладут адрес
    в исключение (#485); здесь ловится следующий такой же: ``error=str(error)``
    чужого исключения и трейсбек ``exception`` (его уже собрал ``format_exc_info``) —
    те же стоки, что маска Sentry закрывает в ``before_send``. Проход — по верхнему
    уровню записи: секрет несут строки ``error`` и ``exception``.
    """
    for key, value in event_dict.items():
        if isinstance(value, str):
            event_dict[key] = redact_secrets_in_path(value)
    return event_dict


def _ensure_required_fields(
    _logger: WrappedLogger, _method_name: str, event_dict: EventDict
) -> EventDict:
    for field in _REQUIRED_CONTEXT_FIELDS:
        event_dict.setdefault(field, None)
    return event_dict


def _add_module_from_stdlib_record(
    _logger: WrappedLogger, _method_name: str, event_dict: EventDict
) -> EventDict:
    # Логи сторонних библиотек идут через stdlib logging и не знают про наше
    # поле module — берём его из имени stdlib-логгера ("uvicorn.error" и т.п.).
    record: logging.LogRecord | None = event_dict.get("_record")
    if record is not None:
        event_dict.setdefault("module", record.name)
    return event_dict


def _wrap_for_formatter(
    logger: WrappedLogger, method_name: str, event_dict: EventDict
) -> tuple[tuple[EventDict], dict[str, Any]]:
    """``ProcessorFormatter.wrap_for_formatter`` плюс ``exc_info`` в запись stdlib (#411).

    Штатная обёртка оставляет ``exc_info`` внутри словаря события: трейсбек в JSON
    рендерит ``format_exc_info`` форматтера, а ``LogRecord.exc_info`` остаётся
    ``None``. Sentry берёт исключение только оттуда — и ``logger.error(...,
    exc_info=True)`` фоновых задач приходил событием без типа, текста и трассы
    (``logger.exception`` не страдал: stdlib ставит ``exc_info`` сам). Здесь обе
    формы равны. Трейсбек в JSON-логе остаётся один: форматтер берёт исключение
    из словаря, а у своей копии записи ``exc_info`` снимает (``keep_exc_info=False``).
    """
    args, kwargs = structlog.stdlib.ProcessorFormatter.wrap_for_formatter(
        logger, method_name, event_dict
    )
    stdlib_kwargs: dict[str, Any] = dict(kwargs)
    exc_info = event_dict.get("exc_info")
    if exc_info:
        stdlib_kwargs["exc_info"] = exc_info
    return args, stdlib_kwargs


# Общая часть конвейера structlog-логов и логов сторонних библиотек:
# одинаковые записи независимо от источника (P-12).
_shared_processors: list[structlog.typing.Processor] = [
    structlog.contextvars.merge_contextvars,
    structlog.stdlib.add_log_level,
    structlog.processors.TimeStamper(fmt="iso", utc=True, key="timestamp"),
    _add_module_from_stdlib_record,
    _ensure_required_fields,
]


def configure_logging(level: str = "INFO") -> None:
    """Настроить JSON-логирование процесса. Идемпотентно: повторный вызов
    заменяет конфигурацию, а не дублирует обработчики."""
    structlog.configure(
        processors=[
            *_shared_processors,
            _wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=_shared_processors,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.format_exc_info,
            _redact_secrets_in_values,
            structlog.processors.JSONRenderer(),
        ],
    )
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    root_logger.handlers = [handler]
    root_logger.setLevel(level.upper())

    # Логи uvicorn — через общий корневой обработчик (тот же JSON).
    for logger_name in ("uvicorn", "uvicorn.error"):
        uvicorn_logger = logging.getLogger(logger_name)
        uvicorn_logger.handlers = []
        uvicorn_logger.propagate = True

    # Access-log uvicorn выключен: его заменяет событие http_request
    # из CorrelationIdMiddleware (см. docstring модуля).
    access_logger = logging.getLogger("uvicorn.access")
    access_logger.handlers = []
    access_logger.propagate = False

    # httpx на INFO логирует полный URL исходящего запроса. У Telegram Bot API
    # токен бота — часть пути (`/bot<ТОКЕН>/sendMessage`), поэтому на INFO секрет
    # утёк бы в логи открытым текстом (FOUNDATION §11). Глушим до WARNING
    # независимо от уровня приложения: наш канонический след исходящих вызовов —
    # структурные события адаптеров, а не сырой URL httpx.
    logging.getLogger("httpx").setLevel(logging.WARNING)


def get_logger(module: str) -> structlog.stdlib.BoundLogger:
    """Канонический способ получить логгер: ``get_logger(module=__name__)``."""
    return structlog.stdlib.get_logger(module, module=module)
