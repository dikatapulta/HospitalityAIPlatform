"""Браузерная обвязка страниц кабинета: заголовки, CSRF-щит форм, cookie, тексты отказов.

Выделено из `router.py` в PR F серии #48 (R-3): ровно те же правила нужны
второму роутеру страниц — анонимным страницам приглашения (`invites.py`), а
импорт из `router.py` замкнул бы цикл (`router.py` включает их роутер). Сами
контракты не менялись; их описание живёт в докстринге `router.py` (CSRF,
кэширование, CSP) и в README пакета.
"""

from __future__ import annotations

import re
from typing import Final
from urllib.parse import quote, urlencode, urlsplit

from fastapi import Request, Response
from fastapi.responses import HTMLResponse, PlainTextResponse

from hospitality.platform import staff_auth, staff_devices
from hospitality.platform.staff_auth import STAFF_SESSION_COOKIE
from hospitality.platform.staff_credentials import (
    ERR_AUTH_LOGIN_INVALID,
    ERR_AUTH_LOGIN_RATE_LIMITED,
)
from hospitality.platform.staff_password_policy import (
    ERR_AUTH_PASSWORD_GUESSABLE,
    ERR_AUTH_PASSWORD_TOO_SHORT,
)
from hospitality.shared.clientip import client_network
from hospitality.shared.config import get_settings
from hospitality.shared.errors import AppError
from hospitality.shared.hash_slots import ERR_HASH_BUSY
from hospitality.shared.humanize import plural
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

# Аутентифицированный HTML: не кэшировать нигде, не встраивать во фреймы
# (clickjacking на кнопках действий), не отдавать наружу путь страницы. CSP
# default-src 'self' — свой JS только файлом из /staff/static, inline и чужие
# источники запрещены (ревью PR #153: ужесточено с появлением своего JS).
#
# `Referrer-Policy: strict-origin`, а НЕ `no-referrer` (issue #164) — это не
# послабление, а единственное значение, при котором обе защиты работают разом:
#
# - `Referer` и так не унесёт секрет: `strict-origin` шлёт ОДИН источник, без
#   пути, поэтому токен приглашения `/staff/invite/{token}` наружу не уходит —
#   ровно то, ради чего ставился `no-referrer` (ревью PR #155/#159);
# - а вот `no-referrer` ломал вход: по Fetch (§ append a request Origin header)
#   запрос в режиме навигации — то есть ЛЮБАЯ отправка HTML-формы — при этой
#   политике обязан прислать `Origin: null`. Щит ниже видел непрозрачный
#   источник и отвечал 403 на собственные логин, логаут, заселение и принятие
#   приглашения. Кабинет не пускал никого; нашлось первым живым прогоном на
#   staging (#164) — httpx браузерную связку не воспроизводит.
#
# Обнулять `Origin` `strict-origin` умеет только при понижении https → http,
# чего у браузера не бывает: снаружи обе стороны https (TLS терминирует
# Cloudflare), локально обе — http. Кто пойдёт «ужесточать» обратно — сначала
# прочитайте `test_page_referrer_policy_does_not_null_form_origin`.
PAGE_HEADERS: Final[dict[str, str]] = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'",
    "Referrer-Policy": "strict-origin",
}
# Единственное послабление — картинки ещё и `blob:`, собранные скриптом страницы
# (`URL.createObjectURL`). Только «Товары и меню» (spec 0038 PR 7, `catalog_photo.js` — фото
# до загрузки) и демо «Забытые вещи» (#604, `demo_lost_found.js` — фото не покидает браузер);
# у печати записки с вложениями — своя строка ниже. blob-адрес создаёт только
# скрипт самой страницы, а скрипт по-прежнему — только файл `/staff/static`;
# inline и чужие источники закрыты, как везде.
PHOTO_PREVIEW_PAGE_CSP: Final = "default-src 'self'; img-src 'self' blob:; frame-ancestors 'none'"

# Образец подписи с фото (spec 0077 §4.1) лежит в самой странице `data:`-картинкой: отдельного
# адреса, по которому подпись можно скачать, нет. Только «Моя подпись», карточка записки и её
# печатный лист; скрипты и остальное закрыты, как везде.
SIGNATURE_PAGE_CSP: Final = "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'"

# Записка с вложениями — печать (#1879) и карточка отправленной (#1907): на одной странице и
# листы файлов, которые собрал `memo_file_sheets.js` (`blob:`), и подписи с фото (`data:`) —
# нужны оба послабления сразу.
SIGNATURE_AND_FILES_PAGE_CSP: Final = (
    "default-src 'self'; img-src 'self' blob: data:; frame-ancestors 'none'"
)

# Голос «Наставника» (spec 0110 §5): озвучка приходит ответом на POST и играется
# blob-адресом, который создаёт только `mentor_voice.js`. Только «Тренировка» и «Кодекс» и
# только у того, кому голос открыт; остальное закрыто, как везде.
VOICE_PAGE_CSP: Final = "default-src 'self'; media-src 'self' blob:; frame-ancestors 'none'"

# Код каталога ошибок (docs/runbooks/errors.md, R-8): JSON-действие кабинета
# отклонено CSRF-щитом (не-JSON Content-Type, нет Origin или он чужой).
ERR_STAFF_CSRF_REJECTED: Final = "ERR-AUTH-009"

# Сообщения форм аутентификации по кодам каталога ошибок: пользователю —
# по-русски и без деталей (тексты — spec 0037 §7). Один текст на «нет логина»
# и «неверный пароль» — перечисление логинов запрещено. ERR-AUTH-012 —
# подсказка формата: формат не секрет, а логин в русской раскладке — самая
# частая ошибка ввода.
AUTH_ERROR_MESSAGES: Final[dict[str, str]] = {
    staff_auth.ERR_AUTH_INVALID_CREDENTIALS: "Неверный логин или пароль.",
    ERR_AUTH_LOGIN_INVALID: (
        "Логин — латинские буквы и цифры, от 3 до 12 знаков, первой — буква. "
        "Проверьте раскладку клавиатуры."
    ),
    staff_auth.ERR_AUTH_USER_DEACTIVATED: (
        "Учётная запись деактивирована — обратитесь к менеджеру."
    ),
    # Решение 10.11 (#402, docs/founder-review): знакомое устройство лимит не запирает.
    ERR_AUTH_LOGIN_RATE_LIMITED: (
        "Слишком много неудачных попыток входа. Подождите несколько минут "
        "или войдите с устройства, на котором уже входили."
    ),
    # Место argon2 не освободилось (#1765): пароль не проверялся, бюджет цел.
    ERR_HASH_BUSY: "Сейчас много входов одновременно. Подождите минуту и попробуйте ещё раз.",
    ERR_AUTH_PASSWORD_TOO_SHORT: "Пароль должен быть не короче 8 символов.",
    # Текст #967 — решение по рекомендации окна, docs/founder-review.
    ERR_AUTH_PASSWORD_GUESSABLE: (
        "Такой пароль легко угадать. Придумайте другой — без имени, логина, "
        "названия отеля и города, не из одних цифр и не вроде qwerty. "
        "Проще всего — три-четыре слова, которые вы запомните."
    ),
}

# Cookie «отель этого браузера» (spec 0037 §3): общий вход `/staff/login` по
# нему ведёт сразу на страницу входа отеля. Значение — slug, не секрет;
# ставится только успешным входом, поэтому опечатка в коде не «залипает».
STAFF_HOTEL_COOKIE: Final = "staff_hotel"
_STAFF_HOTEL_COOKIE_MAX_AGE: Final = 365 * 86400

# Cookie знакомого устройства (spec 0033 §3.3, #402): токен, с которым лимит
# входа не запирает браузер, где по логину уже входили. Секрет — HttpOnly;
# выход её не стирает.
STAFF_DEVICE_COOKIE: Final = "staff_device"


def html_page(html: str, *, status_code: int = 200) -> HTMLResponse:
    """Единственный способ отдать HTML кабинета (заголовки — `PAGE_HEADERS`)."""
    return HTMLResponse(html, status_code=status_code, headers=PAGE_HEADERS)


def is_cross_origin(request: Request) -> bool:
    """CSRF-щит HTML-форм (докстринг `router.py`).

    `Origin` шлют все современные браузеры на POST; отсутствие заголовка
    (curl, смоук-тесты) не считается кросс-сайтом — это оборона в глубину
    поверх SameSite=Lax, а не единственная граница.

    Непрозрачный источник `Origin: null` (форма из песочного iframe, документ
    после кросс-доменного редиректа) — наоборот, ОТКАЗ, а не «источника нет»:
    значение подделывается, а на логине cookie-сессии ещё нет, поэтому
    SameSite не подстрахует (login-CSRF, #160). Своя страница `null` присылать
    не должна — за это отвечает `Referrer-Policy` в `PAGE_HEADERS` выше;
    прежняя политика присылала, и щит резал собственный вход (#164).
    """
    origin = request.headers.get("origin")
    if not origin:
        return False
    if origin == "null":
        return True
    return urlsplit(origin).netloc != request.headers.get("host", "")


def cross_origin_rejected(request: Request) -> Response:
    # Браузерная граница до чтения формы — вне конверта ошибок R-8 (осознанно):
    # это не API-ответ клиенту, а отказ навигации; диагноз — по лог-событию.
    # Сеть клиента, не адрес (#173): «одна сеть раз за разом или много разных» —
    # развилка рунбука errors.md; сам адрес — ПД и в лог не пишется.
    logger.warning(
        "staff.cross_origin_rejected",
        origin=request.headers.get("origin", ""),
        client_network=client_network(request),
    )
    return PlainTextResponse("Запрос отклонён: чужой источник (CSRF).", status_code=403)


def short_idle_phrase() -> str:
    """«после 15 минут без действий» — срок запирания короткой сессии словами
    (spec 0073 §4): подсказка формы входа и плашка сигнала говорят одно."""
    minutes = get_settings().staff_session_short_idle_minutes
    return f"после {minutes} {plural(minutes, 'минуты', 'минут', 'минут')} без действий"


def set_session_cookie(response: Response, token: str) -> None:
    """Cookie сессии кабинета — контракт ревью PR #148 (spec 0033 §3.3).

    Max-Age = absolute TTL: idle-срок и отзыв всё равно проверяет сервер на
    каждом запросе (`resolve_staff_session`) — атрибуты cookie не граница
    безопасности, как и в гостевом канале.
    """
    response.set_cookie(
        STAFF_SESSION_COOKIE,
        token,
        max_age=get_settings().staff_session_absolute_ttl_days * 86400,
        path="/staff",
        httponly=True,
        secure=True,
        samesite="lax",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(
        STAFF_SESSION_COOKIE, path="/staff", httponly=True, secure=True, samesite="lax"
    )


def set_hotel_cookie(response: Response, tenant_slug: str) -> None:
    """Запомнить отель браузера на год (spec 0037 §3). Выход её не стирает:
    следующий вход на общем компьютере начинается со страницы того же отеля."""
    response.set_cookie(
        STAFF_HOTEL_COOKIE,
        tenant_slug,
        max_age=_STAFF_HOTEL_COOKIE_MAX_AGE,
        path="/staff",
        httponly=True,
        secure=True,
        samesite="lax",
    )


def set_device_cookie(response: Response, device_token: str) -> None:
    """Токен знакомого устройства — каждым успешным входом: срок cookie
    продлевается вместе со сроком пары на сервере (`staff_devices`)."""
    response.set_cookie(
        STAFF_DEVICE_COOKIE,
        device_token,
        max_age=staff_devices.KNOWN_DEVICE_TTL_DAYS * 86400,
        path="/staff",
        httponly=True,
        secure=True,
        samesite="lax",
    )


def hotel_login_path(
    tenant_slug: str, *, switch: bool = False, next_path: str | None = None
) -> str:
    """Адрес страницы входа отеля; `switch` — признак «войти под другим
    логином» в обход 303 в кабинет (spec 0037 §3, ссылка с экрана 403);
    `next_path` — куда вернуть после входа (`safe_next` уже проверил).

    Slug экранируется: на 401 он приходит из пути запроса, а не из БД."""
    path = f"/staff/{quote(tenant_slug, safe='')}/login"
    query = {"switch": "1"} if switch else {}
    if next_path:
        query["next"] = next_path
    return f"{path}?{urlencode(query)}" if query else path


MAX_NEXT_CHARS: Final = 2000
_NEXT_SEGMENT = re.compile(r"[A-Za-z0-9._~-]+")
_NEXT_QUERY = re.compile(r"[!-~]*")  # видимые ASCII: без пробелов и служебных знаков
# Куда после входа не возвращают: сама форма входа и JSON-действия.
_NEXT_REFUSED: Final = frozenset({"login", "api"})


def safe_next(tenant_slug: str, value: str | None) -> str | None:
    """Адрес «вернуть после входа» (#1928) — только страница кабинета этого же отеля:
    `/staff/<отель>` и глубже. Иначе `None`, и вход ведёт как обычно.

    Вход — дверь, поэтому список узкий, а не «всё, кроме опасного»: путь — сегменты из
    латиницы, цифр и `._~-`, без пустых (`//`), без `.` и `..` (браузер свернул бы их в чужой
    отель) и без `%` (`%2e%2e` — те же `..`, `%2f` — косая черта); обратной косой черты и
    пробелов нет нигде, запрос после `?` — видимые ASCII. Чужой сайт, `//host`, `\\host`,
    `javascript:` и другой отель под это не подходят."""
    if not value or len(value) > MAX_NEXT_CHARS or "\\" in value:
        return None
    path, mark, query = value.partition("?")
    if mark and not _NEXT_QUERY.fullmatch(query):
        return None
    if not _NEXT_SEGMENT.fullmatch(tenant_slug) or set(tenant_slug) == {"."}:
        return None  # на 401 slug — из пути запроса
    home = f"/staff/{tenant_slug}"
    if path != home and not path.startswith(f"{home}/"):
        return None
    segments = path.removeprefix(home).split("/")[1:]
    if segments and segments[-1] == "":
        segments.pop()  # косая черта в конце
    if segments and segments[0] in _NEXT_REFUSED:
        return None
    for segment in segments:
        if not _NEXT_SEGMENT.fullmatch(segment) or set(segment) == {"."}:
            return None
    return value


def require_json_same_origin(request: Request) -> None:
    """CSRF-щит JSON-действий (докстринг `queue_api.py`); нарушение — 403 в конверте.

    В отличие от HTML-форм (`is_cross_origin`) отсутствующий Origin
    ЗДЕСЬ отказ: fetch шлёт Origin на POST всегда, а не-браузерным клиентам
    в кабинете делать нечего (сервисный API — `/api/v1/*` с токеном).

    Непрозрачный `Origin: null` — разбор в `is_cross_origin`; здесь
    он даёт тот же 403, пока `Host` есть (пустой `netloc` с ним не совпадёт).
    """
    _require_same_origin(request, "application/json")


def require_upload_same_origin(request: Request) -> None:
    """CSRF-щит загрузки файла из кабинета (фото товара, spec 0038 PR 7) — тот же 403.

    Тело — `multipart/form-data`: его чужой сайт отправить может (простой
    запрос CORS, без предварительной проверки), поэтому решает только Origin —
    тот же, что у JSON-действий, и так же обязателен.
    """
    _require_same_origin(request, "multipart/form-data")


def require_audio_same_origin(request: Request) -> None:
    """CSRF-щит записи голоса (spec 0110 §5): тело — сам звук `audio/*`, тот же 403.

    Не форма: multipart Starlette сбрасывает на диск, а звук на диск не пишется (ADR-035
    п. 9). Какой именно звук принят, решает порт речи (ERR-SPEECH-003); Origin обязателен.
    """
    _require_same_origin(request, "audio/*")


def _require_same_origin(request: Request, expected_content_type: str) -> None:
    content_type = request.headers.get("content-type", "")
    origin = request.headers.get("origin", "")
    # Сравнивается только netloc, БЕЗ схемы (осознанно, рекомендация 3 ревью
    # PR #154): за Cloudflare-туннелем uvicorn пока видит http (#149,
    # --proxy-headers), полное сравнение дало бы ложные 403 всем живым
    # пользователям staging. Downgrade-подмену http-Origin закрывают Secure
    # cookie + schemeful SameSite; ужесточить вместе с фиксом #149.
    same_origin = bool(origin) and urlsplit(origin).netloc == request.headers.get("host", "")
    sent = content_type.lower().partition(";")[0].strip()
    expected = (
        sent.startswith("audio/")
        if expected_content_type == "audio/*"
        else sent == expected_content_type
    )
    if not expected or not same_origin:
        logger.warning(
            "staff.action_csrf_rejected",
            content_type=content_type,
            origin=origin,
            client_network=client_network(request),
        )
        raise AppError(
            code=ERR_STAFF_CSRF_REJECTED,
            message=(
                f"Staff action requires {expected_content_type} and a same-origin Origin header"
            ),
            status_code=403,
        )
