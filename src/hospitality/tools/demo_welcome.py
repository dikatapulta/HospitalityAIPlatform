"""Выдуманный курс Welcome-тренинга демо-отеля (spec 0118 §3, §10): `demo_welcome.md` и рисунки.

Сид кладёт курс тем же путём, что менеджер, — архивом через `replace_welcome_course`, — и только
отелю, где раздел включён, а курса нет: загруженный руками не трогается. «Показывать новым с …» —
с этой минуты: чья учётка на staging заведена позже, тот войдёт в режим новичка, а прежние учётки
живут как жили. Рисунки в `demo_welcome_photos/` нарисованы для примера: людей и мест за ними нет.

Сбой файлов (нет ключа шифрования, занята песочница) — WARNING и дальше: деплой из-за примера не
падает, следующий сид попробует снова.
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from typing import Final

from hospitality.modules.mentor import api as mentor_api
from hospitality.modules.requests.api import list_categories
from hospitality.shared.db import utc_now
from hospitality.shared.errors import AppError
from hospitality.shared.logging import get_logger

logger = get_logger(module=__name__)

DEMO_WELCOME_PATH: Final = Path(__file__).with_name("demo_welcome.md")
DEMO_WELCOME_PHOTOS_DIR: Final = Path(__file__).with_name("demo_welcome_photos")


def demo_welcome_archive() -> bytes:
    """Архив примера — таким его собрал бы менеджер."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.write(DEMO_WELCOME_PATH, DEMO_WELCOME_PATH.name)
        for photo in sorted(DEMO_WELCOME_PHOTOS_DIR.glob("*.jpg")):
            archive.write(photo, photo.name)
    return out.getvalue()


async def seed_demo_welcome() -> None:
    """Курс демо-отелю, если его нет. Вызывается в контексте отеля."""
    if await mentor_api.get_welcome_course() is not None:
        logger.info("demo_welcome_seed_skipped")
        return
    services = {category.key: category.name for category in await list_categories()}
    try:
        await mentor_api.replace_welcome_course(
            demo_welcome_archive(), service_names=services, uploaded_by_user_id=None
        )
    except AppError as error:
        logger.warning("demo_welcome_seed_failed", error_code=error.code)
        return
    await mentor_api.set_welcome_newcomers_since(utc_now())
