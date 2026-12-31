"""Изменённое и отменённое мероприятие на листе и в архиве формата 10 (spec 0117 §6, §8, §11;
#1902): `проверка.py` сверяет отозванные и снятые с исполнения записки, одно подтверждение на все
три — у каждой, «взамен» — в обе стороны; подменённое называет.

F811 отключён на файл: фикстуры модуля реимпортированы, и параметр теста обязан называться
как они — так pytest связывает их.
"""

# ruff: noqa: F811

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.tests import banquet
from hospitality.modules.memos.tests.banquet import CANCEL, KITCHEN, SERVICE, SUPPLY
from hospitality.modules.memos.tests.conftest import (  # noqa: F401  (фикстуры модуля)
    Hotel,
    act,
    fake_redis,
    hotel,
)
from hospitality.modules.memos.tests.payment import SEND, card, mark
from hospitality.modules.memos.tests.payout import ACCRUED
from hospitality.staff_portal import memos_archive_verify as verify
from hospitality.staff_portal.tests.test_memos_archive_verify import _verify
from hospitality.staff_portal.tests.test_memos_banquet_paper import _unpack
from hospitality.staff_portal.tests.test_memos_execution_paper import (
    _package,
    _problems,
    _to_march,
)
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура хранилища)


def _evidence(files: dict[str, bytes], number: str | None) -> tuple[dict[str, Any], str]:
    assert number is not None
    stem = number.replace("/", "-")
    sheet = files[f"записки/{stem}.html"].decode()
    return json.loads(files[f"доказательства/{stem}.json"]), sheet


async def test_changed_event_verifies_and_names_the_replacements(
    hotel: Hotel, tmp_path: Path
) -> None:
    """Согласованная и начисленная снята, вторая отозвана с одной подписью, третья — без подписей;
    ключ подписал изменение один раз. Новые отправлены: замены названы и в проверке, и на листах."""
    await banquet.set_up(hotel)
    old = await banquet.sent(hotel)
    await banquet.sign(hotel, SERVICE, old[SERVICE])
    await mark(hotel, hotel.signer_b, old[SERVICE], ACCRUED)
    await act(hotel, hotel.senior, old[KITCHEN], memos_api.SignIntent())
    done = await banquet.close(hotel, old[SERVICE], banquet.change(), device=hotel.author_device)
    for memo_id in done.memo_ids[:2]:
        await act(hotel, hotel.author, memo_id, SEND)
    await banquet.sign(hotel, SERVICE, done.memo_ids[0])
    await _to_march(hotel, *old.values(), done.memo_ids[0])

    files = await _package(hotel)
    numbers = {
        memo_id: (await card(hotel, hotel.author, memo_id)).number
        for memo_id in (*old.values(), *done.memo_ids)
    }
    service, kitchen, new, new_kitchen = (
        numbers[memo_id]
        for memo_id in (old[SERVICE], old[KITCHEN], done.memo_ids[0], done.memo_ids[1])
    )
    script = _unpack(files, tmp_path / "архив")
    shown = _verify(script, code=0, tmp_path=tmp_path).stdout
    assert shown.count("  Лист: совпадает с доказательствами") == 4
    assert "Касса: снята с исполнения (мероприятие изменили" in shown
    assert f"  {new} — взамен {service}\n" in shown
    # Новая записка поваров ещё на подписи: в архиве её нет, но прежняя на неё указывает.
    assert f"  {kitchen} — заменена запиской {new_kitchen}, её в этом архиве нет\n" in shown

    memo, html = _evidence(files, service)
    assert memo["format"] == verify.FORMAT == 11 and _problems(memo, html) == []
    assert "Статус: Согласовано" in html and f"Заменена запиской {new}" in html
    assert "Снята с исполнения: мероприятие изменили" in html
    off = memo["executions"][-1]
    assert off["event"]["action"] == verify.BANQUET_CHANGE
    assert verify.check_signature(memo, off).answer == verify.OK
    withdrawn, html = _evidence(files, kitchen)
    assert _problems(withdrawn, html) == [] and "Статус: Отозвана" in html
    assert verify.outcome(withdrawn) == "withdrawn"
    replaced, html = _evidence(files, new)
    assert replaced["content"][5] == str(old[SERVICE]) and f"Взамен {service}" in html


async def test_tampered_taking_off_is_named(hotel: Hotel) -> None:
    """Отметку чужой записки не подставить, причину и вид не подменить, снять чужим действием —
    тоже: каждая подмена — «не сходится»."""
    await banquet.set_up(hotel)
    memos = await banquet.approved(hotel)
    await banquet.close(hotel, memos[SERVICE], CANCEL, device=hotel.author_device)
    await _to_march(hotel, *memos.values())
    files = await _package(hotel)
    evidence = {
        kind: _evidence(files, (await card(hotel, hotel.author, memo_id)).number)
        for kind, memo_id in memos.items()
    }
    memo, html = evidence[SUPPLY]
    [off] = memo["executions"]
    assert verify.check_signature(memo, off).answer == verify.OK and _problems(memo, html) == []
    assert CANCEL.reason in html

    def answer(**changes: object) -> verify.Verdict:
        return verify.check_signature(memo, {**copy.deepcopy(off), **changes})

    missing = "этой отметки в подтверждённом изменении мероприятия нет"
    other = evidence[KITCHEN][0]["executions"][0]
    assert answer(parts=other["parts"]).reason == missing
    assert answer(parts=[*off["parts"][:3], "Другая причина", "1"]).reason == missing
    done = [off["parts"][0], "done", "118", "", "1"]
    assert answer(parts=done).reason == "неизвестное действие"
    own = verify.parts_sha256([verify.parts_sha256(memo["content"]), *done[:1], *off["parts"][1:]])
    forged = {**off["event"], "parts": ["1", "0", f"{memo['memo_id']}:{own}"]}
    assert answer(event=forged).reason.startswith("подписано не это")
    assert answer(event={**off["event"], "action": verify.DONE}).reason == "неизвестное действие"
    assert answer(event=None).reason.startswith("подписано не это")


def test_replacements_across_archives() -> None:
    """Прежняя в архиве другого месяца — номер по отметке программы; без замен строк нет."""

    def memo(memo_id: str, source: str = "", **fields: object) -> dict[str, Any]:
        return {
            "memo_id": memo_id,
            "number": f"СЗ-{memo_id}",
            "content": [""] * 5 + [source],
            **fields,
        }

    assert verify.replacement_lines([memo("1"), memo("2")]) == []
    lines = verify.replacement_lines(
        [
            memo("1", replaced_by_number="СЗ-2"),
            memo("2", "1", based_on_number="СЗ-1"),
            memo("3", "9", based_on_number="СЗ-9"),
            memo("4", replaced_by_number="СЗ-8"),
        ]
    )
    assert lines == [
        "СЗ-2 — взамен СЗ-1",
        "СЗ-3 — взамен СЗ-9, её в этом архиве нет",
        "СЗ-4 — заменена запиской СЗ-8, её в этом архиве нет",
    ]
