"""Файл архива месяца или выгрузки за период — `zip` для хранителя (spec 0088 §4, §3.1).

`записки/<номер>.html` — лист печати (`_memo_paper.html`) со стилями, подписями и
логотипом внутри: открывается любым браузером без кабинета, скриптов и внешних адресов
нет. `вложения/<номер>/<место> <имя>` — файлы вложений как хранятся (spec 0077 §5.2), там же
`редакция <k>/` — лист прежней редакции с подписями и файлы, убранные доработкой (spec 0095 §5.2).
`реестр.csv` и `реестр.html`, `не-завершены.csv`, `контрольные-суммы.txt`;
доказательства подписей и проверка без программы — `memos_archive_evidence.py` (§4.1).

Собирается в памяти: временный файл оставил бы открытый текст записок на диске сервера
(§5). Рендер листов и сжатие — в потоке, чтобы сотня листов не держала цикл событий;
вложения читаются из хранилища по одному между шагами потока — в памяти `zip` и один
файл. Имена людей — нынешние из «Сотрудников», как на странице печати.
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import uuid
import zipfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from typing import Any, Final
from urllib.parse import quote

from hospitality.modules.memos import api as memos_api
from hospitality.platform.config import TenantConfig
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.db import utc_now
from hospitality.staff_portal import (
    memos_acks,
    memos_archive_verify,
    memos_card,
    memos_deposit,
    memos_execution,
    memos_logo,
    memos_print,
    memos_selection,
)
from hospitality.staff_portal import memos_archive_evidence as evidence
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.checkin import format_local
from hospitality.staff_portal.memos_people import (
    Person,
    directory,
    participant_name,
    person_name,
    row_name,
)
from hospitality.staff_portal.rendering import STATIC_ASSETS, render_page
from hospitality.staff_portal.team import SUPERADMIN_LABEL

REGISTER_CSV: Final = "реестр.csv"
REGISTER_HTML: Final = "реестр.html"
UNFINISHED_CSV: Final = "не-завершены.csv"
# Имена, по которым файлы архива находит проверка без программы.
CHECKSUMS: Final = memos_archive_verify.CHECKSUMS
MEMOS_DIR: Final = memos_archive_verify.SHEETS_DIR

# С этих знаков Excel начинает формулу: заголовок сотрудника исполнился бы у бухгалтера.
_FORMULA_STARTS: Final = ("=", "+", "-", "@", "\t", "\r")


@dataclass(frozen=True)
class _Sources:
    """Всё, что нужно сборке, прочитано до потока: в нём нет ни базы, ни сети."""

    hotel: str
    keeper: str
    people: dict[uuid.UUID, Person]
    logo: dict[str, str] | None
    templates: dict[str, str]
    zone: tzinfo
    built_at: datetime
    # Заголовок реестра, хвост листа и строка отбора: у месяца и у выгрузки (§3.1) свои.
    title: str
    tail: str
    filters: str | None


async def build(
    staff: StaffContext,
    config: TenantConfig,
    archive: memos_api.MonthArchive,
    read: memos_api.AttachmentReader,
) -> bytes:
    """Сборщик `memos_api.complete_archive` и `complete_selection`: байты `zip`."""
    people = await directory(staff)
    if archive.selection is None:
        month = texts.month_text(archive.month)
        title = texts.ARCHIVE_REGISTER.format(month=month)
        tail = texts.ARCHIVE_TAIL.format(month=month)
        filters = None
    else:
        period = memos_selection.period_text(archive.selection)
        title = memos_selection.REGISTER.format(period=period)
        tail = memos_selection.TAIL.format(period=period)
        services = await memos_selection.service_names()
        filters = memos_selection.filters_text(archive.selection, services, config)
    sources = _Sources(
        hotel=staff.tenant_name,
        # Суперадмина в списке сотрудников нет: «Собран …, скачал(а) Суперадмин» (#1358).
        keeper=SUPERADMIN_LABEL if staff.is_platform_admin else person_name(people, staff.user_id),
        people=people,
        logo=await memos_logo.embedded_logo(config),
        templates=memos_deposit.template_names(config),
        zone=config.tzinfo,
        built_at=utc_now(),
        title=title,
        tail=tail,
        filters=filters,
    )
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as package:
        writer = _Writer(package, sources.built_at.astimezone(sources.zone).timetuple()[:6])
        await asyncio.to_thread(_pages, writer, archive, sources)
        for memo in archive.memos:
            for attachment_id, path in evidence.attachment_paths(memo).items():
                data = await read(attachment_id)
                await asyncio.to_thread(writer.add, path, data)
        writer.add(CHECKSUMS, ("\n".join(writer.sums) + "\n").encode())
    return out.getvalue()


def file_name(number: str, suffix: str = "html") -> str:
    """«СЗ-2026/14» → «СЗ-2026-14.html»: имя не уводит из папки архива."""
    return f"{evidence.file_stem(number)}.{suffix}"


def csv_bytes(columns: Sequence[str], rows: Iterable[Sequence[str]]) -> bytes:
    """CSV, который Excel открывает двойным щелчком: BOM, `;`, формул нет (§4)."""
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";", quoting=csv.QUOTE_ALL, lineterminator="\r\n")
    writer.writerow(columns)
    for row in rows:
        writer.writerow([f"'{cell}" if cell.startswith(_FORMULA_STARTS) else cell for cell in row])
    return out.getvalue().encode("utf-8-sig")


@dataclass
class _Writer:
    """Файлы `zip` с одной датой и их суммы для `контрольные-суммы.txt`."""

    package: zipfile.ZipFile
    stamp: tuple[int, int, int, int, int, int]
    sums: list[str] = field(default_factory=list)

    def add(self, name: str, content: bytes) -> None:
        entry = zipfile.ZipInfo(name, date_time=self.stamp)
        entry.compress_type = zipfile.ZIP_DEFLATED
        entry.external_attr = 0o644 << 16
        self.package.writestr(entry, content)
        self.sums.append(f"{hashlib.sha256(content).hexdigest()}  {name}")


def _pages(writer: _Writer, archive: memos_api.MonthArchive, sources: _Sources) -> None:
    """Листы, доказательства, реестры и проверка — всё, кроме файлов вложений и сумм."""
    title = sources.title
    css = str(STATIC_ASSETS["memo_print.css"].content)
    add = writer.add
    register = [_register_row(memo, sources) for memo in archive.memos]
    unfinished = [_unfinished_row(row, sources.zone) for row in archive.unfinished]
    for memo in archive.memos:
        common: dict[str, Any] = {
            "tenant_name": sources.hotel,
            "logo": sources.logo,
            "tail": sources.tail,
            "printed_at": sources.built_at,
        }
        sheet = memos_print.sheet_context(
            memo, sources.people, sources.zone, attach_editions=True, **common
        )
        page = render_page("memo_archive_sheet.html", css=css, **sheet)
        add(f"{MEMOS_DIR}/{file_name(_number(memo))}", page.encode())
        for revision in memo.revisions[:-1]:  # прежняя редакция — приложением (spec 0095 §5.2)
            sheet = memos_print.edition_context(
                memo, revision.number, sources.people, sources.zone, **common
            )
            page = render_page("memo_archive_sheet.html", css=css, **sheet)
            add(evidence.edition_sheet_path(memo, revision.number), page.encode())
        proofs = f"{evidence.EVIDENCE_DIR}/{file_name(_number(memo), 'json')}"
        add(proofs, evidence.evidence_json(memo, sources.people))
    add(REGISTER_CSV, csv_bytes(texts.ARCHIVE_COLUMNS, register))
    add(
        REGISTER_HTML,
        render_page(
            "memo_archive_register.html",
            hotel=sources.hotel,
            title=title,
            filters=sources.filters,
            built=texts.ARCHIVE_BUILT.format(
                when=format_local(sources.built_at, sources.zone),
                name=sources.keeper,
                count=len(archive.memos),
                format=evidence.ARCHIVE_FORMAT,
            ),
            note=texts.ARCHIVE_REGISTER_NOTE,
            verify_note=texts.ARCHIVE_VERIFY_NOTE,
            verify_link=texts.ARCHIVE_VERIFY_LINK,
            verify_href=quote(evidence.VERIFY_GUIDE),
            columns=texts.ARCHIVE_COLUMNS,
            rows=[(quote(f"{MEMOS_DIR}/{file_name(row[0])}"), row) for row in register],
            unfinished_title=texts.ARCHIVE_UNFINISHED,
            unfinished_empty=texts.ARCHIVE_UNFINISHED_EMPTY,
            unfinished_columns=texts.ARCHIVE_UNFINISHED_COLUMNS,
            unfinished=unfinished,
        ).encode(),
    )
    add(UNFINISHED_CSV, csv_bytes(texts.ARCHIVE_UNFINISHED_COLUMNS, unfinished))
    add(evidence.VERIFY_GUIDE, evidence.guide_page(hotel=sources.hotel, title=title))
    add(evidence.VERIFY_SCRIPT, evidence.verify_script())


def _number(memo: memos_api.MemoCard) -> str:
    # Завершённая записка отправлена, а номер выдаёт отправка (spec 0077 §3.2).
    return memo.number or str(memo.id)


def _register_row(memo: memos_api.ArchivedMemo, sources: _Sources) -> tuple[str, ...]:
    """Строка реестра в порядке `texts.ARCHIVE_COLUMNS`."""
    if memo.template_key is None:
        template = texts.FREE_FORM
    else:
        template = sources.templates.get(memo.template_key, texts.ARCHIVE_TEMPLATE_GONE)
    signers = []
    for row in memo.signatures:
        if row.role is memos_api.SignatureRole.SIGNER:
            # Этап, имя и ответ: «закрыта раньше» — у тех, до кого записка не дошла (#1278).
            parts = (
                memos_deposit.stage_title(memo, row.stage) if row.stage is not None else "",
                row_name(sources.people, row),
                memos_card.response_text(memo, row),
            )
            signers.append(" — ".join(part for part in parts if part))
    return (
        _number(memo),
        format_local(memo.sent_at, sources.zone) if memo.sent_at else "",
        format_local(memo.completed_at, sources.zone),
        template,
        memo.title,
        participant_name(sources.people, memo.signatures, memo.author_id),
        memos_card.to_whom(memo, sources.people),
        "; ".join(signers),
        memos_deposit.status_text(memo),
        memos_acks.register_cell(memo),
        memos_execution.register_cell(memo),
        str(len(memo.attachments)),
        "" if memo.content_intact else texts.ARCHIVE_CHANGED,
        evidence.confirmations_cell(memo),
    )


def _unfinished_row(row: memos_api.UnfinishedMemo, zone: tzinfo) -> tuple[str, ...]:
    status = texts.status_text(memos_api.MemoKind.MEMO, row.status)
    return (row.number, format_local(row.sent_at, zone), status)
