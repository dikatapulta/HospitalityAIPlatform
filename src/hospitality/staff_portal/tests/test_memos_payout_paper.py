"""Записка о выплате на листе и в архиве формата 10 (spec 0117 §8–§9, §11; #1894): проверка из
архива сходится, реестр называет порядок и исполнение без фамилий и сумм, прежние записки — рядом.

F811 отключён на файл: фикстуры модуля реимпортированы, и параметр теста обязан называться
как они — так pytest связывает их.
"""

# ruff: noqa: F811

from __future__ import annotations

import csv
import io
from pathlib import Path

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.tests import payment
from hospitality.modules.memos.tests.conftest import (  # noqa: F401  (фикстуры модуля)
    Hotel,
    approved_memo,
    fake_redis,
    hotel,
)
from hospitality.modules.memos.tests.payment import mark
from hospitality.modules.memos.tests.payout import (
    ACCRUED,
    FNB,
    FNB_TITLE,
    PAID,
    ROOMS_TITLE,
    approved,
    payroll,
    routes,
    set_up,
)
from hospitality.staff_portal import memos_archive_file, memos_selection
from hospitality.staff_portal import memos_archive_verify as verify
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.tests.test_memos_archive_verify import _verify
from hospitality.staff_portal.tests.test_memos_execution_paper import (
    _one,
    _package,
    _problems,
    _to_march,
)
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура хранилища)

ARCHIVED = memos_archive_file.REGISTER_CSV


async def test_archive_with_payouts_verifies(hotel: Hotel, tmp_path: Path) -> None:
    """Обычная, денежная, исполненная выплата и недоделанная по другому порядку — в одном файле."""
    ordinary = await approved_memo(hotel)
    await payment.set_up(hotel)
    money = await payment.approved(hotel)
    await set_up(hotel)
    done, half = await approved(hotel), await approved(hotel, FNB, hotel.signer_b)
    await mark(hotel, hotel.signer_b, done, ACCRUED)
    await mark(hotel, hotel.outsider, done, PAID)
    await _to_march(hotel, ordinary, money, done, half)

    files = await _package(hotel)
    for name, content in files.items():
        path = tmp_path / "архив" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    shown = _verify(tmp_path / "архив" / "проверка.py", code=0, tmp_path=tmp_path).stdout
    assert shown.count("  Лист: совпадает с доказательствами") == 4
    for line in (
        "Отдел кадров: Подписал(а)",
        "Операционный директор: Подписал(а)",
        "Бухгалтер расчётов: исполнено · Отметил(а) исполнение",
        "Касса: исполнено, № 77 · Отметил(а) исполнение",
    ):
        assert line in shown, line

    register = files[ARCHIVED].decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(register), delimiter=";"))[1:]
    execution, template, title = (
        texts.ARCHIVE_COLUMNS.index(name) for name in ("Исполнение", "Вид", "Тема")
    )
    assert [(row[template], row[title]) for row in rows[2:]] == [
        (ROOMS_TITLE, ROOMS_TITLE),
        (FNB_TITLE, FNB_TITLE),
    ]
    assert [row[execution] for row in rows[2:]] == [
        "Бухгалтер расчётов: исполнено; Касса: исполнено, расходный кассовый ордер № 77",
        "Бухгалтер расчётов: не исполнено; Касса: не исполнено",
    ]
    for name in (ARCHIVED, memos_archive_file.REGISTER_HTML, memos_archive_file.UNFINISHED_CSV):
        body = files[name].decode("utf-8-sig")
        assert "Тестов" not in body and "12 000" not in body


async def test_payout_sheet_has_steps_and_no_method(hotel: Hotel) -> None:
    await set_up(hotel)
    memo_id = await approved(hotel)
    await _to_march(hotel, memo_id)
    memo, html = _one(await _package(hotel))
    assert memo["format"] == verify.FORMAT == 10 and _problems(memo, html) == []
    assert "Способ оплаты" not in html and "Тема" in html and ROOMS_TITLE in html
    [found] = verify.sheet_problems(memo, html.replace(">Отдел кадров<", ">Директор<"))
    assert found.startswith("названия шагов на листе не те")


async def test_archive_filter_names_the_routes(hotel: Hotel) -> None:
    """Порядок выплаты — вид записки в отборе выгрузки: ключ порядка стоит на месте шаблона."""
    from hospitality.modules.memos.tests.test_payout_settings import _config

    await set_up(hotel)
    names = memos_selection._template_names(await _config(hotel))
    assert {route.key: route.title for route in routes(hotel)}.items() <= names.items()
    assert len(payroll(hotel)) == 2 and memos_api.FREE_FORM_TEMPLATE in names
