"""JSON-действия вкладок месяца «Табеля» (spec 0096 §6; #1477): «Исправить день», «Закрыть
месяц» с подтверждением, «Открыть месяц заново»; зовёт `static/timesheet_month.js`.

Канон — `timesheet_api.py`: право — `timesheet.keeper_action` (CSRF-щит, отметка «ведёт
табель»; смотрящему — 403, без отметки — 404). Закрытие — окно подтверждения действия под
именем, тот же путь, что у архива записок (`memos_archive_api.py`, `static/memo_confirm.js`):
`begin` отдаёт вызов, `complete` принимает ключ устройства или пароль. Месяц — в пути, «ГГГГ-ММ».
Проверки модуля: день закрытого месяца — 409 ERR-TIMESHEET-002, исправление не подходит —
422 ERR-TIMESHEET-003, есть дни, ждущие решения, — 409 ERR-TIMESHEET-004. В логах — id.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Path, Request
from pydantic import BaseModel, ConfigDict

from hospitality.modules.timesheet import api as timesheet_api
from hospitality.shared.clientip import client_ip
from hospitality.staff_portal import browser, timesheet
from hospitality.staff_portal.memos_confirm_body import ConfirmAnswer

router = APIRouter(prefix="/{tenant_slug}/api/timesheet", tags=["staff-portal"])

_Month = Annotated[str, Path(pattern=r"^20\d{2}-(0[1-9]|1[0-2])$")]


class CloseIntent(BaseModel):
    """«Закрыть месяц» — единственное действие под именем у месяца."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal["close"] = "close"


class BeginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: CloseIntent


class CompleteBody(ConfirmAnswer):
    intent: CloseIntent


def _first_day(month: str) -> date:
    return date.fromisoformat(f"{month}-01")


def _answer(
    request: Request, body: ConfirmAnswer
) -> timesheet_api.PasskeyAnswer | timesheet_api.PasswordAnswer:
    if body.credential is not None:
        return timesheet_api.PasskeyAnswer(
            challenge_id=body.challenge_id, credential_json=body.credential
        )
    assert body.password is not None  # валидатор: ровно одно из двух
    return timesheet_api.PasswordAnswer(
        challenge_id=body.challenge_id,
        password=body.password,
        client_ip=client_ip(request),
        device_token=request.cookies.get(browser.STAFF_DEVICE_COOKIE),
    )


@router.post("/corrections", summary="Табель: исправить день (spec 0096 §6)")
async def correct_timesheet_day(
    request: Request, body: timesheet_api.CorrectionCreate
) -> dict[str, str]:
    staff, _ = await timesheet.keeper_action(request)
    saved = await timesheet_api.correct_day(body, actor_user_id=staff.user_id)
    return {"id": str(saved.id)}


@router.post("/months/{month}/begin", summary="Табель: закрыть месяц — окно подтверждения")
async def begin_close_month(
    request: Request, month: _Month, body: BeginBody
) -> dict[str, str | None]:
    del body  # действие одно — «Закрыть месяц»
    staff, _ = await timesheet.keeper_action(request)
    started = await timesheet_api.begin_close(staff, _first_day(month))
    return {"challenge_id": started.challenge_id, "options": started.options_json}


@router.post("/months/{month}/complete", summary="Табель: закрыть месяц — ключ или пароль")
async def complete_close_month(
    request: Request, month: _Month, body: CompleteBody
) -> dict[str, str]:
    staff, _ = await timesheet.keeper_action(request)
    await timesheet_api.complete_close(staff, _first_day(month), _answer(request, body))
    return {"status": "closed"}


@router.post("/months/{month}/reopen", summary="Табель: открыть месяц заново с причиной")
async def reopen_timesheet_month(
    request: Request, month: _Month, body: timesheet_api.ReopenRequest
) -> dict[str, str]:
    staff, _ = await timesheet.keeper_action(request)
    await timesheet_api.reopen_month(_first_day(month), body.reason, actor_user_id=staff.user_id)
    return {"status": "open"}
