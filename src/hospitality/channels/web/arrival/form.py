"""Анкета до заезда на странице ссылки заезда (spec 0104 §3): карточка в виде экрана входа.

Показывает поля, которые включил отель, и ничего — из присланного раньше: письмо могло
прийти на чужой адрес. Язык гостя неизвестен, поэтому подписи — на трёх языках в строку,
как поле комнаты на экране входа чата.

Это НЕ `<form>`: у формы без скрипта отправка — GET, и данные документа легли бы в адрес,
в историю телефона и в логи. Отправляет только скрипт — `fetch` с JSON-телом (он же щит от
кросс-доменной формы, #160). Названия стран даёт браузер (`Intl.DisplayNames`), страница
несёт только коды.
"""

from __future__ import annotations

import html
from collections.abc import Iterable
from pathlib import Path
from typing import Final

from hospitality.channels.common.consent import (
    CONSENT_LANGUAGES,
    CONSENT_VERSION,
    prearrival_consent_text,
)
from hospitality.channels.web import page
from hospitality.channels.web.arrival import texts
from hospitality.channels.web.styles import compact_css, compact_js, tight_html
from hospitality.modules.prearrival.api import (
    COUNTRY_CODES,
    DOCUMENT_FIELDS,
    LATIN_NAME_PATTERN,
    ArrivalTime,
    DocumentKind,
    PrearrivalField,
    PrearrivalForm,
    PrearrivalRequestOption,
)
from hospitality.platform.guest_chat_look import GuestChatLook
from hospitality.platform.legal import privacy_policy_url

# Адрес отправки — подпуть ссылки: токен в нём прячет та же маска логов и Sentry.
SUBMIT_PATH: Final = "/form"

_ASSETS: Final = Path(__file__).resolve().parent / "assets"
_CSS: Final = compact_css((_ASSETS / "form.css").read_text(encoding="utf-8"))
_JS: Final = compact_js((_ASSETS / "form.js").read_text(encoding="utf-8"))

_ARRIVAL_TIMES: Final[dict[ArrivalTime, str]] = {
    ArrivalTime.BEFORE_14: "14:00-ге дейін · До 14:00 · Before 14:00",
    ArrivalTime.FROM_14_TO_18: "14:00–18:00",
    ArrivalTime.FROM_18_TO_22: "18:00–22:00",
    ArrivalTime.AFTER_22: "22:00-ден кейін · После 22:00 · After 22:00",
    ArrivalTime.UNKNOWN: "Әзірге білмеймін · Пока не знаю · Not sure yet",
}
_DOCUMENT_KINDS: Final[dict[DocumentKind, str]] = {
    DocumentKind.PASSPORT: "Төлқұжат · Паспорт · Passport",
    DocumentKind.ID_CARD: "Жеке куәлік · Удостоверение личности · ID card",
}
_LABELS: Final[dict[PrearrivalField, str]] = {
    PrearrivalField.ARRIVAL_TIME: "Қашан келесіз? · Когда вы приедете? · When will you arrive?",
    PrearrivalField.REQUESTS: "Не дайындап қояйық? · Что подготовить? · What should we prepare?",
    PrearrivalField.LAST_NAME: "Тегі · Фамилия · Last name",
    PrearrivalField.FIRST_NAME: "Аты · Имя · First name",
    PrearrivalField.CITIZENSHIP: "Азаматтығы · Гражданство · Citizenship",
    PrearrivalField.BIRTH_DATE: "Туған күні · Дата рождения · Date of birth",
    PrearrivalField.DOCUMENT_KIND: "Құжат · Документ · Document",
    PrearrivalField.DOCUMENT_NUMBER: "Құжат нөмірі · Номер документа · Document number",
}
_EMPTY_OPTION: Final = '<option value=""></option>'
# Поля документа; `pattern` — те же правила, что у схемы ответов (`form_schemas.py`),
# у номера — до снятия пробелов и дефисов и до заглавных.
_CONTROLS: Final[dict[PrearrivalField, str]] = {
    PrearrivalField.LAST_NAME: '<input id="last_name" autocomplete="family-name" maxlength="60"'
    f' pattern="{html.escape(LATIN_NAME_PATTERN)}">',
    PrearrivalField.FIRST_NAME: '<input id="first_name" autocomplete="given-name" maxlength="60"'
    f' pattern="{html.escape(LATIN_NAME_PATTERN)}">',
    PrearrivalField.CITIZENSHIP: '<select id="citizenship" autocomplete="off" data-codes="'
    f'{" ".join(sorted(COUNTRY_CODES))}">{_EMPTY_OPTION}</select>',
    PrearrivalField.BIRTH_DATE: '<input id="birth_date" type="date" autocomplete="bday"'
    ' min="1900-01-01">',
    PrearrivalField.DOCUMENT_KIND: '<select id="document_kind" autocomplete="off">'
    + _EMPTY_OPTION
    + "".join(
        f'<option value="{kind.value}">{label}</option>' for kind, label in _DOCUMENT_KINDS.items()
    )
    + "</select>",
    PrearrivalField.DOCUMENT_NUMBER: '<input id="document_number" autocomplete="off"'
    ' autocapitalize="characters" maxlength="20" pattern="[A-Za-z0-9 \\-]{4,20}">',
}

_PAGE: Final = (
    tight_html(
        page._HEAD.replace("__CSS__", "__CSS__" + _CSS)
        + """<section class="gate"><div class="card prearrival"><h1>__TITLE__</h1>
<div id="questions"><p class="lead">__INVITE__</p>
__FIELDS__
<div class="consent">__CONSENT__</div>
<p class="field-error" id="form-error" role="alert" hidden></p>
<button type="button" class="cta" id="send">Жіберу · Отправить · Send</button>
<p class="lead">__RESEND__</p>
<p class="version">Келісім · Согласие · Consent """
        + CONSENT_VERSION
        + """</p></div>
<p class="lead" id="sent" role="status" tabindex="-1" hidden>__SENT__</p>
</div></section></div></div>
<script id="form-texts" type="application/json">__TEXTS__</script>"""
    )
    + "\n<script>\n"
    + _JS.replace("__SUBMIT_PATH__", SUBMIT_PATH)
    + "\n</script>\n</body>\n</html>\n"
)


def render(
    form: PrearrivalForm,
    *,
    title: str,
    hotel_name: str,
    tenant_slug: str,
    look: GuestChatLook | None,
    logo_url: str | None,
) -> str:
    """HTML анкеты; `title` — «{Отель} ждёт вас {дата}», та же строка, что без анкеты."""
    client_texts = {
        "incomplete": texts.FORM_INCOMPLETE,
        "invalid": texts.FORM_INVALID,
        "changed": texts.FORM_CHANGED,
        # Без «позвоните из номера»: до заезда номера у гостя ещё нет.
        "down": page._GATE_ERROR,
    }
    return (
        page._shell(
            _PAGE,
            hotel_name=hotel_name,
            subtitle="",
            langs="",
            gate_hidden=False,
            look=look,
            logo_url=logo_url,
            tenant_slug=tenant_slug,
        )
        .replace("__APP__", "")
        .replace("__INVITE__", html.escape(texts.FORM_INVITE))
        .replace("__RESEND__", html.escape(texts.FORM_RESEND))
        .replace("__SENT__", html.escape(texts.FORM_SENT))
        .replace("__CONSENT__", _consent_html(tenant_slug))
        .replace("__TEXTS__", page._json(client_texts))
        # Слова отеля — последними: маркеры выше они не зацепят.
        .replace("__TITLE__", html.escape(title))
        .replace("__FIELDS__", _fields_html(form))
    )


def _fields_html(form: PrearrivalForm) -> str:
    parts = []
    if PrearrivalField.ARRIVAL_TIME in form.fields:
        # «Пока не знаю» отмечено сразу: ответ честный, и лишней ошибки «не выбрано» нет.
        parts.append(
            _choices(
                PrearrivalField.ARRIVAL_TIME,
                "radio",
                (
                    (slot.value, label, slot is ArrivalTime.UNKNOWN)
                    for slot, label in _ARRIVAL_TIMES.items()
                ),
            )
        )
    if PrearrivalField.REQUESTS in form.fields:
        parts.append(
            _choices(
                PrearrivalField.REQUESTS,
                "checkbox",
                ((option.key, _option_label(option), False) for option in form.request_options),
            )
        )
    if PrearrivalField.LAST_NAME in form.fields:
        controls = "".join(
            f'<label for="{name.value}">{_LABELS[name]}</label>{_CONTROLS[name]}'
            for name in DOCUMENT_FIELDS
        )
        parts.append(
            f'<fieldset id="document"><legend>{html.escape(texts.FORM_DOCUMENT)}</legend>'
            f'<p class="lead">{html.escape(texts.FORM_DOCUMENT_OPTIONAL)}</p>{controls}'
            f'<p class="lead">{html.escape(texts.FORM_NO_PHOTO)}</p></fieldset>'
        )
    return "".join(parts)


def _choices(name: PrearrivalField, kind: str, options: Iterable[tuple[str, str, bool]]) -> str:
    rows = "".join(
        f'<label class="option"><input type="{kind}" name="{name.value}" '
        f'value="{html.escape(value)}"{" checked" if checked else ""}>'
        f"<span>{html.escape(label)}</span></label>"
        for value, label, checked in options
    )
    return f"<fieldset><legend>{_LABELS[name]}</legend>{rows}</fieldset>"


def _option_label(option: PrearrivalRequestOption) -> str:
    """Слова отеля на языках, на которых он их написал, — в порядке канона согласия."""
    return " · ".join(filter(None, (option.text.kk, option.text.ru, option.text.en)))


def _consent_html(tenant_slug: str) -> str:
    """Согласие на трёх языках; ссылка на политику отеля — живая (канон `page._consent_html`)."""
    url = html.escape(privacy_policy_url(tenant_slug=tenant_slug))
    link = f'<a href="{url}" target="_blank" rel="noopener">{url}</a>'
    return "".join(
        "<p>"
        + html.escape(prearrival_consent_text(code, tenant_slug=tenant_slug)).replace(url, link)
        + "</p>"
        for code in CONSENT_LANGUAGES
    )
