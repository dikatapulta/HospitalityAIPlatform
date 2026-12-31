"""Лист записки о возврате депозита и проверка архива без программы (spec 0095 §6; PR 4а, #1397).

Лист архива собирается тем же `sheet_context`, что печать: поля и расчёт, «РЕШЕНИЕ» ГМ с суммами
только выбранного варианта и строки подписей рукой. `проверка.py` сверяет ячейки полей и решения
со своими доказательствами, комментарий ГМ на листе не принимает за «на переделку» и называет
итог «Принята к исполнению» (later pr1410-archive-decision-remark, pr1403-decision-sums-other).
С редакциями (PR 4б) лист несёт текст последней с зачёркнутым удалённым — проверка сверяет только
текст последней редакции; прежние приложены своими листами (`test_memos_archive_editions.py`).

F811 отключён на файл: фикстуры модуля реимпортированы, и параметр теста обязан называться
как они — так pytest связывает их.
"""

# ruff: noqa: F811

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any
from zoneinfo import ZoneInfo

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.tests.conftest import (  # noqa: F401  (фикстуры модуля)
    Hotel,
    act,
    fake_redis,
    hotel,
)
from hospitality.modules.memos.tests.test_archive import (  # noqa: F401  (фикстура хранителя)
    MARCH_START,
    _download,
    _shift,
    keeper,
)
from hospitality.modules.memos.tests.test_deposit_refund import _sent, _setup
from hospitality.modules.memos.tests.test_deposit_revisions import revise
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import memos_archive_verify as verify
from hospitality.staff_portal import memos_deposit_texts as dtexts
from hospitality.staff_portal import memos_print
from hospitality.staff_portal import memos_revision_texts as rtexts
from hospitality.staff_portal.memos_archive_evidence import evidence_json
from hospitality.staff_portal.memos_people import directory
from hospitality.staff_portal.rendering import render_page
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура хранилища)

ZONE = ZoneInfo("Asia/Almaty")
COMMENT = "Удержать 10 000 ₸ за меню, вернуть 140 000 ₸ — договорились с заказчиком"


async def _archived(
    hotel: Hotel, keeper: StaffContext, decide: memos_api.DecideIntent, *, edited: str = ""
) -> tuple[memos_api.ArchivedMemo, str, dict[str, Any]]:
    """Проверка → решение ГМ → исполнение (главбух на шагах 1 и 3); лист архива и файл
    доказательств закрытой в марте записки. `edited` — главбух сначала правит текст сам."""
    a, boss = hotel.signer_a, hotel.boss
    await _setup(hotel)
    memo_id = await _sent(hotel)
    if edited:
        await revise(hotel, a, memo_id, base=1, body=edited)
    shown = 2 if edited else 1  # редакция на экране (spec 0095 §5)
    await act(hotel, a, memo_id, memos_api.SignIntent(revision=shown))
    await act(hotel, boss, memo_id, decide.model_copy(update={"revision": shown}))
    await act(hotel, a, memo_id, memos_api.SignIntent(revision=shown))
    moment = MARCH_START + timedelta(days=3)
    await _shift(hotel, memo_id, sent_at=moment - timedelta(hours=1), decided_at=moment)
    [memo] = (await _download(hotel, keeper)).memos
    with tenant_context(hotel.tenant_id):
        people = await directory(hotel.boss)
    sheet = memos_print.sheet_context(
        memo,
        people,
        ZONE,
        tenant_name="Отель",
        logo=None,
        tail="архив",
        printed_at=moment,
        attach_editions=True,
    )
    html = render_page("memo_archive_sheet.html", css="", **sheet)
    loaded: dict[str, Any] = json.loads(evidence_json(memo, people))
    return memo, html, loaded


async def test_sheet_of_decision_by_rules_matches_evidence(
    hotel: Hotel, keeper: StaffContext
) -> None:
    decide = memos_api.DecideIntent(decision=memos_api.DepositDecision.BY_RULES)
    memo, html, evidence = await _archived(hotel, keeper, decide)
    assert memo.status is memos_api.MemoStatus.APPROVED
    # Предоплата 150 000, отмена за 5 дней — правило «7 дней — 50 %».
    for text in ("20.12.2026", "15.12.2026", "150 000,00 ₸", "75 000,00 ₸"):
        assert text in html.replace(" ", " ")
    assert dtexts.DECISION_TITLE in html and dtexts.PAPER_SIGNS in html
    assert f"Статус: {dtexts.STATUS_APPROVED}" in html
    assert "Шаг 2. Решение" in html and "Этап 2" not in html
    assert verify.sheet_problems(evidence, html) == []

    # Подменённая на листе сумма к возврату — названа; подменённый расчёт — тоже.
    forged = html.replace("Вернуть</dt><dd>75 000,00 ₸", "Вернуть</dt><dd>150 000,00 ₸")
    assert forged != html
    assert verify.sheet_problems(evidence, forged) == [
        "решение ГМ на листе не то, что в доказательствах"
    ]
    forged = html.replace("<dd>150 000,00 ₸</dd>", "<dd>15 000,00 ₸</dd>", 1)
    assert verify.sheet_problems(evidence, forged) == [
        "поля и расчёт возврата на листе не те, что в доказательствах"
    ]


async def test_other_decision_sums_live_in_the_comment(hotel: Hotel, keeper: StaffContext) -> None:
    """«Другое»: суммы — «в комментарии», а не по инструкции; комментарий ГМ — в «РЕШЕНИИ»,
    не в строке листа, и проверка не принимает его за «на переделку»."""
    decide = memos_api.DecideIntent(decision=memos_api.DepositDecision.OTHER, comment=COMMENT)
    memo, html, evidence = await _archived(hotel, keeper, decide)
    assert html.count(dtexts.IN_COMMENT) == 2
    assert "memo-paper-remark" not in html
    assert "<dd>75 000,00 ₸" not in html.split(dtexts.DECISION_TITLE)[1]
    assert verify.sheet_problems(evidence, html) == []
    # Ячейка комментария подменена — названо.
    forged = html.replace("вернуть 140 000 ₸", "вернуть 150 000 ₸")
    assert verify.sheet_problems(evidence, forged) == [
        "решение ГМ на листе не то, что в доказательствах"
    ]


async def test_revised_sheet_matches_the_latest_revision(
    hotel: Hotel, keeper: StaffContext
) -> None:
    """Редакция 2 главбухом: на листе — её текст с выделенным, «ред. k» у подписей, прежняя
    редакция строкой «Приложений»; проверка сходится. Зачёркнутое, выданное за текст, —
    названо."""
    decide = memos_api.DecideIntent(decision=memos_api.DepositDecision.NO_RETENTION)
    edited = "Заказчик: ТОО «Банкет», договор № 7.\nКуда вернуть: на счёт заказчика."
    _, html, evidence = await _archived(hotel, keeper, decide, edited=edited)
    assert "<del>" in html and "<ins>" in html
    assert rtexts.PREVIOUS_PAPER not in html and rtexts.PAPER_TAIL in html
    assert "Первая редакция от " in html  # прежняя — приложением, своим листом (§5.2)
    assert "ред. 1" in html and "ред. 2" in html
    assert verify.sheet_problems(evidence, html) == []
    forged = html.replace("<del>", "<span>").replace("</del>", "</span>")
    assert forged != html
    assert verify.sheet_problems(evidence, forged) == [
        "текст на листе не тот, что в доказательствах"
    ]
