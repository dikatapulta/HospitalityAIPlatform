"""Места на приём формы жалобы (#1954): тел с фото в памяти — не больше трёх разом."""

# ruff: noqa: F811

from __future__ import annotations

import asyncio
import io
import os
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import AsyncClient, Response
from PIL import Image
from structlog.testing import capture_logs

from hospitality.channels.web.complaint import form as complaint_form
from hospitality.channels.web.complaint import page, slots
from hospitality.channels.web.tests.conftest import WebHotel
from hospitality.channels.web.tests.test_complaint_form import (
    LIFT_FORM,
    _cases,
    _code,
    _files,
    _send,
    client,  # noqa: F401  (фикстура для pytest)
    hotel,  # noqa: F401  (фикстура для pytest)
    photos_on,  # noqa: F401  (фикстура для pytest)
    redis,  # noqa: F401  (фикстура для pytest)
)
from hospitality.modules.feedback import api as feedback_api
from hospitality.platform.upload_form import read_upload_form
from tests.conftest import fake_file_storage  # noqa: F401  (фикстура для pytest)


def _heavy_photo() -> bytes:
    """Снимок из шума: не сжимается, и тело с ним больше `LIGHT_BODY_BYTES`."""
    out = io.BytesIO()
    Image.frombytes("RGB", (200, 150), os.urandom(200 * 150 * 3)).save(out, format="PNG")
    assert len(out.getvalue()) > slots.LIGHT_BODY_BYTES
    return out.getvalue()


PHOTO = _heavy_photo()


class _Gate:
    """Тела, лежащие в памяти: от начала чтения до сохранённых фото; стоят, пока закрыт `open`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.open = asyncio.Event()
        self.held = self.peak = 0
        store = complaint_form._store_photos

        async def counted_read(*args: Any, **kwargs: Any) -> Any:
            self.held += 1
            self.peak = max(self.peak, self.held)
            await self.open.wait()
            return await read_upload_form(*args, **kwargs)

        async def counted_store(*args: Any, **kwargs: Any) -> None:
            await store(*args, **kwargs)
            self.held -= 1

        monkeypatch.setattr(complaint_form, "read_upload_form", counted_read)
        monkeypatch.setattr(complaint_form, "_store_photos", counted_store)

    async def full(self) -> None:
        async with asyncio.timeout(10):
            while self.held < slots.PHOTO_SLOTS:
                await asyncio.sleep(0.01)


async def test_burst_with_photos_reads_no_more_bodies_than_slots(
    client: AsyncClient, hotel: WebHotel, photos_on: None, fake_file_storage: Any,
    monkeypatch: pytest.MonkeyPatch
) -> None:  # fmt: skip
    gate = _Gate(monkeypatch)
    burst = [asyncio.create_task(_send(client, photos=[PHOTO])) for _ in range(8)]
    await gate.full()
    await asyncio.sleep(0.3)  # остальные дошли до места и ждут
    assert gate.held == slots.PHOTO_SLOTS

    gate.open.set()
    answers = await asyncio.gather(*burst)

    assert [answer.status_code for answer in answers] == [200] * 8
    assert gate.peak == slots.PHOTO_SLOTS
    assert len(await _cases(hotel)) == 8


async def test_words_go_through_while_photos_wait_for_a_slot(
    client: AsyncClient, hotel: WebHotel, photos_on: None, fake_file_storage: Any,
    monkeypatch: pytest.MonkeyPatch
) -> None:  # fmt: skip
    """Места заняты: фото — 503 и ничего не записано, а жалоба без фото уходит сразу."""
    gate = _Gate(monkeypatch)
    burst = [asyncio.create_task(_send(client, photos=[PHOTO])) for _ in range(slots.PHOTO_SLOTS)]
    await gate.full()
    monkeypatch.setattr(slots, "WAIT_SECONDS", 0.05)

    with capture_logs() as logs:
        refused = await _send(client, photos=[PHOTO])
    assert (refused.status_code, _code(refused)) == (503, feedback_api.ERR_COMPLAINT_FORM_BUSY)
    assert [log["reason"] for log in logs if log["event"] == "complaint_form_busy"] == ["no_slot"]

    monkeypatch.setattr(complaint_form, "read_upload_form", read_upload_form)
    assert (await _send(client)).json()["number"] == 1
    assert len(await _cases(hotel)) == 1 and await _files(hotel) == set()

    gate.open.set()
    assert {answer.status_code for answer in await asyncio.gather(*burst)} == {200}


async def test_slow_sender_is_cut_off_and_frees_the_slot(
    client: AsyncClient, hotel: WebHotel, photos_on: None, fake_file_storage: Any,
    monkeypatch: pytest.MonkeyPatch
) -> None:  # fmt: skip
    """Тело без конца: через `BODY_SECONDS` — отказ, а место достаётся следующему."""
    monkeypatch.setattr(slots, "PHOTO_SLOTS", 1)
    monkeypatch.setattr(slots, "BODY_SECONDS", 0.2)

    async def endless() -> AsyncIterator[bytes]:
        yield b'--b\r\nContent-Disposition: form-data; name="text"\r\n\r\n'
        await asyncio.Event().wait()

    async def slow() -> Response:
        headers = {
            page.DEVICE_HEADER: str(uuid.uuid4()),
            "Content-Type": "multipart/form-data; boundary=b",
        }
        return await client.post(LIFT_FORM, content=endless(), headers=headers)

    with capture_logs() as logs:
        async with asyncio.timeout(8):  # без потолка первая отправка не кончилась бы никогда
            refused, sent = await asyncio.gather(slow(), _send(client, photos=[PHOTO]))

    assert (refused.status_code, _code(refused)) == (503, feedback_api.ERR_COMPLAINT_FORM_BUSY)
    assert [log["reason"] for log in logs if log["event"] == "complaint_form_busy"] == ["slow_body"]
    assert sent.status_code == 200
    assert len(await _cases(hotel)) == 1


async def test_slot_is_free_before_the_complaint_is_written(
    client: AsyncClient, hotel: WebHotel, photos_on: None, fake_file_storage: Any,
    monkeypatch: pytest.MonkeyPatch
) -> None:  # fmt: skip
    """Запись дела ждёт своих мест (#1946) уже без байтов фото — место приёма не держит."""
    monkeypatch.setattr(slots, "PHOTO_SLOTS", 1)
    written = feedback_api.open_complaint

    async def with_a_free_slot(*args: Any, **kwargs: Any) -> feedback_api.ComplaintRead:
        async with asyncio.timeout(1), slots.photo_slot():
            pass
        return await written(*args, **kwargs)

    monkeypatch.setattr(feedback_api, "open_complaint", with_a_free_slot)

    assert (await _send(client, photos=[PHOTO])).status_code == 200


def test_waiting_fits_into_the_patience_of_the_page() -> None:
    """Страница ждёт 90 секунд (`assets/form.js`): отказ сервера приходит раньше."""
    assert slots.WAIT_SECONDS + slots.BODY_SECONDS <= 75
