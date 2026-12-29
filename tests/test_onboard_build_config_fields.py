"""Каждое поле `TenantConfig` названо в `build_config` (класс #177).

Поле, которого `build_config` не называет, повторный онбординг молча сбрасывает в
умолчание: настройка отеля пропадает, а заметят это по тому, что перестало работать.
Тест держит это не вниманием автора нового поля, а разбором исходника.
"""

from __future__ import annotations

import ast
import inspect
import textwrap

from hospitality.platform.config_schema import TenantConfig
from hospitality.tools import onboard_tenant

# Константа схемы, а не данные отеля: её версию задаёт `TenantConfig`, не профиль.
_NOT_FROM_BUILD_CONFIG = {"schema_version"}


def _keywords_of_tenant_config_call(source: str) -> set[str]:
    tree = ast.parse(textwrap.dedent(source))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "TenantConfig"
    ]
    assert len(calls) == 1, "build_config собирает конфиг одним вызовом TenantConfig(...)"
    (call,) = calls
    assert all(keyword.arg is not None for keyword in call.keywords), (
        "**распаковка прячет, какие поля переданы, — называйте поля явно"
    )
    return {keyword.arg for keyword in call.keywords if keyword.arg is not None}


def test_build_config_names_every_tenant_config_field() -> None:
    passed = _keywords_of_tenant_config_call(inspect.getsource(onboard_tenant.build_config))
    expected = set(TenantConfig.model_fields) - _NOT_FROM_BUILD_CONFIG

    missing = expected - passed
    assert not missing, (
        f"build_config не передаёт {sorted(missing)}: повторный онбординг сбросит их "
        "в умолчание — возьмите из профиля или перенесите из previous"
    )
    assert not passed - set(TenantConfig.model_fields)
