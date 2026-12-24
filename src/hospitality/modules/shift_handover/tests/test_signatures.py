"""Подписи смены в своей сессии (spec 0103 §6, §11 «Подписи»; #1564): состав при фиксации,
подпись к редакции, закрытие при одной и одной, поздняя подпись, «Исправить» гасит подписи,
только вставка в базе и RLS."""

# ruff: noqa: F811

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from hospitality.modules.shift_handover import api as handover_api
from hospitality.modules.shift_handover.signature_models import HandoverSignature
from hospitality.modules.shift_handover.signature_reading import signature_aad
from hospitality.modules.shift_handover.signing import signed_sha
from hospitality.modules.shift_handover.tests.conftest import (
    PAST,
    Hotel,
    configure,
    fill,
    make_hotel,
    member,
)
from hospitality.modules.shift_handover.tests.test_revisions import MISMATCH
from hospitality.platform.field_encryption import decrypt_field
from hospitality.platform.models import StaffRole
from hospitality.platform.staff_auth import StaffContext
from hospitality.platform.staff_confirm import (
    ConfirmationProof,
    ConfirmationSubject,
    ProofStatus,
    verify_proof,
)
from hospitality.platform.staff_passkey_binding import begin_binding, finish_binding
from hospitality.shared.db import session_scope
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context
from tests.conftest import FakeRateLimitRedis
from tests.passkey_authenticator import IPHONE_SAFARI_UA, SoftAuthenticator, staff_member
from tests.test_staff_auth import PASSWORD

IP = "10.0.0.11"


@pytest.fixture
def shared_redis() -> Iterator[FakeRateLimitRedis]:
    """Один фейк Redis на тест: вызов подтверждения живёт между `begin` и `complete`."""
    fake = FakeRateLimitRedis()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("hospitality.shared.ratelimit.create_redis_client", lambda: fake)
        yield fake


@pytest.fixture
async def signing_hotel(hotel: Hotel, shared_redis: FakeRateLimitRedis) -> Hotel:
    await configure(hotel.tenant_id, signatures_enabled=True)
    return hotel


async def problem(call: Any) -> tuple[str, str | None]:
    with pytest.raises(AppError) as caught:
        await call
    details = caught.value.details or [{}]
    return caught.value.code, details[0].get("problem")


async def frozen_with(
    hotel: Hotel, out: list[StaffContext], into: list[StaffContext], shift: str = "day"
) -> handover_api.HandoverRead:
    with tenant_context(hotel.tenant_id):
        handover = await handover_api.open_handover(hotel.desk, PAST, shift)
    roster = {f"out.{n}": str(staff.user_id) for n, staff in enumerate(out, start=1)}
    roster |= {f"in.{n}": str(staff.user_id) for n, staff in enumerate(into, start=1)}
    await fill(hotel, handover.id, {**MISMATCH, **roster})
    with tenant_context(hotel.tenant_id):
        return await handover_api.freeze(hotel.desk, handover.id)


async def sign(
    hotel: Hotel, staff: StaffContext, read: handover_api.HandoverRead, remark: str = ""
) -> handover_api.HandoverRead:
    # Логин отеля хранится заглавными (`create_staff_user`), как его приводит вход.
    assert staff.login is not None
    staff = staff.model_copy(update={"login": staff.login.upper()})
    with tenant_context(hotel.tenant_id):
        request = await handover_api.begin_signature(staff, read.id, read.revision.number, remark)
        answer = handover_api.PasswordAnswer(
            challenge_id=request.challenge_id, password=PASSWORD, client_ip=IP
        )
        return await handover_api.complete_signature(
            staff, read.id, read.revision.number, remark, answer
        )


async def test_roster_is_chosen_from_reception_and_managers_once_per_person(
    signing_hotel: Hotel,
) -> None:
    hotel = signing_hotel
    with tenant_context(hotel.tenant_id):
        options = {option.user_id for option in await handover_api.signer_options(hotel.desk)}
        handover = await handover_api.open_handover(hotel.desk, PAST, "day")
    assert {hotel.desk.user_id, hotel.senior.user_id, hotel.manager.user_id} <= options
    assert hotel.maid.user_id not in options

    await fill(hotel, handover.id, {"out.1": str(hotel.desk.user_id)})
    with tenant_context(hotel.tenant_id):
        change = handover_api.FieldChange
        assert await problem(
            handover_api.save_field(hotel.desk, handover.id, change(name="in.1", value="x"))
        ) == ("ERR-HANDOVER-004", "signer")
        assert await problem(
            handover_api.save_field(
                hotel.desk, handover.id, change(name="in.1", value=str(hotel.maid.user_id))
            )
        ) == ("ERR-HANDOVER-004", "signer")
        assert await problem(
            handover_api.save_field(
                hotel.desk, handover.id, change(name="in.2", value=str(hotel.desk.user_id))
            )
        ) == ("ERR-HANDOVER-004", "signer_twice")
        # Без принимающего не фиксируется.
        assert await problem(handover_api.freeze(hotel.desk, handover.id)) == (
            "ERR-HANDOVER-004",
            "roster",
        )
    read = await fill(hotel, handover.id, {"in.2": str(hotel.second_desk.user_id)})
    assert read.revision.roster is not None
    assert read.revision.roster.out[0] == hotel.desk.user_id
    assert read.revision.roster.into == (None, hotel.second_desk.user_id, None)
    assert read.revision.signers_in[1] == "Test Staff"


async def test_one_and_one_close_the_shift_late_signature_goes_to_same_revision(
    signing_hotel: Hotel,
) -> None:
    hotel = signing_hotel
    read = await frozen_with(hotel, [hotel.desk], [hotel.second_desk, hotel.senior])
    with tenant_context(hotel.tenant_id):
        assert [item.side for item in await handover_api.awaiting_signatures(hotel.desk)] == [
            handover_api.SignatureSide.OUT
        ]
        # «Подписано на бумаге» при подписях в программе нет.
        assert (await problem(handover_api.sign_on_paper(hotel.second_desk, read.id)))[0] == (
            "ERR-HANDOVER-002"
        )
        # Не в составе — не его подпись; замечание — только у принимающего.
        assert (await problem(handover_api.begin_signature(hotel.manager, read.id, 1)))[0] == (
            "ERR-HANDOVER-001"
        )
        assert await problem(handover_api.begin_signature(hotel.desk, read.id, 1, "мелочь")) == (
            "ERR-HANDOVER-004",
            "remark",
        )
        # Подписант видел другую редакцию.
        assert (await problem(handover_api.begin_signature(hotel.desk, read.id, 2)))[0] == (
            "ERR-HANDOVER-002"
        )

    after_out = await sign(hotel, hotel.desk, read)
    assert after_out.status is handover_api.HandoverStatus.FROZEN
    with tenant_context(hotel.tenant_id):
        assert await handover_api.awaiting_signatures(hotel.desk) == []
        assert (await problem(handover_api.begin_signature(hotel.desk, read.id, 1)))[0] == (
            "ERR-HANDOVER-002"
        )

    closed = await sign(hotel, hotel.second_desk, read, "Не хватает ключа, чек 4111111111111111")
    assert closed.status is handover_api.HandoverStatus.CLOSED
    assert closed.closed_by_user_id == hotel.second_desk.user_id
    assert closed.signed_revision == 1
    accepted = closed.signatures[1]
    # Номер карты в замечании не хранится (NG-3).
    assert (accepted.side, accepted.remark) == (
        handover_api.SignatureSide.IN,
        "Не хватает ключа, чек [card ****1111]",
    )

    # Объявленный и не подписавший видит смену и после закрытия; подпись — к той же редакции.
    with tenant_context(hotel.tenant_id):
        late = await handover_api.awaiting_signatures(hotel.senior)
    assert [(item.revision, item.status) for item in late] == [
        (1, handover_api.HandoverStatus.CLOSED)
    ]
    final = await sign(hotel, hotel.senior, read)
    assert [signature.user_id for signature in final.signatures] == [
        hotel.desk.user_id,
        hotel.second_desk.user_id,
        hotel.senior.user_id,
    ]
    with tenant_context(hotel.tenant_id):
        history = await handover_api.list_handovers(hotel.senior)
    assert history[0].signed_in_program


async def test_reopen_voids_signatures_and_new_draft_takes_previous_acceptors(
    signing_hotel: Hotel,
) -> None:
    hotel = signing_hotel
    read = await frozen_with(hotel, [hotel.desk], [hotel.second_desk])
    await sign(hotel, hotel.desk, read)
    with tenant_context(hotel.tenant_id):
        draft = await handover_api.reopen(hotel.desk, read.id)
        assert (draft.signed_revision, draft.signatures) == (None, ())
        assert draft.revision.roster == read.revision.roster
        # Страница со старой редакцией устарела.
        assert (await problem(handover_api.begin_signature(hotel.second_desk, read.id, 1)))[
            0
        ] == "ERR-HANDOVER-002"
        again = await handover_api.freeze(hotel.desk, read.id)
        assert again.revision.content_sha256 != read.revision.content_sha256
        assert [item.revision for item in await handover_api.awaiting_signatures(hotel.desk)] == [2]
    await sign(hotel, hotel.desk, again)
    closed = await sign(hotel, hotel.second_desk, again)
    assert closed.status is handover_api.HandoverStatus.CLOSED
    assert {signature.user_id for signature in closed.signatures} == {
        hotel.desk.user_id,
        hotel.second_desk.user_id,
    }

    # Следующая смена: «Сдают» по умолчанию — принявшие эту.
    with tenant_context(hotel.tenant_id):
        night = await handover_api.open_handover(hotel.senior, PAST, "night")
    assert night.revision.roster is not None
    assert night.revision.roster.out == (hotel.second_desk.user_id, None, None)
    assert night.revision.signers_out[0] == "Test Staff"


async def test_passkey_signature_proves_revision_hash_with_remark(signing_hotel: Hotel) -> None:
    hotel = signing_hotel
    manager = (
        await staff_member(hotel.tenant_id, "hotel-handover", role=StaffRole.MANAGER)
    ).context
    device = SoftAuthenticator()
    options = await begin_binding(
        manager, PASSWORD, client_ip=IP, device_token=None, user_agent=IPHONE_SAFARI_UA
    )
    await finish_binding(
        manager, device.register(options), user_agent=IPHONE_SAFARI_UA, notice_url="/"
    )
    read = await frozen_with(hotel, [hotel.desk], [manager])
    with tenant_context(hotel.tenant_id):
        request = await handover_api.begin_signature(manager, read.id, 1, "Сейф пересчитан")
        answer = handover_api.PasskeyAnswer(
            challenge_id=request.challenge_id, credential_json=device.sign(request.options_json)
        )
        signed = await handover_api.complete_signature(
            manager, read.id, 1, "Сейф пересчитан", answer
        )
    assert signed.signatures[0].method is handover_api.SignatureMethod.PASSKEY
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            row = (
                await session.execute(
                    text(
                        "SELECT s.id, s.proof_ciphertext, s.content_sha256, r.id,"
                        " r.content_sha256 FROM handover_signatures s"
                        " JOIN handover_revisions r ON r.id = s.revision_id"
                    )
                )
            ).one()
    stub = HandoverSignature(id=row[0], tenant_id=hotel.tenant_id)
    proof = ConfirmationProof.model_validate_json(
        decrypt_field(row[1], signature_aad(stub, "proof_ciphertext"))
    )
    expected = signed_sha(row[4], handover_api.SignatureSide.IN, "Сейф пересчитан")
    assert row[2] == expected
    subject = ConfirmationSubject(
        tenant_id=hotel.tenant_id,
        record_id=row[3],
        action=handover_api.ACTION_ACCEPT,
        content_sha256=expected,
    )
    assert await verify_proof(subject, proof, signer_user_id=manager.user_id) is (
        ProofStatus.VERIFIED
    )
    # Другое замечание — другая подпись: доказательство к нему не подходит.
    other = subject.model_copy(
        update={"content_sha256": signed_sha(row[4], handover_api.SignatureSide.IN, "")}
    )
    assert await verify_proof(other, proof, signer_user_id=manager.user_id) is (
        ProofStatus.MISMATCH
    )


async def test_signatures_are_insert_only_and_isolated(signing_hotel: Hotel) -> None:
    hotel = signing_hotel
    read = await frozen_with(hotel, [hotel.desk], [hotel.second_desk])
    await sign(hotel, hotel.desk, read)
    with tenant_context(hotel.tenant_id):
        for statement in (
            "UPDATE handover_signatures SET content_sha256 = repeat('0', 64)",
            "DELETE FROM handover_signatures",
        ):
            with pytest.raises(DBAPIError, match="insert-only"):
                async with session_scope() as session:
                    await session.execute(text(statement))
        draft = await handover_api.reopen(hotel.desk, read.id)
        with pytest.raises(DBAPIError, match="only a frozen"):
            async with session_scope() as session:
                # Под незамороженную редакцию подпись не вставить.
                await session.execute(
                    text(
                        "INSERT INTO handover_signatures (id, tenant_id, revision_id, side,"
                        " signer_user_id, signer_ciphertext, method, proof_ciphertext,"
                        " content_sha256, session_user_id, signed_at)"
                        " SELECT :id, tenant_id, id, 'in', :user, '\\x00', 'password',"
                        " '\\x00', repeat('0', 64), :user, now()"
                        " FROM handover_revisions WHERE number = 2"
                    ),
                    {"id": uuid.uuid4(), "user": hotel.second_desk.user_id},
                )
    assert draft.revision.number == 2

    other = await make_hotel("hotel-handover-other")
    with tenant_context(other.tenant_id):
        async with session_scope() as session:
            assert await session.scalar(text("SELECT count(*) FROM handover_signatures")) == 0


async def test_without_flag_roster_is_not_kept_and_signing_is_absent(hotel: Hotel) -> None:
    newcomer = await member(hotel.tenant_id, "hotel-handover")
    with tenant_context(hotel.tenant_id):
        handover = await handover_api.open_handover(hotel.desk, PAST, "day")
    read = await fill(hotel, handover.id, {**MISMATCH, "out.1": "Айгерим"})
    assert read.revision.roster is None
    with tenant_context(hotel.tenant_id):
        frozen = await handover_api.freeze(hotel.desk, handover.id)
        assert frozen.revision.signers_out[0] == "Айгерим"
        assert (await problem(handover_api.awaiting_signatures(newcomer)))[0] == (
            "ERR-HANDOVER-001"
        )
        assert (await problem(handover_api.begin_signature(hotel.desk, handover.id, 1)))[0] == (
            "ERR-HANDOVER-001"
        )
        closed = await handover_api.sign_on_paper(hotel.second_desk, handover.id)
    assert (closed.status, closed.signatures) == (handover_api.HandoverStatus.CLOSED, ())
