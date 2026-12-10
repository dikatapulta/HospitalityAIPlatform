"""Шаблон «Возврат депозита за банкет» (spec 0095, #1397): черновик, маршрут шагами, решение ГМ
и подпись исполнителя.

Порядок шагов — здесь, в коде (§2): 1 «Проверка», 2 «Решение», 3 «На исполнение». Номер шага
ложится этапом в строку листа (`memo_signatures.stage`), и дальше записка идёт по листу обычным
ходом spec 0077 §3.3–3.7. Отель задаёт людей на шагах и правила удержания
(`platform/memo_deposit_config.py`); маршрут настройкой у любого шаблона — NG-8, только через ADR.
Деньги программа не двигает: считает вариант по инструкции отеля, решает ГМ (P-9).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Final

from hospitality.modules.memos.access import active_members, invalid_input, wrong_state
from hospitality.modules.memos.codec import (
    ACTION_DECIDE,
    ACTION_EXECUTE,
    ACTION_SIGN,
    comment,
    memo_deposit,
    subject,
)
from hospitality.modules.memos.deposit_schemas import DecideIntent, DepositRecord, calculate
from hospitality.modules.memos.models import DepositDecision, Memo, MemoKind, MemoSignature
from hospitality.modules.memos.route import Stop
from hospitality.modules.memos.schemas import MemoDraftInput, MemoIntent
from hospitality.platform.memo_deposit_config import (
    DEPOSIT_REFUND_TEMPLATE_KEY,
    DepositRefundTemplate,
)
from hospitality.shared.pii import mask_payment_card_numbers

if TYPE_CHECKING:
    from hospitality.platform.config import TenantConfig
    from hospitality.platform.staff_auth import StaffContext
    from hospitality.platform.staff_confirm import ConfirmationSubject

STEP_CHECK: Final = 1
STEP_DECIDE: Final = 2
STEP_EXECUTE: Final = 3


def is_deposit(memo: Memo) -> bool:
    return memo.kind is MemoKind.MEMO and memo.template_key == DEPOSIT_REFUND_TEMPLATE_KEY


def ready_template(config: TenantConfig) -> DepositRefundTemplate | None:
    """Настройка, с которой шаблон есть в черновике (§3): флаг, люди на шагах и хотя бы одно
    правило; иначе None."""
    template = config.memo_deposit_refund
    if not config.memo_deposit_refund_enabled or template is None or not template.tiers:
        return None
    return template


def draft_deposit(config: TenantConfig, draft: MemoDraftInput) -> DepositRecord | None:
    """Поля черновика (§3): у шаблона депозита обязательны, получателей автор не выбирает;
    у других записок полей нет. Расчёт — по нынешним правилам, для показа: отправка считает
    заново."""
    if draft.template_key != DEPOSIT_REFUND_TEMPLATE_KEY:
        if draft.deposit is not None:
            raise invalid_input("deposit", "not_deposit_template")
        return None
    template = ready_template(config)
    if template is None:
        raise invalid_input("template_key", "unknown_template")
    if draft.recipient_ids:
        raise invalid_input("recipient_ids", "route_by_template")
    if draft.deposit is None:
        raise invalid_input("deposit", "required")
    return DepositRecord(fields=draft.deposit, calc=calculate(draft.deposit, template.tiers))


def masked(text: str) -> str:
    """Текст записки о возврате — без номера карты (NG-3, ревью PR #1403): похожий на номер
    карты ряд цифр маскируется до шифрования, видны последние четыре цифры."""
    return mask_payment_card_numbers(text)


async def plan_deposit_route(
    staff: StaffContext, memo: Memo, config: TenantConfig
) -> tuple[list[Stop], DepositRecord]:
    """Отправка (§4): маршрут шагами из настройки и расчёт по правилам на её момент. Автор
    выпадает с шага проверки — его отправка уже подпись; с шага исполнения — нет: подпись
    исполнителя — согласие с решением ГМ, которого автор при отправке не видел (ревью PR
    #1403). Пустой шаг пропускается. Автор — ГМ шаблона, кто-то с шага ушёл из отеля или
    настройки нет — ERR-PLATFORM-002, отправки нет."""
    template = ready_template(config)
    stored = memo_deposit(memo)
    if template is None or stored is None:
        raise invalid_input("route", "route_not_configured")
    if template.decider_id == staff.user_id:
        raise invalid_input("route", "author_decides")
    active = await active_members(staff.tenant_id)
    steps = (
        (STEP_CHECK, [user_id for user_id in template.check_ids if user_id != staff.user_id]),
        (STEP_DECIDE, [template.decider_id]),
        (STEP_EXECUTE, list(template.execute_ids)),
    )
    route: list[Stop] = []
    for stage, people in steps:
        for user_id in people:
            if user_id not in active:
                raise invalid_input("route", "not_a_member")
            route.append(Stop(stage=stage, user_id=user_id))
    fresh = DepositRecord(fields=stored.fields, calc=calculate(stored.fields, template.tiers))
    return sorted(route), fresh


def decision_row(rows: Iterable[MemoSignature]) -> MemoSignature | None:
    """Строка решения ГМ; до решения — None."""
    return next((row for row in rows if row.decision is not None), None)


def _decided_parts(record: DepositRecord, decided: MemoSignature) -> tuple[str, ...]:
    assert decided.decision is not None  # `decision_row` отдаёт только строку с решением
    return record.decision_parts(decided.decision, comment(decided))


def step_action(
    rows: Iterable[MemoSignature], row: MemoSignature, record: DepositRecord
) -> tuple[str, tuple[str, ...]] | None:
    """Что подтверждала подписанная строка записки о возврате: решение ГМ — вариант, суммы
    и комментарий; исполнитель — решение ГМ (§4). None — обычная подпись шага проверки."""
    if row.decision is not None:
        return ACTION_DECIDE, record.decision_parts(row.decision, comment(row))
    decided = decision_row(rows)
    if row.stage == STEP_EXECUTE and decided is not None:
        return ACTION_EXECUTE, _decided_parts(record, decided)
    return None


def deposit_subject(
    memo: Memo,
    rows: Iterable[MemoSignature],
    own: MemoSignature,
    intent: MemoIntent,
    record: DepositRecord,
    memo_hash: str,
) -> ConfirmationSubject:
    """Ответ получателя записки о возврате, кроме «на переделку» и отказа (§4): на шаге
    «Решение» — только «Решить»; «По инструкции» при 0 % — нечего удерживать
    (ERR-PLATFORM-002 `nothing_to_retain`); на шаге исполнения подтверждается и решение ГМ."""
    if own.stage == STEP_DECIDE:
        if not isinstance(intent, DecideIntent):
            raise wrong_state()
        if intent.decision is DepositDecision.BY_RULES and record.calc.percent == 0:
            raise invalid_input("decision", "nothing_to_retain")
        parts = record.decision_parts(intent.decision, intent.comment)
        return subject(memo, ACTION_DECIDE, memo_hash, *parts)
    if isinstance(intent, DecideIntent):
        raise wrong_state()
    if own.stage == STEP_EXECUTE:
        decided = decision_row(rows)
        if decided is None:
            raise wrong_state()
        return subject(memo, ACTION_EXECUTE, memo_hash, *_decided_parts(record, decided))
    return subject(memo, ACTION_SIGN, memo_hash)
