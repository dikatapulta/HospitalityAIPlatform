"""Ответ окна подтверждения действия под именем (spec 0077 §4) — одно тело на действия
записок, «Получил(а)» требования и скачивание архива (`memo_confirm.js`).
"""

from __future__ import annotations

from typing import Self

from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from hospitality.modules.memos import api as memos_api
from hospitality.shared.clientip import client_ip
from hospitality.staff_portal import browser

# Пароль кабинета — тот же предел, что у формы входа и «Моей подписи».
_PASSWORD_MAX_LENGTH = 256
# Ответ браузера на `navigator.credentials.get` — сотни байт (как в `staff_confirm`).
_CREDENTIAL_MAX_LENGTH = 16_384


class ConfirmAnswer(BaseModel):
    """Ключ устройства (`credential`) или пароль — одно из двух."""

    model_config = ConfigDict(extra="forbid")

    challenge_id: str = Field(min_length=1, max_length=128)
    credential: str | None = Field(default=None, min_length=1, max_length=_CREDENTIAL_MAX_LENGTH)
    password: str | None = Field(default=None, min_length=1, max_length=_PASSWORD_MAX_LENGTH)

    @model_validator(mode="after")
    def _one_answer(self) -> Self:
        if (self.credential is None) == (self.password is None):
            raise ValueError("send either credential or password")
        return self


def module_answer(
    request: Request, body: ConfirmAnswer
) -> memos_api.PasskeyAnswer | memos_api.PasswordAnswer:
    if body.credential is not None:
        return memos_api.PasskeyAnswer(
            challenge_id=body.challenge_id, credential_json=body.credential
        )
    assert body.password is not None  # валидатор: ровно одно из двух
    return memos_api.PasswordAnswer(
        challenge_id=body.challenge_id,
        password=body.password,
        client_ip=client_ip(request),
        device_token=request.cookies.get(browser.STAFF_DEVICE_COOKIE),
    )
