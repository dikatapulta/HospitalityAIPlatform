"""Коды каталога ошибок модуля shift_handover (docs/runbooks/errors.md, R-8; spec 0103 §9)."""

from __future__ import annotations

from typing import Final

from hospitality.shared.errors import AppError

ERR_HANDOVER_NOT_FOUND: Final = "ERR-HANDOVER-001"
ERR_HANDOVER_WRONG_STATE: Final = "ERR-HANDOVER-002"
ERR_HANDOVER_UNKNOWN_FIELD: Final = "ERR-HANDOVER-003"
ERR_HANDOVER_BAD_VALUE: Final = "ERR-HANDOVER-004"
ERR_HANDOVER_SENIOR_ONLY: Final = "ERR-HANDOVER-005"
ERR_HANDOVER_PMS_UNAVAILABLE: Final = "ERR-HANDOVER-006"


def not_found() -> AppError:
    """Раздел выключен, передачи нет в этом отеле или раздел не для этого сотрудника (404)."""
    return AppError(code=ERR_HANDOVER_NOT_FOUND, message="Handover not found", status_code=404)


def wrong_state() -> AppError:
    """Действие не по состоянию передачи: повтор из второй вкладки или страница устарела (409)."""
    return AppError(
        code=ERR_HANDOVER_WRONG_STATE,
        message="Handover has changed, reload the page",
        status_code=409,
    )


def unknown_field(name: str) -> AppError:
    """Поля нет на бланке отеля: банк или номинал вне конфига, опечатка в имени (422)."""
    return AppError(
        code=ERR_HANDOVER_UNKNOWN_FIELD,
        message="Field is not on the hotel blank",
        status_code=422,
        details=[{"field": name}],
    )


def bad_value(problem: str) -> AppError:
    """Значение не принято; `problem` — класс причины (422): `amount`, `quantity`, `text`,
    `note_required`, `reason_required`, `shift`; у хвоста — ещё `rooms`, `text_required`,
    `currency`, `tail_kind`, `confirmation`, `outcome`; подписи смены (#1564) — `signer` (не из
    списка состава), `signer_twice` (человек уже в составе), `roster` (нет сдающего или
    принимающего), `remark` (замечание — только у принимающего)."""
    return AppError(
        code=ERR_HANDOVER_BAD_VALUE,
        message=f"Handover value rejected: {problem}",
        status_code=422,
        details=[{"problem": problem}],
    )


def senior_only() -> AppError:
    """Действие старшего ресепшена или менеджера (403)."""
    return AppError(
        code=ERR_HANDOVER_SENIOR_ONLY,
        message="Senior reception or manager only",
        status_code=403,
    )


def pms_unavailable(problem: str) -> AppError:
    """«Подтянуть из Opera» не из чего (409); `problem`: `not_configured` — у отеля нет
    соответствия кодов оплаты банкам, `no_report` — отчёта оплат ещё не было."""
    return AppError(
        code=ERR_HANDOVER_PMS_UNAVAILABLE,
        message=f"Opera payments unavailable: {problem}",
        status_code=409,
        details=[{"problem": problem}],
    )
