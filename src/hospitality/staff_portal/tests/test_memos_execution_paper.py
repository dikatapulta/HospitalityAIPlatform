"""«ИСПОЛНЕНИЕ» на листе и в архиве формата 10 (spec 0117 §8, §11; #1883): `проверка.py` сверяет
способ, названия шагов и отметки со своими доказательствами, называет пропавшую отметку и не
путает новые части с маршрутом. Файл хранителя собирается настоящим сборщиком кабинета, проверка
запускается отдельным процессом.

F811 отключён на файл: фикстуры модуля реимпортированы, и параметр теста обязан называться
как они — так pytest связывает их.
"""

# ruff: noqa: F811

from __future__ import annotations

import copy
import csv
import io
import json
import uuid
import zipfile
from collections.abc import Callable
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.tests.conftest import (  # noqa: F401  (фикстуры модуля)
    IP,
    Hotel,
    act,
    approved_memo,
    fake_redis,
    hotel,
)
from hospitality.modules.memos.tests.payment import (
    CHIEF,
    INVOICE,
    approved,
    chains,
    mark,
    sent,
    set_up,
)
from hospitality.modules.memos.tests.test_acknowledgements import _device
from hospitality.modules.memos.tests.test_archive import (  # noqa: F401  (фикстура хранителя)
    MARCH,
    MARCH_START,
    _make_keeper,
    _shift,
)
from hospitality.platform.config import load_tenant_config
from hospitality.shared.db import platform_session_scope
from hospitality.shared.tenancy import tenant_context
from hospitality.staff_portal import memos_archive_file, memos_execution
from hospitality.staff_portal import memos_archive_verify as verify
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.tests.test_memos_archive_verify import _verify
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура хранилища)
from tests.test_staff_auth import PASSWORD

PAID = memos_api.DoneIntent(step_key="kassa", number="118")
FIX = memos_api.CorrectIntent(step_key="kassa", number="181", reason="описка <в номере>")
Memo = dict[str, Any]


async def _to_march(hotel: Hotel, *memo_ids: uuid.UUID) -> None:
    for days, memo_id in enumerate(memo_ids, start=1):
        moment = MARCH_START + timedelta(days=days)
        await _shift(hotel, memo_id, sent_at=moment - timedelta(hours=1), decided_at=moment)


async def _package(hotel: Hotel) -> dict[str, bytes]:
    """Архив марта, скачанный хранителем, — файлами zip. Хранитель — отдельный от бухгалтерии."""
    await _make_keeper(hotel, hotel.signer_a)
    async with platform_session_scope() as session:
        config = await load_tenant_config(session, hotel.tenant_id)
    build = partial(memos_archive_file.build, hotel.signer_a, config)
    with tenant_context(hotel.tenant_id):
        request = await memos_api.begin_archive(hotel.signer_a, MARCH)
        answer = memos_api.PasswordAnswer(
            challenge_id=request.challenge_id, password=PASSWORD, client_ip=IP
        )
        file = await memos_api.complete_archive(hotel.signer_a, MARCH, answer, build)
    with zipfile.ZipFile(io.BytesIO(file.content)) as package:
        return {name: package.read(name) for name in package.namelist()}


def _one(files: dict[str, bytes]) -> tuple[Memo, str]:
    """Доказательства и лист единственной записки архива."""
    [proofs] = [body for name, body in files.items() if name.startswith("доказательства/")]
    [sheet] = [body for name, body in files.items() if name.startswith("записки/")]
    return json.loads(proofs), sheet.decode()


def _problems(memo: Memo, html: str) -> list[str]:
    return [
        *verify.roster_problems(memo),
        *verify.execution_of(memo).problems,
        *verify.sheet_problems(memo, html),
    ]


async def test_archive_with_every_outcome_verifies(hotel: Hotel, tmp_path: Path) -> None:
    """Исполненная с исправленным номером, недоделанная, снятая с исполнения, отозванная до конца
    подписей и обычная прежняя: проверка из архива сходится на всех, реестр называет исполнение."""
    ordinary = await approved_memo(hotel)
    phone = await _device(hotel.outsider)
    await set_up(hotel, memo_execution_chains=chains(hotel, cashiers=(hotel.outsider,)))
    done, half, off = await approved(hotel), await approved(hotel, INVOICE), await approved(hotel)
    withdrawn = await sent(hotel)
    await mark(hotel, hotel.outsider, done, PAID, device=phone)
    await mark(hotel, hotel.outsider, done, FIX, device=phone)
    await mark(hotel, hotel.senior, done, memos_api.DoneIntent(step_key="report"))
    cancel = memos_api.CancelIntent(step_key="kassa", reason="Купили дешевле")
    await mark(hotel, hotel.outsider, off, cancel)
    with tenant_context(hotel.tenant_id):
        await memos_api.withdraw(hotel.author, withdrawn)
    moment = MARCH_START + timedelta(days=9)
    await _shift(hotel, withdrawn, sent_at=moment, withdrawn_at=moment)
    await _to_march(hotel, ordinary, done, half, off)

    files = await _package(hotel)
    for name, content in files.items():
        path = tmp_path / "архив" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    script = tmp_path / "архив" / "проверка.py"
    shown = _verify(script, "--text", code=0, tmp_path=tmp_path).stdout
    assert shown.count("  Лист: совпадает с доказательствами") == 5
    for line in (
        "Касса: исполнено, № 118 · Отметил(а) исполнение",
        "Касса: номер исправлен, № 181 (описка <в номере>) · Отметил(а) исполнение",
        "Авансовый отчёт: исполнено · Отметил(а) исполнение",
        "Касса: снята с исполнения (Купили дешевле)",
        f"{CHIEF}: Подписал(а)",
        "Способ оплаты: счёт на оплату",
    ):
        assert line in shown, line

    rows = csv.reader(
        io.StringIO(files[memos_archive_file.REGISTER_CSV].decode("utf-8-sig")), delimiter=";"
    )
    at = texts.ARCHIVE_COLUMNS.index("Исполнение")
    assert [row[at] for row in rows][1:] == [
        "",
        "Касса: исполнено, расходный кассовый ордер № 181; Авансовый отчёт: исполнено",
        "Безналичные платежи: не исполнено",
        "Касса: не исполнено; Авансовый отчёт: не исполнено; Снята с исполнения: Купили дешевле",
        "",
    ]


async def _paid_and_corrected(hotel: Hotel) -> tuple[Memo, str]:
    await set_up(hotel)
    memo_id = await approved(hotel)
    await mark(hotel, hotel.outsider, memo_id, PAID)
    await mark(hotel, hotel.outsider, memo_id, FIX)
    await _to_march(hotel, memo_id)
    return _one(await _package(hotel))


async def test_sheet_says_what_the_evidence_says(hotel: Hotel) -> None:
    memo, html = await _paid_and_corrected(hotel)
    assert memo["format"] == verify.FORMAT == 10 and memo["execution_intact"] is True
    assert _problems(memo, html) == []
    for text in (
        memos_execution.PAPER_TITLE,
        "Способ оплаты: наличные",
        f'<h3 class="memo-paper-step">{CHIEF}</h3>',
        "расходный кассовый ордер № 181",
        "было № 118, исправлено: описка &lt;в номере&gt;",
        "Статус: Согласовано",
    ):
        assert text in html, text
    assert "Этап 11" not in html and "не исполнено</span> на " in html


SHEET = "«ИСПОЛНЕНИЕ» на листе не то, что в доказательствах"


@pytest.mark.parametrize(
    ("before", "after", "problem"),
    [
        ("ордер № 181", "ордер № 182", SHEET),
        ("было № 118", "было № 117", SHEET),
        ("не исполнено", "исполнено", SHEET),
        ("оплаты: наличные", "оплаты: счёт на оплату", "способ оплаты на листе не тот"),
        (f">{CHIEF}<", ">Директор<", "названия шагов на листе не те"),
    ],
)
async def test_forged_sheet_is_named(hotel: Hotel, before: str, after: str, problem: str) -> None:
    memo, html = await _paid_and_corrected(hotel)
    forged = html.replace(before, after, 1)
    assert forged != html
    [found] = verify.sheet_problems(memo, forged)
    assert found.startswith(problem)


def _drop(index: int) -> Callable[[Memo], None]:
    def change(memo: Memo) -> None:
        del memo["executions"][index]

    return change


def _part(index: int, place: int, value: str) -> Callable[[Memo], None]:
    def change(memo: Memo) -> None:
        memo["executions"][index]["parts"][place] = value

    return change


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        (_drop(0), "в истории исполнения нет отметки 1"),
        (_part(1, 4, "3"), "в истории исполнения нет отметки 2"),
        (_part(1, 4, "1"), "отметка исполнения 1 не следует из предыдущих"),
        (_part(0, 0, "report"), "отметка исполнения 1 не следует из предыдущих"),
        (_part(0, 2, ""), "отметка исполнения 1 не следует из предыдущих"),
        (_part(1, 1, "cancelled"), "отметка исполнения 2 не следует из предыдущих"),
        (lambda memo: memo.update(execution_intact=False), verify.EXECUTION_EDITED),
        (
            lambda memo: memo["executions"][0].update(parts=["kassa"]),
            "отметка исполнения испорчена",
        ),
    ],
)
async def test_edited_history_is_named(
    hotel: Hotel, change: Callable[[Memo], None], problem: str
) -> None:
    memo, _ = await _paid_and_corrected(hotel)
    changed = copy.deepcopy(memo)
    change(changed)
    assert problem in verify.execution_of(changed).problems


async def test_mark_by_key_breaks_when_its_words_change(hotel: Hotel) -> None:
    """Отметка с телефона: подменённые шаг, вид, номер, причина, место в истории и способ в
    содержимом — «не сходится»."""
    phone = await _device(hotel.outsider)
    await set_up(hotel)
    memo_id = await approved(hotel)
    await mark(hotel, hotel.outsider, memo_id, PAID, device=phone)
    await mark(hotel, hotel.outsider, memo_id, FIX, device=phone)
    await _to_march(hotel, memo_id)
    memo, _ = _one(await _package(hotel))
    assert [verify.check_signature(memo, row).answer for row in memo["executions"]] == [
        verify.OK
    ] * 2
    for place, value in enumerate(("report", "done", "182", "другая", "3")):
        changed = copy.deepcopy(memo)
        _part(1, place, value)(changed)
        assert verify.check_signature(changed, changed["executions"][1]).answer == verify.BAD
    changed = copy.deepcopy(memo)
    changed["content"] = [
        part.replace("method:cash", "method:invoice") for part in changed["content"]
    ]
    assert verify.check_signature(changed, changed["executions"][0]).answer == verify.BAD


def test_execution_of_a_memo_without_a_route_is_refused() -> None:
    memo = {
        "content": ["memo", "", "Тема", "Текст", "", "", f"1:{uuid.uuid4()}"],
        "signatures": [{"action": verify.SIGN}],
        "acknowledgements": [],
        "executions": [{"action": verify.DONE, "parts": ["kassa", "done", "1", "", "1"]}],
    }
    assert verify.execution_of(memo).problems == [
        "исполнение отмечено у записки, которой оно не положено"
    ]
    assert verify.execution_cells(memo) == []


def test_words_cover_every_method_document_and_mark() -> None:
    """Новый способ, документ или вид отметки без слова проверки лист не соберёт."""
    from hospitality.platform.memo_routes_config import ExecutionDocument, PaymentMethod

    assert set(verify.METHODS) == {method.value for method in PaymentMethod}
    assert set(verify.DOCUMENTS) == {document.value for document in ExecutionDocument}
    assert set(verify.MARKS) == {kind.value for kind in memos_api.ExecutionKind}
