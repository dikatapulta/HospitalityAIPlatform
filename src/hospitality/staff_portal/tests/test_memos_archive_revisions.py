"""Архив с редакциями (с формата 7, spec 0095 §6, PR 3 серии #1397): записка о возврате депозита с
редакцией — от модуля до `проверка.py`.

Модуль кладёт в доказательства части редакции 1 и каждой следующей, номер редакции у строки
листа и подтверждение правившего; файл доказательств кабинета (`evidence_json`) читает проверка
без программы: каждая подпись сходится со своей редакцией, цепочка `previous:` цела, а подмена
прежней редакции в файле названа.

F811 отключён на файл: фикстуры модуля реимпортированы, и параметр теста обязан называться
как они — так pytest связывает их.
"""

# ruff: noqa: F811

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.tests.conftest import (  # noqa: F401  (фикстуры модуля)
    Hotel,
    act,
    fake_redis,
    hotel,
)
from hospitality.modules.memos.tests.test_acknowledgements import _device
from hospitality.modules.memos.tests.test_archive import (  # noqa: F401  (фикстура хранителя)
    MARCH_START,
    _download,
    _shift,
    keeper,
)
from hospitality.modules.memos.tests.test_deposit_refund import _fields, _sent, _setup
from hospitality.modules.memos.tests.test_deposit_revisions import revise
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_confirm import content_sha256
from hospitality.staff_portal import memos_archive_verify as verify
from hospitality.staff_portal.memos_archive_evidence import evidence_json
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура хранилища)


async def _archived_with_revision(hotel: Hotel, keeper: StaffContext) -> dict[str, Any]:
    """Проверка → правка проверяющим сам (редакция 2) → подпись → решение → исполнение; всё
    ключами устройств; записка закрыта в марте — файл доказательств архива."""
    a, boss = hotel.signer_a, hotel.boss
    await _setup(hotel)
    keys = {staff.user_id: await _device(staff) for staff in (a, boss)}
    memo_id = await _sent(hotel)
    later = _fields(cancel=date(2026, 12, 17))
    await revise(hotel, a, memo_id, base=1, fields=later, device=keys[a.user_id])
    await act(hotel, a, memo_id, memos_api.SignIntent(revision=2), device=keys[a.user_id])
    decide = memos_api.DecideIntent(decision=memos_api.DepositDecision.BY_RULES, revision=2)
    await act(hotel, boss, memo_id, decide, device=keys[boss.user_id])
    await act(hotel, a, memo_id, memos_api.SignIntent(revision=2), device=keys[a.user_id])
    moment = MARCH_START + timedelta(days=3)
    await _shift(hotel, memo_id, sent_at=moment - timedelta(hours=1), decided_at=moment)
    [memo] = (await _download(hotel, keeper)).memos
    assert memo.revision == 2 and memo.content_intact
    loaded: dict[str, Any] = json.loads(evidence_json(memo, {}))
    return loaded


def _rows(memo: dict[str, Any]) -> list[dict[str, Any]]:
    return [*memo["signatures"], *verify.revision_rows(memo)]


async def test_every_signature_matches_its_own_revision(hotel: Hotel, keeper: StaffContext) -> None:
    memo = await _archived_with_revision(hotel, keeper)
    assert memo["format"] == verify.FORMAT == 11
    [revision] = memo["revisions"]
    assert revision["content"][-2:] == [
        "revision:2",
        f"previous:{content_sha256(*memo['content'])}",
    ]
    assert revision["action"] == verify.REVISE and revision["assigned_by_id"] is None
    assert {row.get("revision") for row in memo["signatures"]} == {1, 2}
    assert verify.roster_problems(memo) == [] and verify.revision_problems(memo) == []
    assert verify.outcome(memo) == "approved"
    verdicts = {verify.check_signature(memo, row).answer for row in _rows(memo)}
    assert verdicts == {verify.OK}

    # Подменённая в файле редакция 1: её подпись (автор) не сходится, а цепочка редакции 2
    # называет разрыв — собственная подпись редакции 2 при этом цела.
    original = memo["content"][3]
    memo["content"][3] = "Подменённый текст"
    assert verify.check_signature(memo, memo["signatures"][0]).answer == verify.BAD
    assert verify.revision_problems(memo) == ["редакция 2 не продолжает предыдущую"]
    memo["content"][3] = original
    # Редакция, сменившая не только заголовок, текст, поля и вложения (здесь — шаблон), — названа.
    revision["content"][1] = "purchase"
    assert verify.revision_problems(memo) == [
        "редакция 2 изменила не только заголовок, текст, поля и вложения"
    ]
