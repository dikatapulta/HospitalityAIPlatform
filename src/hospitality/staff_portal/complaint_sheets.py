"""«Листы QR» раздела «Жалобы» (spec 0119 §7, #1940): печатный лист на каждое место отеля.

QR ведёт в форму без кода заселения (`channels/web/complaint`). Мест в номерах здесь нет: там
уже висит QR чата, и на его экране кода стоит ссылка на ту же форму. Тексты листа — гостю,
поэтому их владелец — `channels/web/complaint/texts.py`.
"""

from __future__ import annotations

from typing import Any, Final

from fastapi import HTTPException

from hospitality.channels.common.consent import CONSENT_LANGUAGES
from hospitality.channels.web.complaint import texts
from hospitality.channels.web.complaint.hotel import form_is_on, form_url
from hospitality.platform.complaints_config import ComplaintPlace
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.staff_portal import checkin
from hospitality.staff_portal import complaint_rights as rights

# Два листа формата A5 на странице A4: видно с двух шагов, и бумаги вдвое меньше.
PER_PAGE: Final = 2


def sheets_context(staff: StaffContext, config: TenantConfig) -> dict[str, Any]:
    """Контекст `complaint_sheets.html`; форма гостю закрыта — 404."""
    if not form_is_on(config.complaints):
        raise HTTPException(status_code=404)
    cards = [_card(staff.tenant_slug, place) for place in config.complaints.places]
    return {
        "tenant_name": staff.tenant_name,
        "back_href": rights.list_path(staff.tenant_slug),
        "count": len(cards),
        "sheets": [cards[start : start + PER_PAGE] for start in range(0, len(cards), PER_PAGE)],
        "titles": [texts.SHEET_TITLE[code] for code in CONSENT_LANGUAGES],
        "hints": [texts.SHEET_HINT[code] for code in CONSENT_LANGUAGES],
    }


def _card(tenant_slug: str, place: ComplaintPlace) -> dict[str, str]:
    # «Лифт · Lift», а не «Лифт · Лифт · Lift»: названия на разных языках бывают одинаковы.
    names = dict.fromkeys(place.names.text_for(code) for code in CONSENT_LANGUAGES)
    return {
        "place": " · ".join(names),
        "qr_svg": checkin.qr_svg(form_url(tenant_slug, place.key)),
    }
