"""Данные тестов Welcome-тренинга (spec 0118): архив, фото, загрузка, сотрудник."""

from __future__ import annotations

import io
import uuid
import zipfile
from collections.abc import Collection, Mapping
from datetime import UTC, datetime
from pathlib import Path

from PIL import Image

from hospitality import tools
from hospitality.modules.mentor.api import (
    WelcomeLearner,
    WelcomeRead,
    WelcomeUpload,
    finish_welcome_step,
    read_welcome_step,
    replace_welcome_course,
)
from hospitality.modules.mentor.tests.conftest import make_user

DEMO = (Path(tools.__file__).parent / "demo_welcome.md").read_text(encoding="utf-8")
DEMO_PHOTOS = Path(tools.__file__).parent / "demo_welcome_photos"
SERVICES = {"hall": "Ресторан", "kitchen": "Кухня", "housekeeping": "Хаускипинг"}
JOINED = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)

# Общий шаг, шаг зала и шаг кухни; у каждого шага — вопрос. Казахский есть у шага `hotel` и у дел.
COURSE = """Название: Добро пожаловать в «Пример»
Дорожка: Зал | Ресторан
Дорожка: Кухня | Кухня
## Шаг. Куда вы пришли
Ключ: hotel
Қазақша: Сіз қайда келдіңіз
### Карточка. Отель за минуту
Фото: lobby.png
Короткий текст.
- пункт
Запомни: улыбка бесплатна
#### Қазақша. Қонақүй бір минутта
Қысқа мәтін.
- тармақ
Есте сақта: күлкі тегін
### Карточка. Вторая
Ещё текст.
#### Қазақша. Екінші
Тағы мәтін.
### Тест. Когда приходить?
+ За 15 минут
- Ровно к началу
Почему: нужно переодеться.
#### Қазақша. Қашан келу керек?
+ 15 минут бұрын
- Дәл басталғанда
Неге: киім ауыстыру керек.
## Шаг. Зал
Ключ: hall
Для: Зал
### Люди. К кому идти
- Управляющий | Анна Примерова | График | anna.png
- Старший смены | Борис Образцов | Замены |
### Места. Где что
- Столовая | Минус первый | 12:00–15:00 | canteen.png
- Раздевалка | Минус первый |
### Тест. Сколько ждут меню?
- Десять минут
+ Две минуты
Почему: первые минуты решают.
## Шаг. Кухня
Ключ: kitchen
Для: Кухня
### Вопрос — ответ. Первый день
В: Что взять?
О: Сменную обувь.
### Тест. Порезали палец. Что первым?
+ Сказать шефу
- Терпеть
Почему: рана опасна.
## Первая неделя
### Дело. Получил форму
Ключ: uniform
Қазақша: Форма алдым
### Дело. Прошёл по залу
Ключ: hall-tour
Для: Зал
Қазақша: Залды аралап шықтым
"""


# Начало курса по-казахски (#1928): название, приветствие, дорожки — строкой «Қазақша:» под своей.
KAZAKH_START = COURSE.replace(
    "Название: Добро пожаловать в «Пример»\nДорожка: Зал | Ресторан\nДорожка: Кухня | Кухня\n",
    "Название: Добро пожаловать в «Пример»\n"
    "Қазақша: «Пример»-ге қош келдіңіз\n"
    "Приветствие: Коротко о главном.\n"
    "Қазақша: Ең бастысы қысқаша.\n"
    "Дорожка: Зал | Ресторан\n"
    "Қазақша: Зал kk\n"
    "Дорожка: Кухня | Кухня\n"
    "Қазақша: Ас үй\n",
)


def photo(color: tuple[int, int, int] = (200, 30, 30)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (32, 24), color).save(out, format="PNG")
    return out.getvalue()


LOBBY, ANNA, CANTEEN = photo((10, 10, 200)), photo((200, 10, 10)), photo((10, 200, 10))
PHOTOS: Mapping[str, bytes] = {"lobby.png": LOBBY, "anna.png": ANNA, "canteen.png": CANTEEN}


def archive(files: Mapping[str, bytes | str]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as target:
        for name, content in files.items():
            target.writestr(name, content)
    return out.getvalue()


async def upload(
    text: str = COURSE, photos: Mapping[str, bytes] = PHOTOS, *, by: uuid.UUID | None = None
) -> WelcomeUpload:
    """Загрузить курс: текст и только те фото, что он называет."""
    named = {name: data for name, data in photos.items() if name in text}
    return await replace_welcome_course(
        archive({"course.md": text, **named}),
        service_names=SERVICES,
        uploaded_by_user_id=by or await make_user("Менеджер"),
    )


async def newcomer(
    *services: str, joined_at: datetime = JOINED, name: str = "Новичок"
) -> WelcomeLearner:
    return WelcomeLearner(
        user_id=await make_user(name), service_keys=frozenset(services), joined_at=joined_at
    )


async def pass_steps(learner: WelcomeLearner, keys: Collection[str]) -> WelcomeRead:
    """Пройти шаги `keys` тем текстом, который показан сейчас."""
    for key in keys:
        step = await read_welcome_step(learner, key)
        result = await finish_welcome_step(learner, key, digest=step.digest)
    return result
