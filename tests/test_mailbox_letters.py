"""Разбор и сборка писем адаптера `imap_smtp` без сети и базы (spec 0100 §3, §12, #1523):
вложения на любом уровне письма, текст, адрес отправителя, цепочка, письма-ловушки."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from email import policy
from email.parser import BytesParser

import pytest

from hospitality.integrations.mailbox.imap_smtp.adapter import _parsed
from hospitality.integrations.mailbox.imap_smtp.imap import RawLetter
from hospitality.integrations.mailbox.imap_smtp.letter_body import (
    TOO_MANY_FILES_TEXT,
    html_to_text,
)
from hospitality.integrations.mailbox.imap_smtp.letters import (
    UNREADABLE_TEXT,
    build_letter,
    parse_letter,
)
from hospitality.shared.ports.mailbox import MAX_ATTACHMENTS, IncomingMail, OutgoingMail

WHEN = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
PDF = b"%PDF-1.4\n"


def part(content_type: str, body: str, *headers: str) -> str:
    return "\r\n".join([f"Content-Type: {content_type}", *headers, "", body])


def multipart(subtype: str, *parts: str) -> str:
    boundary = f"b{abs(hash(parts))}"
    inside = "".join(f"--{boundary}\r\n{item}\r\n" for item in parts)
    return part(f'multipart/{subtype}; boundary="{boundary}"', f"{inside}--{boundary}--")


def letter(content: str, *headers: str) -> bytes:
    head = headers or ("From: client@company.example", "Message-ID: <m1@company.example>")
    return ("\r\n".join([*head, "MIME-Version: 1.0"]) + "\r\n" + content + "\r\n").encode()


def pdf(name: str = "guests.pdf", disposition: str = "attachment") -> str:
    return part(
        "application/pdf",
        "JVBERi0xLjQK",
        "Content-Transfer-Encoding: base64",
        f'Content-Disposition: {disposition}; filename="{name}"',
    )


TEXT = part("text/plain; charset=utf-8", "Список гостей")
HTML = part("text/html; charset=utf-8", "<p>Список <b>гостей</b></p>")
LOGO = part(
    "image/png",
    "iVBORw0KGgo=",
    "Content-Transfer-Encoding: base64",
    "Content-ID: <logo>",
    'Content-Disposition: inline; filename="logo.png"',
)


def read(raw: bytes) -> IncomingMail:
    mail = _parsed(RawLetter(uid=1, received_at=WHEN, data=raw, too_large=False))
    assert mail is not None
    return mail


@pytest.mark.parametrize(
    "content",
    [
        # Apple Mail: файл внутри `alternative`, HTML разрезан им пополам.
        multipart("alternative", TEXT, multipart("mixed", HTML, pdf(disposition="inline"), HTML)),
        multipart("signed", multipart("mixed", TEXT, pdf()), part("application/pgp-signature", "")),
        multipart("mixed", multipart("related", multipart("alternative", TEXT, HTML)), pdf()),
        multipart("alternative", TEXT, HTML, pdf()),
    ],
    ids=["apple-mail", "signed", "outlook", "file-in-alternative"],
)
def test_attachment_is_found_at_any_level(content: str) -> None:
    mail = read(letter(content))

    assert mail.text == "Список гостей"
    assert [(a.filename, a.content_type, a.data) for a in mail.attachments] == [
        ("guests.pdf", "application/pdf", PDF)
    ]


def test_letter_that_is_only_a_file() -> None:
    mail = read(letter(pdf()))

    assert mail.text == ""
    assert [(a.filename, a.data) for a in mail.attachments] == [("guests.pdf", PDF)]


def test_text_after_a_file_is_not_lost_and_pictures_come_after_files() -> None:
    tail = part("text/plain; charset=utf-8", "Ждём ответ до пятницы")
    mail = read(letter(multipart("mixed", multipart("related", HTML, LOGO), pdf(), tail)))

    assert mail.text == "Список гостей\n\nЖдём ответ до пятницы"
    assert [a.filename for a in mail.attachments] == ["guests.pdf", "logo.png"]


def test_named_text_part_after_the_letter_is_a_file() -> None:
    named = part(
        "text/plain; charset=utf-8", "a;b", 'Content-Disposition: inline; filename="g.csv"'
    )
    mail = read(letter(multipart("mixed", TEXT, named)))

    assert (mail.text, [a.filename for a in mail.attachments]) == ("Список гостей", ["g.csv"])


def test_letter_with_more_files_than_the_port_takes_says_so() -> None:
    files = [pdf(f"{number}.pdf") for number in range(MAX_ATTACHMENTS + 1)]
    mail = read(letter(multipart("mixed", TEXT, *files)))

    assert len(mail.attachments) == MAX_ATTACHMENTS
    assert mail.text == f"Список гостей\n\n{TOO_MANY_FILES_TEXT}"


def test_forwarded_letter_is_an_attachment_and_calendar_variant_is_not() -> None:
    invite = part("text/calendar; charset=utf-8", "BEGIN:VCALENDAR")
    forwarded = part("message/rfc822", "Subject: Old\r\n\r\nold text")
    mail = read(letter(multipart("mixed", multipart("alternative", TEXT, invite), forwarded)))

    assert mail.text == "Список гостей"
    assert [a.content_type for a in mail.attachments] == ["message/rfc822"]
    assert b"old text" in mail.attachments[0].data


@pytest.mark.parametrize(
    "content",
    [
        multipart("alternative", part("text/plain; charset=utf-8", "  \r\n "), HTML),
        part("text/html; charset=utf-8", "<html><head><title>x</title><p>Список гостей</p></html>"),
        part("text/plain", "Список гостей"),  # кодировка не названа
        part("text/plain; charset=no-such-charset", "Список гостей"),
    ],
    ids=["blank-plain", "unclosed-head", "no-charset", "unknown-charset"],
)
def test_text_does_not_come_empty_or_garbled(content: str) -> None:
    assert read(letter(content)).text == "Список гостей"


def test_html_head_styles_and_scripts_are_not_text() -> None:
    page = (
        "<head><meta x><title>T</title><style>p{}</style></head><body>A<script>1</script>B</body>"
    )
    assert html_to_text(page) == "AB"


@pytest.mark.parametrize(
    ("header", "sender"),
    [
        ("Ivan (Sales <ivan@client.example>", "ivan@client.example"),
        ('"Ivan <Ivan@client.example>', "ivan@client.example"),
        ("[x] <ivan@client.example>", "ivan@client.example"),
        ('"boss@hotel.example" <ivan@client.example>', "ivan@client.example"),
        ("(a <one@client.example> <two@client.example>", None),  # который из двух — не гадаем
        ("undisclosed", None),
    ],
)
def test_sender_of_a_crooked_from(header: str, sender: str | None) -> None:
    mail = parse_letter(letter(TEXT, f"From: {header}"), WHEN)

    assert (mail.from_address if mail else None) == sender


def nested(kind: str, depth: int) -> str:
    if kind == "message/rfc822":
        return "Content-Type: message/rfc822\r\n\r\n" * depth + "\r\nx"
    return "".join(
        f"Content-Type: multipart/mixed; boundary=b{n}\r\n\r\n--b{n}\r\n" for n in range(depth)
    )


NUL = "=?utf-8?Q?=3Ca=00b=40x=3E?="
FROM = "From: client@company.example"
TRAPS = {
    "message-id": letter(TEXT, FROM, f"Message-ID: {NUL}"),
    "in-reply-to": letter(TEXT, FROM, f"In-Reply-To: {NUL}"),
    "references": letter(TEXT, FROM, f"References: {NUL}"),
    "subject": letter(TEXT, FROM, "Subject: =?utf-8?Q?a=00b?="),
    "surrogate-subject": letter(TEXT, FROM, "Subject: =?utf-7?Q?a+2AA-b?="),
    "from": letter(TEXT, "From: Client <cli\x00ent@company.example>"),
    "body": letter(part("text/plain", "a\x00b"), FROM),
    "surrogate-body": letter(part("text/plain; charset=utf-7", "a+2AA-b"), FROM),
    "file-name": letter(
        multipart(
            "mixed",
            TEXT,
            part("a/b", "x", "Content-Disposition: attachment; filename*=utf-8''a%00b.pdf"),
        ),
        FROM,
    ),
    "charset": letter(part('text/plain; charset="utf\x00-8"', "ab"), FROM),
    "deep-multipart": letter(nested("multipart", 2000), FROM),
    "deep-forwarded": letter(nested("message/rfc822", 2000), FROM),
    "many-lines": letter(part("text/plain", "a\r\n" * 500_001), FROM),
}


@pytest.mark.parametrize("name", TRAPS)
def test_trap_letter_comes_with_strings_the_database_takes(name: str) -> None:
    mail = read(TRAPS[name])

    assert mail.from_address == "client@company.example"
    strings = [mail.message_id, mail.subject, mail.text, *mail.thread_ids]
    strings += [text for a in mail.attachments for text in (a.filename, a.content_type)]
    for text in strings:
        assert "\x00" not in text
        text.encode()  # половинка суррогатной пары не кодируется


@pytest.mark.parametrize("name", ["deep-multipart", "many-lines"])
def test_letter_too_complex_to_parse_comes_with_a_note(name: str) -> None:
    mail = read(TRAPS[name])

    assert (mail.text, mail.attachments) == (UNREADABLE_TEXT, ())


def test_endless_headers_are_cut_before_parsing() -> None:
    """Без предела один такой `From` в 200 КБ разбирается больше минуты, `Content-Type` — тоже."""
    words = "a " * 100_000
    sender = letter(TEXT, f"From: {words}<client@company.example>")
    kind = letter(part(f"text/plain; charset=utf-8; {words}", "x"), FROM)
    started = time.process_time()

    assert _parsed(RawLetter(uid=1, received_at=WHEN, data=sender, too_large=False)) is None
    assert read(kind).text == "x"
    assert time.process_time() - started < 20

    many = ", ".join(f"guest{number}@company.example" for number in range(3000))
    thread = " ".join(f"<{number}@company.example>" for number in range(3000))
    mail = read(letter(TEXT, FROM, f"To: {many}", f"References: {thread}"))
    assert mail.to_addresses == tuple(f"guest{n}@company.example" for n in range(50))
    assert mail.references[-1] == "<2999@company.example>"


def test_repeated_headers_do_not_add_up() -> None:
    """Повторы длинного заголовка: читается первый, остальные времени не берут (все — ~40 с)."""
    crooked = letter(TEXT, *[f"From: <{'@' * 15_900}"] * 40)
    words = "a " * 8000
    crowd = [f"{name}: {words}" for name in ("To", "Cc", "References") for _ in range(20)]
    crowded = letter(TEXT, FROM, "To: guest@company.example", "Cc: boss@company.example", *crowd)
    started = time.process_time()

    for too_large in (False, True):  # целиком и по одним заголовкам
        skipped = RawLetter(uid=1, received_at=WHEN, data=crooked, too_large=too_large)
        assert _parsed(skipped) is None
        mail = _parsed(RawLetter(uid=1, received_at=WHEN, data=crowded, too_large=too_large))
        assert mail is not None
        assert mail.to_addresses == ("guest@company.example",)
        assert mail.cc_addresses == ("boss@company.example",)
    assert time.process_time() - started < 10


def test_long_thread_ids_leave_as_they_came() -> None:
    long = f"<{'A' * 85}@prod.outlook.example>"
    mail = OutgoingMail(
        to_addresses=("client@company.example",),
        subject="Re: Группа",
        text="Ответ отдела",
        in_reply_to=long,
        references=("<m0@x>", long, "<bad\r\nBcc: x@y>"),
        list_unsubscribe=f"https://hotel.example/{'u' * 90}",
    )
    raw = build_letter("sales@hotel.example", "<k1@hotel.example>", mail, WHEN)
    message = BytesParser(policy=policy.compat32).parsebytes(raw)

    assert f"In-Reply-To: {long}\r\n".encode() in raw
    assert str(message["References"]).split() == ["<m0@x>", long]
    assert message["List-Unsubscribe"] == f"<https://hotel.example/{'u' * 90}>"
    assert message["Bcc"] is None
    assert message["Message-ID"] == "<k1@hotel.example>"
    assert max(len(line) for line in raw.splitlines()) < 998
