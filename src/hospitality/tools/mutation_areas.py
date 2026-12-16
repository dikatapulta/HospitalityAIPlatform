"""Области ночной мутационной проверки (#1040, spec 0092) — владелец списка.

Что мутировать (исходники области), чем ловить первым этапом (тесты области) и каких
мутантов cosmic-ray не порождать. Прогон — `mutation_nightly.py`.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Area:
    key: str
    title: str
    # Шаблоны fnmatch от корня репозитория; `*` захватывает и `/`.
    sources: tuple[str, ...]
    # Шаблоны Path.glob от корня: тесты, которые гоняются первым этапом.
    tests: tuple[str, ...]


# Области пробы аудита 11.11 (#1040): изоляция, вход и права, деньги, экзамен.
# Файл попадает в первую область, чей шаблон его накрыл. Тесты области — ускорение,
# а не приговор: выжившего проверяет полный набор, поэтому неполный список стоит
# времени прогона, а не ложного «выжил». Каждый шаблон обязан находить файлы —
# это сверяет tests/test_mutation_nightly.py в обязательном `check`.
AREAS: tuple[Area, ...] = (
    Area(
        key="isolation",
        title="изоляция отелей",
        sources=(
            "src/hospitality/shared/tenancy.py",
            "src/hospitality/shared/db.py",
            "src/hospitality/platform/config.py",
            "src/hospitality/platform/config_cache.py",
            "src/hospitality/platform/staff_team.py",
        ),
        tests=(
            "tests/test_tenant_isolation.py",
            "tests/test_property_tenant_isolation.py",
            "tests/test_tenancy.py",
            "tests/test_second_hotel.py",
            "tests/test_tenant_config*.py",
            "tests/test_staff_team.py",
            "src/hospitality/*/*/tests/test_tenant_isolation.py",
            "src/hospitality/staff_portal/tests/test_team*.py",
        ),
    ),
    Area(
        key="login",
        title="вход и права",
        sources=(
            "src/hospitality/platform/auth.py",
            "src/hospitality/platform/totp.py",
            "src/hospitality/platform/staff_auth.py",
            "src/hospitality/platform/staff_confirm.py",
            "src/hospitality/platform/staff_credentials.py",
            "src/hospitality/platform/staff_devices.py",
            "src/hospitality/platform/staff_invite*.py",
            "src/hospitality/platform/staff_logins.py",
            "src/hospitality/platform/staff_manager_grants.py",
            "src/hospitality/platform/staff_passkey*.py",
            "src/hospitality/platform/staff_password*.py",
            "src/hospitality/platform/staff_superadmin.py",
            "src/hospitality/staff_portal/login.py",
            "src/hospitality/staff_portal/entry_limits.py",
            "src/hospitality/channels/telegram/binding.py",
            "src/hospitality/modules/guests/bindlink.py",
            "src/hospitality/modules/guests/logins.py",
        ),
        tests=(
            "tests/test_staff_*.py",
            "tests/test_totp.py",
            "tests/test_superadmin*.py",
            "src/hospitality/staff_portal/tests/test_login.py",
            "src/hospitality/staff_portal/tests/test_known_device_login.py",
            "src/hospitality/staff_portal/tests/test_entry_flood.py",
            "src/hospitality/staff_portal/tests/test_session_lock.py",
            "src/hospitality/staff_portal/tests/test_invite_pages.py",
            # Приглашения ловят они, а не test_staff_*: без них ночь 08.12 гнала полный
            # набор на 13 мутантов из 37 и упёрлась в бюджет (итог пробы, spec 0092 §6).
            "src/hospitality/staff_portal/tests/test_invite_memo_seat.py",
            "src/hospitality/staff_portal/tests/test_team*.py",
            "src/hospitality/staff_portal/tests/test_senior_scope.py",
            "src/hospitality/staff_portal/tests/test_superadmin_pages.py",
            "src/hospitality/channels/telegram/tests/test_binding.py",
            "src/hospitality/channels/web/tests/test_bind_link.py",
            "src/hospitality/modules/guests/tests/test_bind*.py",
            "src/hospitality/modules/guests/tests/test_logins.py",
        ),
    ),
    Area(
        key="money",
        title="деньги и лимиты",
        sources=(
            "src/hospitality/platform/service_quotas.py",
            "src/hospitality/modules/room_service/*.py",
            "src/hospitality/modules/table_booking/bookings.py",
            "src/hospitality/modules/documents/acts.py",
            "src/hospitality/ai/gateway/spend.py",
            "src/hospitality/ai/gateway/price_list.py",
        ),
        tests=(
            "tests/test_service_quotas_config.py",
            "tests/test_room_service_config.py",
            "tests/test_accounting_port_acts.py",
            "src/hospitality/ai/tests/test_service_quota.py",
            "src/hospitality/modules/requests/tests/test_quota.py",
            "src/hospitality/modules/room_service/tests",
            "src/hospitality/modules/table_booking/tests",
            "src/hospitality/modules/documents/tests/test_acts.py",
            "src/hospitality/ai/gateway/tests/test_spend.py",
            "src/hospitality/ai/gateway/tests/test_budget_reservation.py",
            "src/hospitality/staff_portal/tests/test_orders.py",
            "src/hospitality/staff_portal/tests/test_work_completion_acts.py",
        ),
    ),
    Area(
        key="exam",
        title="экзамен",
        sources=(
            "src/hospitality/modules/mentor/exams.py",
            "src/hospitality/modules/mentor/assignments.py",
            "src/hospitality/modules/mentor/schemas.py",
            "src/hospitality/ai/mentor/exam.py",
        ),
        tests=(
            "src/hospitality/modules/mentor/tests",
            "src/hospitality/ai/mentor/tests",
            "src/hospitality/staff_portal/tests/test_mentor*.py",
        ),
    ),
)

# Операторы cosmic-ray, которые не порождаем (регулярные выражения `re.match` по имени):
# подмена и вставка переменных — случайные и почти всегда эквивалентные, снятие
# декоратора — роутер краснеет сам, а кэш даёт эквивалентного мутанта; битовые,
# сдвиги и степень вместо арифметики и сравнение, ставшее `is`, — шум.
EXCLUDED_OPERATORS: tuple[str, ...] = (
    "core/VariableReplacer",
    "core/VariableInserter",
    "core/RemoveDecorator",
    "core/ReplaceBinaryOperator_(?!Add_Sub|Sub_Add|Mul_Div|Div_Mul|FloorDiv_Mul|Mod_)",
    "core/ReplaceComparisonOperator_(?!Is_|IsNot_).*_(Is|IsNot)$",
)
