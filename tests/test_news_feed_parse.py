"""Разбор лент адаптера `rss` (spec 0100 §7, #1524): форматы, текст, защита от XML-сущностей."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from structlog.testing import capture_logs

from hospitality.integrations.news_feed.parse import parse_feed, parse_xml, plain_text
from hospitality.shared.ports.news_feed import (
    MAX_ITEMS,
    MAX_SUMMARY_LENGTH,
    NewsFeedUnavailableError,
)

SOURCE = "https://news.example.kz/rss"


def rss(items: str, *, head: str = '<?xml version="1.0" encoding="utf-8"?>') -> bytes:
    return f'{head}<rss version="2.0"><channel><title>Город</title>{items}</channel></rss>'.encode()


def test_rss2_item_fields_text_and_time() -> None:
    body = rss(
        "<item><title>Форум &amp;amp; выставка</title><link>https://news.example.kz/a</link>"
        "<description>&lt;p&gt;Съезд &lt;b&gt;500&lt;/b&gt; гостей&lt;/p&gt;&lt;script&gt;x()"
        "&lt;/script&gt;</description><pubDate>Wed, 23 Dec 2026 15:00:00 +0500</pubDate></item>"
    )
    (item,) = parse_feed(body, SOURCE)

    assert item.source == SOURCE
    assert item.title == "Форум & выставка"
    assert item.link == "https://news.example.kz/a"
    assert item.summary == "Съезд 500 гостей"
    assert item.published_at == datetime(2026, 12, 23, 10, 0, tzinfo=UTC)


def test_rss_link_from_guid_relative_link_and_missing_date() -> None:
    body = rss(
        '<item><title>Первая</title><guid isPermaLink="true">https://news.example.kz/g</guid></item>'
        "<item><title>Вторая</title><link>/n/2</link><pubDate>не дата</pubDate></item>"
        '<item><title>Без ссылки</title><guid isPermaLink="false">id-3</guid></item>'
        "<item><link>https://news.example.kz/no-title</link></item>"
        "<item><title>Скрипт</title><link>javascript:alert(1)</link></item>"
    )
    items = parse_feed(body, SOURCE)

    assert [item.link for item in items] == [
        "https://news.example.kz/g",
        "https://news.example.kz/n/2",
    ]
    assert items[1].published_at is None


def test_rss1_and_atom() -> None:
    rdf = (
        b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
        b'xmlns="http://purl.org/rss/1.0/" xmlns:dc="http://purl.org/dc/elements/1.1/">'
        b"<item><title>RDF</title><link>https://news.example.kz/r</link>"
        b"<dc:date>2026-12-23T09:30:00Z</dc:date></item></rdf:RDF>"
    )
    atom = (
        '<feed xmlns="http://www.w3.org/2005/Atom"><title>Город</title>'
        '<entry><title type="html">Atom &lt;i&gt;новость&lt;/i&gt;</title>'
        '<link rel="self" href="https://news.example.kz/self"/>'
        '<link href="https://news.example.kz/atom"/>'
        "<content>" + "длинный текст " * 200 + "</content>"
        "<updated>2026-12-23T11:00:00+06:00</updated></entry></feed>"
    ).encode()
    (from_rdf,) = parse_feed(rdf, SOURCE)
    (from_atom,) = parse_feed(atom, SOURCE)

    assert from_rdf.published_at == datetime(2026, 12, 23, 9, 30, tzinfo=UTC)
    assert from_atom.title == "Atom новость"
    assert from_atom.link == "https://news.example.kz/atom"
    assert from_atom.published_at == datetime(2026, 12, 23, 5, 0, tzinfo=UTC)
    assert len(from_atom.summary) == MAX_SUMMARY_LENGTH
    assert from_atom.summary.endswith("…")


def test_windows_1251_feed() -> None:
    body = (
        '<?xml version="1.0" encoding="windows-1251"?><rss version="2.0"><channel>'
        "<item><title>Концерт на площади</title><link>https://news.example.kz/c</link></item>"
        "</channel></rss>"
    ).encode("cp1251")
    assert parse_feed(body, SOURCE)[0].title == "Концерт на площади"


def test_items_are_capped() -> None:
    rows = "".join(
        f"<item><title>N{n}</title><link>https://news.example.kz/{n}</link></item>"
        for n in range(MAX_ITEMS + 10)
    )
    assert len(parse_feed(rss(rows), SOURCE)) == MAX_ITEMS


@pytest.mark.parametrize(
    "body",
    [
        # «billion laughs»: сущности, раскрывающиеся в гигабайты.
        b'<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">'
        b'<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">]>'
        b'<rss version="2.0"><channel><item><title>&lol2;</title></item></channel></rss>',
        # XXE: внешняя сущность читает файл сервера.
        b'<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        b'<rss version="2.0"><channel><item><title>&xxe;</title></item></channel></rss>',
        # Параметрическая сущность с внешним адресом.
        b'<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY % ext SYSTEM "http://10.0.0.1/x.dtd">'
        b'%ext;]><rss version="2.0"/>',
    ],
    ids=["billion-laughs", "xxe-file", "parameter-entity"],
)
def test_dtd_subset_and_entities_refuse_the_feed(body: bytes) -> None:
    with pytest.raises(NewsFeedUnavailableError, match="DTD"):
        parse_feed(body, SOURCE)


def test_doctype_without_subset_is_allowed() -> None:
    body = rss(
        "<item><title>Старый формат</title><link>https://news.example.kz/o</link></item>",
        head='<?xml version="1.0"?><!DOCTYPE rss PUBLIC '
        '"-//Netscape Communications//DTD RSS 0.91//EN" '
        '"http://my.netscape.com/publish/formats/rss-0.91.dtd">',
    )
    assert parse_feed(body, SOURCE)[0].title == "Старый формат"


@pytest.mark.parametrize(
    "body",
    [b"", b"<html><body>not a feed</body></html>", b"<rss><channel>", b"\xff\xfe junk"],
)
def test_not_a_feed_is_refused(body: bytes) -> None:
    with pytest.raises(NewsFeedUnavailableError):
        parse_feed(body, SOURCE)


def test_parse_xml_keeps_namespaces() -> None:
    root = parse_xml(b'<a xmlns="urn:x" xmlns:b="urn:y" b:k="v"><b:c/></a>')
    assert root.tag == "{urn:x}a"
    assert root.get("{urn:y}k") == "v"
    assert root.find("{urn:y}c") is not None


def test_plain_text_collapses_spaces_and_cuts() -> None:
    assert plain_text("  a<br>b\n\n c &nbsp;&mdash; d ", 100) == "a b c — d"
    assert plain_text("абвгдежз", 5) == "абвг…"


@pytest.mark.parametrize(
    "date",
    [
        "<pubDate>Fri, 31 Dec 9999 23:59:59 -0500</pubDate>",
        '<dc:date xmlns:dc="http://purl.org/dc/elements/1.1/">0001-01-01T00:00:00+05:00</dc:date>',
        '<dc:date xmlns:dc="http://purl.org/dc/elements/1.1/">9999-12-31T23:59:59-05:00</dc:date>',
    ],
)
def test_impossible_date_is_news_without_a_date(date: str) -> None:
    body = rss(f"<item><title>Т</title><link>https://news.example.kz/d</link>{date}</item>")
    assert [item.published_at for item in parse_feed(body, SOURCE)] == [None]


def test_broken_link_skips_only_its_item() -> None:
    body = rss(
        "<item><title>Кривая</title><link>http://[bad/</link></item>"
        "<item><title>Целая</title><link>https://news.example.kz/ok</link></item>"
    )
    with capture_logs() as logs:
        assert [item.title for item in parse_feed(body, SOURCE)] == ["Целая"]
    (log,) = logs
    assert (log["event"], log["host"], log["skipped"]) == (
        "news_items_skipped",
        "news.example.kz",
        1,
    )


def test_unknown_encoding_is_refused() -> None:
    body = rss("", head='<?xml version="1.0" encoding="no-such-encoding"?>')
    with pytest.raises(NewsFeedUnavailableError, match="well-formed"):
        parse_feed(body, SOURCE)


def test_blank_line_before_the_declaration_is_forgiven() -> None:
    body = rss("<item><title>Т</title><link>https://news.example.kz/b</link></item>")
    assert len(parse_feed(b"\r\n\n" + body, SOURCE)) == 1
