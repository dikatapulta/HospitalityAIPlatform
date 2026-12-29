"""Раздел «Для бухгалтерии: листы для 1С» карточки запроса «Продаж» (spec 0100 §5, #1520).

Контекст шаблона `_sales_accounting.html`: кнопка листа — когда модуль соберёт его сейчас, иначе
строка, почему нет и что сделать. Раздела нет у того, у кого нет `transfer_accounting` в отделе
запроса (`accounting_state` → None). «Строки для акта» несут ФИО гостей: без `export_pd` кнопки
нет, строка подсказки называет полномочие. Надписи — запись founder-review PR этой задачи.
"""

from __future__ import annotations

from typing import Any, Final

from hospitality.modules.sales import api as sales_api

TITLE: Final = "Для бухгалтерии: листы для 1С"
INTRO: Final = (
    "Листы Excel для бухгалтера: он переносит их в 1С сам — загрузка в 1С не обещается. "
    "Номер счёта из 1С впишите в веху оплаты в разделе «Деньги»."
)
INVOICE_BUTTON: Final = "Данные счёта для 1С"
SALE_LINES_BUTTON: Final = "Строки для акта"
SALE_LINES_NOTE: Final = "Строки для акта — по номерам из списка гостей, с именами гостей."
_Invoice = sales_api.InvoiceProblem
_Sale = sales_api.SaleLinesProblem
INVOICE_HINTS: Final[dict[sales_api.InvoiceProblem, str]] = {
    _Invoice.NO_ACCEPTED: (
        "Данные счёта — по версии предложения, которую принял клиент: такой пока нет."
    ),
    _Invoice.NO_PAYER: "У запроса не назван ни заказчик, ни плательщик — назовите его выше.",
    _Invoice.NO_REQUISITES: "У плательщика не внесены реквизиты для счёта.",
    _Invoice.UNVERIFIED: (
        "Реквизиты плательщика не проверены бухгалтером: без проверки данные счёта не собираются."
    ),
}
SALE_LINES_HINTS: Final[dict[sales_api.SaleLinesProblem, str]] = {
    _Sale.NO_ACCEPTED: "Строки для акта — по принятой клиентом версии предложения: такой пока нет.",
    _Sale.NO_ROOMS: "В принятой версии нет номеров — акт по «Данным счёта».",
    _Sale.NOT_DEPARTED: "Строки для акта — после выезда гостей, с {departure}.",
    _Sale.NO_GUEST_LIST: "Строки для акта собираются по списку гостей — его ещё не загрузили.",
    _Sale.COMP_OR_DISCOUNT: (
        "В принятой версии есть бесплатные номера или скидка на номера — по гостям цену "
        "не разложить. Акт — по «Данным счёта»."
    ),
    _Sale.UNMATCHED: (
        "Строки списка гостей {lines} не совпадают с номерами принятой версии по типу "
        "или датам — поправьте список или версию."
    ),
    _Sale.TOO_MANY_ROOMS: (
        "По списку гостей номеров одного типа больше, чем в принятой версии — поправьте "
        "список или версию."
    ),
}
NO_EXPORT_PD: Final = (
    "В строках для акта — имена гостей: скачивает тот, у кого есть право скачивать "
    "персональные данные (руководитель отдела)."
)


def _sale_lines_hint(state: sales_api.AccountingState) -> str | None:
    if state.sale_lines_problem is None:
        return None if state.sale_lines_allowed else NO_EXPORT_PD
    return SALE_LINES_HINTS[state.sale_lines_problem].format(
        departure=f"{state.departure:%d.%m.%Y}" if state.departure else "",
        lines=", ".join(str(line) for line in state.lines_off),
    )


async def card_accounting(
    read: sales_api.InquiryRead, actor: sales_api.SalesActor, *, base: str
) -> dict[str, Any] | None:
    """Раздел карточки; None — сотруднику листы для 1С не положены."""
    state = await sales_api.accounting_state(actor, read.id)
    if state is None:
        return None
    invoice_ready = state.invoice_problem is None and state.accepted_quote_id is not None
    sale_ready = state.sale_lines_problem is None and state.sale_lines_allowed
    return {
        "title": TITLE,
        "intro": INTRO,
        "invoice_label": INVOICE_BUTTON,
        "invoice_href": f"{base}/quotes/{state.accepted_quote_id}/invoice-data"
        if invoice_ready
        else None,
        "invoice_hint": INVOICE_HINTS[state.invoice_problem] if state.invoice_problem else None,
        "sale_lines_label": SALE_LINES_BUTTON,
        "sale_lines_href": f"{base}/inquiries/{read.id}/sale-lines" if sale_ready else None,
        "sale_lines_hint": _sale_lines_hint(state),
        "sale_lines_note": SALE_LINES_NOTE,
    }
