"""Шаблоны WhatsApp: настройки отеля (spec 0102 §4.3).

Поле `TenantConfig.whatsapp_templates`; под-схема в своём файле, как остальные
под-схемы конфига (#340). Пишет основатель по docs/runbooks/whatsapp.md, шаг 5.
"""

from __future__ import annotations

from typing import Annotated, Final

from pydantic import BaseModel, ConfigDict, Field

# Виды уведомлений гостю, у которых в WhatsApp бывает шаблон (spec 0102 §4.3). Те же
# значения, что `channels/common/guest_push.GuestNoticeKind`: ядро не импортирует
# каналы (R-5), совпадение сверяет тест канала.
WHATSAPP_TEMPLATE_KINDS: Final = frozenset(
    {"request_done", "request_done_partial", "request_cancelled", "request_reopened"}
)


class WhatsAppTemplate(BaseModel):
    """Одобренный Meta шаблон уведомления гостю, молчащему больше суток (spec 0102 §4.3).

    `languages` — коды языков, на которых шаблон одобрен (`ru`, `kk`, `en`, `en_US`);
    первый — запасной, когда языка гостя среди них нет. Параметр `{{1}}` — суть заявки.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(pattern=r"^[a-z0-9_]{1,512}$")
    languages: tuple[Annotated[str, Field(pattern=r"^[a-z]{2,3}(_[A-Z]{2})?$")], ...] = Field(
        min_length=1
    )


def ensure_known_whatsapp_template_kinds(
    value: dict[str, WhatsAppTemplate],
) -> dict[str, WhatsAppTemplate]:
    """Опечатка в виде молча оставила бы уведомление без шаблона — отказ записи."""
    unknown = sorted(set(value) - WHATSAPP_TEMPLATE_KINDS)
    if unknown:
        raise ValueError(f"unknown whatsapp template kinds: {unknown}")
    return value
