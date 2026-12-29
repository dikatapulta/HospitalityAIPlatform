"""Ссылка на оплату вехи и возврат по ней в кабинете (spec 0100 §6, #1528) — вид для разделов
«Деньги» карточки и вкладки (`sales_money.py`).

У вехи: «Ссылка на оплату» выпускает, дальше адрес с «Скопировать ссылку» — клиенту её шлёт
менеджер сам — и «Отозвать ссылку»; строка состояния, если банк отказал, срок вышел или отозвать
не вышло. У поступления от ссылки: «Вернуть клиенту» — сумма и номер записки, затем окно
подтверждения действия под именем; провайдер не вернул — «Повторить возврат». Тексты — запись
founder-review `2026-12-25-pr1842-sales-payment-links.md`.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import timedelta
from typing import Any, Final

from hospitality.modules.sales import api as sales_api
from hospitality.platform.config import TenantConfig
from hospitality.shared.config import get_settings
from hospitality.staff_portal.sales_views import moment, money

State = sales_api.LinkState

ISSUE: Final = "Ссылка на оплату"
ISSUE_AGAIN: Final = "Новая ссылка на оплату"
ACTIVE: Final = "Ссылка на оплату {sum} · действует до {until}"
SEND_HINT: Final = (
    "Отправьте ссылку клиенту сами — письмом или в мессенджере. Оплата придёт поступлением: "
    "его ещё нужно отнести к вехе и подтвердить."
)
REVOKE_CONFIRM: Final = "Отозвать ссылку на {sum}? Клиент больше не сможет по ней заплатить."
REVOKE_FAILED: Final = (
    "Отозвать ссылку не удалось: до {until} клиент ещё может по ней заплатить. Предупредите его "
    "или попробуйте отозвать ещё раз."
)
STATES: Final = {
    State.PAID: "Клиент заплатил по ссылке {sum}, {when} — деньги в поступлениях",
    State.DECLINED: "Оплата по ссылке не прошла: отказал банк или отменил клиент, {when}",
    State.EXPIRED: "Срок ссылки на {sum} вышел {when} — клиент не заплатил",
    State.REVOKED: "Ссылка на {sum} отозвана {when}",
    State.FAILED: "Платёжный провайдер не выдал ссылку, {when} — попробуйте ещё раз",
}
TRAINING: Final = "Учебный режим: оплаты не настоящие."
REFUND_LIMIT: Final = "Деньги клиенту вернёт платёжный провайдер. Можно вернуть до {sum}."
REFUND_CONFIRM: Final = "Вернуть клиенту {sum} ₸? Деньги уйдут сразу, отменить возврат нельзя."
REFUND_TOO_MUCH: Final = "Можно вернуть не больше {sum}."
REFUND_PENDING: Final = (
    "Провайдер не подтвердил возврат {sum}. Нажмите «Повторить возврат»: если деньги уже "
    "вернулись, второй раз они не уйдут. Снова отказ — верните переводом."
)
RETRY_CONFIRM: Final = "Повторить возврат {sum} клиенту?"


def training() -> str | None:
    """«Учебный режим» на экранах денег, пока провайдер ссылок — Fake (spec 0100 §1)."""
    if sales_api.payment_links_enabled() and get_settings().payment_backend == "fake":
        return TRAINING
    return None


def _shown(links: Sequence[sales_api.PaymentLinkRead]) -> list[sales_api.PaymentLinkRead]:
    """Последняя ссылка и те прежние, что ещё живы или оплачены; остальное — журнал."""
    return [
        link
        for index, link in enumerate(links)
        if index == len(links) - 1 or link.state in (State.ACTIVE, State.PAID)
    ]


def _link(
    link: sales_api.PaymentLinkRead, config: TenantConfig, *, can_revoke: bool
) -> dict[str, Any]:
    amount = money(link.amount)
    # Ссылка живёт до полуночи: «до 30 декабря, 23:59» понятнее, чем «до 31 декабря, 00:00».
    until = moment(link.expires_at - timedelta(minutes=1), config) if link.expires_at else "—"
    active = link.state is State.ACTIVE
    if active:
        text = (REVOKE_FAILED if link.revoke_failed else ACTIVE).format(sum=amount, until=until)
    else:
        when = moment(link.changed_at, config) if link.changed_at else "—"
        when = until if link.state is State.EXPIRED else when
        text = STATES[link.state].format(sum=amount, when=when)
    return {
        "id": str(link.id),
        "text": text,
        "warn": link.revoke_failed or link.state in (State.DECLINED, State.EXPIRED, State.FAILED),
        # Ссылку, которую просили отозвать, копировать не предлагаем: по ней платить уже не нужно.
        "url": link.url if active and not link.revoke_failed else None,
        "revoke": REVOKE_CONFIRM.format(sum=amount) if active and can_revoke else None,
    }


def milestone_links(
    found: sales_api.MilestoneLinks | None, config: TenantConfig, *, can_revoke: bool
) -> dict[str, Any]:
    links = found.links if found is not None else []
    return {
        "issue": (ISSUE_AGAIN if links else ISSUE)
        if found is not None and found.can_issue
        else None,
        "items": [_link(link, config, can_revoke=can_revoke) for link in _shown(links)],
        "hint": SEND_HINT,
    }


async def refund_views(
    actor: sales_api.SalesActor, receipts: Sequence[sales_api.ReceiptRead]
) -> dict[uuid.UUID, dict[str, Any]]:
    """«Вернуть клиенту» у поступлений от ссылок; у остальных ключа нет."""
    from_links = [
        r.id
        for r in receipts
        if r.source is sales_api.ReceiptSource.PROVIDER
        and r.direction is sales_api.ReceiptDirection.IN
    ]
    if not from_links:
        return {}
    return {
        receipt_id: {
            "limit": f"{state.refundable.normalize():f}" if state.refundable > 0 else None,
            "hint": REFUND_LIMIT.format(sum=money(state.refundable)),
            "too_much": REFUND_TOO_MUCH.format(sum=money(state.refundable)),
            "confirm": REFUND_CONFIRM,
            "pending": [
                {
                    "id": str(item.refund_id),
                    "text": REFUND_PENDING.format(sum=money(item.amount)),
                    "confirm": RETRY_CONFIRM.format(sum=money(item.amount)),
                }
                for item in state.pending
            ],
        }
        for receipt_id, state in (await sales_api.receipt_refunds(actor, from_links)).items()
    }
