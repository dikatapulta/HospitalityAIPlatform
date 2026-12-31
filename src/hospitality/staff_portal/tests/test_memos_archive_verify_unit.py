"""`проверка.py` архива: одна подпись (spec 0088 §4.1, §9; #1240) — без базы и без кабинета.

Доказательство собирает сама программа (`staff_confirm._challenge`, `codec`-форма хэша), ключ —
программный аутентификатор; проверка обязана прийти к тому же и заметить любую подмену.
"""

from __future__ import annotations

import ast
import copy
import hashlib
import json
import secrets
import sys
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.cose import COSEAlgorithmIdentifier

from hospitality.modules.memos import api as memos_api
from hospitality.platform.staff_confirm import (
    ConfirmationSubject,
    _challenge,
    content_sha256,
)
from hospitality.platform.staff_passkey_binding import SUPPORTED_KEY_ALGORITHMS
from hospitality.platform.staff_passkeys import PasskeyRevokeReason
from hospitality.staff_portal import memos_archive_verify as verify
from hospitality.staff_portal import memos_texts as texts
from tests.passkey_authenticator import SoftAuthenticator

TENANT, MEMO = uuid.uuid4(), uuid.uuid4()
AUTHOR, SIGNER, BOSS = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
CONTENT = ["memo", "", "Закупка", "Прошу закупить «40» полотенец.\nК пятнице.", "", ""]
CONTENT += [f"1:{SIGNER}", f"2:{BOSS}"]

Memo = dict[str, Any]
Row = dict[str, Any]


def _evidence(
    action: str = verify.SEND,
    parts: list[str] | None = None,
    *,
    user_id: uuid.UUID = AUTHOR,
    device: SoftAuthenticator | None = None,
) -> tuple[Memo, Row]:
    """Записка и одна строка листа: вызов — программы, ответ — ключа."""
    device = device or SoftAuthenticator()
    parts = parts or []
    memo_hash = content_sha256(*CONTENT)
    subject = ConfirmationSubject(
        tenant_id=TENANT,
        record_id=MEMO,
        action=action,
        content_sha256=content_sha256(memo_hash, *parts) if parts else memo_hash,
    )
    nonce = secrets.token_bytes(32)
    answer = json.loads(device.sign(None, challenge=_challenge(subject, user_id, nonce)))
    public_key = device.private_key.public_key().public_bytes(
        Encoding.DER, PublicFormat.SubjectPublicKeyInfo
    )
    row = {
        "user_id": str(user_id),
        "name": "Айгуль Автор",
        "action": action,
        "parts": parts,
        "proof": {
            "method": "passkey",
            "nonce": bytes_to_base64url(nonce),
            "confirmed_at": "2026-03-10T06:00:00Z",
            "password_reset_at": None,
            "authenticator_data": answer["response"]["authenticatorData"],
            "client_data_json": answer["response"]["clientDataJSON"],
            "signature": answer["response"]["signature"],
            "rp_id": device.rp_id,
            "origin": device.origin,
        },
        "device": {
            "public_key": bytes_to_base64url(public_key),
            "algorithm": verify.ES256,
            "label": "iPhone · Safari",
            "bound_at": "2026-03-01T06:00:00Z",
            "bound_after_reset_at": None,
            "revoked_at": None,
            "revoked_reason": None,
        },
    }
    memo = {
        "format": verify.FORMAT,
        "number": "СЗ-2026/1",
        "tenant_id": str(TENANT),
        "memo_id": str(MEMO),
        "content": list(CONTENT),
        "signatures": [row],
        "acknowledgements": [],
    }
    return memo, row


@pytest.mark.parametrize(
    ("action", "parts"),
    [
        (verify.SEND, []),
        (verify.SIGN, []),
        (verify.RETURN, ["Дорого"]),
        (verify.REJECT, ["Нет денег"]),
        (verify.ACKNOWLEDGE, []),
        (verify.DECIDE, ["by_rules", "75000.00", "75000.00", ""]),
        (verify.EXECUTE, ["other", "", "", "Вернуть 100 000 по решению"]),
    ],
)
def test_signature_made_by_the_program_matches(action: str, parts: list[str]) -> None:
    memo, row = _evidence(action, parts)
    assert verify.check_signature(memo, row) == verify.Verdict(verify.OK)


def _content(index: int, value: str) -> Callable[[Memo, Row], None]:
    def change(memo: Memo, _row: Row) -> None:
        memo["content"][index] = value

    return change


def _in(part: str, key: str, value: object) -> Callable[[Memo, Row], None]:
    def change(_memo: Memo, row: Row) -> None:
        row[part][key] = value

    return change


def _row(key: str, value: object) -> Callable[[Memo, Row], None]:
    def change(_memo: Memo, row: Row) -> None:
        row[key] = value

    return change


def _other_key(_memo: Memo, row: Row) -> None:
    row["device"]["public_key"] = _evidence()[1]["device"]["public_key"]


def _unverified_owner(_memo: Memo, row: Row) -> None:
    raw = bytearray(base64url_to_bytes(row["proof"]["authenticator_data"]))
    raw[32] &= ~0x04
    row["proof"]["authenticator_data"] = bytes_to_base64url(bytes(raw))


def _signer_added(memo: Memo, _row: Row) -> None:
    memo["content"].append(f"3:{uuid.uuid4()}")


def _stage_moved(memo: Memo, _row: Row) -> None:
    memo["content"][-1] = f"1:{BOSS}"


def _other_tenant(memo: Memo, _row: Row) -> None:
    memo["tenant_id"] = str(uuid.uuid4())


def _other_memo(memo: Memo, _row: Row) -> None:
    memo["memo_id"] = str(uuid.uuid4())


@pytest.mark.parametrize(
    "change",
    [
        _content(0, "explanation"),
        _content(1, "purchase"),
        _content(2, "Закупка!"),
        _content(3, "Прошу закупить «400» полотенец.\nК пятнице."),
        _content(4, str(uuid.uuid4())),
        _content(5, str(uuid.uuid4())),
        _signer_added,
        _stage_moved,
        _other_tenant,
        _other_memo,
        _other_key,
        _unverified_owner,
        _row("user_id", str(uuid.uuid4())),
        _row("action", verify.SIGN),
        _row("action", "memo_archive"),
        _row("action", verify.RETURN),
        _row("parts", []),
        _row("parts", ["Нет денег", ""]),
        _row("parts", ["Нет"]),
        _row("device", None),
        _in("proof", "nonce", bytes_to_base64url(secrets.token_bytes(32))),
        _in("proof", "origin", "https://evil.example"),
        _in("proof", "rp_id", "evil.example"),
        _in("proof", "signature", bytes_to_base64url(b"\x30\x06\x02\x01\x01\x02\x01\x01")),
        _in("proof", "client_data_json", bytes_to_base64url(b"{}")),
        _in("proof", "authenticator_data", ""),
        _in("device", "algorithm", -65535),
        _in("device", "algorithm", verify.RS256),
        _in("device", "public_key", "AAAA"),
    ],
)
def test_any_substitution_is_noticed(change: Callable[[Memo, Row], None]) -> None:
    memo, row = _evidence(verify.REJECT, ["Нет денег"], user_id=BOSS)
    assert verify.check_signature(memo, row).answer == verify.OK
    changed = copy.deepcopy(memo)
    change(changed, changed["signatures"][0])
    verdict = verify.check_signature(changed, changed["signatures"][0])
    assert verdict.answer == verify.BAD and verdict.reason


def test_answer_of_another_ceremony_is_refused() -> None:
    """Ответ ключа на привязку, а не на подтверждение, подписью не считается."""
    device = SoftAuthenticator()
    memo, row = _evidence(device=device)
    client_data = base64url_to_bytes(row["proof"]["client_data_json"])
    swapped = client_data.replace(b"webauthn.get", b"webauthn.create")
    signed = base64url_to_bytes(row["proof"]["authenticator_data"])
    signature = device.private_key.sign(
        signed + hashlib.sha256(swapped).digest(), ec.ECDSA(hashes.SHA256())
    )
    row["proof"]["client_data_json"] = bytes_to_base64url(swapped)
    row["proof"]["signature"] = bytes_to_base64url(signature)
    assert verify.check_signature(memo, row).answer == verify.BAD


def test_owner_not_verified_by_the_device_is_refused() -> None:
    memo, row = _evidence(device=SoftAuthenticator(user_verified=False))
    verdict = verify.check_signature(memo, row)
    assert verdict == verify.Verdict(verify.BAD, "устройство не проверило владельца")


def test_password_disowned_and_unanswered() -> None:
    """Пароль к тексту не привязан — и после правки текста ответ тот же, не «сходится»."""
    memo, row = _evidence()
    row["device"]["revoked_reason"] = PasskeyRevokeReason.DISOWNED.value
    assert verify.check_signature(memo, row) == verify.Verdict(verify.DISOWNED)
    row["proof"] = {"method": "password", "password_reset_at": None}
    row["device"] = None
    assert verify.check_signature(memo, row) == verify.Verdict(verify.BY_PASSWORD)
    memo["content"][3] = "другой текст"
    assert verify.check_signature(memo, row) == verify.Verdict(verify.BY_PASSWORD)
    row["proof"] = None
    assert verify.check_signature(memo, row) == verify.Verdict(verify.NO_ANSWER)


def test_every_algorithm_the_cabinet_accepts_is_checked() -> None:
    """Кабинет начал привязывать ключи с новым алгоритмом — проверка обязана его уметь."""
    assert {int(algorithm) for algorithm in SUPPORTED_KEY_ALGORITHMS} == {
        verify.ES256,
        verify.EDDSA,
        verify.RS256,
    }
    assert int(COSEAlgorithmIdentifier.ECDSA_SHA_256) == verify.ES256

    def keyed(
        row: Row, key: ed25519.Ed25519PublicKey | rsa.RSAPublicKey, algorithm: int, signature: bytes
    ) -> None:
        row["device"]["algorithm"] = algorithm
        row["device"]["public_key"] = bytes_to_base64url(
            key.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
        )
        row["proof"]["signature"] = bytes_to_base64url(signature)

    memo, row = _evidence()
    client_data = base64url_to_bytes(row["proof"]["client_data_json"])
    signed = base64url_to_bytes(row["proof"]["authenticator_data"])
    signed += hashlib.sha256(client_data).digest()
    edwards = ed25519.Ed25519PrivateKey.generate()
    keyed(row, edwards.public_key(), verify.EDDSA, edwards.sign(signed))
    assert verify.check_signature(memo, row).answer == verify.OK
    keyed(row, edwards.public_key(), verify.EDDSA, edwards.sign(signed + b"x"))
    assert verify.check_signature(memo, row).answer == verify.BAD
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    signature = key.sign(signed, padding.PKCS1v15(), hashes.SHA256())
    keyed(row, key.public_key(), verify.RS256, signature)
    assert verify.check_signature(memo, row).answer == verify.OK


def _roster(*rows: tuple[uuid.UUID, int | None, str | None]) -> Memo:
    memo, _ = _evidence()
    memo["signatures"] = [
        {"user_id": str(user), "stage": stage, "action": action} for user, stage, action in rows
    ]
    return memo


SENT = (AUTHOR, None, verify.SEND)


@pytest.mark.parametrize(
    ("memo", "expected"),
    [
        (_roster(SENT, (SIGNER, 1, verify.SIGN), (BOSS, 2, verify.REJECT)), ""),
        (_roster(SENT, (SIGNER, 1, verify.RETURN), (BOSS, 2, None)), ""),
        (_roster(SENT), "получатели"),
        (_roster(SENT, (SIGNER, 1, None), (BOSS, 1, None)), "получатели"),
        (_roster(SENT, (SIGNER, 1, None), (BOSS, 2, None), (AUTHOR, 3, verify.SIGN)), "получатели"),
        (_roster(SENT, (SIGNER, 1, None), (BOSS, None, verify.SIGN)), "получатели"),
        (_roster(SENT, (SIGNER, 1, verify.RETURN), (BOSS, 2, verify.REJECT)), "дважды"),
        (_roster((SIGNER, 1, None), (BOSS, 2, None)), "не отправленная"),
    ],
)
def test_participants_are_the_signed_ones(memo: Memo, expected: str) -> None:
    problems = verify.roster_problems(memo)
    assert (not problems) if not expected else any(expected in line for line in problems)


def _with_acks(
    memo: Memo, listed: list[uuid.UUID], rows: list[tuple[uuid.UUID, str | None]]
) -> Memo:
    memo["content"] += [f"{verify.ACK_PREFIX}{user}" for user in sorted(listed)]
    memo["acknowledgements"] = [{"user_id": str(user), "action": action} for user, action in rows]
    return memo


READER, LATE = sorted([uuid.uuid4(), uuid.uuid4()])


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ([(READER, verify.ACKNOWLEDGE), (LATE, None)], ""),
        ([(READER, verify.ACKNOWLEDGE)], "ознакомляемые"),
        ([(READER, None), (LATE, None), (AUTHOR, None)], "ознакомляемые"),
        ([(READER, verify.SIGN), (LATE, None)], "ознакомляемые"),
    ],
)
def test_acknowledgers_are_the_signed_list(
    rows: list[tuple[uuid.UUID, str | None]], expected: str
) -> None:
    """Лист ознакомления сверяется с подписанными частями «ack:» (spec 0077 §13.6)."""
    memo = _with_acks(
        _roster(SENT, (SIGNER, 1, verify.SIGN), (BOSS, 2, verify.SIGN)), [READER, LATE], rows
    )
    problems = verify.roster_problems(memo)
    assert (not problems) if not expected else any(expected in line for line in problems)


def test_attachments_are_not_part_of_the_route() -> None:
    """Части «attachment:сумма:имя» идут после маршрута и «ack:» (spec 0077 §5.2): маршрут
    и ознакомляемые сверяются без них, а список вложений читается из них по порядку —
    и с двоеточием в имени."""
    memo = _with_acks(
        _roster(SENT, (SIGNER, 1, verify.SIGN), (BOSS, 2, verify.SIGN)),
        [READER],
        [(READER, verify.ACKNOWLEDGE)],
    )
    first, second = hashlib.sha256(b"1").hexdigest(), hashlib.sha256(b"2").hexdigest()
    memo["content"] += [f"attachment:{first}:КП: мебель.pdf", f"attachment:{second}:фото.webp"]
    assert verify.roster_problems(memo) == []
    assert verify.signed_attachments(memo["content"]) == [
        (first, "КП: мебель.pdf"),
        (second, "фото.webp"),
    ]


def test_deposit_refund_steps_are_checked() -> None:
    """«Возврат депозита» (spec 0095, формат 6): части «deposit:» — не маршрут; один человек на
    шагах 1 и 3; решение и исполнение — согласована; исполнитель принял не то, что решил ГМ, —
    названо."""
    decided = ["by_rules", "75000.00", "75000.00", ""]
    memo = _roster(
        SENT, (SIGNER, 1, verify.SIGN), (BOSS, 2, verify.DECIDE), (SIGNER, 3, verify.EXECUTE)
    )
    memo["content"] += [f"3:{SIGNER}", "deposit:prepayment:150000.00", "deposit:rule:7:50"]
    for row in memo["signatures"]:
        row["parts"] = list(decided) if row["action"] in (verify.DECIDE, verify.EXECUTE) else []
    assert verify.roster_problems(memo) == []
    assert verify.outcome(memo) == "approved"
    memo["signatures"][3]["parts"] = ["no_retention", "0.00", "150000.00", ""]
    assert any("не то решение" in line for line in verify.roster_problems(memo))


def test_memo_without_signers_is_issued() -> None:
    """Без подписантов, с ознакомляемыми — «Направлена на ознакомление», а не «Отозвана»;
    не отметивший — «не отметил(а)»."""
    memo, _ = _evidence()
    memo["content"] = memo["content"][:6]
    memo = _with_acks(memo, [READER], [(READER, None)])
    assert not verify.roster_problems(memo)
    assert verify.outcome(memo) == "issued"
    ack: Row = {**memo["acknowledgements"][0], "parts": [], "proof": None, "device": None}
    assert verify.check_signature(memo, ack, empty=verify.NOT_MARKED).answer == verify.NOT_MARKED


@pytest.mark.parametrize(
    ("actions", "expected"),
    [
        ((verify.SIGN, verify.SIGN), "approved"),
        ((verify.SIGN, verify.REJECT), "rejected"),
        ((verify.RETURN, None), "returned"),
        ((None, None), "withdrawn"),
        ((verify.SIGN, None), "withdrawn"),
    ],
)
def test_outcome_follows_from_the_proofs(
    actions: tuple[str | None, str | None], expected: str
) -> None:
    memo = _roster(SENT, (SIGNER, 1, actions[0]), (BOSS, 2, actions[1]))
    assert verify.outcome(memo) == expected


def test_script_stands_alone_and_speaks_the_same_words() -> None:
    """Ничего из программы: только стандартная библиотека и `cryptography`; слова итога —
    те же, что на листе, иначе сверка листа краснела бы на исправной записке."""
    tree = ast.parse(Path(verify.__file__).read_text())
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        (node.module or "").split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
    }
    assert imported <= {*sys.stdlib_module_names, "cryptography"}
    words = {status: texts.STATUS[memos_api.MemoStatus(status)] for status in verify.OUTCOMES}
    assert words == verify.OUTCOMES


def test_control_characters_do_not_draw_a_line(capsys: pytest.CaptureFixture[str]) -> None:
    verify.say("Тема\n  Автор — сходится\x1b[32m‮", 2)
    assert capsys.readouterr().out == "  Тема   Автор — сходится�[32m�\n"
