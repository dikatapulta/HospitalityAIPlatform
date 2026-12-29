"""Записки банкета на листе и в архиве формата 10 (spec 0117 §6, §8, §11; #1897): `проверка.py`
сверяет мероприятие и расчёт с подписанным и пересчитывает его, подменённые числа и версию стандарта
называет; реестр — без названия мероприятия и сумм, прежние записки сходятся рядом.

F811 отключён на файл: фикстуры модуля реимпортированы, и параметр теста обязан называться
как они — так pytest связывает их.
"""

# ruff: noqa: F811

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.tests import banquet, payment
from hospitality.modules.memos.tests.banquet import EVENT, KITCHEN, SERVICE, SUPPLY
from hospitality.modules.memos.tests.conftest import (  # noqa: F401  (фикстуры модуля)
    Hotel,
    act,
    approved_memo,
    fake_redis,
    hotel,
)
from hospitality.modules.memos.tests.payment import mark
from hospitality.modules.memos.tests.payout import ACCRUED, PAID
from hospitality.staff_portal import memos_archive_file
from hospitality.staff_portal import memos_archive_verify as verify
from hospitality.staff_portal.tests.test_memos_archive_verify import _verify
from hospitality.staff_portal.tests.test_memos_execution_paper import (
    _one,
    _package,
    _problems,
    _to_march,
)
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура хранилища)

NBSP = "\N{NO-BREAK SPACE}"
PROBLEM = "расчёт банкета не следует из норм, числа гостей и ставок"


def _unpack(files: dict[str, bytes], folder: Path) -> Path:
    for name, content in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return folder / "проверка.py"


async def test_archive_with_banquets_verifies(hotel: Hotel, tmp_path: Path) -> None:
    """Обычная, денежная и три записки банкета — исполненная, согласованная и отказанная — в одном
    файле; название мероприятия и суммы — только внутри записок."""
    ordinary = await approved_memo(hotel)
    await payment.set_up(hotel)
    money = await payment.approved(hotel)
    await banquet.set_up(hotel)
    memos = await banquet.sent(hotel, title="Юбилей: 10 лет")
    await banquet.sign(hotel, SERVICE, memos[SERVICE])
    await mark(hotel, hotel.signer_b, memos[SERVICE], ACCRUED)
    await mark(hotel, hotel.outsider, memos[SERVICE], PAID)
    await banquet.sign(hotel, SUPPLY, memos[SUPPLY])
    reject = memos_api.RejectIntent(comment="Повара свои")
    await act(hotel, hotel.senior, memos[KITCHEN], reject)
    await _to_march(hotel, ordinary, money, *memos.values())

    files = await _package(hotel)
    script = _unpack(files, tmp_path / "архив")
    shown = _verify(script, "--text", code=0, tmp_path=tmp_path).stdout
    assert shown.count("  Лист: совпадает с доказательствами") == 5
    for line in (
        "Мероприятие: Юбилей: 10 лет",
        "Дата и начало: 14.02.2027, 18:00",
        "Официанты: 1 на 10 гостей — 11 чел.",
        "Стоимость банкета: 1 000 000,10 ₸",
        "Снабжение: 12,5 % = 125 000,01 ₸",
        "Стандарт отеля: версия 1",
        "Способ оплаты: наличные",
        "Бухгалтер расчётов: исполнено",
    ):
        assert line in shown.replace(NBSP, " "), line
    for name in (memos_archive_file.REGISTER_CSV, memos_archive_file.REGISTER_HTML):
        register = files[name].decode("utf-8-sig").replace(NBSP, " ")
        assert "Банкет: повара · 14.02.2027" in register
        assert "Юбилей" not in register and "000,00" not in register


@pytest.fixture
async def service(hotel: Hotel) -> tuple[dict[str, Any], str]:
    await banquet.set_up(hotel)
    memo_id = (await banquet.sent(hotel))[SERVICE]
    await banquet.sign(hotel, SERVICE, memo_id)
    await _to_march(hotel, memo_id)
    return _one(await _package(hotel))


async def test_changed_numbers_are_named(service: tuple[dict[str, Any], str]) -> None:
    """Подменили лист, расчёт или версию стандарта — «не сходится», каждое своими словами. Отправка
    подтверждена ключом: подпись не сойдётся с изменённым содержимым."""
    memo, html = service
    assert memo["format"] == verify.FORMAT == 10
    assert _problems(memo, html) == [] == verify.banquet_problems(memo)
    author = next(row for row in memo["signatures"] if row["action"] == verify.SEND)
    assert verify.check_signature(memo, author).answer == verify.OK
    on_sheet = "мероприятие и расчёт на листе не те, что в доказательствах"
    for was, now in (
        ("11 чел.", "12 чел."),
        ("версия 1", "версия 2"),
        (EVENT, "Свадьба"),
        ("14.02.2027, 18:00", "15.02.2027, 18:00"),
    ):
        assert was in html
        assert on_sheet in verify.sheet_problems(memo, html.replace(was, now))
    parts = memo["content"]
    for was, now, broken in (
        ("form:standard:1", "form:standard:2", False),
        ("form:guests:101", "form:guests:100", True),
        ("form:total:159001.50", "form:total:59001.50", True),
        (
            "form:staff:waiters:10:11:12000.00:132000.00",
            "form:staff:waiters:10:12:12000.00:144000.00",
            True,
        ),
    ):
        wrong = copy.deepcopy(memo)
        wrong["content"] = [now if part == was else part for part in parts]
        assert wrong["content"] != parts, was
        assert verify.check_signature(wrong, author).answer == verify.BAD
        assert on_sheet in verify.sheet_problems(wrong, html)
        assert (verify.banquet_problems(wrong) == [PROBLEM]) is broken


async def test_unknown_field_is_not_silent(service: tuple[dict[str, Any], str]) -> None:
    """Поле, которого этой проверке не показали на листе, она называет, а не пропускает."""
    memo, html = service
    memo["content"].append("form:bonus:5000.00")
    [found] = verify.sheet_problems(memo, html)
    assert found.startswith("мероприятие и расчёт на листе")


def test_supply_is_recounted() -> None:
    """Доля — до тиына половиной вверх, как в программе."""

    def memo(amount: str, percent: str, total: str) -> dict[str, Any]:
        fields = [f"amount:cost:{amount}", f"supply:{percent}", f"total:{total}", "guests:5"]
        return {"content": [""] * 6 + [f"form:{field}" for field in fields]}

    assert verify.banquet_problems(memo("0.10", "5.00", "0.01")) == []
    assert verify.banquet_problems(memo("0.10", "5.00", "0.00")) == [PROBLEM]
    rows = verify.banquet_rows(["supply:33.30", "total:10.00"])
    assert rows == [("Снабжение", f"33,3 % = 10,00{NBSP}₸")]  # итог назван в самой строке
    assert verify.percent_text("30.00") == "30"
