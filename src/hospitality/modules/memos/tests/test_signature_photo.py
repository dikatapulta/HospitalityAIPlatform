"""Образец подписи снимком (spec 0077 §4.1, #1881): хранится рядом со штрихами в той же
колонке, прежние строки читаются, подписанное штрихами после замены не меняется, правила
гашения и ретеншна — одни на оба вида."""

from __future__ import annotations

import base64
import io

import pytest
from PIL import Image
from sqlalchemy import select, text
from structlog.testing import capture_logs

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos import samples
from hospitality.modules.memos.models import MemoSignatureSample
from hospitality.modules.memos.tests.conftest import STROKES, Hotel, act, draft
from hospitality.platform.field_encryption import decrypt_field, encrypt_field, field_aad
from hospitality.platform.file_sandbox import SandboxFailedError
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context
from tests.test_file_signature import make_signature, png_bytes

PHOTO = png_bytes(make_signature())


async def _rows(hotel: Hotel) -> list[MemoSignatureSample]:
    async with session_scope() as session:
        rows = await session.scalars(
            select(MemoSignatureSample)
            .where(MemoSignatureSample.user_id == hotel.author.user_id)
            .order_by(MemoSignatureSample.created_at)
        )
        return list(rows)


def _aad(row: MemoSignatureSample) -> str:
    return field_aad(row.tenant_id, "memo_signature_samples", row.id, "strokes_ciphertext")


async def test_photo_replaces_strokes_but_not_signed_memos(hotel: Hotel) -> None:
    """Снимок гасит штрихи; записка, подписанная штрихами, показывает штрихи и дальше."""
    with tenant_context(hotel.tenant_id):
        old = await memos_api.create_draft(hotel.author, draft(hotel))
    await act(hotel, hotel.author, old, memos_api.SendIntent())

    with tenant_context(hotel.tenant_id), capture_logs() as logs:
        await memos_api.set_signature_photo(hotel.author, PHOTO)
        current = await memos_api.current_signature_sample(hotel.author)
        new = await memos_api.create_draft(hotel.author, draft(hotel))
    assert current is not None and isinstance(current.drawing, memos_api.SignatureImage)
    with Image.open(io.BytesIO(current.drawing.png)) as picture:
        assert picture.size == (current.drawing.width, current.drawing.height)
    assert current.drawing.png != PHOTO  # собран заново
    # В логах — id и вид, а не байты; в `repr` их тоже нет.
    [line] = [log for log in logs if log["event"] == "memo_signature_sample_set"]
    assert line["kind"] == "photo" and "png" not in line
    assert "png" not in repr(current)

    await act(hotel, hotel.author, new, memos_api.SendIntent())
    with tenant_context(hotel.tenant_id):
        signed_before = (await memos_api.get_memo(hotel.author, old)).signatures[0]
        signed_after = (await memos_api.get_memo(hotel.author, new)).signatures[0]
        assert signed_before.sample is not None and signed_before.sample.drawing == STROKES
        assert signed_after.sample is not None and signed_after.sample.drawing == current.drawing
        # Доказательство — подтверждение, а не картинка: от вида образца ответ не зависит.
        assert signed_before.proof_status == signed_after.proof_status

        # «Сбросить подпись» гасит и снимок.
        assert await memos_api.revoke_signature_sample(hotel.author.user_id)
        assert await memos_api.current_signature_sample(hotel.author) is None


async def test_rows_written_before_photos_are_read_as_they_are(hotel: Hotel) -> None:
    """Формат шифртекста штрихов прежний: строка, записанная до #1881, читается без переделки."""
    with tenant_context(hotel.tenant_id):
        [row] = await _rows(hotel)
        stored = decrypt_field(row.strokes_ciphertext, _aad(row))
        assert stored == '{"strokes":[[[10,10],[200,180],[400,90]]]}'

        async with session_scope() as session:
            await session.execute(
                text("UPDATE memo_signature_samples SET strokes_ciphertext = :blob WHERE id = :id"),
                {"blob": encrypt_field('{"strokes":[[[1,2],[3,4]]]}', _aad(row)), "id": row.id},
            )
        current = await memos_api.current_signature_sample(hotel.author)
    assert current is not None
    assert current.drawing == memos_api.SignatureStrokes(strokes=(((1, 2), (3, 4)),))


async def test_photo_is_stored_encrypted(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        await memos_api.set_signature_photo(hotel.author, PHOTO)
        current = await memos_api.current_signature_sample(hotel.author)
        [drawn, photo] = await _rows(hotel)
    assert current is not None and isinstance(current.drawing, memos_api.SignatureImage)
    assert drawn.revoked_at is not None and photo.revoked_at is None
    assert b"PNG" not in photo.strokes_ciphertext
    assert base64.b64encode(current.drawing.png)[:16] not in photo.strokes_ciphertext


async def test_bad_photo_keeps_the_sample(hotel: Hotel, monkeypatch: pytest.MonkeyPatch) -> None:
    """Не подпись — ERR-PLATFORM-002 с причиной; песочница не отвечает — 503. Образец прежний."""
    blank = png_bytes(Image.new("RGBA", (300, 100), (0, 0, 0, 0)))
    white = png_bytes(Image.new("RGB", (300, 100), "white"))
    with tenant_context(hotel.tenant_id):
        for data, reason in ((b"GIF89a", "not_image"), (blank, "blank"), (white, "solid")):
            with pytest.raises(AppError) as refused:
                await memos_api.set_signature_photo(hotel.author, data)
            assert refused.value.status_code == 422
            assert refused.value.details == [{"field": "image", "reason": reason}]

        async def dead(data: bytes) -> object:
            raise SandboxFailedError("child did not start")

        monkeypatch.setattr(samples, "rebuild_signature_isolated", dead)
        with pytest.raises(AppError) as failed:
            await memos_api.set_signature_photo(hotel.author, PHOTO)
        assert (failed.value.code, failed.value.status_code) == ("ERR-FILES-006", 503)

        current = await memos_api.current_signature_sample(hotel.author)
        assert current is not None and current.drawing == STROKES
        assert len(await _rows(hotel)) == 1
