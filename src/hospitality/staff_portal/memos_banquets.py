"""Банкет на экранах (spec 0117 §6, #1897): форма «Новый банкет», блок мероприятия в черновике, на
карточке и на листе печати, «Стандарты банкетов».

Строки мероприятия и расчёта собирает `memos_archive_verify.banquet_rows` из подписываемых частей:
черновик, карточка, печать и архив говорят одно и то же. Числа считает модуль
(`banquet_schemas.calculate`). Действия — `memos_banquet_api.py`, страницы —
`memos_banquet_pages.py`, порядки трёх записок — `memos_route_settings.banquet_context`, «Изменить»
и «Отменить мероприятие» — `memos_banquet_event.py`, график — `memos_calendar.py`.
"""

from __future__ import annotations

import uuid
from datetime import tzinfo
from typing import Any

from hospitality.modules.memos import api as memos_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.memo_routes_config import BANQUET_KINDS, MemoRouteKind, PaymentMethod
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_confirm import ProofStatus
from hospitality.staff_portal import memos_archive_verify as verify
from hospitality.staff_portal import memos_banquet_texts as btexts
from hospitality.staff_portal import memos_execution_texts as etexts
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.checkin import format_local
from hospitality.staff_portal.memos import BANQUETS_TAB, base_path, card_href, confirm_context
from hospitality.staff_portal.memos_deposit import money_text
from hospitality.staff_portal.memos_people import Person, directory, person_name

Status = memos_api.MemoStatus
State = memos_api.StandardState


def new_href(staff: StaffContext, config: TenantConfig | None) -> str | None:
    """«Новый банкет» — только тому, кто их ведёт."""
    if config is None or not memos_api.runs_banquets(config, staff.user_id):
        return None
    return f"{base_path(staff.tenant_slug)}/banquets/new"


def is_banquet(memo: memos_api.MemoSummary) -> bool:
    return memo.route_kind in BANQUET_KINDS


def rejected_line(memo: memos_api.MemoSummary) -> str | None:
    """«По банкету отказ: СЗ-2027/16» — на всех трёх записках и в списке; отказа нет — None."""
    if not memo.banquet_rejected:
        return None
    return btexts.REJECTED.format(numbers=", ".join(memo.banquet_rejected))


def calc_rows(calc: memos_api.BanquetCalc) -> list[tuple[str, str]]:
    return verify.banquet_rows(memos_api.calc_parts(calc))


def paper_rows(card: memos_api.MemoCard) -> list[tuple[str, str]] | None:
    """Мероприятие и расчёт листа (§8): ячейки сверяет проверка архива; не банкет — None."""
    return None if card.banquet is None else verify.banquet_rows(card.banquet.parts())


def _places(staff: StaffContext, card: memos_api.MemoCard) -> list[dict[str, Any]]:
    """Три записки мероприятия ссылками — автору; остальным соседних не называют."""
    assert card.banquet is not None
    rows = []
    for memo in card.banquet.memos:
        draft = memo.status is Status.DRAFT
        rows.append(
            {
                "title": btexts.KIND_NAMES[memo.kind],
                "current": memo.memo_id == card.id,
                "href": card_href(staff, memo.memo_id) + ("/edit" if draft else ""),
                "status": (
                    etexts.STATUS_CANCELLED if memo.taken_off else texts.STATUS[memo.status]
                ),
                "status_key": (Status.WITHDRAWN if memo.taken_off else memo.status).value,
                "number": memo.number,
            }
        )
    return rows


def card_block(staff: StaffContext, card: memos_api.MemoCard) -> dict[str, Any] | None:
    """Мероприятие с расчётом и записки банкета — карточке и черновику; не банкет — None."""
    banquet = card.banquet
    if banquet is None:
        return None
    return {
        "title": btexts.BLOCK_TITLE,
        "rows": verify.banquet_rows(banquet.parts()),
        "problem": btexts.PROBLEMS[banquet.problem] if banquet.problem else None,
        "memos_title": btexts.MEMOS_TITLE,
        "memos": _places(staff, card),
        "current": btexts.MEMO_CURRENT,
    }


def replaceable(card: memos_api.MemoCard) -> bool:
    """Отозванную записку банкета автор пишет заново, пока её место никто не занял (§4) и само
    мероприятие не изменили и не отменили (§6)."""
    banquet = card.banquet
    return (
        banquet is not None
        and card.banquet_closed is None
        and card.status is Status.WITHDRAWN
        and any(memo.memo_id == card.id for memo in banquet.memos)
    )


def _next_draft(card: memos_api.MemoCard) -> uuid.UUID | None:
    """Следующая неотправленная записка — после этой, а нет — из пропущенных раньше."""
    assert card.banquet is not None
    places = card.banquet.memos
    here = next((at for at, memo in enumerate(places) if memo.memo_id == card.id), 0)
    ordered = [*places[here + 1 :], *places[:here]]
    return next((memo.memo_id for memo in ordered if memo.status is Status.DRAFT), None)


def draft_block(
    staff: StaffContext, config: TenantConfig, card: memos_api.MemoCard | None
) -> dict[str, Any] | None:
    """Черновик записки банкета: мероприятие и расчёт, порядок словами, «Отправить (1 из 3)» и куда
    вести дальше. `option` — единственная строка «Шаблона»: заголовок и порядок не выбирают."""
    if card is None or card.route_kind is None or card.banquet is None:
        return None
    block = card_block(staff, card)
    assert block is not None
    place, count = BANQUET_KINDS.index(card.route_kind) + 1, len(BANQUET_KINDS)
    routes = memos_api.banquet_routes(config)
    gone = routes is None or not memos_api.runs_banquets(config, staff.user_id)
    if routes is None or gone:
        route = etexts.PAYOUT_GONE
    else:
        steps = [step.title for step in routes[card.route_kind].steps]
        steps += [step.title for step in config.memo_execution_chains.of(card.payment_method)]
        route = btexts.DRAFT_ROUTE.format(steps=etexts.PAY_ARROW.join(steps))
    following = _next_draft(card)
    return {
        **block,
        "heading": btexts.DRAFT_TITLE.format(
            place=place, count=count, kind=btexts.KIND_NAMES[card.route_kind].lower()
        ),
        "hint": btexts.DRAFT_HINT,
        "wrong": btexts.DRAFT_WRONG,
        "send": btexts.SEND.format(place=place, count=count),
        "next_href": card_href(staff, following) + "/edit" if following else None,
        "payout": {
            "options": [
                {
                    "key": card.template_key,
                    "title": card.title,
                    "body": "",
                    "payout": True,
                    "route": route,
                }
            ],
            "hint": etexts.PAYOUT_HINT,
            "title_hint": etexts.PAYOUT_TITLE_HINT,
            "no_card": etexts.PAYOUT_NO_CARD,
        },
    }


def _values(banquet: memos_api.BanquetRead | None, base: str) -> dict[str, Any]:
    """Поля формы нынешними данными мероприятия; нового — пусто. Отель стал считать снабжение от
    другой суммы — прежнее число под новой подписью не подставляется."""
    if banquet is None:
        return dict.fromkeys(("title", "day", "start", "hall", "guests", "amount", "method"), "")
    event = banquet.event
    same_base = banquet.amount_base is not None and banquet.amount_base.value == base
    return {
        "title": event.title,
        "day": event.day.isoformat(),
        "start": event.start,
        "hall": event.hall,
        "guests": event.guests,
        "amount": _plain(banquet.amount) if same_base else "",
        "method": banquet.supply_method.value if banquet.supply_method is not None else "",
    }


async def form_fields(
    staff: StaffContext, banquet: memos_api.BanquetRead | None = None
) -> dict[str, Any]:
    """Поля мероприятия (`_memo_banquet_fields.html`) — «Новому банкету» и «Изменить мероприятие»
    (`banquet` — нынешние данные записки о снабжении); ведёт банкеты не он — ERR-MEMO-001. Стандарта
    нет — вместо формы, каких именно: подпись суммы зависит от стандарта снабжения."""
    standards = await memos_api.form_standards(staff)
    missing = [btexts.KIND_NAMES[kind].lower() for kind in BANQUET_KINDS if kind not in standards]
    supply = standards.get(MemoRouteKind.BANQUET_SUPPLY)
    base = (
        supply.rules.base.value
        if supply is not None and isinstance(supply.rules, memos_api.SupplyRules)
        else memos_api.SupplyBase.COST.value
    )
    return {
        "api": f"/staff/{staff.tenant_slug}/api/memos/banquets",
        "event": _values(banquet, base),
        "blocked": btexts.NEW_BLOCKED.format(kinds=", ".join(missing)) if missing else None,
        "base": base,
        "amount_label": btexts.FIELD_AMOUNTS[base],
        "methods": [
            {"value": method.value, "label": etexts.PAY_METHODS[method.value]}
            for method in PaymentMethod
        ],
        "limits": {
            "title": memos_api.BANQUET_TITLE_MAX_CHARS,
            "hall": memos_api.BANQUET_HALL_MAX_CHARS,
            "guests": memos_api.MAX_BANQUET_GUESTS,
        },
        "standards_href": f"{base_path(staff.tenant_slug)}/{BANQUETS_TAB}",
    }


async def new_context(staff: StaffContext) -> dict[str, Any]:
    """Форма «Новый банкет»."""
    return {
        "form": await form_fields(staff),
        "texts": btexts,
        "list_href": f"{base_path(staff.tenant_slug)}/mine",
    }


def _numbers(rules: memos_api.BanquetRules) -> list[tuple[str, str]]:
    """Версия стандарта словами: «Официанты — 1 на 10 гостей, 12 000,00 ₸ за выход»."""
    if isinstance(rules, memos_api.SupplyRules):
        percent = verify.percent_text(f"{rules.percent:.2f}")
        return [(btexts.SHARE_LABEL, btexts.SHARE_LINE[rules.base.value].format(percent=percent))]
    return [
        (
            verify.BANQUET_STAFF[position.value],
            btexts.NORM_LINE.format(norm=norm.guests_per_person, rate=money_text(norm.rate)),
        )
        for position, norm in rules.norms()
    ]


def _plain(value: Any) -> str:
    """Число для поля ввода: «12000», «9000,50»."""
    return f"{value:.2f}".removesuffix(".00").replace(".", ",")


def _form(kind: MemoRouteKind, latest: memos_api.BanquetRules | None) -> dict[str, Any]:
    """Поля новой версии — с числами последней; версий ещё нет — пустые."""
    if kind is MemoRouteKind.BANQUET_SUPPLY:
        rules = latest if isinstance(latest, memos_api.SupplyRules) else None
        base = rules.base.value if rules else memos_api.SupplyBase.COST.value
        return {
            "norms": [],
            "percent": _plain(rules.percent) if rules else "",
            "bases": [
                {"value": value, "label": label, "checked": value == base}
                for value, label in btexts.BASES.items()
            ],
        }
    names = ("waiters", "dishwashers") if kind is MemoRouteKind.BANQUET_SERVICE else ("cooks",)
    known = (
        {position.value: norm for position, norm in latest.norms()}
        if latest is not None and not isinstance(latest, memos_api.SupplyRules)
        else {}
    )
    return {
        "norms": [
            {
                "name": name,
                "norm_label": btexts.NORM_LABELS[name],
                "rate_label": btexts.RATE_LABELS[name],
                "norm": known[name].guests_per_person if name in known else "",
                "rate": _plain(known[name].rate) if name in known else "",
            }
            for name in names
        ],
        "percent": None,
        "bases": [],
    }


def _version(
    row: memos_api.StandardRead, people: dict[uuid.UUID, Person], zone: tzinfo
) -> dict[str, Any]:
    proposed = {
        "who": person_name(people, row.proposed_by_id),
        "day": format_local(row.proposed_at, zone)[:10],
    }
    if row.approved_at is None or row.approved_by_id is None:
        line = btexts.PENDING if row.state is State.PENDING else btexts.REPLACED
        about = line.format(**proposed)
    else:
        line = btexts.ACTIVE if row.state is State.ACTIVE else btexts.PAST
        about = line.format(
            day=format_local(row.approved_at, zone)[:10],
            who=row.approver_job_title or person_name(people, row.approved_by_id),
        )
    return {
        "id": str(row.id),
        "version": btexts.VERSION.format(version=row.version),
        "rows": _numbers(row.rules),
        "about": about,
        "mismatch": btexts.MISMATCH if row.proof_status is ProofStatus.MISMATCH else None,
    }


async def standards_context(staff: StaffContext, config: TenantConfig) -> dict[str, Any]:
    """«Стандарты банкетов»: действующая версия, ждущая с «Утвердить», форма новой и прежние; не
    его дело — ERR-MEMO-001."""
    found = await memos_api.list_standards(staff, config)
    people = await directory(staff)
    zone = config.tzinfo
    approver = config.memo_banquets.standard_approver_id
    kinds = []
    for kind in BANQUET_KINDS:
        rows = found.standards[kind]
        shown = {
            state: [_version(row, people, zone) for row in rows if row.state is state]
            for state in State
        }
        kinds.append(
            {
                "kind": kind.value,
                "name": btexts.KIND_NAMES[kind],
                "active": next(iter(shown[State.ACTIVE]), None),
                "pending": next(iter(shown[State.PENDING]), None),
                "past": shown[State.PAST],
                "form": _form(kind, rows[0].rules if rows else None),
            }
        )
    return {
        **confirm_context(staff),
        "api": f"/staff/{staff.tenant_slug}/api/memos/banquets/standards",
        "kinds": kinds,
        "can_propose": found.can_propose,
        "can_approve": found.can_approve,
        "waiting_for": (
            btexts.WAIT_APPROVER.format(who=person_name(people, approver))
            if approver is not None
            else btexts.NO_APPROVER
        ),
        "new_href": new_href(staff, config),
        "max_guests": memos_api.MAX_GUESTS_PER_PERSON,
        "texts": btexts,
    }
