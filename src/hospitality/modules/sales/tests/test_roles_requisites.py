"""Роли сделки и реквизиты клиента (spec 0098 §3, §11; spec 0108 §3)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from hospitality.modules.sales import api as sales_api
from hospitality.modules.sales.tests.conftest import Hotel, add_member, create, rooms_inquiry
from hospitality.shared.errors import AppError
from hospitality.shared.tenancy import tenant_context

REQUISITES = sales_api.RequisitesInput(
    legal_address="г. Алматы, ул. Примерная, 1",
    iik="kz12 3456 7890 1234 5678",
    bik="hsbkkzkx",
    bank_name="Банк",
)


async def _client(hotel: Hotel, name: str) -> sales_api.ClientRead:
    return await sales_api.create_client(
        hotel.rooms, sales_api.ClientCreate(kind=sales_api.ClientKind.COMPANY, name=name)
    )


async def test_payer_and_recipient_default_to_the_customer(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        agency = await _client(hotel, "Агентство")
        head_office = await _client(hotel, "Головная компания")
        branch = await _client(hotel, "Филиал")
    plain = await create(hotel, rooms_inquiry(client_id=agency.id))
    assert (plain.payer_client_id, plain.recipient_client_id) == (None, None)
    assert plain.payer_id == plain.recipient_id == agency.id  # счёт — заказчику
    # Агентство заказало, головная компания платит, живут сотрудники филиала — три карточки.
    split = await create(
        hotel,
        rooms_inquiry(
            client_id=agency.id, payer_client_id=head_office.id, recipient_client_id=branch.id
        ),
    )
    assert (split.payer_id, split.recipient_id) == (head_office.id, branch.id)
    with tenant_context(hotel.tenant_id):
        # Плательщик, совпавший с заказчиком, — «тот же, кто заказчик» и идёт за ним.
        same = await sales_api.update_inquiry(
            hotel.rooms, split.id, sales_api.InquiryUpdate(payer_client_id=agency.id)
        )
        assert same.payer_client_id is None and same.recipient_client_id == branch.id
        moved = await sales_api.update_inquiry(
            hotel.rooms, split.id, sales_api.InquiryUpdate(client_id=head_office.id)
        )
        assert (moved.payer_id, moved.recipient_id) == (head_office.id, branch.id)
        with pytest.raises(AppError) as error:
            await sales_api.update_inquiry(
                hotel.rooms,
                split.id,
                sales_api.InquiryUpdate(recipient_client_id=hotel.rooms.user_id),
            )
        assert error.value.code == sales_api.ERR_SALES_ROLE_CLIENT


async def test_requisites_rights_and_verification(hotel: Hotel) -> None:
    with tenant_context(hotel.tenant_id):
        client = await _client(hotel, "ТОО Плательщик")
        assert await sales_api.get_client_requisites(hotel.rooms, client.id) is None
        saved = await sales_api.set_client_requisites(hotel.rooms, client.id, REQUISITES)
        assert (saved.iik, saved.bik, saved.verified) == ("KZ123456789012345678", "HSBKKZKX", False)
        # Бухгалтер видит и отмечает «Проверено бухгалтером»; повтор — без изменений.
        verified = await sales_api.verify_client_requisites(hotel.accountant, client.id)
        assert verified.verified_by_user_id == hotel.accountant.user_id
        again = await sales_api.verify_client_requisites(hotel.rooms_head, client.id)
        assert again.verified_by_user_id == hotel.accountant.user_id
        # Те же значения проверку не снимают, другие — снимают.
        same = await sales_api.set_client_requisites(hotel.events, client.id, REQUISITES)
        assert same.verified
        changed = await sales_api.set_client_requisites(
            hotel.accountant, client.id, REQUISITES.model_copy(update={"bank_name": "Другой"})
        )
        assert not changed.verified and changed.updated_by_user_id == hotel.accountant.user_id
        # «Смотрит» реквизитов не видит и не правит; без полномочия передачи в 1С — не правит.
        for call in (
            sales_api.get_client_requisites(hotel.viewer, client.id),
            sales_api.set_client_requisites(hotel.viewer, client.id, REQUISITES),
        ):
            with pytest.raises(AppError) as error:
                await call
            assert error.value.code == sales_api.ERR_SALES_FORBIDDEN
        narrowed = await add_member(hotel.tenant_id, ["rooms:member", "-transfer_accounting"])
        assert await sales_api.get_client_requisites(narrowed, client.id) is not None
        with pytest.raises(AppError) as error:
            await sales_api.verify_client_requisites(narrowed, client.id)
        assert error.value.code == sales_api.ERR_SALES_FORBIDDEN
        empty = await _client(hotel, "Без реквизитов")
        with pytest.raises(AppError) as error:
            await sales_api.verify_client_requisites(hotel.accountant, empty.id)
        assert error.value.code == sales_api.ERR_SALES_INVALID_TRANSITION


@pytest.mark.parametrize(
    "fields", [{"iik": "KZ12"}, {"iik": "RU1234567890123456789"}, {"bik": "HSB"}, {"bank_name": ""}]
)
def test_requisites_input_rejects(fields: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        sales_api.RequisitesInput.model_validate({**REQUISITES.model_dump(), **fields})
