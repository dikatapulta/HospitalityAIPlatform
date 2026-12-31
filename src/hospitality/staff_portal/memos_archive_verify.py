"""Проверка подписей архива служебных записок — без программы, в которой они поставлены.

    python проверка.py                   папка, где лежит этот файл (архив распакован)
    python проверка.py архив.zip         архив, как он скачан
    python проверка.py --text архив.zip  ещё и подписанный текст каждой записки

Нужен Python 3.10 или новее и библиотека cryptography (pip install cryptography).
В сеть не ходит, файлов не меняет. Что значат ответы и чего подпись не доказывает —
«как-проверить.html» рядом. Код выхода: 0 — всё сошлось, 1 — есть несходящееся,
2 — проверить не удалось.

Файл самостоятельный: кроме стандартной библиотеки и cryptography ничего не импортирует —
его кладёт в каждый архив сборщик (`memos_archive_evidence.py`, spec 0088 §4.1).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import sys
import uuid
import zipfile
import zlib
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from typing import Any, Final

try:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa
    from cryptography.hazmat.primitives.serialization import load_der_public_key
except ImportError:
    print("Нужна библиотека cryptography: pip install cryptography", file=sys.stderr)
    raise SystemExit(2) from None

# 4 — лист ознакомления (#1371): части «ack:id» в содержимом, отметки `memo_acknowledge`;
# 5 — вложения (#1369): части «attachment:сумма:имя», файлы в «вложения/»;
# 6 — «Возврат депозита» (spec 0095, #1397): части «deposit:…», решение ГМ и исполнитель;
# 7 — редакции (spec 0095 §5): «revisions» с частями и подтверждением правившего, у строки — её
# редакция, части «revision:k» и «previous:хэш» в конце редакции 2…;
# 8 — порядок денежной записки и исполнение (spec 0117, #1883): части «route:номер:название»,
# «form:method:способ», «execute:место:ключ:документ:название», отметки `memo_done` в «executions»;
# 9 — банкет (spec 0117 §6, #1897): мероприятие и расчёт частями «form:» — «event», «date», «time»,
# «hall», «guests», «amount:от чего:сумма», «staff:должность:норма:человек:ставка:сумма»,
# «supply:доля», «total», «standard:версия»;
# 10 — банкет изменили или отменили (spec 0117 §6, #1902): у отметки «снята с исполнения» — «event»:
# одно подтверждение на все записки мероприятия; номера «взамен» в обе стороны;
# 11 — доработка любой записки (spec 0095 §5.2, #1957): редакция меняет и заголовок с вложениями,
# прежние — приложениями в «editions» (лист с подписями и файлы), «approvals» — подтверждения
# утверждающего, подписавшего до правки (`memo_approve_revision`).
FORMAT: Final = 11
# Прежние форматы той же проверкой: состав частей у них тот же, новых полей — нет.
OLDEST_FORMAT: Final = 7
EDITIONS_SINCE: Final = 11
EVIDENCE_DIR: Final = "доказательства"
SHEETS_DIR: Final = "записки"
ATTACHMENTS_DIR: Final = "вложения"
CHECKSUMS: Final = "контрольные-суммы.txt"

OK: Final = "сходится"
BAD: Final = "не сходится"
BY_PASSWORD: Final = "подтверждено паролем — к тексту не привязано"  # noqa: S105 — ответ проверки
DISOWNED: Final = "сходится, но владелец назвал устройство чужим"
NO_ANSWER: Final = "не ответил(а)"
NOT_MARKED: Final = "не отметил(а)"
NOT_APPROVED: Final = "не подтвердил(а)"

SEND: Final = "memo_send"
SIGN: Final = "memo_sign"
RETURN: Final = "memo_return"
REJECT: Final = "memo_reject"
ACKNOWLEDGE: Final = "memo_acknowledge"
DECIDE: Final = "memo_decide"
EXECUTE: Final = "memo_execute"
REVISE: Final = "memo_revise"
APPROVE: Final = "memo_approve_revision"
DONE: Final = "memo_done"
BANQUET_CHANGE: Final = "memo_banquet_change"
BANQUET_CANCEL: Final = "memo_banquet_cancel"
ACK_PREFIX: Final = "ack:"
ATTACHMENT_PREFIX: Final = "attachment:"
DEPOSIT_PREFIX: Final = "deposit:"
REVISION_PREFIX: Final = "revision:"
PREVIOUS_PREFIX: Final = "previous:"
ROUTE_PREFIX: Final = "route:"
FORM_PREFIX: Final = "form:"
EXECUTE_PREFIX: Final = "execute:"
# Что в хвосте содержимого маршрутом не является: остальное там — «этап:учётка».
NOT_ROUTE: Final = (
    ACK_PREFIX,
    ATTACHMENT_PREFIX,
    DEPOSIT_PREFIX,
    ROUTE_PREFIX,
    FORM_PREFIX,
    EXECUTE_PREFIX,
)
# Этапы сотрудников — 1…9, шаги порядка денежной записки — с 11: у шага есть название.
LAST_STAGE: Final = 10
# Действие → как назвать строку и сколько текстов подтверждено сверх содержимого записки.
ACTIONS: Final = {
    SEND: ("Автор", 0),
    SIGN: ("Подписал(а)", 0),
    RETURN: ("Вернул(а) на переделку", 1),
    REJECT: ("Отказал(а)", 1),
    ACKNOWLEDGE: ("Ознакомлен(а)", 0),
    # Решение ГМ и подпись исполнителя: вариант, удержать, вернуть, комментарий.
    DECIDE: ("Решение", 4),
    EXECUTE: ("Принял(а) к исполнению", 4),
    # Новая редакция записки — её части, без текстов сверх них.
    REVISE: ("Внёс(ла) редакцию", 0),
    APPROVE: ("Подтвердил(а) правку после своей подписи", 0),
    # Отметка исполнения: ключ шага, вид, номер документа, причина, место в истории.
    DONE: ("Отметил(а) исполнение", 5),
}
# Итог записки по доказательствам → слова строки «Статус:» листа (те же, что у кабинета).
OUTCOMES: Final = {
    "approved": "Согласовано",
    "rejected": "Отказ",
    "returned": "На переделку",
    "withdrawn": "Отозвана",
    "issued": "Направлена на ознакомление",
}
# Записка о возврате депозита (spec 0095 §6, §8): итог, ячейки полей и расчёта, «РЕШЕНИЕ» —
# теми же словами, что у кабинета (`memos_deposit.py`, `memos_deposit_texts.py`).
DEPOSIT_APPROVED: Final = "Принята к исполнению"
CALC_RULE: Final = (
    "По инструкции отеля: отмена за {days} дн. до мероприятия — удержать {percent} % "
    "({retained}), вернуть {refund}"
)
CALC_NONE: Final = (
    "По инструкции отеля: отмена за {days} дн. до мероприятия — без удержания, вернуть {refund}"
)
DECISIONS: Final = {"by_rules": "По инструкции", "no_retention": "Без удержания", "other": "Другое"}
IN_COMMENT: Final = "в комментарии"
# Денежная записка (spec 0117 §8): способ и блок «ИСПОЛНЕНИЕ» листа — этими же словами их
# ставит кабинет (`memos_execution.py`).
METHOD_LINE: Final = "Способ оплаты: {method}"
METHODS: Final = {"cash": "наличные", "invoice": "счёт на оплату"}
# Банкет (spec 0117 §6, §8): подписи и ячейки мероприятия и расчёта — ими же их ставит кабинет на
# лист, карточку и черновик (`memos_banquets.py`).
BANQUET_EVENT: Final = "Мероприятие"
BANQUET_WHEN: Final = "Дата и начало"
BANQUET_HALL: Final = "Зал"
BANQUET_GUESTS: Final = "Гостей"
BANQUET_AMOUNTS: Final = {"cost": "Стоимость банкета", "prime_cost": "Себестоимость банкета"}
BANQUET_STAFF: Final = {
    "waiters": "Официанты",
    "dishwashers": "Посудомойщицы",
    "cooks": "Повара",
}
BANQUET_STAFF_LINE: Final = "1 на {norm} гостей — {people} чел. × {rate} = {total}"
BANQUET_SUPPLY: Final = "Снабжение"
BANQUET_SUPPLY_LINE: Final = "{percent} % = {total}"
BANQUET_TOTAL: Final = "Всего"
BANQUET_STANDARD: Final = "Стандарт отеля"
BANQUET_STANDARD_LINE: Final = "версия {version}"
DOCUMENTS: Final = {
    "cash_order": "расходный кассовый ордер",
    "payment_order": "платёжное поручение",
}
EXECUTED: Final = "исполнено"
EXECUTED_BY: Final = "исполнено, {document} № {number}"
NOT_EXECUTED: Final = "не исполнено"
CORRECTED_FROM: Final = "было № {number}, исправлено: {reason}"
TAKEN_OFF: Final = "Снята с исполнения: {reason}"
# Вид отметки → как назвать её строку в ответе проверки.
MARKS: Final = {
    "done": "исполнено",
    "corrected": "номер исправлен",
    "reopened": "отметка снята",
    "cancelled": "снята с исполнения",
}
EXECUTION_EDITED: Final = (
    "по отметке программы история исполнения изменена в базе (execution_intact)"
)
# `content_intact: false` — программа при сборке архива пересчитала хэш, и он не сошёлся с
# отправленным: правка видна и там, где всё подтверждено паролем и ключу сверять нечего.
EDITED_IN_DATABASE: Final = (
    "по отметке программы содержимое записки изменено в базе после отправки (content_intact)"
)
# Алгоритмы ключей, которые кабинет принимает при привязке устройства (COSE).
ES256: Final = -7
EDDSA: Final = -8
RS256: Final = -257

_USER_PRESENT: Final = 0x01
_USER_VERIFIED: Final = 0x04


class BadSignatureError(Exception):
    """Подпись не сходится; текст — причина."""


@dataclass(frozen=True)
class Verdict:
    answer: str
    reason: str = ""

    def __str__(self) -> str:
        return f"{self.answer}: {self.reason}" if self.reason else self.answer


# --- Как собран вызов, который подписал ключ ------------------------------------------


def parts_sha256(parts: list[str]) -> str:
    """SHA-256 JSON-массива строк: UTF-8, без пробелов, не-ASCII как есть."""
    encoded = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def content_of(memo: dict[str, Any], number: int) -> list[str]:
    """Части редакции `number`: 1 — «content», дальше — из «revisions»."""
    if number == 1:
        return list(memo["content"])
    for revision in memo.get("revisions", []):
        if revision["number"] == number:
            return list(revision["content"])
    raise BadSignatureError(f"редакции {number} в файле нет")


def latest_content(memo: dict[str, Any]) -> list[str]:
    """Части последней редакции — их текст стоит на листе."""
    revisions = memo.get("revisions", [])
    return list(revisions[-1]["content"]) if revisions else list(memo["content"])


def challenge(memo: dict[str, Any], row: dict[str, Any]) -> bytes:
    """Вызов ключа: содержимое редакции строки → предмет подтверждения → учётка и одноразовое
    число. У записки, снятой с исполнения вместе с мероприятием, предмет — мероприятие, а сама
    отметка — строка среди подтверждённых частей."""
    confirmed = parts_sha256(content_of(memo, row.get("revision", 1)))
    if row["parts"]:
        confirmed = parts_sha256([confirmed, *row["parts"]])
    record, action = str(uuid.UUID(memo["memo_id"])), row["action"]
    event = row.get("event")
    if event is not None:
        if (
            event["action"] not in (BANQUET_CHANGE, BANQUET_CANCEL)
            or row["parts"][1] != "cancelled"
        ):
            raise BadSignatureError("неизвестное действие")
        if f"{record}:{confirmed}" not in event["parts"]:
            raise BadSignatureError("этой отметки в подтверждённом изменении мероприятия нет")
        record, action = str(uuid.UUID(event["id"])), event["action"]
        confirmed = parts_sha256(event["parts"])
    subject_lines = (
        "necturn/confirm-subject/v1",
        str(uuid.UUID(memo["tenant_id"])),
        record,
        action,
        confirmed,
    )
    subject = hashlib.sha256("\n".join(subject_lines).encode()).digest()
    signer = uuid.UUID(row["user_id"]).bytes
    nonce = from_base64url(row["proof"]["nonce"])
    return hashlib.sha256(b"necturn/staff-confirm/v1\n" + subject + signer + nonce).digest()


def from_base64url(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def fingerprint(public_key: str) -> str:
    """Отпечаток открытого ключа: первые 16 байт SHA-256 от SubjectPublicKeyInfo (DER)."""
    digest = hashlib.sha256(from_base64url(public_key)).hexdigest()[:32]
    return " ".join(digest[at : at + 4] for at in range(0, 32, 4))


# --- Проверка одной подписи --------------------------------------------------------------


def check_signature(
    memo: dict[str, Any], row: dict[str, Any], *, empty: str = NO_ANSWER
) -> Verdict:
    """Ответ на строку листа. Испорченное доказательство — тоже «не сходится»."""
    try:
        proof = row["proof"]
        if proof is None:
            return Verdict(empty)
        if proof["method"] == "password":
            return Verdict(BY_PASSWORD)
        _check_passkey(memo, row)
        disowned = row["device"]["revoked_reason"] == "disowned"
        return Verdict(DISOWNED if disowned else OK)
    except BadSignatureError as exc:
        return Verdict(BAD, str(exc))
    except Exception as exc:
        return Verdict(BAD, f"доказательство испорчено ({type(exc).__name__})")


def _check_passkey(memo: dict[str, Any], row: dict[str, Any]) -> None:
    proof, device = row["proof"], row["device"]
    if device is None:
        raise BadSignatureError("ключа этого сотрудника в файле нет")
    if row["action"] not in ACTIONS or len(row["parts"]) != ACTIONS[row["action"]][1]:
        raise BadSignatureError("неизвестное действие")
    client_data_raw = from_base64url(proof["client_data_json"])
    authenticator_data = from_base64url(proof["authenticator_data"])
    client_data = json.loads(client_data_raw)
    if client_data["type"] != "webauthn.get":
        raise BadSignatureError("это не ответ ключа на подтверждение")
    if from_base64url(client_data["challenge"]) != challenge(memo, row):
        raise BadSignatureError("подписано не это: текст, участник, действие или запись другие")
    if client_data["origin"] != proof["origin"]:
        raise BadSignatureError("подписано на другом сайте")
    if authenticator_data[:32] != hashlib.sha256(proof["rp_id"].encode()).digest():
        raise BadSignatureError("подписано для другого сайта")
    flags = authenticator_data[32]
    if not flags & _USER_PRESENT or not flags & _USER_VERIFIED:
        raise BadSignatureError("устройство не проверило владельца")
    signed = authenticator_data + hashlib.sha256(client_data_raw).digest()
    _check_key(device, from_base64url(proof["signature"]), signed)


def _check_key(device: dict[str, Any], signature: bytes, signed: bytes) -> None:
    key = load_der_public_key(from_base64url(device["public_key"]))
    algorithm = device["algorithm"]
    try:
        if algorithm == ES256 and isinstance(key, ec.EllipticCurvePublicKey):
            key.verify(signature, signed, ec.ECDSA(hashes.SHA256()))
        elif algorithm == EDDSA and isinstance(key, ed25519.Ed25519PublicKey):
            key.verify(signature, signed)
        elif algorithm == RS256 and isinstance(key, rsa.RSAPublicKey):
            key.verify(signature, signed, padding.PKCS1v15(), hashes.SHA256())
        else:
            raise BadSignatureError(f"алгоритм ключа {algorithm} этой проверке неизвестен")
    except InvalidSignature:
        raise BadSignatureError("подпись сделана не этим ключом") from None


# --- Лист записки: то, что читает человек, против файла доказательств ---------------------


class _SheetParser(HTMLParser):
    """Подписанные места листа `записки/*.html`: тема, абзацы, комментарии получателей,
    имена и суммы «Приложений». Зачёркнутое (`<del>`) — удалённое в последней редакции
    (spec 0095 §6): его на листе показывают, но в подписанный текст оно не входит."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.found: dict[str, list[str]] = {
            name: []
            for name in (
                *("field", "text", "remark", "status", "file", "sum", "deposit", "decision"),
                *("method", "step", "execution", "banquet", "edition"),
            )
        }
        self._open: list[tuple[str, set[str]]] = []
        self._target: tuple[str, int] | None = None  # какое место читаем и на какой глубине

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        pass  # пустой элемент: внутрь листа текста не несёт

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("meta", "img", "br", "link"):
            return
        classes = set((dict(attrs).get("class") or "").split())
        self._open.append((tag, classes))
        name = self._place(tag, classes)
        if name is not None and self._target is None:
            self.found[name].append("")
            self._target = (name, len(self._open))

    def handle_endtag(self, tag: str) -> None:
        while self._open:
            if self._open.pop()[0] == tag:
                break
        if self._target is not None and len(self._open) < self._target[1]:
            self._target = None

    def handle_data(self, data: str) -> None:
        if self._target is not None and all(tag != "del" for tag, _ in self._open):
            self.found[self._target[0]][-1] += data

    def _place(self, tag: str, classes: set[str]) -> str | None:
        around = {name for _, own in self._open for name in own}
        if tag == "dd" and "memo-paper-fields" in around:
            return "field"
        if tag == "p" and "memo-paper-text" in around:
            return "text"
        if tag == "dd" and "memo-paper-deposit" in around:
            return "deposit"
        if tag == "dd" and "memo-paper-decision" in around:
            return "decision"
        if tag == "dd" and "memo-paper-banquet" in around:
            return "banquet"
        if "memo-paper-remark" in classes:
            return "remark"
        if "memo-paper-status" in classes:
            return "status"
        if "memo-paper-file" in classes:
            return "file"
        if "memo-paper-sum" in classes:
            return "sum"
        if "memo-paper-edition" in classes:
            return "edition"
        if "memo-paper-method" in classes:
            return "method"
        if "memo-paper-step" in classes:
            return "step"
        if "memo-paper-execution" in classes:
            return "execution"
        return None


def _plain(values: list[str]) -> list[str]:
    return [" ".join(value.split()) for value in values]


def _read_sheet(html: str) -> dict[str, list[str]]:
    parser = _SheetParser()
    parser.feed(html)
    return {name: _plain(values) for name, values in parser.found.items()}


def _content_problems(found: dict[str, list[str]], content: list[str]) -> list[str]:
    """Чем подписанные места листа — тема, текст, поля возврата, «Приложения» — отличаются от
    частей его редакции."""
    paragraphs = [line for line in content[3].splitlines() if line.strip()]
    problems = []
    if found["field"][-1:] != _plain([content[2]]):
        problems.append("тема на листе не та, что в доказательствах")
    if found["text"] != _plain(paragraphs):
        problems.append("текст на листе не тот, что в доказательствах")
    if found["deposit"] != _plain(deposit_cells(content)):
        problems.append("поля и расчёт возврата на листе не те, что в доказательствах")
    signed = signed_attachments(content)
    if found["file"] != _plain([name for _, name in signed]) or found["sum"] != [
        digest for digest, _ in signed
    ]:
        problems.append("«Приложения» на листе не те, что в доказательствах")
    return problems


def sheet_problems(memo: dict[str, Any], html: str) -> list[str]:
    """Чем лист отличается от доказательств; пусто — совпадает."""
    found = _read_sheet(html)
    content = latest_content(memo)
    comments = [row["parts"][0] for row in _in_order(memo) if row["action"] in (RETURN, REJECT)]
    problems = _content_problems(found, content)
    if found["remark"] != _plain(comments):
        problems.append("комментарии «на переделку» и отказа на листе не те, что в доказательствах")
    status = OUTCOMES[outcome(memo)]
    if deposit_cells(content) and outcome(memo) == "approved":
        status = DEPOSIT_APPROVED
    if found["status"] != [f"Статус: {status}"]:
        problems.append("статус на листе не тот, что следует из доказательств")
    if found["decision"] != _plain(decision_cells(memo)):
        problems.append("решение ГМ на листе не то, что в доказательствах")
    if found["method"] != _plain(method_cells(memo)):
        problems.append("способ оплаты на листе не тот, что в доказательствах")
    if found["banquet"] != _plain([value for _, value in banquet_rows(banquet_parts(memo))]):
        problems.append("мероприятие и расчёт на листе не те, что в доказательствах")
    if found["step"] != _plain(list(route_titles(memo).values())):
        problems.append("названия шагов на листе не те, что в доказательствах")
    if found["execution"] != _plain(execution_cells(memo)):
        problems.append("«ИСПОЛНЕНИЕ» на листе не то, что в доказательствах")
    previous = len(memo.get("revisions", [])) if _has_editions(memo) else 0
    if len(found["edition"]) != previous:
        problems.append("прежние редакции в «Приложениях» на листе не те, что в доказательствах")
    return problems


def _has_editions(memo: dict[str, Any]) -> bool:
    """Прежние редакции лежат приложениями — с формата 11."""
    return bool(memo.get("format", FORMAT) >= EDITIONS_SINCE)


def edition_problems(archive: Archive, memo: dict[str, Any]) -> list[str]:
    """Каждая прежняя редакция приложена: её лист несёт её тему, текст, поля и вложения, а файлы —
    те, что под ней подписаны (spec 0095 §5.2)."""
    if not _has_editions(memo):
        return []
    listed = memo.get("editions", [])
    problems = []
    if [entry["number"] for entry in listed] != list(range(1, len(memo["revisions"]) + 1)):
        problems.append("прежние редакции в доказательствах названы не все")
    for entry in listed:
        content, name = content_of(memo, entry["number"]), f"редакция {entry['number']}"
        sheet = _attached(archive, entry["sheet"])
        if sheet is None:
            problems.append(f"{name}: листа в архиве нет")
        else:
            found = _read_sheet(sheet.decode("utf-8", "replace"))
            problems += [f"{name}: {text}" for text in _content_problems(found, content)]
        files = file_problems(archive, content, entry["attachments"])
        problems += [f"{name}: {text}" for text in files]
    return problems


def approval_problems(memo: dict[str, Any]) -> list[str]:
    """Подтверждения утверждающих: подтверждать мог тот, кто подписал раньше этой редакции, а
    согласованная записка неподтверждённых не несёт (spec 0095 §5.2)."""
    signed: dict[str, int] = {}
    for row in memo["signatures"]:
        if row["action"] is not None:
            number = row.get("revision", 1)
            signed[row["user_id"]] = min(number, signed.get(row["user_id"], number))
    problems = []
    for row in memo.get("approvals", []):
        number = row["revision"]
        if signed.get(row["user_id"], number) >= number:
            problems.append(f"редакцию {number} подтвердил тот, кто раньше не подписывал")
        if row["action"] is None and outcome(memo) == "approved":
            problems.append(f"записка согласована, а утверждающий редакцию {number} не подтвердил")
    return problems


def _money(text: str) -> str:
    """«45 000,00 ₸» из подписанного «45000.00»."""
    return f"{Decimal(text):,.2f}".replace(",", "\u00a0").replace(".", ",") + "\u00a0₸"


def deposit_cells(content: list[str]) -> list[str]:
    """Ячейки полей и расчёта редакции, как их ставит лист; без частей «deposit:» — пусто."""
    found = {}
    # Только хвост после маршрута, как у вложений: тема или текст, начатые с «deposit:», —
    # не поля возврата.
    for part in content[6:]:
        if part.startswith(DEPOSIT_PREFIX):
            name, _, value = part[len(DEPOSIT_PREFIX) :].partition(":")
            found[name] = value
    if not found:
        return []
    percent = found["rule"].rpartition(":")[2]
    refund = _money(found["refund"])
    if percent == "0":
        line = CALC_NONE.format(days=found["days"], refund=refund)
    else:
        retained = _money(found["retained"])
        line = CALC_RULE.format(
            days=found["days"], percent=percent, retained=retained, refund=refund
        )
    days = [
        date.fromisoformat(found[name]).strftime("%d.%m.%Y")
        for name in ("event_date", "cancel_date")
    ]
    return [*days, _money(found["prepayment"]), line]


def decision_cells(memo: dict[str, Any]) -> list[str]:
    """«РЕШЕНИЕ» листа из подписанного ГМ: вариант, удержать, вернуть («Другое» — в
    комментарии), комментарий; решения нет — пусто."""
    decided = [row["parts"] for row in memo["signatures"] if row["action"] == DECIDE]
    if not decided:
        return []
    decision, retained, refund, comment = decided[0]
    cells = [
        DECISIONS.get(decision, decision),
        _money(retained) if retained else IN_COMMENT,
        _money(refund) if refund else IN_COMMENT,
    ]
    return [*cells, comment] if comment else cells


def signed_attachments(content: list[str]) -> list[tuple[str, str]]:
    """Вложения из частей редакции по порядку «Приложений»: (SHA-256, имя)."""
    found = []
    for part in content[6:]:
        if part.startswith(ATTACHMENT_PREFIX):
            digest, _, name = part[len(ATTACHMENT_PREFIX) :].partition(":")
            found.append((digest, name))
    return found


def _attached(archive: Archive, path: str) -> bytes | None:
    return archive.read(path) if path.startswith(f"{ATTACHMENTS_DIR}/") else None


def attachment_problems(archive: Archive, memo: dict[str, Any]) -> list[str]:
    """Файлы последней редакции — те, что на листе записки."""
    return file_problems(archive, latest_content(memo), memo.get("attachments", []))


def file_problems(archive: Archive, content: list[str], listed: list[dict[str, Any]]) -> list[str]:
    """Каждый файл в «вложения/» — тот, чья сумма подписана; список в доказательствах —
    тот, что подписан. Нет файла или сумма другая — названо."""
    signed = signed_attachments(content)
    problems = []
    if [(entry["sha256"], entry["name"]) for entry in listed] != signed:
        problems.append("список вложений в доказательствах не тот, что подписан")
    for number, (digest, name) in enumerate(signed, start=1):
        found = _attached(archive, listed[number - 1]["path"] if number <= len(listed) else "")
        if found is None:
            problems.append(f"файла вложения {number} «{name}» в архиве нет")
        elif hashlib.sha256(found).hexdigest() != digest:
            problems.append(f"файл вложения {number} «{name}» не тот, что подписан")
    return problems


def _tail(memo: dict[str, Any], prefix: str) -> list[str]:
    """Части хвоста содержимого с этой приставкой — без неё."""
    return [part[len(prefix) :] for part in memo["content"][6:] if part.startswith(prefix)]


def route_titles(memo: dict[str, Any]) -> dict[int, str]:
    """Названия шагов подписи денежной записки по номеру строки листа."""
    named = (part.split(":", 1) for part in _tail(memo, ROUTE_PREFIX))
    return {int(stage): title for stage, title in named}


def method_cells(memo: dict[str, Any]) -> list[str]:
    """Строка «Способ оплаты» листа из подписанного «form:method:…»; нет — пусто."""
    fields = (part.partition(":") for part in _tail(memo, FORM_PREFIX))
    values = [value for name, _, value in fields if name == "method"]
    return [METHOD_LINE.format(method=METHODS.get(value, value)) for value in values]


def banquet_parts(memo: dict[str, Any]) -> list[str]:
    """Части мероприятия и расчёта записки банкета — все «form:», кроме способа оплаты."""
    return [part for part in _tail(memo, FORM_PREFIX) if part.partition(":")[0] != "method"]


def percent_text(value: str) -> str:
    """«12,5» из подписанного «12.50»."""
    return value.rstrip("0").rstrip(".").replace(".", ",") if "." in value else value


def banquet_rows(parts: list[str]) -> list[tuple[str, str]]:
    """Подпись и ячейка каждой строки банкета из частей «имя:значение», в порядке листа: день с
    временем и доля с суммой — одной ячейкой. Незнакомая часть — своей строкой: на листе её нет, и
    проверка это назовёт."""
    fields = [(name, value) for name, _, value in (part.partition(":") for part in parts)]
    single = dict(fields)
    rows: list[tuple[str, str]] = []
    for name, value in fields:
        if name == "event":
            rows.append((BANQUET_EVENT, value))
        elif name == "date":
            day = date.fromisoformat(value).strftime("%d.%m.%Y")
            rows.append((BANQUET_WHEN, f"{day}, {single.get('time', '')}"))
        elif name == "hall":
            rows.append((BANQUET_HALL, value))
        elif name == "guests":
            rows.append((BANQUET_GUESTS, value))
        elif name == "amount":
            base, _, amount = value.partition(":")
            rows.append((BANQUET_AMOUNTS.get(base, base), _money(amount)))
        elif name == "staff":
            position, norm, people, rate, total = value.split(":")
            line = BANQUET_STAFF_LINE.format(
                norm=norm, people=people, rate=_money(rate), total=_money(total)
            )
            rows.append((BANQUET_STAFF.get(position, position), line))
        elif name == "supply":
            total = _money(single.get("total", "0"))
            line = BANQUET_SUPPLY_LINE.format(percent=percent_text(value), total=total)
            rows.append((BANQUET_SUPPLY, line))
        elif name == "total":
            if sum(other == "staff" for other, _ in fields) > 1:  # иначе итог уже в строке расчёта
                rows.append((BANQUET_TOTAL, _money(value)))
        elif name == "standard":
            rows.append((BANQUET_STANDARD, BANQUET_STANDARD_LINE.format(version=value)))
        elif name != "time":
            rows.append((name, value))
    return rows


def banquet_problems(memo: dict[str, Any]) -> list[str]:
    """Следует ли расчёт из подписанных норм, гостей и суммы: людей — вверх до целого, доля — до
    тиына половиной вверх (spec 0117 §6). Подпись паролем к числам не привязана, а это — видно."""
    fields = [
        (name, value) for name, _, value in (part.partition(":") for part in banquet_parts(memo))
    ]
    single = dict(fields)
    if not fields:
        return []
    staff = [value.split(":") for name, value in fields if name == "staff"]
    guests, total = int(single["guests"]), Decimal(single["total"])
    if "supply" in single:
        amount = Decimal(single["amount"].partition(":")[2])
        share = (amount * Decimal(single["supply"]) / 100).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        right = not staff and total == share
    else:
        right = total == sum(Decimal(line[4]) for line in staff) and all(
            int(people) == -(-guests // int(norm)) and Decimal(line) == int(people) * Decimal(rate)
            for _, norm, people, rate, line in staff
        )
    return [] if right else ["расчёт банкета не следует из норм, числа гостей и ставок"]


@dataclass
class Execution:
    """Свёртка отметок по подписанной цепочке: шаги (ключ, документ, название), действующие
    номера отмеченных, исправления и снятие с исполнения."""

    chain: list[tuple[str, str, str]]
    numbers: dict[str, str] = field(default_factory=dict)
    corrections: dict[str, list[str]] = field(default_factory=dict)
    cancelled: str | None = None
    problems: list[str] = field(default_factory=list)

    def waiting(self) -> str | None:
        if self.cancelled is not None:
            return None
        return next((key for key, _, _ in self.chain if key not in self.numbers), None)

    def document(self, key: str) -> str:
        return next((document for step, document, _ in self.chain if step == key), "")

    def allowed(self, key: str, kind: str, number: str) -> bool:
        """Следует ли отметка из предыдущих — те же правила, что у программы."""
        if kind == "done":
            return key == self.waiting() and bool(number) == bool(self.document(key))
        if kind == "cancelled":
            paid = any(self.document(step) for step in self.numbers)
            return key == self.waiting() and not paid
        if kind == "corrected":
            return key in self.numbers and bool(self.document(key)) and bool(number)
        marked = [step for step, _, _ in self.chain if step in self.numbers]
        return kind == "reopened" and self.cancelled is None and marked[-1:] == [key]

    def apply(self, key: str, kind: str, number: str, reason: str) -> None:
        if kind == "done":
            self.numbers[key], self.corrections[key] = number, []
        elif kind == "corrected":
            before = CORRECTED_FROM.format(number=self.numbers[key], reason=reason)
            self.corrections[key].append(before)
            self.numbers[key] = number
        elif kind == "reopened":
            del self.numbers[key]
        else:
            self.cancelled = reason


def execution_of(memo: dict[str, Any]) -> Execution:
    """Ход исполнения из отметок: пропущенная названа, не следующая из предыдущих — тоже."""
    chain = []
    for part in _tail(memo, EXECUTE_PREFIX):
        _, key, document, title = part.split(":", 3)
        chain.append((key, document, title))
    found = Execution(chain)
    rows = memo.get("executions", [])
    if rows and (not chain or outcome(memo) != "approved"):
        found.problems.append("исполнение отмечено у записки, которой оно не положено")
        return found
    expected = 1
    for row in rows:
        if row["action"] != DONE or len(row["parts"]) != ACTIONS[DONE][1]:
            found.problems.append("отметка исполнения испорчена")
            continue
        key, kind, number, reason, place = row["parts"]
        for missing in range(expected, int(place)):
            found.problems.append(f"в истории исполнения нет отметки {missing}")
        in_order = int(place) >= expected
        expected = int(place) + 1
        if in_order and found.allowed(key, kind, number):
            found.apply(key, kind, number, reason)
        else:
            found.problems.append(f"отметка исполнения {place} не следует из предыдущих")
    if memo.get("execution_intact") is False:
        found.problems.append(EXECUTION_EDITED)
    return found


def execution_cells(memo: dict[str, Any]) -> list[str]:
    """Ячейки блока «ИСПОЛНЕНИЕ» листа: шаг, что с ним и прежние номера; снятие — последней.
    Записка не согласована или порядка у неё нет — пусто."""
    found = execution_of(memo)
    if not found.chain or outcome(memo) != "approved":
        return []
    cells = []
    for key, document, title in found.chain:
        if key not in found.numbers:
            state = NOT_EXECUTED
        elif document:
            state = EXECUTED_BY.format(
                document=DOCUMENTS.get(document, document), number=found.numbers[key]
            )
        else:
            state = EXECUTED
        cells += [title, state, *(found.corrections[key] if key in found.numbers else ())]
    if found.cancelled is not None:
        cells.append(TAKEN_OFF.format(reason=found.cancelled))
    return cells


def _frame(content: list[str], *, own_files: bool) -> list[str]:
    """Части, которых редакция не меняет: всё, кроме текста, полей и звена цепочки, а с формата 11
    (`own_files`) — ещё заголовка и вложений."""
    places = (2, 3) if own_files else (3,)
    changing = [DEPOSIT_PREFIX, REVISION_PREFIX, PREVIOUS_PREFIX]
    if own_files:
        changing.append(ATTACHMENT_PREFIX)
    head = [part for index, part in enumerate(content[:6]) if index not in places]
    return head + [part for part in content[6:] if not part.startswith(tuple(changing))]


def revision_problems(memo: dict[str, Any]) -> list[str]:
    """Редакции идут по порядку с 2, каждая кончается своим номером и хэшем предыдущей и меняет
    только текст и поля, с формата 11 — и заголовок с вложениями (spec 0095 §5, §5.2): вид, маршрут,
    ознакомление, порядок и расчёт банкета остаются."""
    problems = []
    own_files = _has_editions(memo)
    allowed = "заголовок, текст, поля и вложения" if own_files else "текст и поля"
    frame = _frame(list(memo["content"]), own_files=own_files)
    previous = list(memo["content"])
    for number, revision in enumerate(memo.get("revisions", []), start=2):
        content = list(revision["content"])
        tail = [f"{REVISION_PREFIX}{number}", f"{PREVIOUS_PREFIX}{parts_sha256(previous)}"]
        if revision["number"] != number or content[-2:] != tail:
            problems.append(f"редакция {revision['number']} не продолжает предыдущую")
        elif _frame(content, own_files=own_files) != frame:
            problems.append(f"редакция {number} изменила не только {allowed}")
        previous = content
    return problems


def outcome(memo: dict[str, Any]) -> str:
    """Итог по доказательствам: отказ или «на переделку» — их строкой; подписали (решили,
    приняли к исполнению) все получатели — согласована; получателей нет, а ознакомляемые
    есть — направлена на ознакомление; иначе записку отозвали (в архив идут только
    завершённые)."""
    receivers = [row for row in memo["signatures"] if row["action"] != SEND]
    actions = [row["action"] for row in receivers]
    if REJECT in actions:
        return "rejected"
    if RETURN in actions:
        return "returned"
    if actions and all(action in (SIGN, DECIDE, EXECUTE) for action in actions):
        return "approved"
    if not receivers and memo["acknowledgements"]:
        return "issued"
    return "withdrawn"


def _in_order(memo: dict[str, Any]) -> list[dict[str, Any]]:
    """Строки как на листе: автор, затем получатели по этапам."""
    return sorted(
        memo["signatures"],
        key=lambda row: (-1 if row.get("stage") is None else row["stage"], row["user_id"]),
    )


def roster_problems(memo: dict[str, Any]) -> list[str]:
    """Участники: автор один, адресата у записки нет, получатели с этапами — те, что
    в подписанном маршруте, ознакомляемые — те, что в подписанном списке «ack:»;
    «на переделку» или отказ — не больше одного; исполнитель принял то решение, что
    подписал ГМ; у каждого шага порядка денежной записки есть подписанное название."""
    content, rows, acks = memo["content"], memo["signatures"], memo["acknowledgements"]
    problems = []
    if content[0] != "memo" or sum(row["action"] == SEND for row in rows) != 1:
        problems.append("это не отправленная служебная записка")
    if content[4]:
        problems.append("у записки стоит адресат — так записки не ходят")
    route = [
        f"{row['stage']}:{uuid.UUID(row['user_id'])}"
        for row in _in_order(memo)
        if row["action"] != SEND and row.get("stage") is not None
    ]
    tail = content[6:]
    signed_route = sorted(
        (part for part in tail if not part.startswith(NOT_ROUTE)),
        key=lambda part: (int(part.split(":")[0]), part),
    )
    if route != signed_route or any(
        row["action"] != SEND and row.get("stage") is None for row in rows
    ):
        problems.append("получатели в листе не те, что в подписанном маршруте")
    steps = {stage for row in rows if (stage := row.get("stage") or 0) > LAST_STAGE}
    if set(route_titles(memo)) != steps:
        problems.append("названия шагов в доказательствах не те, что в маршруте")
    listed = sorted(f"{ACK_PREFIX}{uuid.UUID(row['user_id'])}" for row in acks)
    if listed != sorted(part for part in tail if part.startswith(ACK_PREFIX)) or any(
        row["action"] not in (None, ACKNOWLEDGE) for row in acks
    ):
        problems.append("ознакомляемые в листе не те, что в подписанном списке")
    if sum(row["action"] in (RETURN, REJECT) for row in rows) > 1:
        problems.append("записку закрыли дважды")
    decided = [row["parts"] for row in rows if row["action"] == DECIDE]
    executed = [row["parts"] for row in rows if row["action"] == EXECUTE]
    if len(decided) > 1 or any(not decided or parts != decided[0] for parts in executed):
        problems.append("к исполнению принято не то решение, что подписал ГМ")
    return problems


# --- Архив ---------------------------------------------------------------------------------


class Archive:
    """Файлы архива: распакованная папка или сам `zip` (без распаковки на диск)."""

    def __init__(self, path: Path) -> None:
        self._folder = path if path.is_dir() else None
        self._package = None if self._folder else zipfile.ZipFile(path)
        self.damaged: set[str] = set()  # файлы zip, которые не распаковались

    def names(self, folder: str, suffix: str) -> list[str]:
        if self._package is not None:
            names = self._package.namelist()
        else:
            assert self._folder is not None
            names = [f"{folder}/{entry.name}" for entry in (self._folder / folder).glob("*")]
        # «._имя» — служебный файл macOS на флешке exFAT, а не записка.
        return sorted(
            name
            for name in names
            if PurePosixPath(name).parent.as_posix() == folder
            and name.endswith(suffix)
            and not PurePosixPath(name).name.startswith("._")
        )

    def read(self, name: str) -> bytes | None:
        """Содержимое файла; нет такого, имя ведёт из архива или байты в zip повреждены — None
        (повреждённый — ещё и в `damaged`)."""
        if name.startswith("/") or ".." in PurePosixPath(name).parts:
            return None
        try:
            if self._package is not None:
                return self._package.read(name)
            assert self._folder is not None
            return (self._folder / name).read_bytes()
        except (KeyError, OSError):
            return None
        except (zipfile.BadZipFile, zlib.error, EOFError):
            self.damaged.add(name)
            return None


def checksum_problems(archive: Archive) -> list[str]:
    content = archive.read(CHECKSUMS)
    if content is None:
        return [f"нет файла {CHECKSUMS}"]
    problems = []
    for line in content.decode("utf-8", "replace").splitlines():
        expected, _, name = line.partition("  ")
        found = archive.read(name)
        if found is None:
            problems.append(
                f"файл повреждён: {name}" if name in archive.damaged else f"нет файла {name}"
            )
        elif hashlib.sha256(found).hexdigest() != expected:
            problems.append(f"файл изменён: {name}")
    return problems


# --- Ответ проверяющему ----------------------------------------------------------------------


def say(text: str = "", indent: int = 0) -> None:
    """Строка ответа. Управляющие знаки из темы и имён заменяются: текст записки не должен
    нарисовать строку, которой проверка не писала."""
    shown = "".join(
        char if char.isprintable() else " " if char.isspace() else "\N{REPLACEMENT CHARACTER}"
        for char in text
    )
    print(" " * indent + shown)


def _row_line(
    row: dict[str, Any],
    verdict: Verdict,
    *,
    unanswered: str = "Получатель",
    edited: bool = False,
    titles: dict[int, str] | None = None,
) -> str:
    label = ACTIONS[row["action"]][0] if row["action"] in ACTIONS else unanswered
    if row.get("stage") is not None:
        place = (titles or {}).get(row["stage"], f"Этап {row['stage']}")
        label = f"{place}: {label}"
    if edited and row["action"] is not None:
        label = f"{label}, ред. {row.get('revision', 1)}"
    notes = []
    proof, device = row["proof"], row["device"]
    if device is not None:
        notes.append(f"{device['label']}, ключ {fingerprint(device['public_key'])}")
        if device["bound_after_reset_at"]:
            notes.append(f"привязан после сброса пароля {device['bound_after_reset_at'][:10]}")
        if device["revoked_reason"] == "password_reset":
            notes.append("позже погашен новым паролем по ссылке")
    if proof is not None and proof.get("password_reset_at"):
        notes.append(f"пароль задан по ссылке {proof['password_reset_at'][:10]}")
    tail = f" ({'; '.join(notes)})" if notes else ""
    return f"{label}, {row['name']} — {verdict}{tail}"


def _show_text(memo: dict[str, Any], *, signed: bool) -> None:
    say("Подписанный текст:" if signed else "Текст (ключом не подписан):", 2)
    editions = [list(memo["content"]), *(list(r["content"]) for r in memo.get("revisions", []))]
    for number, content in enumerate(editions, start=1):
        if len(editions) > 1:
            say(f"Редакция {number}:", 4)
        say(f"Тема: {content[2]}", 4)
        for line in content[3].splitlines():
            say(line, 6)
        for part in content[6:]:
            if part.startswith(DEPOSIT_PREFIX):
                say(f"Возврат депозита, {part[len(DEPOSIT_PREFIX) :]}", 6)
        for place, (digest, name) in enumerate(signed_attachments(content), start=1):
            say(f"Приложение {place}: {name}, SHA-256: {digest}", 4)
    for line in method_cells(memo):
        say(line, 4)
    for label, value in banquet_rows(banquet_parts(memo)):
        say(f"{label}: {value}", 4)
    for row in _in_order(memo):
        for part in row["parts"]:
            if part:
                say(f"{row['name']}: {part}", 4)


@dataclass
class Report:
    """Ответы по всем запискам — для итога и ключей."""

    memos: list[dict[str, Any]] = field(default_factory=list)
    answers: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def check_memo(archive: Archive, name: str, report: Report, *, show_text: bool) -> None:
    """Ответы по одной записке: лист против доказательств и каждая подпись."""
    raw = archive.read(name)
    if raw is None and name in archive.damaged:
        raise ValueError("файл повреждён")
    memo: dict[str, Any] = json.loads(raw or b"{}")
    if memo.get("format") not in range(OLDEST_FORMAT, FORMAT + 1):
        raise ValueError(f"формат доказательств {memo.get('format')} этой проверке неизвестен")
    say()
    say(f"{memo['number']} — {memo['content'][2]}")
    sheet = archive.read(f"{SHEETS_DIR}/{PurePosixPath(name).stem}.html")
    problems = roster_problems(memo) + revision_problems(memo) + execution_of(memo).problems
    problems += banquet_problems(memo) + approval_problems(memo)
    if memo.get("content_intact") is False:
        problems.append(EDITED_IN_DATABASE)
    if sheet is None:
        problems.append("листа записки в архиве нет")
    else:
        problems += sheet_problems(memo, sheet.decode("utf-8", "replace"))
    say("Лист: " + ("; ".join(problems) if problems else "совпадает с доказательствами"), 2)
    files = attachment_problems(archive, memo)
    count = len(signed_attachments(latest_content(memo)))
    if files or count:
        say("Вложения: " + ("; ".join(files) if files else f"{count}, файлы те, что подписаны"), 2)
    editions = edition_problems(archive, memo)
    if _has_editions(memo) and memo.get("revisions"):
        right = f"приложено {len(memo['revisions'])}, совпадают с доказательствами"
        say("Прежние редакции: " + ("; ".join(editions) if editions else right), 2)
    problems += files + editions
    # Автор, затем получатели по этапам — как на листе; затем редакции и лист ознакомления.
    edited = bool(memo.get("revisions"))
    rows = _in_order(memo)
    verdicts = [check_signature(memo, row) for row in rows]
    for row, verdict in zip(rows, verdicts, strict=True):
        say(_row_line(row, verdict, edited=edited, titles=route_titles(memo)), 2)
    revisions = revision_rows(memo)
    revision_verdicts = [check_signature(memo, row) for row in revisions]
    for row, verdict in zip(revisions, revision_verdicts, strict=True):
        say(_row_line(row, verdict, edited=edited), 2)
    verdicts += revision_verdicts
    approvals = memo.get("approvals", [])
    approval_verdicts = [check_signature(memo, row, empty=NOT_APPROVED) for row in approvals]
    for row, verdict in zip(approvals, approval_verdicts, strict=True):
        say(_row_line(row, verdict, unanswered="Утверждающий", edited=edited), 2)
    verdicts += approval_verdicts
    marks = memo.get("executions", [])
    mark_verdicts = [check_signature(memo, row) for row in marks]
    for row, verdict in zip(marks, mark_verdicts, strict=True):
        say(f"{mark_label(memo, row)} · {_row_line(row, verdict)}", 2)
    verdicts += mark_verdicts
    acks = memo["acknowledgements"]
    ack_verdicts = [check_signature(memo, row, empty=NOT_MARKED) for row in acks]
    for row, verdict in zip(acks, ack_verdicts, strict=True):
        say(_row_line(row, verdict, unanswered="На ознакомление", edited=edited), 2)
    verdicts += ack_verdicts
    if show_text:
        answers = {verdict.answer for verdict in verdicts}
        _show_text(memo, signed=bool(answers & {OK, DISOWNED}))
    report.memos.append(memo)
    report.problems += problems
    report.answers += [verdict.answer for verdict in verdicts]


def mark_label(memo: dict[str, Any], row: dict[str, Any]) -> str:
    """«Касса: исполнено, № 118» — что сказала отметка; испорченная названа в строке «Лист»."""
    if len(row["parts"]) != ACTIONS[DONE][1]:
        return "Исполнение"
    key, kind, number, reason, _ = row["parts"]
    chain = execution_of(memo).chain
    title = next((title for step, _, title in chain if step == key), key)
    tail = f", № {number}" if number else ""
    return f"{title}: {MARKS.get(kind, kind)}{tail}{f' ({reason})' if reason else ''}"


def revision_rows(memo: dict[str, Any]) -> list[dict[str, Any]]:
    """Подтверждения редакций — строками, как у листа: своя редакция, без частей сверх неё."""
    return [
        {**revision, "revision": revision["number"], "parts": []}
        for revision in memo.get("revisions", [])
    ]


def replacement_lines(memos: list[dict[str, Any]]) -> list[str]:
    """Какая записка взамен какой. Ссылка подписана в новой (шестая часть содержимого — id прежней);
    прежняя или новая в другом архиве — номер назван по отметке программы."""
    numbers = {memo["memo_id"]: memo["number"] for memo in memos}
    absent = "{number} — {link}, её в этом архиве нет"
    lines, replaced = [], set()
    for memo in memos:
        source = memo["content"][5]
        if source in numbers:
            replaced.add(source)
            lines.append(f"{memo['number']} — взамен {numbers[source]}")
        elif source:
            link = f"взамен {memo.get('based_on_number') or 'записки ' + source}"
            lines.append(absent.format(number=memo["number"], link=link))
    for memo in memos:
        if memo.get("replaced_by_number") and memo["memo_id"] not in replaced:
            link = f"заменена запиской {memo['replaced_by_number']}"
            lines.append(absent.format(number=memo["number"], link=link))
    return lines


def _devices(memos: list[dict[str, Any]]) -> list[str]:
    """Ключи архива с отпечатками; ключ, стоящий у двух учёток или без даты привязки, —
    проблема."""
    owners: dict[str, dict[str, str]] = {}
    problems: list[str] = []
    for memo in memos:
        for row in [
            *memo["signatures"],
            *revision_rows(memo),
            *memo.get("approvals", []),
            *memo.get("executions", []),
            *memo["acknowledgements"],
        ]:
            if row["device"] is None:
                continue
            device = row["device"]
            bound = device.get("bound_at")
            if not isinstance(bound, str):
                problems.append(f"у ключа {fingerprint(device['public_key'])} нет даты привязки")
                bound = "?"
            owners.setdefault(device["public_key"], {})[row["user_id"]] = (
                f"{row['name']} — {device['label']}, привязан {bound[:10]}"
            )
    if owners:
        say()
        say("Ключи устройств (сравните с архивами других месяцев; даты — UTC):")
    for public_key, users in owners.items():
        for line in users.values():
            say(f"{fingerprint(public_key)}  {line}", 2)
        if len(users) > 1:
            problems.append(f"ключ {fingerprint(public_key)} стоит у двух учёток")
    for problem in problems:
        say(f"Внимание: {problem}", 2)
    return problems


def run(path: Path, *, show_text: bool) -> int:
    try:
        archive = Archive(path)
    except (OSError, zipfile.BadZipFile) as exc:
        say(f"Не открывается {path}: {type(exc).__name__}. Нужна папка архива или zip.")
        return 2
    names = archive.names(EVIDENCE_DIR, ".json")
    if archive.read(CHECKSUMS) is None and not names:
        say(f"В {path} нет архива записок: ни папки «{EVIDENCE_DIR}», ни файла «{CHECKSUMS}».")
        return 2
    sums = checksum_problems(archive)
    say("Суммы файлов: " + ("; ".join(sums) if sums else "сходятся"))
    report = Report(problems=sums)
    for name in names:
        try:
            check_memo(archive, name, report, show_text=show_text)
        except Exception as exc:  # испорченный файл — ответ о нём, а не остановка проверки
            report.problems.append(f"{name}: не читается ({exc})")
            say(report.problems[-1], 2)
    proven = {PurePosixPath(name).stem for name in names}
    for sheet in archive.names(SHEETS_DIR, ".html"):
        if PurePosixPath(sheet).stem not in proven:
            report.problems.append(f"{sheet}: доказательств в архиве нет")
            say(report.problems[-1], 2)
    links = replacement_lines(report.memos)
    if links:
        say()
        say("Замены записок:")
    for line in links:
        say(line, 2)
    report.problems += _devices(report.memos)
    counts = Counter(report.answers)
    say()
    say(
        f"Итого: записок {len(report.memos)}; «{OK}»: {counts[OK]}; «{BY_PASSWORD}»: "
        f"{counts[BY_PASSWORD]}; «{DISOWNED}»: {counts[DISOWNED]}; «{BAD}»: {counts[BAD]}; "
        f"«{NOT_MARKED}»: {counts[NOT_MARKED]}; других расхождений: {len(report.problems)}."
    )
    return 1 if counts[BAD] or report.problems else 0


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Проверка подписей архива служебных записок.")
    parser.add_argument(
        "path",
        nargs="?",
        type=Path,
        default=Path(__file__).resolve().parent,
        help="распакованная папка архива или zip; по умолчанию — папка этого файла",
    )
    parser.add_argument("--text", action="store_true", help="печатать подписанный текст записок")
    chosen = parser.parse_args(arguments)
    return run(chosen.path, show_text=chosen.text)


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")  # type: ignore[union-attr]
    raise SystemExit(main())
