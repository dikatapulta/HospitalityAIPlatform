"""Архив месяца (spec 0088 §9, PR 2): что вошло и что нет, кто вправе (и суперадмин —
хранитель по умолчанию, #1358), подтверждение, журнал выгрузок, строка участнику, срок
хранения журнала.

Времена записок сдвигаются в базе в закончившийся месяц: подтверждаемое содержимое
времён не несёт, доказательства сходятся как были. Март 2026 для прогона всегда прошлый.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Awaitable
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import func, select, update
from structlog.testing import capture_logs

from hospitality.modules.memos import api as memos_api
from hospitality.modules.memos.codec import archive_subject, seal_memo
from hospitality.modules.memos.models import Memo, MemoArchiveExport
from hospitality.modules.memos.tests.conftest import (
    BODY,
    IP,
    STROKES,
    Hotel,
    act,
    configure,
    draft,
    make_hotel,
    sent_memo,
    stage_of,
)
from hospitality.platform.events import SuperadminActionKind
from hospitality.platform.field_encryption import decrypt_field, field_aad
from hospitality.platform.models import TenantMembership, User
from hospitality.platform.staff_auth import ERR_AUTH_FORBIDDEN, StaffContext
from hospitality.platform.staff_confirm import (
    ConfirmationMethod,
    ConfirmationProof,
    ProofStatus,
    verify_proof,
)
from hospitality.platform.staff_passkey_binding import begin_binding, finish_binding
from hospitality.platform.staff_passkeys import ERR_AUTH_CONFIRMATION_FAILED
from hospitality.platform.staff_team import deactivate_member
from hospitality.shared.db import platform_session_scope, session_scope, utc_now
from hospitality.shared.errors import VALIDATION_ERROR_CODE, AppError
from hospitality.shared.events import OutboxEvent
from hospitality.shared.tenancy import tenant_context
from tests.passkey_authenticator import IPHONE_SAFARI_UA, SoftAuthenticator, staff_member
from tests.test_staff_auth import PASSWORD

Status = memos_api.MemoStatus

MARCH = date(2026, 3, 1)
FEBRUARY = date(2026, 2, 1)
# Полночь по Алматы (UTC+5): март отеля — с 28.02 19:00 до 31.03 19:00 UTC.
MARCH_START = datetime(2026, 2, 28, 19, 0, tzinfo=UTC)
MARCH_END = datetime(2026, 3, 31, 19, 0, tzinfo=UTC)
SECOND = timedelta(seconds=1)
FILE = b"archive"


async def _code(call: Awaitable[object]) -> str:
    with pytest.raises(AppError) as error:
        await call
    return error.value.code


async def _make_keeper(hotel: Hotel, staff: StaffContext) -> None:
    async with platform_session_scope() as session:
        await session.execute(
            update(TenantMembership)
            .where(
                TenantMembership.user_id == staff.user_id,
                TenantMembership.tenant_id == hotel.tenant_id,
            )
            .values(memo_archive_keeper=True)
        )


@pytest.fixture
async def keeper(hotel: Hotel) -> StaffContext:
    """Хранитель — сотрудник, в записках не участвующий."""
    await _make_keeper(hotel, hotel.outsider)
    return hotel.outsider


async def _shift(hotel: Hotel, memo_id: uuid.UUID, **times: datetime) -> None:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(update(Memo).where(Memo.id == memo_id).values(**times))


async def _decided(hotel: Hotel, moment: datetime, outcome: Status = Status.APPROVED) -> uuid.UUID:
    """Записка с одним этапом, закрытая им в этот миг; отправлена — часом раньше."""
    memo_id = await sent_memo(hotel, signers=(hotel.boss,))
    intent: memos_api.MemoIntent = memos_api.SignIntent()
    if outcome is Status.REJECTED:
        intent = memos_api.RejectIntent(comment="Переделать")
    elif outcome is Status.RETURNED:
        intent = memos_api.ReturnIntent(comment="Переделать")
    await act(hotel, hotel.boss, memo_id, intent)
    await _shift(hotel, memo_id, sent_at=moment - timedelta(hours=1), decided_at=moment)
    return memo_id


async def _withdrawn(hotel: Hotel, moment: datetime) -> uuid.UUID:
    memo_id = await sent_memo(hotel)
    with tenant_context(hotel.tenant_id):
        await memos_api.withdraw(hotel.author, memo_id)
    await _shift(hotel, memo_id, sent_at=moment - timedelta(hours=1), withdrawn_at=moment)
    return memo_id


class _Builder:
    """Сборщик кабинета в тестах: запоминает прочитанный месяц, читает файлы его вложений
    читателем модуля, как кабинет, и отдаёт готовые байты."""

    def __init__(self) -> None:
        self.archive: memos_api.MonthArchive | None = None
        self.files: dict[uuid.UUID, bytes] = {}
        self.read: memos_api.AttachmentReader | None = None

    async def __call__(
        self, archive: memos_api.MonthArchive, read: memos_api.AttachmentReader
    ) -> bytes:
        self.archive, self.read = archive, read
        for memo in archive.memos:
            for attachment in memo.attachments:
                self.files[attachment.id] = await read(attachment.id)
        return FILE


async def _download(
    hotel: Hotel,
    staff: StaffContext,
    month: date = MARCH,
    *,
    device: SoftAuthenticator | None = None,
    builder: _Builder | None = None,
) -> memos_api.MonthArchive:
    builder = builder or _Builder()
    with tenant_context(hotel.tenant_id):
        request = await memos_api.begin_archive(staff, month)
        answer: memos_api.PasskeyAnswer | memos_api.PasswordAnswer
        if device is not None:
            answer = memos_api.PasskeyAnswer(
                challenge_id=request.challenge_id,
                credential_json=device.sign(request.options_json),
            )
        else:
            answer = memos_api.PasswordAnswer(
                challenge_id=request.challenge_id, password=PASSWORD, client_ip=IP
            )
        file = await memos_api.complete_archive(staff, month, answer, builder)
    assert builder.archive is not None
    assert file.content == FILE and file.memo_count == len(builder.archive.memos)
    return builder.archive


async def _exports(hotel: Hotel) -> list[MemoArchiveExport]:
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            return list(await session.scalars(select(MemoArchiveExport)))


async def test_month_holds_finished_memos_by_the_hotel_clock(
    hotel: Hotel, keeper: StaffContext
) -> None:
    """Решённые всеми тремя решениями и отозванные после отправки; месяц — по поясу отеля."""
    inside = [
        await _decided(hotel, MARCH_START),
        await _decided(hotel, MARCH_START + timedelta(days=9), Status.REJECTED),
        await _withdrawn(hotel, MARCH_START + timedelta(days=10)),
        await _decided(hotel, MARCH_END - SECOND, Status.RETURNED),
    ]
    february = await _decided(hotel, MARCH_START - SECOND)
    await _decided(hotel, MARCH_END)

    archive = await _download(hotel, keeper)
    assert archive.month == MARCH
    assert [memo.id for memo in archive.memos] == inside
    assert [memo.status for memo in archive.memos] == [
        Status.APPROVED,
        Status.REJECTED,
        Status.WITHDRAWN,
        Status.RETURNED,
    ]
    assert [memo.completed_at for memo in archive.memos] == [
        MARCH_START,
        MARCH_START + timedelta(days=9),
        MARCH_START + timedelta(days=10),
        MARCH_END - SECOND,
    ]
    for memo in archive.memos:
        assert memo.body == BODY and memo.number is not None and memo.content_intact
        assert memo.views == [] and memo.archive_exports == []
    [rejected] = [row for row in archive.memos[1].signatures if row.user_id == hotel.boss.user_id]
    assert rejected.comment == "Переделать"
    assert archive.unfinished == []
    assert [memo.id for memo in (await _download(hotel, keeper, FEBRUARY)).memos] == [february]


async def test_drafts_explanations_and_other_hotel_stay_out(
    hotel: Hotel, keeper: StaffContext
) -> None:
    """Объяснительная не входит ни в файлы, ни в «не завершены» — даже с решением в базе."""
    inside = await _decided(hotel, MARCH_START + SECOND)
    with tenant_context(hotel.tenant_id):
        draft_id = await memos_api.create_draft(hotel.author, draft(hotel))
        await memos_api.withdraw(hotel.author, draft_id)
        explanation = await memos_api.create_explanation(
            hotel.author,
            memos_api.ExplanationDraftInput(
                title="Опоздание", body="Автобус сломался.", addressee_id=hotel.boss.user_id
            ),
        )
    await _shift(hotel, draft_id, withdrawn_at=MARCH_START + SECOND)
    await act(hotel, hotel.author, explanation, memos_api.SendIntent())
    await _shift(hotel, explanation, sent_at=MARCH_START + SECOND)
    assert [m.id for m in (await _download(hotel, keeper)).memos] == [inside]
    assert (await _download(hotel, keeper)).unfinished == []
    await _shift(hotel, explanation, decided_at=MARCH_START + SECOND)
    assert [m.id for m in (await _download(hotel, keeper)).memos] == [inside]

    other = await make_hotel("hotel-memos-b")
    await _make_keeper(other, other.outsider)
    foreign = await _decided(other, MARCH_START + SECOND)
    assert [m.id for m in (await _download(hotel, keeper)).memos] == [inside]
    assert [m.id for m in (await _download(other, other.outsider)).memos] == [foreign]
    # Хранитель своего отеля в чужом — никто, и строк чужого журнала не видит (RLS).
    with tenant_context(other.tenant_id):
        stranger = keeper.model_copy(update={"tenant_id": other.tenant_id})
        assert await _code(memos_api.begin_archive(stranger, MARCH)) == ERR_AUTH_FORBIDDEN
    assert {row.user_id for row in await _exports(other)} == {other.outsider.user_id}


async def test_unfinished_numbers_go_without_text(hotel: Hotel, keeper: StaffContext) -> None:
    """Отправленные до конца месяца и не завершённые сегодня; завершённые позже — уже нет."""
    await _decided(hotel, MARCH_END - SECOND)
    waiting = await sent_memo(hotel)
    await _shift(hotel, waiting, sent_at=MARCH_START - timedelta(days=40))
    asked = await sent_memo(hotel)
    with tenant_context(hotel.tenant_id):
        await memos_api.ask_question(hotel.signer_a, asked, memos_api.MemoText(text="?"))
    await _shift(hotel, asked, sent_at=MARCH_END - SECOND)
    later = await sent_memo(hotel)
    await _shift(hotel, later, sent_at=MARCH_END)
    decided_later = await _decided(hotel, MARCH_END + timedelta(days=2))
    await _shift(hotel, decided_later, sent_at=MARCH_START)

    with tenant_context(hotel.tenant_id):
        numbers = [
            (await memos_api.get_memo(hotel.author, memo_id)).number for memo_id in (waiting, asked)
        ]
    archive = await _download(hotel, keeper)
    assert [(row.number, row.status) for row in archive.unfinished] == [
        (numbers[0], Status.SIGNING),
        (numbers[1], Status.QUESTION),
    ]
    assert set(type(archive.unfinished[0]).model_fields) == {"number", "status", "sent_at"}


@pytest.mark.parametrize("signers", [5, 10])
async def test_sheet_is_whole(hotel: Hotel, keeper: StaffContext, signers: int) -> None:
    """Пять и десять получателей на одном этапе и отказ на следующем: подпись, «не ответил»,
    комментарий, способ, время, образец, этап."""
    people = [(await staff_member(hotel.tenant_id, hotel.slug)).context for _ in range(signers)]
    with tenant_context(hotel.tenant_id):
        for person in people:
            await memos_api.set_signature_sample(person, STROKES)
    for person in people:
        await stage_of(hotel, person, 2)
    memo_id = await sent_memo(hotel, signers=(*people, hotel.boss))
    for person in people[1:-1]:
        await act(hotel, person, memo_id, memos_api.SignIntent())
    # Отказ на этапе 2: последний на нём молчит, этап 3 записка так и не прошла.
    await act(hotel, people[0], memo_id, memos_api.RejectIntent(comment="Дорого"))
    await _shift(hotel, memo_id, sent_at=MARCH_START, decided_at=MARCH_START + SECOND)
    # Образец погашен после подписи: лист архива держит тот, что был при подписи.
    with tenant_context(hotel.tenant_id):
        await memos_api.revoke_signature_sample(people[0].user_id)
        card = await memos_api.get_memo(hotel.author, memo_id)

    [memo] = (await _download(hotel, keeper)).memos
    assert memo.signatures == card.signatures
    rows = {row.user_id: row for row in memo.signatures}
    assert len(rows) == signers + 2
    author, silent = rows[hotel.author.user_id], rows[people[-1].user_id]
    assert author.method is ConfirmationMethod.PASSKEY
    assert author.proof_status is ProofStatus.VERIFIED
    assert silent.response is None and silent.signed_at is None and silent.sample is None
    for person in people[:-1]:
        row = rows[person.user_id]
        assert row.method is ConfirmationMethod.PASSWORD and row.signed_at is not None
        assert row.sample is not None and row.sample.strokes == STROKES
    assert rows[people[0].user_id].comment == "Дорого"
    assert rows[hotel.boss.user_id].response is None
    assert {rows[person.user_id].stage for person in people} == {2}


async def test_memo_edited_in_database_stays_with_a_warning(
    hotel: Hotel, keeper: StaffContext
) -> None:
    memo_id = await _decided(hotel, MARCH_START)
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            memo = await session.get(Memo, memo_id)
            assert memo is not None
            memo.body_ciphertext = seal_memo(memo, "body_ciphertext", BODY + " И ещё 100.")
    [archived] = (await _download(hotel, keeper)).memos
    assert archived.id == memo_id and archived.content_intact is False
    author = next(r for r in archived.signatures if r.user_id == hotel.author.user_id)
    assert author.proof_status is ProofStatus.MISMATCH


async def test_only_an_active_keeper_gets_the_archive(hotel: Hotel, keeper: StaffContext) -> None:
    """Не-хранитель, менеджер, участник записки и отключённый хранитель — ERR-AUTH-003 на
    каждом шаге: вкладка, окно подтверждения, файл. Суперадмин — ниже: он хранитель по
    умолчанию (#1358)."""
    await _decided(hotel, MARCH_START)
    with tenant_context(hotel.tenant_id):
        request = await memos_api.begin_archive(keeper, MARCH)
    answer = memos_api.PasswordAnswer(
        challenge_id=request.challenge_id, password=PASSWORD, client_ip=IP
    )
    await deactivate_member(
        keeper.user_id, hotel.tenant_id, actor_user_id=hotel.other_manager.user_id
    )
    builder = _Builder()
    with tenant_context(hotel.tenant_id):
        for staff in (hotel.author, hotel.boss, hotel.other_manager, keeper):
            assert not await memos_api.is_archive_keeper(staff)
            assert await _code(memos_api.list_archive_months(staff)) == ERR_AUTH_FORBIDDEN
            assert await _code(memos_api.begin_archive(staff, MARCH)) == ERR_AUTH_FORBIDDEN
            refused = memos_api.complete_archive(staff, MARCH, answer, builder)
            assert await _code(refused) == ERR_AUTH_FORBIDDEN
    assert builder.archive is None
    assert await _exports(hotel) == []


async def _superadmin(hotel: Hotel) -> StaffContext:
    """Суперадмин отеля: учётка с флагом и членством, без отметки хранителя."""
    superadmin = (await staff_member(hotel.tenant_id, hotel.slug)).context
    async with platform_session_scope() as session:
        await session.execute(
            update(User).where(User.id == superadmin.user_id).values(is_platform_admin=True)
        )
    return superadmin.model_copy(update={"is_platform_admin": True})


async def _alerts() -> list[dict[str, object]]:
    async with platform_session_scope() as session:
        rows = await session.scalars(
            select(OutboxEvent).where(OutboxEvent.event_name == "staff.superadmin_acted")
        )
        return [row.payload for row in rows]


async def test_superadmin_is_a_keeper_by_default_and_the_founder_is_told(
    hotel: Hotel, keeper: StaffContext
) -> None:
    """Суперадмин без отметки (#1358) видит месяцы и скачивает тот же месяц, что хранитель;
    строка журнала — его, `SuperadminActed` — основателю, участник видит выгрузку с пометкой
    суперадмина. Выгрузка хранителя основателю не идёт."""
    march = await _decided(hotel, MARCH_START)
    superadmin = await _superadmin(hotel)
    with tenant_context(hotel.tenant_id):
        assert await memos_api.is_archive_keeper(superadmin)
        months = await memos_api.list_archive_months(superadmin)
    assert [month.memo_count for month in months if month.month == MARCH] == [1]

    by_keeper = await _download(hotel, keeper)
    assert await _alerts() == []
    builder = _Builder()
    with tenant_context(hotel.tenant_id):
        request = await memos_api.begin_archive(superadmin, MARCH)
        answer = memos_api.PasswordAnswer(
            challenge_id=request.challenge_id, password=PASSWORD, client_ip=IP
        )
        file = await memos_api.complete_archive(superadmin, MARCH, answer, builder)
    assert builder.archive is not None and builder.archive.memos == by_keeper.memos
    assert file.by_superadmin and file.content == FILE

    rows = {row.user_id: row for row in await _exports(hotel)}
    assert set(rows) == {keeper.user_id, superadmin.user_id}
    assert rows[superadmin.user_id].id == file.export_id
    [alert] = await _alerts()
    assert alert["kind"] == SuperadminActionKind.MEMO_ARCHIVE_EXPORTED.value
    assert alert["actor_user_id"] == str(superadmin.user_id)
    with tenant_context(hotel.tenant_id):
        card = await memos_api.get_memo(hotel.author, march)
        # Карточка чужой записки суперадмину по-прежнему закрыта (spec 0044).
        assert await _code(memos_api.get_memo(superadmin, march)) == memos_api.ERR_MEMO_NOT_FOUND
    by_whom = {seen.user_id: seen.by_superadmin for seen in card.archive_exports}
    assert by_whom == {keeper.user_id: False, superadmin.user_id: True}


async def test_nothing_is_read_without_confirmation(hotel: Hotel, keeper: StaffContext) -> None:
    """Чужой вызов, неверный пароль и подтверждение другого месяца — отказ: сборщик записок
    не видел, строки журнала нет."""
    await _decided(hotel, MARCH_START - SECOND)
    await _decided(hotel, MARCH_START)
    builder = _Builder()

    def password(challenge_id: str, value: str = PASSWORD) -> memos_api.PasswordAnswer:
        return memos_api.PasswordAnswer(challenge_id=challenge_id, password=value, client_ip=IP)

    with tenant_context(hotel.tenant_id):
        unknown = memos_api.complete_archive(keeper, MARCH, password("AAAA"), builder)
        assert await _code(unknown) == ERR_AUTH_CONFIRMATION_FAILED
        request = await memos_api.begin_archive(keeper, MARCH)
        wrong = password(request.challenge_id, "wrong-password-123")
        refused = memos_api.complete_archive(keeper, MARCH, wrong, builder)
        assert await _code(refused) == ERR_AUTH_CONFIRMATION_FAILED
        other_month = memos_api.complete_archive(
            keeper, FEBRUARY, password(request.challenge_id), builder
        )
        assert await _code(other_month) == ERR_AUTH_CONFIRMATION_FAILED
    assert builder.archive is None
    assert await _exports(hotel) == []


async def test_export_is_journaled_and_shown_to_participants(
    hotel: Hotel, keeper: StaffContext
) -> None:
    """Строка журнала: кто, месяц, число, SHA-256, доказательство — шифртекстом; участник
    видит выгрузку на карточке своей записки того месяца, и только того."""
    march = await _decided(hotel, MARCH_START)
    february = await _decided(hotel, MARCH_START - SECOND)
    waiting = await sent_memo(hotel)
    device = SoftAuthenticator()
    await _bind(keeper, device)
    started = utc_now()
    await _download(hotel, keeper, device=device)

    [row] = await _exports(hotel)
    assert (row.user_id, row.month, row.memo_count) == (keeper.user_id, MARCH, 1)
    assert row.sha256 == hashlib.sha256(FILE).hexdigest()
    assert row.exported_at >= started
    stored = decrypt_field(
        row.proof_ciphertext,
        field_aad(hotel.tenant_id, "memo_archive_exports", row.id, "proof_ciphertext"),
    )
    proof = ConfirmationProof.model_validate(json.loads(stored))
    confirmed = archive_subject(hotel.tenant_id, MARCH)
    status = await verify_proof(confirmed, proof, signer_user_id=keeper.user_id)
    assert status is ProofStatus.VERIFIED
    other = archive_subject(hotel.tenant_id, FEBRUARY)
    assert await verify_proof(other, proof, signer_user_id=keeper.user_id) is ProofStatus.MISMATCH

    with tenant_context(hotel.tenant_id):
        card = await memos_api.get_memo(hotel.author, march)
        [seen] = card.archive_exports
        assert (seen.month, seen.user_id, seen.exported_at) == (
            MARCH,
            keeper.user_id,
            row.exported_at,
        )
        assert seen.method is ConfirmationMethod.PASSKEY
        assert seen.proof_status is ProofStatus.VERIFIED
        # Число записок и сумма файла — хранителю, участнику их нет.
        assert not {"memo_count", "sha256"} & set(seen.model_dump())
        for memo_id in (february, waiting):
            assert (await memos_api.get_memo(hotel.author, memo_id)).archive_exports == []
        # Право хранителя — только на файл: карточка чужой записки ему не открывается.
        assert await _code(memos_api.get_memo(keeper, march)) == memos_api.ERR_MEMO_NOT_FOUND
        assert await memos_api.list_memos(keeper, memos_api.MemoBox.ALL) == []


async def _bind(staff: StaffContext, device: SoftAuthenticator) -> None:
    options = await begin_binding(
        staff, PASSWORD, client_ip=IP, device_token=None, user_agent=IPHONE_SAFARI_UA
    )
    await finish_binding(
        staff, device.register(options), user_agent=IPHONE_SAFARI_UA, notice_url="/"
    )


async def test_failed_build_leaves_no_journal_row(hotel: Hotel, keeper: StaffContext) -> None:
    await _decided(hotel, MARCH_START)

    async def broken(archive: memos_api.MonthArchive, read: memos_api.AttachmentReader) -> bytes:
        raise RuntimeError("template")

    with tenant_context(hotel.tenant_id):
        request = await memos_api.begin_archive(keeper, MARCH)
        answer = memos_api.PasswordAnswer(
            challenge_id=request.challenge_id, password=PASSWORD, client_ip=IP
        )
        with pytest.raises(RuntimeError):
            await memos_api.complete_archive(keeper, MARCH, answer, broken)
    assert await _exports(hotel) == []


async def test_export_proof_of_another_month_does_not_match(
    hotel: Hotel, keeper: StaffContext
) -> None:
    """Месяц строки журнала правлен в базе — показ говорит «не сходится», а не «сходится»."""
    march = await _decided(hotel, MARCH_START)
    device = SoftAuthenticator()
    await _bind(keeper, device)
    await _download(hotel, keeper, device=device)
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(update(MemoArchiveExport).values(month=FEBRUARY))
        [seen] = (await memos_api.get_memo(hotel.author, march)).archive_exports
    assert seen.proof_status is ProofStatus.MISMATCH


async def test_unreadable_memo_stops_the_month_and_is_named(
    hotel: Hotel, keeper: StaffContext
) -> None:
    """Испорченный шифртекст — отказ всего месяца с id записки в логе, без строки журнала."""
    await _decided(hotel, MARCH_START)
    broken = await _decided(hotel, MARCH_START + SECOND)
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            memo = await session.get(Memo, broken)
            assert memo is not None
            memo.body_ciphertext = memo.title_ciphertext
        request = await memos_api.begin_archive(keeper, MARCH)
        answer = memos_api.PasswordAnswer(
            challenge_id=request.challenge_id, password=PASSWORD, client_ip=IP
        )
        with capture_logs() as logs:
            refused = memos_api.complete_archive(keeper, MARCH, answer, _Builder())
            assert await _code(refused) == "ERR-FILES-005"
    assert [entry["memo_id"] for entry in logs if entry["event"] == "memo_archive_unreadable"] == [
        str(broken)
    ]
    assert await _exports(hotel) == []


async def test_keeper_sees_finished_months_with_counts_and_exports(
    hotel: Hotel, keeper: StaffContext
) -> None:
    """От месяца первой отправленной записки до прошлого, новые сверху, без пропусков;
    текущий, ещё не начавшийся и бывший до первой записки не скачиваются."""
    with tenant_context(hotel.tenant_id):
        assert await memos_api.list_archive_months(keeper) == []
        assert await _code(memos_api.begin_archive(keeper, MARCH)) == VALIDATION_ERROR_CODE
    await _decided(hotel, MARCH_START + SECOND)
    await _decided(hotel, MARCH_END - SECOND)
    await _decided(hotel, MARCH_END)
    first = await _decided(hotel, MARCH_START - timedelta(days=40))
    await _shift(hotel, first, sent_at=MARCH_START - timedelta(days=40))
    await _download(hotel, keeper)

    with tenant_context(hotel.tenant_id):
        months = await memos_api.list_archive_months(keeper)
        local_today = utc_now() + timedelta(hours=5)
        current = date(local_today.year, local_today.month, 1)
        for month in (current, date(2025, 12, 1), date(2026, 3, 2), date.min, date.max):
            assert await _code(memos_api.begin_archive(keeper, month)) == VALIDATION_ERROR_CODE
    assert months[0].month < current <= months[0].month + timedelta(days=31)
    assert [(m.month, m.memo_count, len(m.exports)) for m in months[::-1][:4]] == [
        (date(2026, 1, 1), 1, 0),
        (FEBRUARY, 0, 0),
        (MARCH, 2, 1),
        (date(2026, 4, 1), 1, 0),
    ]
    [export] = next(m for m in months if m.month == MARCH).exports
    assert (export.user_id, export.memo_count) == (keeper.user_id, 2)
    assert export.method is ConfirmationMethod.PASSWORD
    assert export.proof_status is ProofStatus.PASSWORD_ONLY
    assert export.sha256 == hashlib.sha256(FILE).hexdigest()


async def test_retention_clears_the_export_journal(hotel: Hotel, keeper: StaffContext) -> None:
    await configure(hotel.tenant_id, memo_retention_days=365)
    await _decided(hotel, MARCH_START)
    await _download(hotel, keeper)
    await _download(hotel, keeper)
    old, _ = await _exports(hotel)
    with tenant_context(hotel.tenant_id):
        async with session_scope() as session:
            await session.execute(
                update(MemoArchiveExport)
                .where(MemoArchiveExport.id == old.id)
                .values(exported_at=utc_now() - timedelta(days=366))
            )
        await memos_api.delete_expired_memos(drafts_before=utc_now() - timedelta(days=90))
        async with session_scope() as session:
            left = await session.scalar(select(func.count()).select_from(MemoArchiveExport))
    assert left == 1
    assert old.id not in {row.id for row in await _exports(hotel)}
