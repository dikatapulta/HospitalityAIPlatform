"""Хронология инцидента по correlation id и черновик отчёта (spec 0097, issue #1190).

Главное, что держат тесты: в черновик идут только поля белого списка — текст гостя, имя,
трасса и `user_id` не проходят, даже когда лежат в записи или в поле из списка; статьи
каталога — из настоящего `errors.md`; время по поясу отеля — из его конфига в базе.
"""

from __future__ import annotations

import gzip
import io
import json
import logging
import re
import uuid
from collections.abc import Collection, Iterator
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from hospitality.platform.models import Tenant
from hospitality.platform.seed import DEMO_TENANT_SLUG, seed_demo_tenant
from hospitality.shared.db import platform_session_scope
from hospitality.tools.incident import Hotel, HotelLookup, load_hotels, lookup_hotels, main
from hospitality.tools.incident import render_report as render
from hospitality.tools.incident_logs import (
    EVENT_CODES,
    ParsedLog,
    load_catalog,
    mask_path,
    parse_catalog,
    read_entries,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CID = "3f2a9c1e-5d6b-4c7a-8e9f-0a1b2c3d4e5f"
TENANT = uuid.UUID("11111111-1111-4111-8111-111111111111")
ALMATY = ZoneInfo("Asia/Almaty")
GUEST_TEXT = "Иванов из 305 просит врача"
USER_ID = "99999999-9999-4999-8999-999999999999"


def _line(prefix: str = "app-1  | ", **fields: Any) -> str:
    record: dict[str, Any] = {
        "timestamp": "2026-12-16T07:00:01.000000Z",
        "level": "info",
        "event": "something_happened",
        "correlation_id": CID,
        "tenant_id": None,
        "trace_id": None,
        "module": "hospitality.x",
        **fields,
    }
    return prefix + json.dumps(record, ensure_ascii=False) + "\n"


def _incident_lines() -> list[str]:
    """Типичный 500: воркер, ошибка, дубль uvicorn и итог запроса — не по порядку."""
    return [
        _line(
            event="http_request",
            timestamp="2026-12-16T07:00:03.500000Z",
            method="POST",
            path="/g/demo-hotel/305/messages",
            status_code=500,
            duration_ms=12.3,
        ),
        _line(
            "worker-1  | 2026-12-16T07:00:01.000000000Z ",
            event="event_delivery_failed",
            level="warning",
            tenant_id=str(TENANT),
            error_code="ERR-EVENTS-001",
            event_name="conversation.escalated",
            attempts=2,
        ),
        _line(
            event="unhandled_error",
            level="error",
            timestamp="2026-12-16T07:00:03.400000Z",
            tenant_id=str(TENANT),
            error_type="RuntimeError",
            exception=f"Traceback ...\nValueError: {GUEST_TEXT}",
        ),
    ]


def _report(
    lines: list[str],
    lookup: HotelLookup | None = None,
    catalog: dict[str, str] | None = None,
) -> str:
    parsed = read_entries(lines, CID)
    hotels = HotelLookup(hotels={TENANT: Hotel(slug="demo-hotel", tz=ALMATY)})
    return render(CID, parsed, lookup or hotels, catalog if catalog is not None else {})


@pytest.fixture(autouse=True)
def _restore_root_handlers() -> Iterator[None]:
    """`main` переводит обработчик логов в stderr — чужим тестам он нужен прежним."""
    root = logging.getLogger()
    handlers = root.handlers[:]
    yield
    root.handlers = handlers


def test_reads_only_this_request_in_time_order_with_process_names() -> None:
    lines = [
        *_incident_lines(),
        _line(correlation_id="other", event="foreign"),
        # id упомянут в поле чужой записи — это не запись запроса.
        _line(correlation_id="other", event="alert_sent", about=CID),
        _line("hospitality-pilot-alerter-1  | ", event="alerter_saw", level="info"),
    ]

    parsed = read_entries(lines, CID)

    assert [(e.process, e.event) for e in parsed.entries] == [
        ("worker", "event_delivery_failed"),
        ("alerter", "alerter_saw"),
        ("app", "unhandled_error"),
        ("app", "http_request"),
    ]
    assert parsed.unreadable == 0


def test_duplicates_count_once_and_garbage_is_counted_not_parsed() -> None:
    record = _line(event="once")
    lines = [
        record,
        record,
        _line(prefix="", event="no_prefix"),
        f"app-1  | {CID} — не JSON\n",
        f"app-1  | {{битый json {CID}\n",
        "app-1  | " + json.dumps({"event": "no_time", "correlation_id": CID}) + "\n",
    ]

    parsed = read_entries(lines, CID)

    assert [(e.process, e.event) for e in parsed.entries] == [("app", "once"), (None, "no_prefix")]
    assert parsed.unreadable == 3


def test_whitelist_lets_no_guest_text_name_trace_or_person_id_through() -> None:
    lines = [
        *_incident_lines(),
        _line(
            event="guest_turn_failed",
            level="error",
            text=GUEST_TEXT,
            guest_name="Иванов",
            user_id=USER_ID,
            # Поле из белого списка со свободным текстом — второй замок его не пропускает.
            reason=GUEST_TEXT,
            error_type="Value Error with spaces",
        ),
        _line(event="Exception in ASGI application", level="error", module="uvicorn.error"),
    ]

    report = _report(lines)

    for leaked in ("Иванов", "врача", "305", USER_ID, "Traceback", "spaces"):
        assert leaked not in report
    assert "path=/g/demo-hotel/*/messages" in report
    assert "`(сообщение библиотеки uvicorn.error)`" in report


@pytest.mark.parametrize(
    ("path", "masked"),
    [
        ("/g/demo-hotel/305/messages", "/g/demo-hotel/*/messages"),
        (f"/staff/requests/{USER_ID}/take", "/staff/requests/*/take"),
        ("/w/demo-hotel/b/***", "/w/demo-hotel/b/***"),
        ("/health/ready", "/health/ready"),
    ],
)
def test_mask_path_hides_segments_with_digits(path: str, masked: str) -> None:
    assert mask_path(path) == masked


def test_codes_come_from_code_fields_and_from_events_the_catalog_names() -> None:
    lines = [
        _line(event="app_error", code="ERR-AUTH-001"),
        _line(event="step_failed", error_code="ERR-EVENTS-005"),
        _line(event="country", code="KZ"),
        _line(event="unhandled_error"),
        _line(event="request_validation_failed", code="ERR-PLATFORM-002"),
    ]

    codes = [entry.codes for entry in read_entries(lines, CID).entries]

    assert codes == [
        ("ERR-AUTH-001",),
        ("ERR-EVENTS-005",),
        (),
        ("ERR-PLATFORM-001",),
        ("ERR-PLATFORM-002",),
    ]


def test_event_codes_match_what_their_catalog_articles_say() -> None:
    catalog = load_catalog()
    assert catalog is not None
    for event, code in EVENT_CODES.items():
        assert f"`{event}`" in catalog[code], f"статья {code} не называет событие {event}"


def test_catalog_is_read_from_errors_md_whole_article_per_code() -> None:
    text = (REPO_ROOT / "docs" / "runbooks" / "errors.md").read_text(encoding="utf-8")
    catalog = load_catalog()

    assert catalog is not None
    headings = re.findall(r"^## (ERR-[A-Z0-9]+-\d{3}) — ", text, flags=re.MULTILINE)
    assert sorted(catalog) == sorted(set(headings))
    article = catalog["ERR-PLATFORM-001"]
    assert article.startswith("## ERR-PLATFORM-001 — необработанная внутренняя ошибка")
    assert "**Что проверить:**" in article
    assert article in text
    assert "## ERR-PLATFORM-002" not in article


def test_parse_catalog_stops_at_next_heading_and_rule() -> None:
    text = "\n".join(
        [
            "# Каталог",
            "## ERR-A-001 — первое",
            "- что значит",
            "## Не код — пропускается",
            "текст",
            "## ERR-B-002 — второе",
            "- вторая",
            "---",
            "хвост",
        ]
    )

    assert parse_catalog(text) == {
        "ERR-A-001": "## ERR-A-001 — первое\n- что значит",
        "ERR-B-002": "## ERR-B-002 — второе\n- вторая",
    }


def test_report_has_local_time_summary_and_catalog_articles() -> None:
    catalog = load_catalog()
    assert catalog is not None

    report = _report(_incident_lines(), catalog=catalog)

    assert "- **Отель:** `demo-hotel`, пояс Asia/Almaty" in report
    assert "16.12.2026 07:00:01 – 16.12.2026 07:00:03 UTC" in report
    assert "по отелю — 16.12.2026 12:00:01 – 16.12.2026 12:00:03" in report
    assert "`POST /g/demo-hotel/*/messages` → 500" in report
    assert "первая ошибка — `unhandled_error` (ERR-PLATFORM-001), app" in report
    # Запись до контекста отеля (http_request без tenant_id) — по поясу отеля запроса.
    assert "| 16.12 07:00:03.500 | 16.12 12:00:03 | app | info | `http_request` |" in report
    assert "### ERR-PLATFORM-001 — необработанная внутренняя ошибка" in report
    assert "### ERR-EVENTS-001 — " in report
    assert "Записи `http_request` нет" not in report


def test_report_names_what_the_logs_lack() -> None:
    lines = [
        _line(prefix="", event="lonely", level="warning"),
        f"app-1  | {CID} — не JSON\n",
    ]

    report = render(CID, read_entries(lines, CID), HotelLookup(hotels={}), None)

    assert "ошибок уровня error нет; первое предупреждение — `lonely`" in report
    assert "Ни в одной записи нет `tenant_id`" in report
    assert "Записи `http_request` нет" in report
    assert "Кодов каталога в записях нет" in report
    assert "Каталог `docs/runbooks/errors.md` не найден" in report
    assert "У записей без имени процесса (1)" in report
    assert "не разобранных как запись журнала, — 1" in report
    assert "Поля вне белого списка" in report


def test_report_says_when_hotel_or_its_zone_is_unknown() -> None:
    other = uuid.UUID("22222222-2222-4222-8222-222222222222")
    lines = [
        _line(event="a", tenant_id=str(TENANT), code="ERR-ZZZ-999"),
        _line(event="b", tenant_id=str(other)),
    ]
    no_zone = HotelLookup(hotels={TENANT: Hotel(slug="demo-hotel", tz=None)})

    report = _report(lines, lookup=no_zone, catalog={})
    failed = _report(lines, lookup=HotelLookup(hotels={}, failure="OperationalError"))

    assert "Конфиг отеля `demo-hotel` не прочитан" in report
    assert f"Отеля `{other}` нет в базе этого контура" in report
    assert "Статьи для ERR-ZZZ-999 в errors.md нет." in report
    assert "ни ошибок, ни предупреждений в записях нет" in report
    assert "База отелей не ответила (OperationalError)" in failed
    assert "`11111111`, `22222222`" in failed


@pytest.mark.usefixtures("canonical_database")
async def test_load_hotels_reads_slug_and_zone_from_tenant_config() -> None:
    demo = await seed_demo_tenant()
    async with platform_session_scope() as session:
        bare = Tenant(slug="no-config-hotel", name="Без конфига")
        session.add(bare)
        await session.flush()
        bare_id = bare.id
    missing = uuid.uuid4()

    hotels = await load_hotels({demo, bare_id, missing})

    assert hotels == {
        demo: Hotel(slug=DEMO_TENANT_SLUG, tz=ZoneInfo("Asia/Almaty")),
        bare_id: Hotel(slug="no-config-hotel", tz=None),
    }


def test_lookup_survives_a_silent_database(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Collection[uuid.UUID]] = []

    async def refuse(tenant_ids: Collection[uuid.UUID]) -> dict[uuid.UUID, Hotel]:
        calls.append(tenant_ids)
        raise ConnectionRefusedError

    monkeypatch.setattr("hospitality.tools.incident.load_hotels", refuse)

    assert lookup_hotels(set()) == HotelLookup(hotels={})
    assert calls == []
    assert lookup_hotels({TENANT}) == HotelLookup(hotels={}, failure="ConnectionRefusedError")


@pytest.fixture
def known_hotel(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake(tenant_ids: Collection[uuid.UUID]) -> dict[uuid.UUID, Hotel]:
        return {TENANT: Hotel(slug="demo-hotel", tz=ALMATY)}

    monkeypatch.setattr("hospitality.tools.incident.load_hotels", fake)


@pytest.mark.usefixtures("known_hotel")
def test_main_prints_the_draft_from_plain_and_gz_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first, *rest = _incident_lines()
    plain = tmp_path / "app.log"
    plain.write_text(first, encoding="utf-8")
    archive = tmp_path / "containers-20261216T000000Z.log.gz"
    with gzip.open(archive, "wt", encoding="utf-8") as stream:
        stream.writelines(rest)

    assert main([CID, str(plain), str(archive)]) == 0

    out, err = capsys.readouterr()
    assert out.startswith("# Черновик отчёта об инциденте")
    assert "- **Записей:** 3: error — 1, info — 1, warning — 1" in out
    assert not any(
        line.startswith("{") for line in out.splitlines()
    )  # логи команды — не в черновик
    assert '"event": "incident_report_built"' in err


@pytest.mark.usefixtures("known_hotel")
def test_main_reads_logs_from_stdin(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data = "".join(_incident_lines()).encode()
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(data)))

    assert main([CID]) == 0
    assert "`unhandled_error`" in capsys.readouterr().out


class _Terminal(io.TextIOWrapper):
    def isatty(self) -> bool:
        return True


def test_main_without_logs_on_a_terminal_asks_for_them(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", _Terminal(io.BytesIO(b"")))

    assert main([CID]) == 2
    assert "Логи не переданы" in capsys.readouterr().err


def test_main_without_records_or_with_unreadable_file_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty = tmp_path / "app.log"
    empty.write_text(_line(correlation_id="other"), encoding="utf-8")

    assert main([CID, str(empty)]) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert f"Записей с correlation id {CID} нет" in err
    assert "logs/containers-*.log.gz" in err

    assert main([CID, str(tmp_path / "missing.log")]) == 1
    assert "Логи не прочитаны" in capsys.readouterr().err


def test_image_carries_the_error_catalog() -> None:
    """Команда идёт в контейнере на сервере: без файла в образе статей там не будет."""
    dockerfile = (REPO_ROOT / "ops" / "Dockerfile").read_text(encoding="utf-8")
    ignore = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()

    assert "COPY docs/runbooks/errors.md ./docs/runbooks/errors.md" in dockerfile
    # Возврат файла обязан стоять после правил, которые его отсекают: последнее совпадение решает.
    assert ignore.index("!docs/runbooks/errors.md") > max(
        ignore.index("docs"), ignore.index("*.md")
    )


def test_parsed_log_of_nothing_is_empty() -> None:
    assert read_entries([], CID) == ParsedLog(entries=(), unreadable=0)
