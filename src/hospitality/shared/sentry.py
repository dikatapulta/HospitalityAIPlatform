"""Sentry — сбор необработанных ошибок (Task 0018, FOUNDATION §10.4, §10.12).

``init_sentry()`` вызывается из composition root'ов процессов —
``app.py`` (``create_app``), ``worker.py`` и ``tools/alerter.py`` (``main``,
алертер — с issue #229) — до сборки приложения.
Пустой ``SENTRY_DSN`` — Sentry выключен (канон «пустой секрет валиден», как
``ANTHROPIC_API_KEY``): dev/CI работают без внешнего сервиса.

Контекст события (§10.4 — «тенант, correlation id, модуль»): ``before_send``
переносит ``tenant_id`` и ``correlation_id`` из contextvars structlog в тэги
события. Один механизм покрывает оба процесса: в HTTP-запросе contextvars
биндят ``CorrelationIdMiddleware``/``TenantContextMiddleware`` (и намеренно
не снимают до конца запроса — см. docstring ``TenantContextMiddleware``),
в воркере — ``tenant_context()`` на каждое событие.

Что попадает в Sentry:

- необработанные исключения HTTP-процесса (интеграции Starlette/FastAPI,
  включаются автоматически) и падения процессов (``excepthook``);
- записи логов уровня ERROR (``LoggingIntegration``) — так ловятся
  «пойманные, но ненормальные» ошибки воркера (``worker_iteration_failed``
  и т.п.); дубль «исключение + его же ERROR-лог» схлопывает штатная
  ``DedupeIntegration``. С SDK 3.x интеграция логов сама не включается, и
  ``init_sentry`` подключает её явно: события от ERROR, крошки от INFO, как
  в 2.x, а сами логи в Sentry не уходят (``level=None``, #1216): у нас их
  место — stdout (§10.1). Исключение событие несёт и при
  ``logger.error(..., exc_info=True)``, не только при ``logger.exception``:
  его доносит до записи stdlib ``_wrap_for_formatter`` в ``shared/logging.py``
  (#411, до него такие события приходили без типа, текста и трассы).

Версия кода события (``release``) — тег образа из ``APP_IMAGE`` (#411,
``Settings.app_release``).

Ожидаемые ``AppError`` логируются на WARNING (``shared/errors.py``) и событий
не порождают — их диагностирует каталог ошибок (§10.5), а не трекер.
Трейсинг производительности не включается (OTel — Phase 1).

PII: что SDK собирает сам, задаёт ``DATA_COLLECTION`` — опция
``data_collection`` SDK 3.x (#1216). Её умолчание — собирать почти всё, поэтому
каждая категория названа явно и выключена; категорию, которой в словаре нет,
тест роняет при обновлении SDK. Чёрный список SDK по имени ключа (``auth``,
``token`` …) не знает про заголовки, которых ещё нет: адрес клиента приходит
заголовком края ``CF-Connecting-IP``, секрет вебхука Telegram — заголовком
``X-Telegram-Bot-Api-Secret-Token``, строка поиска — в ``query_string`` и
``referer`` (#972). Поэтому заголовки — белым списком
``_REQUEST_HEADERS_KEPT`` дважды: в ``data_collection`` и ещё раз в
``before_send``, который вдобавок стирает ``query_string`` и куки. Тело
запроса — сырой текст гостя до маскирования карт и Telegram-update целиком —
не отправляется вовсе: ``http_bodies=[]`` и ``max_request_body_size="never"``
(#433). Параметры SQL (``database_query_data``) — это и текст гостя: при
умолчании их несла бы крошка ``query`` каждого запроса к БД. Локальные
переменные фреймов не отправляются тоже — почему, см. у ``data_collection``
в ``init_sentry``.

Секреты в адресах (§11): ``before_send`` прогоняет ``redact_secrets_in_path``
по КАЖДОЙ строке события, а не по списку полей. Путь со секретом приезжает
многими полями — URL запроса, ``query_string``, заголовок ``referer`` (его нет
в списке чувствительных заголовков SDK), имя транзакции (до роутинга оно
берётся из сырого URL), текст исключения и строки логов в хлебных крошках
(токен бота: ``HTTPStatusError`` httpx несёт полный адрес Bot API, #433).
Список полей каждый раз оказывался неполным (ревью PR #155, #433, #485),
обход всего события — нет.

Исходящие запросы: интеграция httpx пишет в хлебные крошки полный адрес
каждого запроса, а в воркере крошки копятся (до 100) и уходят с любым
ERROR. Адрес подписки на веб-пуш — идентификатор телефона сотрудника
(docs/PII_REGISTRY.md) — не секрет известной формы, и маска его не узнает,
поэтому ``before_breadcrumb`` оставляет от адреса только схему и хост
(``strip_breadcrumb``, ревью PR #501, Н-4). Крошка Redis несёт ключ команды
и в ``message``, и в ``redis.key``, а ключ лимита по адресу — это адрес
клиента (``ratelimit:<ступень>:<окно>:<адрес>:…``); крошка пишется и при
недоступном Redis. От неё остаётся только имя команды (#972).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import sentry_sdk
import structlog
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.transport import Transport
from sentry_sdk.types import Breadcrumb, BreadcrumbHint, Event, Hint

from hospitality.shared.config import Settings
from hospitality.shared.logging import get_logger, redact_secrets_in_path

if TYPE_CHECKING:
    from sentry_sdk._types import DataCollectionUserOptions

logger = get_logger(module=__name__)

# Поля contextvars structlog (§10.1), которые становятся тэгами события.
_CONTEXT_TAG_FIELDS = ("tenant_id", "correlation_id")

# Заголовки запроса, которые доезжают до события (#972), — в нижнем регистре,
# как их отдаёт ASGI. Новый заголовок со значением, нужным для разбора, —
# строка здесь, после проверки, что в нём нет адреса, секрета или данных гостя.
_REQUEST_HEADERS_KEPT = frozenset({"host", "content-type", "content-length", "user-agent"})

# Что SDK собирает сам (#1216; исходники sentry-sdk 3.0.2, прочитаны 02.12.2026).
# Умолчание каждой категории — собирать; категория, которой здесь нет, роняет
# test_every_data_collection_category_is_named при обновлении SDK.
DATA_COLLECTION: DataCollectionUserOptions = {
    # Пользователь области и адрес клиента (`env.REMOTE_ADDR`, `user.ip_address`).
    "user_info": False,
    # Starlette кладёт куки в `request.cookies`; чёрный список SDK оставил бы
    # всё, что не похоже на секрет по имени.
    "cookies": {"mode": "off"},
    # Режим allowlist подменяет значение прочих заголовков на "[Filtered]", ключ
    # остаётся; ключи снимает `_strip_request`.
    "http_headers": {"request": {"mode": "allowlist", "terms": sorted(_REQUEST_HEADERS_KEPT)}},
    "http_bodies": [],
    "url_query_params": {"mode": "off"},
    # Параметры SQL — в том числе текст гостя (крошка `query`, поле `db.params`),
    # и значения команд Redis.
    "database_query_data": False,
    "stack_frame_variables": False,
    # Строки исходника вокруг строки фрейма — наш код, не данные; как в 2.x.
    "frame_context_lines": 5,
    # Интеграции Anthropic и OpenAI включаются сами: промпт — текст гостя.
    "gen_ai": {"inputs": False, "outputs": False},
    "mcp": {"inputs": False, "outputs": False},
    "graphql": {"document": False, "variables": False},
    "queues": False,
}


def strip_breadcrumb(crumb: Breadcrumb, _hint: BreadcrumbHint) -> Breadcrumb:
    """``before_breadcrumb``: исходящий запрос — схема и хост; Redis — без ключа."""
    data = crumb.get("data")
    if crumb.get("category") == "redis":
        crumb.pop("message", None)
        if isinstance(data, dict):
            data.pop("redis.key", None)
        return crumb
    if crumb.get("category") != "httplib" or not isinstance(data, dict):
        return crumb
    url = data.get("url")
    if isinstance(url, str):
        try:
            parts = urlsplit(url)
            data["url"] = f"{parts.scheme}://{parts.hostname or ''}"
        except ValueError:
            data["url"] = ""
    for field in ("http.query", "http.fragment"):
        data.pop(field, None)
    return crumb


def add_context_tags(event: Event, _hint: Hint) -> Event:
    """``before_send``: тэги tenant_id/correlation_id, запрос без лишних заголовков
    и строки запроса, маскирование секретов во всём событии."""
    context = structlog.contextvars.get_contextvars()
    tags = event.setdefault("tags", {})
    for field in _CONTEXT_TAG_FIELDS:
        value = context.get(field)
        if value is not None and field not in tags:
            tags[field] = value
    _strip_request(event)
    _redact_secrets_in_strings(event)
    return event


def _strip_request(event: Event) -> None:
    """Заголовки — только ``_REQUEST_HEADERS_KEPT``; ``query_string`` (#972)
    и куки (#1216) — прочь."""
    request = event.get("request")
    if not isinstance(request, dict):
        return
    headers = request.get("headers")
    if isinstance(headers, dict):
        request["headers"] = {
            name: value
            for name, value in headers.items()
            if isinstance(name, str) and name.lower() in _REQUEST_HEADERS_KEPT
        }
    request.pop("query_string", None)
    request.pop("cookies", None)


def _redact_secrets_in_strings(node: object) -> object:
    """Замаскировать секреты в каждой строке вложенной структуры, на месте.

    До ``before_send`` SDK уже сериализовал событие: внутри только словари,
    списки и скаляры. Ключи словарей не трогаем — секрет живёт в значениях.
    Шаблон маршрута в имени транзакции тоже проходит через маску:
    `/w/{tenant_slug}/b/***` — константа, соответствие маршруту 1:1 сохраняется.
    """
    if isinstance(node, str):
        return redact_secrets_in_path(node)
    if isinstance(node, dict):
        for key, value in node.items():
            node[key] = _redact_secrets_in_strings(value)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            node[index] = _redact_secrets_in_strings(value)
    elif isinstance(node, tuple):
        return [_redact_secrets_in_strings(value) for value in node]
    return node


def init_sentry(settings: Settings, *, transport: Transport | None = None) -> None:
    """Инициализировать Sentry процесса. ``transport`` переопределяют только
    тесты (in-memory перехват событий вместо сети)."""
    if not settings.sentry_dsn:
        logger.info("sentry_disabled")
        return
    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        environment=settings.sentry_environment,
        # Версия кода события — тег образа (#411): без неё событие не привязать
        # к коммиту. None — умолчание SDK (SENTRY_RELEASE, git), в образе пусто.
        release=settings.app_release or None,
        before_send=add_context_tags,
        before_breadcrumb=strip_breadcrumb,
        # Локальные переменные фреймов (`stack_frame_variables`) НЕ отправляем.
        # В стектрейсе каждого ASGI-фрейма лежит `scope` с сырым путём запроса, а у
        # обработчика — path-параметр `token` вложенным словарём; маскирование по
        # форме пути бессильно — там токен лежит голым значением (ревью PR #155).
        # Причина падения видна по трейсбеку и структурным логам, значения
        # переменных того не стоят: любой секрет, доехавший до фрейма, уехал бы
        # в трекер. Опция глобальная: локалов лишаются события ОБОИХ процессов,
        # в том числе ERROR-логи воркера (`worker_iteration_failed` и т.п.).
        data_collection=DATA_COLLECTION,
        # Тело запроса не отправляем (умолчание SDK — до 10 КБ): у гостя там
        # сырой текст сообщения, у вебхука Telegram — update с именем гостя (#433).
        # В 3.x тело выключает и `http_bodies=[]`; эта опция — вторым замком.
        max_request_body_size="never",
        # Стектрейс к событию без исключения (ERROR-лог) — умолчание 3.x; в 2.x
        # его не было, а задача переезда — без новых данных в Sentry (#1216).
        attach_stacktrace=False,
        # В 3.x интеграция логов сама не включается: без неё ERROR-логи воркера
        # не дают событий. `level=None` — сами логи в Sentry не шлём (их место —
        # stdout, §10.1); крошки от INFO и события от ERROR — как в 2.x.
        integrations=[
            LoggingIntegration(
                level=None, event_level=logging.ERROR, breadcrumb_level=logging.INFO
            )
        ],
        transport=transport,
    )
    logger.info(
        "sentry_enabled", environment=settings.sentry_environment, release=settings.app_release
    )
