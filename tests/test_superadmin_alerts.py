"""Уведомления о суперадмине (spec 0044 §6): текст без ПД, доставка, без бота."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from hospitality.platform.events import SuperadminActed, SuperadminActionKind
from hospitality.platform.models import StaffRole, Tenant
from hospitality.platform.superadmin_alerts import (
    build_superadmin_alert_handler,
    format_superadmin_alert,
    runbook_url,
)
from hospitality.shared.db import platform_session_scope
from hospitality.shared.tenancy import tenant_context

ALMATY = ZoneInfo("Asia/Almaty")
MOMENT = datetime(2026, 10, 24, 9, 5, tzinfo=UTC)  # 14:05 в Алматы


def _event(kind: SuperadminActionKind, role: StaffRole | None = None) -> SuperadminActed:
    return SuperadminActed(
        kind=kind,
        occurred_at=MOMENT,
        actor_user_id=uuid.uuid4(),
        target_user_id=uuid.uuid4() if role else None,
        target_role=role,
    )


def _text(event: SuperadminActed) -> str:
    return format_superadmin_alert(
        event, hotel="Тестовый отель", zone=ALMATY, environment="staging", runbook="RB"
    )


def test_login_alert_names_hotel_and_local_time() -> None:
    assert _text(_event(SuperadminActionKind.LOGIN)) == (
        "🔐 [staging] Вход суперадмина — «Тестовый отель», 24.10 14:05 по времени отеля.\nНе вы? RB"
    )


def test_bad_code_alert_says_password_is_known() -> None:
    text = _text(_event(SuperadminActionKind.LOGIN_BAD_CODE))
    assert text.startswith("⚠️ [staging] Суперадмин: пароль верный, код из приложения — нет")
    assert "Если это не вы, пароль знает кто-то ещё: RB" in text


def test_action_alerts_carry_role_not_identity() -> None:
    reset = _event(SuperadminActionKind.PASSWORD_RESET_ISSUED, StaffRole.SENIOR)
    erase = _event(SuperadminActionKind.MEMBER_ERASED, StaffRole.STAFF)
    assert "сотруднику с ролью «Старший службы»" in _text(reset)
    assert "стёр учётку с ролью «Сотрудник»" in _text(erase)
    # Ни логинов, ни имён, ни id в тексте нет — только роль (ПД не уходят в Telegram).
    for event in (reset, erase):
        assert str(event.target_user_id) not in _text(event)
        assert str(event.actor_user_id) not in _text(event)


@pytest.mark.parametrize(
    ("kind", "phrase"),
    [
        (SuperadminActionKind.CREATED_ON_SERVER, "На сервере заведён суперадмин"),
        (SuperadminActionKind.FACTOR_RESET_ON_SERVER, "заменён код из приложения"),
        (SuperadminActionKind.PASSWORD_SET_ON_SERVER, "сменён пароль суперадмина"),
    ],
)
def test_server_command_alerts(kind: SuperadminActionKind, phrase: str) -> None:
    assert phrase in _text(_event(kind))


def test_runbook_link_sits_next_to_alerts_runbook() -> None:
    assert runbook_url().endswith("/docs/runbooks/superadmin.md#если-вход-или-действие-не-ваши")


def test_manager_reset_alert_has_own_text_and_runbook_section() -> None:
    """Сброс пароля менеджером (#944) — не «не вы?»: основатель его не делал."""
    event = _event(SuperadminActionKind.MANAGER_PASSWORD_RESET_ISSUED, StaffRole.STAFF)
    assert _text(event) == (
        "🔑 [staging] Менеджер отеля выдал ссылку сброса пароля сотруднику с ролью "
        "«Сотрудник» — «Тестовый отель», 24.10 14:05 по времени отеля.\nНеожиданно? RB"
    )
    assert runbook_url(event.kind).endswith("/superadmin.md#менеджер-сбросил-пароль")


def test_new_manager_alerts_have_own_texts_and_runbook_section() -> None:
    """Новый менеджер отеля (#970): приглашение — одно и списком — и подъём уровня."""
    one = _event(SuperadminActionKind.MANAGER_INVITE_ISSUED)
    batch = one.model_copy(update={"count": 3})
    raised = _event(SuperadminActionKind.MEMBER_MADE_MANAGER, StaffRole.STAFF)
    assert _text(one) == (
        "👤 [staging] Выпущено приглашение с ролью «Менеджер отеля» — «Тестовый отель», "
        "24.10 14:05 по времени отеля.\nНеожиданно? RB"
    )
    assert "Выпущено приглашений с ролью «Менеджер отеля»: 3 — «Тестовый отель»" in _text(batch)
    assert _text(raised).startswith(
        "👤 [staging] Сотруднику с ролью «Сотрудник» дана роль «Менеджер отеля» — "
    )
    for event in (one, raised):
        assert runbook_url(event.kind).endswith("/superadmin.md#новый-менеджер")


def test_archive_keeper_alerts_have_own_texts() -> None:
    """Хранитель архива записок (spec 0088 §3): действие суперадмина — «Не вы?», без имён."""
    appointed = _event(SuperadminActionKind.MEMO_ARCHIVE_KEEPER_SET, StaffRole.STAFF)
    removed = _event(SuperadminActionKind.MEMO_ARCHIVE_KEEPER_REMOVED, StaffRole.SENIOR)
    assert _text(appointed) == (
        "🗄 [staging] Суперадмин назначил хранителя архива записок — сотрудника с ролью "
        "«Сотрудник» — «Тестовый отель», 24.10 14:05 по времени отеля.\nНе вы? RB"
    )
    assert "снял хранителя архива записок — сотрудника с ролью «Старший службы»" in _text(removed)
    # Суперадмин — хранитель по умолчанию (#1358): его скачивание — тоже «Не вы?».
    exported = _event(SuperadminActionKind.MEMO_ARCHIVE_EXPORTED)
    assert _text(exported) == (
        "🗄 [staging] Суперадмин скачал архив записок отеля — «Тестовый отель», "
        "24.10 14:05 по времени отеля.\nНе вы? RB"
    )


def test_timesheet_access_alerts_have_own_texts() -> None:
    """Доступ к табелю (spec 0096 §8): действие суперадмина — «Не вы?», без имён."""
    granted = _event(SuperadminActionKind.TIMESHEET_ACCESS_SET, StaffRole.STAFF)
    removed = _event(SuperadminActionKind.TIMESHEET_ACCESS_REMOVED, StaffRole.SENIOR)
    assert _text(granted) == (
        "🕒 [staging] Суперадмин дал доступ к табелю сотруднику с ролью «Сотрудник» — "
        "«Тестовый отель», 24.10 14:05 по времени отеля.\nНе вы? RB"
    )
    assert "снял доступ к табелю у сотрудника с ролью «Старший службы»" in _text(removed)


def test_operator_alerts_have_own_texts_and_runbook_section() -> None:
    """Оператор платформы над отелем (spec 0097 §5): «Не вы?» — на раздел оператора."""
    connected = _event(SuperadminActionKind.HOTEL_CONNECTED)
    saved = _event(SuperadminActionKind.HOTEL_PROFILE_SAVED)
    assert _text(connected) == (
        "🏨 [staging] Оператор подключил отель — «Тестовый отель», "
        "24.10 14:05 по времени отеля.\nНе вы? RB"
    )
    assert _text(saved).startswith("🏨 [staging] Оператор изменил профиль отеля — ")
    for event in (connected, saved):
        assert runbook_url(event.kind).endswith("/superadmin.md#оператор-платформы")


async def test_handler_sends_text_with_tenant_name(canonical_database: None) -> None:
    async with platform_session_scope() as session:
        tenant = Tenant(slug="hotel-alert", name="Отель Алерт")
        session.add(tenant)
        await session.flush()
        tenant_id = tenant.id
    sent: list[str] = []

    async def sender(text: str) -> None:
        sent.append(text)

    with tenant_context(tenant_id):
        await build_superadmin_alert_handler(sender)(_event(SuperadminActionKind.LOGIN))

    assert len(sent) == 1
    # Конфига у тенанта нет — время честно в UTC.
    assert "«Отель Алерт», 24.10 09:05 по времени отеля" in sent[0]


async def test_handler_without_alert_bot_only_warns() -> None:
    await build_superadmin_alert_handler(None)(_event(SuperadminActionKind.LOGIN))
