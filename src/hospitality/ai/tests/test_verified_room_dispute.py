"""Спор о комнате в режиме заявок (#1285): модель не переспрашивает, а ведёт на ресепшен.

Прогон 03.12: гость писал «у меня 412», комната по коду входа — 7184; бот четыре раза
спросил «уборку в 7184?», и заявки не было. Абзац о споре — в блоке проверенной
комнаты, только когда заявки включены: в режиме консультаций блок прежний.
"""

from __future__ import annotations

import uuid

from hospitality.ai import orchestrator
from hospitality.ai.gateway.api import MockTurn, ScriptedLlmProvider
from hospitality.shared.tenancy import tenant_context

_DISPUTE = "If the guest says this is not their room"


async def _system_prompt(tenant_id: uuid.UUID, verified_room_number: str | None) -> str:
    provider = ScriptedLlmProvider([MockTurn(text="Здравствуйте!")])
    with tenant_context(tenant_id):
        await orchestrator.handle_message(
            message="уберите в 412-м",
            verified_room_number=verified_room_number,
            provider=provider,
        )
    return provider.calls[0].system or ""


async def test_requests_mode_tells_the_model_to_send_a_disputing_guest_to_reception(
    demo_tenant: uuid.UUID, service_requests_enabled: None
) -> None:
    system = await _system_prompt(demo_tenant, "7184")

    block = system[system.index("# Guest's verified room") :]
    assert _DISPUTE in block
    assert "only to room 7184" in block
    assert "reception desk will help" in block


async def test_consultation_mode_keeps_the_room_block_as_it_was(demo_tenant: uuid.UUID) -> None:
    """Живые гости копии — в консультациях: их блок комнаты не меняется (#1285)."""
    system = await _system_prompt(demo_tenant, "7184")

    assert (
        "\n\n# Guest's verified room\n\n"
        "The guest is verified to be staying in room 7184 "
        "(confirmed by their check-in access code, not by what they typed). "
        "Do not ask the guest for their room number. Service requests are "
        "always created for this room, even if the guest names another one."
    ) in system
    assert _DISPUTE not in system


async def test_no_verified_room_no_dispute_rule(
    demo_tenant: uuid.UUID, service_requests_enabled: None
) -> None:
    """Гость без привязки (Telegram): комнату он называет сам, спорить не с чем."""
    system = await _system_prompt(demo_tenant, None)

    assert "# Guest's verified room" not in system
    assert _DISPUTE not in system
