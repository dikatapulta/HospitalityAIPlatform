"""Страница формы жалобы без кода (spec 0119 §6): анкета в виде переписки, стили — чата.

Язык — телефона (`Accept-Language`), дальше — выбор гостя в шапке: каждая надпись едет на трёх
языках, чужие прячет CSS по `html[lang]`, поэтому смена языка не стирает набранное. Это НЕ
`<form>`: у формы без скрипта отправка — GET, и слова гостя легли бы в адрес и в логи (канон
`arrival/form.py`). Отправляет только скрипт, одним запросом с фото.

Страница ничего не знает о госте: ни проживания, ни прежних жалоб (ADR-039 п. 1).
"""

from __future__ import annotations

import html
import re
from pathlib import Path
from typing import Final

from hospitality.channels.common.consent import (
    CONSENT_LANGUAGES,
    CONSENT_VERSION,
    complaint_consent_text,
    normalize_language,
)
from hospitality.channels.web import page
from hospitality.channels.web.complaint import texts
from hospitality.channels.web.complaint.hotel import ComplaintForm
from hospitality.channels.web.photos.widget import PHOTO_TEXTS
from hospitality.channels.web.styles import compact_css, compact_js, tight_html
from hospitality.modules.feedback import api as feedback_api
from hospitality.platform.guest_chat_look import GuestChatLook
from hospitality.platform.legal import privacy_policy_url

# Язык телефона не из трёх — английский, как у чата (`assets/chat.js`).
FALLBACK_LANGUAGE: Final = "en"

# Ответ на «Где»: значения, которых не бывает у ключа места (тот — строчными буквами).
WHERE_ROOM: Final = "ROOM"
WHERE_OTHER: Final = "OTHER"

HEADERS: Final = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"}
# Ключ страницы для лимита по устройству; заголовок — он же щит от чужой формы: с другого
# сайта браузер его без разрешения не пошлёт (#160).
DEVICE_HEADER: Final = "X-Complaint-Device"

_ASSETS: Final = Path(__file__).resolve().parent / "assets"
_CSS: Final = compact_css((_ASSETS / "form.css").read_text(encoding="utf-8"))
_JS: Final = compact_js(
    (_ASSETS / "form.js")
    .read_text(encoding="utf-8")
    .replace("__MAX_PHOTOS__", str(feedback_api.MAX_COMPLAINT_PHOTOS))
    .replace("__DEVICE_HEADER__", DEVICE_HEADER)
)

_AVATAR: Final = '<span class="ava" aria-hidden="true">__MARK__</span>'
_PHOTOS: Final = f"""<p class="msg outbound">__PHOTOS_LEAD__{_AVATAR}</p>
<div class="answer">
  <div class="shots" id="shots"></div>
  <button type="button" class="add" id="add-photo">
    <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 8h3l2-3h6l2 3h3v11H4z"/>
    <circle cx="12" cy="13" r="3.5"/></svg><span>__ADD_PHOTO__</span></button>
  <input type="file" id="photo-file" accept="image/jpeg,image/png,image/webp" multiple hidden>
  <span id="remove-label" hidden>__REMOVE_PHOTO__</span>
</div>"""

_PAGE: Final = (
    tight_html(
        page._HEAD.replace("__CSS__", "__CSS__" + _CSS)
        + f"""<main id="log" class="complaint">
<div id="questions">
<label class="msg outbound" for="words">__START__{_AVATAR}</label>
<div class="answer">
  <textarea id="words" rows="4" maxlength="{feedback_api.COMPLAINT_TEXT_MAX_CHARS}"
    aria-describedby="words-error"></textarea>
  <p class="field-error" id="words-error" role="alert" hidden>__EMPTY__</p>
</div>
<label class="msg outbound" for="where">__WHERE__{_AVATAR}</label>
<div class="answer"><select id="where">__PLACES__</select></div>
<label class="msg outbound" for="contact">__CONTACT__{_AVATAR}</label>
<div class="answer"><input id="contact" autocomplete="off"
  maxlength="{feedback_api.COMPLAINT_CONTACT_MAX_CHARS}"></div>
__PHOTOS__
<div class="trap" aria-hidden="true"><label for="website">Website</label>
  <input id="website" tabindex="-1" autocomplete="off"></div>
<section class="card">
  <div class="consent">__CONSENT__</div>
  <p class="field-error" id="bad-photo" role="alert" hidden>__BAD_PHOTO__</p>
  <p class="field-error" id="failed" role="alert" hidden>__FAILED__</p>
  <button type="button" class="cta" id="send">__SEND__</button>
  <p class="version">Келісім · Согласие · Consent {CONSENT_VERSION}</p>
</section>
</div>
<div id="done" role="status" tabindex="-1" hidden>
  <p class="msg outbound" id="emergency" hidden><span id="emergency-text"></span>{_AVATAR}</p>
  <p class="msg outbound">__ACCEPTED__{_AVATAR}</p>
</div>
</main></div></div>"""
    )
    + "\n<script>\n"
    + _JS
    + "\n</script>\n</body>\n</html>\n"
)

_CLOSED: Final = tight_html(
    """<section class="gate"><div class="card"><h1>__TITLE__</h1>
<p class="lead">__TEXT__</p></div></section></div></div></body></html>"""
)


def pick_language(accept_language: str | None) -> str:
    """Первый из языков телефона, на котором есть тексты; порядок `q` браузеры уже соблюдают."""
    for item in (accept_language or "").split(","):
        code = normalize_language(item.split(";")[0])
        if code is not None:
            return code
    return FALLBACK_LANGUAGE


def render(
    form: ComplaintForm,
    *,
    language: str,
    hotel_name: str,
    tenant_slug: str,
    look: GuestChatLook | None,
    logo_url: str | None,
    photos: bool,
) -> str:
    phone = form.reception_phone
    start, failed = (
        (texts.START, texts.FAILED) if phone else (texts.START_NO_PHONE, texts.FAILED_NO_PHONE)
    )
    return (
        page._shell(
            _PAGE.replace("__PHOTOS__", tight_html(_PHOTOS) if photos else ""),
            hotel_name=hotel_name,
            subtitle=_each(texts.SUBTITLE),
            langs=page._LANGS,
            gate_hidden=False,
            look=look,
            logo_url=logo_url,
            tenant_slug=tenant_slug,
        )
        .replace('<html lang="en">', f'<html lang="{language}">', 1)
        .replace("__APP__", "")
        .replace("__EMPTY__", _each(texts.EMPTY))
        .replace("__WHERE__", _each(texts.WHERE))
        .replace("__CONTACT__", _each(texts.CONTACT))
        .replace("__PHOTOS_LEAD__", _each(texts.PHOTOS))
        .replace("__ADD_PHOTO__", _each(texts.ADD_PHOTO))
        .replace("__REMOVE_PHOTO__", _each(texts.REMOVE_PHOTO))
        .replace("__BAD_PHOTO__", _each(PHOTO_TEXTS["photo_rejected"]))
        .replace("__SEND__", _each(texts.SEND))
        .replace(
            "__ACCEPTED__",
            _each(texts.ACCEPTED).replace("{number}", "<span data-number></span>"),
        )
        .replace("__CONSENT__", _consent_html(tenant_slug))
        # Слова отеля — последними: маркеры выше они не зацепят.
        .replace("__START__", _each(start).replace("{phone}", _phone_html(phone)))
        .replace("__FAILED__", _each(failed).replace("{phone}", _phone_html(phone)))
        .replace("__PLACES__", _places_html(form, language))
    )


def render_closed(
    phone: str | None, *, hotel_name: str, look: GuestChatLook | None, logo_url: str | None
) -> str:
    """Форму выключили или места больше нет, а QR ещё висит: куда идти, а не JSON с ошибкой."""
    title = "\n".join(texts.SUBTITLE[code] for code in CONSENT_LANGUAGES)
    return (
        page.render_card(_CLOSED, hotel_name=hotel_name, look=look, logo_url=logo_url)
        .replace("__TITLE__", html.escape(title))
        .replace("__TEXT__", html.escape(texts.closed(phone)))
    )


def _each(text: texts.Localized) -> str:
    """Надпись на трёх языках: видна та, чей язык у страницы (`form.css`)."""
    return "".join(
        f'<span lang="{code}" data-l="{code}">{html.escape(text[code])}</span>'
        for code in CONSENT_LANGUAGES
    )


def _phone_html(phone: str | None) -> str:
    """Телефон — касанием; отель пишет его свободной строкой, в `tel:` идут только цифры и «+»."""
    if not phone:
        return ""
    dial = re.sub(r"[^\d+]", "", phone)
    label = html.escape(phone)
    return f'<a href="tel:{dial}">{label}</a>' if dial else label


def _consent_html(tenant_slug: str) -> str:
    url = html.escape(privacy_policy_url(tenant_slug=tenant_slug))
    link = f'<a href="{url}" target="_blank" rel="noopener">{url}</a>'
    return "".join(
        f'<p lang="{code}" data-l="{code}">'
        + html.escape(complaint_consent_text(code, tenant_slug=tenant_slug)).replace(url, link)
        + "</p>"
        for code in CONSENT_LANGUAGES
    )


def _places_html(form: ComplaintForm, language: str) -> str:
    """Место из адреса QR выбрано сразу; остальные места отеля и «в другом месте» — ниже."""
    options: list[tuple[str, texts.Localized]] = []
    if form.room_number is not None:
        room = {code: text.replace("{room}", form.room_number) for code, text in texts.ROOM.items()}
        options.append((WHERE_ROOM, room))
    options.extend(
        (place.key, {code: place.names.text_for(code) for code in CONSENT_LANGUAGES})
        for place in form.places
    )
    options.append((WHERE_OTHER, texts.OTHER_PLACE))
    chosen = form.place_key or WHERE_ROOM
    return "".join(
        f'<option value="{html.escape(value)}"{" selected" if value == chosen else ""}'
        + "".join(f' data-{code}="{html.escape(label[code])}"' for code in CONSENT_LANGUAGES)
        + f">{html.escape(label[language])}</option>"
        for value, label in options
    )
