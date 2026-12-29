"""JSON-действия «Сотрудников» (spec 0033 §7, PR F): пригласить, новая ссылка
и отзыв приглашения, сменить уровень и службы, отметки согласия на ИИ-разделы
(spec 0082), должность для печати записок (spec 0077 §5.1), отключить, ссылка нового пароля
сотруднику и старшему (#944) — только менеджер; суперадмину — ещё ссылка нового
пароля менеджеру и хранителю архива, стирание учётки (spec 0044) и сам хранитель архива
записок (spec 0088). Зовёт `static/team.js`; «Пригласить списком» — `team_invites_api.py`.

Новый менеджер — только с паролем того, кто действует (#970, слово основателя 14.11):
приглашение уровня «Менеджер», «Новая ссылка» у такого приглашения и смена уровня на
него зовут `staff_manager_grants.require_grant_password` до выпуска. Тот же пароль —
перед ссылкой нового пароля, отключением и снятием с «Менеджера» (sec#30) и перед
рычагами маршрута записок (sec#44): имя, должность, этап подписи, «Сбросить подпись»,
приглашение с местом в записках и «Новая ссылка» у него. Из незапертой сессии менеджера
их не сделать. Остальные действия страницы пароля не спрашивают, но пишут строку журнала
изменений (sec#44): уровень и службы, согласия на ИИ, приглашение и «Новая ссылка» без
места в записках, отзыв приглашения.

Канон — `queue_api.py`: CSRF-щит `require_json_same_origin` и `require_role` напрямую.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Final

from fastapi import APIRouter, BackgroundTasks, Body, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from hospitality.modules.memos import api as memos_api
from hospitality.platform import (
    staff_auth,
    staff_display_names,
    staff_invite_reissue,
    staff_invites,
    staff_job_titles,
    staff_manager_grants,
    staff_memo_archive,
    staff_memo_stages,
    staff_superadmin,
    staff_team,
)
from hospitality.platform.models import (
    MAX_DISPLAY_NAME_CHARS,
    MAX_JOB_TITLE_CHARS,
    MAX_MEMO_STAGE,
    AiRecipient,
    StaffRole,
)
from hospitality.shared.clientip import client_ip
from hospitality.shared.config import get_settings
from hospitality.staff_portal import ai_consent, changes, memos, memos_push, queue, team
from hospitality.staff_portal.browser import STAFF_DEVICE_COOKIE, require_json_same_origin

router = APIRouter(prefix="/{tenant_slug}/api", tags=["staff-portal"])

# Состав команды — только менеджер (мини-матрица §3.2, развилка Ф-3 spec 0033).
_manager_role: Final = staff_auth.require_role(StaffRole.MANAGER)


def _one_line(value: str) -> str:
    """Должность — одной строкой: на листе записки она стоит перед именем."""
    return " ".join(value.split())


class InviteBody(BaseModel):
    """«Пригласить»: имя (его увидит сам сотрудник), логин, уровень и службы; при
    записках — должность и этап подписи (#1328), те же поля, что у строки сотрудника.

    Формат и свободу логина проверяет `staff_invites.create_invite`
    (ERR-AUTH-012, spec 0037 §4), службы — `team.normalized_service_keys`
    (ERR-AUTH-015, spec 0045 §6); здесь только потолки размера тела."""

    invited_name: str = Field(min_length=1, max_length=255)
    login: str = Field(max_length=64)
    role_key: StaffRole
    service_keys: list[str] = Field(default_factory=list, max_length=50)
    job_title: str = Field(default="", max_length=MAX_JOB_TITLE_CHARS)
    memo_stage: int | None = Field(default=None, ge=1, le=MAX_MEMO_STAGE)
    memo_stage_required: bool = False
    # Пароль того, кто приглашает, — у уровня «Менеджер» (#970) и с местом в записках (sec#44).
    password: str | None = Field(default=None, max_length=256)

    @field_validator("invited_name")
    @classmethod
    def _strip_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("invited name must not be blank")
        return stripped

    _job_title_one_line = field_validator("job_title")(_one_line)


class AccessBody(BaseModel):
    """«Изменить»: уровень и службы членства в этом отеле — одной формой (spec 0045 §6)."""

    role_key: StaffRole
    service_keys: list[str] = Field(default_factory=list, max_length=50)
    # Пароль того, кто меняет, — при уровне «Менеджер» (#970).
    password: str | None = Field(default=None, max_length=256)


class ReissueBody(BaseModel):
    """«Новая ссылка»: пароль нужен у приглашения уровня «Менеджер» (#970) и с местом
    в записках (sec#44)."""

    password: str | None = Field(default=None, max_length=256)


class ConfirmBody(BaseModel):
    """Пароль того, кто действует, — у ссылки нового пароля и отключения (sec#30), у сброса
    подписи (sec#44)."""

    password: str | None = Field(default=None, max_length=256)


class AiConsentBody(BaseModel):
    """Галочки согласия на ИИ-разделы — полный набор отметок строки (spec 0082 §2.2);
    незнакомый получатель — 422."""

    recipients: list[AiRecipient] = Field(default_factory=list, max_length=8)


class JobTitleBody(BaseModel):
    """«Должность» для печати записок (spec 0077 §5.1); пусто — убрать. Одна строка:
    переносы и лишние пробелы сворачиваются — на листе она стоит перед именем."""

    model_config = ConfigDict(extra="forbid")

    job_title: str = Field(max_length=MAX_JOB_TITLE_CHARS)
    password: str | None = Field(default=None, max_length=256)

    _job_title_one_line = field_validator("job_title")(_one_line)


class DisplayNameBody(BaseModel):
    """«Изменить имя» (#1335): одна строка, как имя в приглашении; пустое — 422. Переносы
    и лишние пробелы сворачиваются — имя стоит в строке листа записки."""

    model_config = ConfigDict(extra="forbid")

    display_name: str = Field(min_length=1, max_length=MAX_DISPLAY_NAME_CHARS)
    password: str | None = Field(default=None, max_length=256)

    @field_validator("display_name")
    @classmethod
    def _one_line(cls, value: str) -> str:
        name = " ".join(value.split())
        if not name:
            raise ValueError("display name must not be blank")
        return name


class MemoStageBody(BaseModel):
    """Этап подписи записок (spec 0077 §3.0, #1278): номер 1…9 или None — снять;
    «обязательный» без номера не бывает — снимается вместе с ним. `leadership` — отметка
    «Руководство» (#1394): форма шлёт её только у старшего, без неё — не меняется.
    `password` — у имени, должности и этапа: пароль того, кто меняет (sec#44)."""

    model_config = ConfigDict(extra="forbid")

    stage: int | None = Field(ge=1, le=MAX_MEMO_STAGE)
    required: bool = False
    leadership: bool | None = None
    password: str | None = Field(default=None, max_length=256)


class InviteLinkView(BaseModel):
    """Свежая ссылка-приглашение: показывается ровно один раз (в БД — хэш).
    `login` — нормализованный логин сотрудника, как он будет входить."""

    invite_url: str
    invited_name: str
    login: str
    expires_in_hours: int


async def _authorized_manager(request: Request) -> staff_auth.StaffContext:
    require_json_same_origin(request)
    return await _manager_role(request)


async def require_grant_password(
    request: Request, context: staff_auth.StaffContext, password: str | None
) -> None:
    """Пароль того, кто действует, — перед новым менеджером (#970), ссылкой нового
    пароля, отключением и снятием с «Менеджера» (sec#30), рычагами маршрута записок
    (sec#44): ERR-AUTH-017, бюджет — ERR-AUTH-006. Зовут и «Пригласить списком»
    (`team_invites_api.py`), и шаблон «Возврат депозита» (`memos_deposit_api.py`)."""
    await staff_manager_grants.require_grant_password(
        context,
        password,
        client_ip=client_ip(request),
        device_token=request.cookies.get(STAFF_DEVICE_COOKIE),
    )


@router.post("/team/invites", summary="Пригласить сотрудника (одноразовая ссылка)")
async def create_team_invite(request: Request, body: InviteBody) -> InviteLinkView:
    """Ссылку менеджер передаёт сам (WhatsApp/лично) — email-порта нет
    (spec 0033 §3.4). Старое приглашение того же человека не гасится
    автоматически: увидев две строки в списке, менеджер отзывает лишнюю.
    Должность или этап при выключенных записках — 404, как у строки сотрудника; с ними —
    пароль, как у уровня «Менеджер» (sec#44)."""
    context = await _authorized_manager(request)
    seat = staff_invites.carries_seat(body.job_title or None, body.memo_stage)
    if seat:
        await memos.require_section(context)
    service_keys = await team.normalized_service_keys(body.role_key, body.service_keys)
    if body.role_key is StaffRole.MANAGER or seat:
        await require_grant_password(request, context, body.password)
    grant = await staff_invites.create_invite(
        context.tenant_id,
        body.role_key,
        body.invited_name,
        body.login,
        invited_by=context.user_id,
        service_keys=service_keys,
        job_title=body.job_title or None,
        memo_stage=body.memo_stage,
        memo_stage_required=body.memo_stage_required,
        actor=context.actor(),
    )
    return InviteLinkView(
        invite_url=team.invite_url(grant.invite_token),
        invited_name=body.invited_name,
        login=grant.login,
        expires_in_hours=get_settings().staff_invite_ttl_hours,
    )


class ReissuedInviteView(BaseModel):
    """Новая ссылка взамен прежней — тоже ровно один раз (spec 0037 §4)."""

    invite_url: str
    login: str
    expires_in_hours: int


@router.post("/team/invites/{invite_id}/reissue", summary="Новая ссылка у приглашения")
async def reissue_team_invite(
    request: Request, invite_id: uuid.UUID, body: Annotated[ReissueBody | None, Body()] = None
) -> ReissuedInviteView:
    """Прежняя ссылка гаснет; имя, логин, уровень и службы те же, срок заново.
    Логин истёкшего приглашения успели занять — ERR-AUTH-012 с 409."""
    context = await _authorized_manager(request)
    if await staff_invite_reissue.reissue_needs_password(invite_id, context.tenant_id):
        await require_grant_password(request, context, body.password if body else None)
    grant = await staff_invite_reissue.reissue_invite(
        invite_id,
        tenant_id=context.tenant_id,
        actor_user_id=context.user_id,
        actor=context.actor(),
    )
    return ReissuedInviteView(
        invite_url=team.invite_url(grant.invite_token),
        login=grant.login,
        expires_in_hours=get_settings().staff_invite_ttl_hours,
    )


@router.post("/team/invites/{invite_id}/revoke", summary="Отозвать приглашение")
async def revoke_team_invite(request: Request, invite_id: uuid.UUID) -> dict[str, bool]:
    context = await _authorized_manager(request)
    await staff_invites.revoke_invite(
        invite_id, tenant_id=context.tenant_id, actor_user_id=context.user_id, actor=context.actor()
    )
    return {"ok": True}


@router.post("/team/members/{user_id}/access", summary="Сменить уровень и службы сотрудника")
async def change_team_member_access(
    request: Request, user_id: uuid.UUID, body: AccessBody
) -> dict[str, bool]:
    """Действует со следующего запроса сотрудника; свой уровень менеджер не
    меняет (ERR-AUTH-011) — иначе последний менеджер запер бы себе отель. Уровень
    «Менеджер» в форме — пароль, даже если человек уже менеджер: форма у менеджера
    меняет только уровень, а чтение прежнего уровня до действия гонялось бы с ним.
    Снятие с «Менеджера» без пароля отказывает ядро по уровню, прочитанному в его
    транзакции (sec#30): пароль в теле проверяется здесь, когда он есть."""
    context = await _authorized_manager(request)
    service_keys = await team.normalized_service_keys(body.role_key, body.service_keys)
    confirmed = body.role_key is StaffRole.MANAGER or bool(body.password)
    if confirmed:
        await require_grant_password(request, context, body.password)
    await staff_team.change_member_access(
        user_id,
        context.tenant_id,
        body.role_key,
        service_keys=service_keys,
        actor_user_id=context.user_id,
        actor=context.actor(),
        password_confirmed=confirmed,
        access_label=await changes.access_label(),
    )
    return {"ok": True}


@router.post(
    "/team/members/{user_id}/ai-consent",
    summary="Отметки согласия сотрудника на ИИ-разделы (spec 0082 §2.2)",
)
async def set_team_member_ai_consent(
    request: Request, user_id: uuid.UUID, body: AiConsentBody
) -> dict[str, bool]:
    """Действует со следующего запроса сотрудника; себе — можно, суперадмину — 409
    ERR-AUTH-013, не из этого отеля — 404 ERR-AUTH-008. Данные раздела не удаляет;
    отметки получателей, чьих галочек у отеля нет, — тоже (раздел выключен, бумага есть)."""
    context = await _authorized_manager(request)
    shown = ai_consent.team_recipients(await queue.tenant_config(context))
    await staff_team.set_member_ai_consents(
        user_id,
        context.tenant_id,
        body.recipients,
        actor_user_id=context.user_id,
        kept=set(AiRecipient) - set(shown),
        actor=context.actor(),
        consents_label=changes.consents_label,
    )
    return {"ok": True}


@router.post(
    "/team/members/{user_id}/display-name",
    summary="Изменить имя сотрудника (#1335)",
)
async def rename_team_member(
    request: Request, user_id: uuid.UUID, body: DisplayNameBody
) -> dict[str, bool]:
    """Себе — можно; суперадмину — 409 ERR-AUTH-013; не действующий, не из этого отеля или
    состоит и в другом — 404 ERR-AUTH-008. Имя стоит в маршруте и на листе записки — только
    с паролем того, кто меняет (sec#44). Строка «Изменено имя» в журнале — тем же шагом;
    подписанные записки остаются с именем на день подписи."""
    context = await _authorized_manager(request)
    await require_grant_password(request, context, body.password)
    await staff_display_names.rename_member(
        user_id, context.tenant_id, body.display_name, actor=context.actor()
    )
    return {"ok": True}


@router.post(
    "/team/members/{user_id}/job-title",
    summary="Должность сотрудника для печати служебных записок (spec 0077 §5.1)",
)
async def set_team_member_job_title(
    request: Request, user_id: uuid.UUID, body: JobTitleBody
) -> dict[str, bool]:
    """Прав не даёт, поэтому себе — можно; суперадмину — 409 ERR-AUTH-013, не из этого
    отеля — 404 ERR-AUTH-008. Записки у отеля выключены — 404: другой цели у поля нет.
    На листе должность называет подписавшего — только с паролем того, кто меняет, и
    строкой журнала (sec#44)."""
    context = await _authorized_manager(request)
    await memos.require_section(context)
    await require_grant_password(request, context, body.password)
    await staff_job_titles.set_member_job_title(
        user_id,
        context.tenant_id,
        body.job_title or None,
        actor_user_id=context.user_id,
        actor=context.actor(),
    )
    return {"ok": True}


@router.post(
    "/team/members/{user_id}/memo-stage",
    summary="Этап подписи служебных записок у сотрудника (spec 0077 §3.0, #1278)",
)
async def set_team_member_memo_stage(
    request: Request, user_id: uuid.UUID, body: MemoStageBody
) -> dict[str, bool]:
    """Себе — можно; суперадмину — 409 ERR-AUTH-013, не из этого отеля — 404
    ERR-AUTH-008. Записки у отеля выключены — 404. «Обязательный» читает и решает новые
    записки — только с паролем того, кто меняет, и строкой журнала (sec#44). Маршрут уже
    отправленных записок правка не меняет: этап записан в их лист отправкой."""
    context = await _authorized_manager(request)
    await memos.require_section(context)
    await require_grant_password(request, context, body.password)
    await staff_memo_stages.set_member_memo_stage(
        user_id,
        context.tenant_id,
        body.stage,
        required=body.required,
        actor_user_id=context.user_id,
        leadership=body.leadership,
        actor=context.actor(),
    )
    return {"ok": True}


@router.post("/team/members/{user_id}/deactivate", summary="Отключить сотрудника")
async def deactivate_team_member(
    request: Request, user_id: uuid.UUID, body: Annotated[ConfirmBody | None, Body()] = None
) -> dict[str, bool]:
    """Убрать из этого отеля (spec 0033 §3.3, #162): доступ закрыт следующим запросом,
    последний отель учётки — учётка отключена, сессии гаснут немедленно.
    Реактивации в v1 нет — вернувшийся сотрудник заводится заново, поэтому
    только с паролем того, кто отключает (sec#30)."""
    context = await _authorized_manager(request)
    await require_grant_password(request, context, body.password if body else None)
    await staff_team.deactivate_member(
        user_id, context.tenant_id, actor_user_id=context.user_id, actor=context.actor()
    )
    return {"ok": True}


@router.post(
    "/team/members/{user_id}/signature-reset",
    summary="Сбросить подпись сотрудника: ключи устройств и образец (spec 0077 §4)",
)
async def reset_team_member_signature(
    request: Request, user_id: uuid.UUID, body: Annotated[ConfirmBody | None, Body()] = None
) -> dict[str, int]:
    """Телефон потерян: ключи гаснут во всех отелях учётки (ключ принадлежит User),
    образец — в этом отеле. Раздел записок выключен — 404; чужого или суперадмина
    не сбросить — отказ ядра (ERR-AUTH-008, ERR-AUTH-013) до образца. Только с паролем
    того, кто сбрасывает, и строкой журнала (sec#44)."""
    context = await _authorized_manager(request)
    await memos.require_section(context)
    await require_grant_password(request, context, body.password if body else None)
    revoked = await staff_team.reset_member_passkeys(
        user_id, context.tenant_id, actor_user_id=context.user_id, actor=context.actor()
    )
    await memos_api.revoke_signature_sample(user_id)
    return {"passkeys_revoked": revoked}


class PasswordResetLinkView(BaseModel):
    """Свежая ссылка нового пароля: показывается ровно один раз (в БД — хэш)."""

    reset_url: str
    login: str
    expires_in_hours: int


async def _authorized_superadmin(request: Request) -> staff_auth.StaffContext:
    require_json_same_origin(request)
    return await staff_superadmin.require_superadmin(request)


@router.post(
    "/team/members/{user_id}/password-reset",
    summary="Ссылка нового пароля сотруднику (spec 0044 §4)",
)
async def reset_team_member_password(
    request: Request, user_id: uuid.UUID, body: Annotated[ConfirmBody | None, Body()] = None
) -> PasswordResetLinkView:
    """Менеджер — сотруднику и старшему, суперадмин — и менеджеру (#944); чей
    пароль кому можно, решает ядро (иначе 403 ERR-AUTH-003). Ссылка — вход под
    сотрудником, поэтому только с паролем того, кто её выдаёт (sec#30). До
    использования ссылки ничего не меняется: старый пароль работает, сессии живы."""
    context = await _authorized_manager(request)
    await require_grant_password(request, context, body.password if body else None)
    grant = await staff_superadmin.issue_password_reset(
        user_id, context.tenant_id, actor_user_id=context.user_id, actor=context.actor()
    )
    return PasswordResetLinkView(
        reset_url=team.reset_url(grant.reset_token),
        login=grant.login,
        expires_in_hours=get_settings().staff_password_reset_ttl_hours,
    )


class ArchiveKeeperBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    keeper: bool


@router.post(
    "/team/members/{user_id}/archive-keeper",
    summary="Суперадмин: назначить или снять хранителя архива записок (spec 0088 §3)",
)
async def set_team_member_archive_keeper(
    request: Request, user_id: uuid.UUID, body: ArchiveKeeperBody, background: BackgroundTasks
) -> dict[str, bool]:
    """Только суперадмин, по приказу отеля: менеджер назначил бы сам себя. Сверх предела
    (два, с флагом допсоглашения № 1 — пять) — ERR-AUTH-021. Смена — строка журнала
    изменений и пуш менеджерам; записки выключены — назначить нельзя (404), снять можно."""
    context = await _authorized_superadmin(request)
    if body.keeper:
        await memos.require_section(context)
    changed = await staff_memo_archive.set_memo_archive_keeper(
        user_id, context.tenant_id, keeper=body.keeper, actor=context.actor()
    )
    if changed:
        background.add_task(memos_push.notify_keeper_change, context, user_id)
    return {"ok": True}


@router.post("/team/members/{user_id}/erase", summary="Суперадмин: стереть учётку (spec 0044 §5)")
async def erase_team_member(request: Request, user_id: uuid.UUID) -> dict[str, bool]:
    """Только суперадмин. Отключение — в том же шаге; восстановления нет."""
    context = await _authorized_superadmin(request)
    await staff_superadmin.erase_member(user_id, context.tenant_id, actor_user_id=context.user_id)
    return {"ok": True}
