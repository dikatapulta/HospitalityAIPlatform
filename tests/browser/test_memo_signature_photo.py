"""«Загрузить фото подписи» против `live` (spec 0077 §4.1, #1881).

Найти подпись на снимке, убрать тень и бумагу умеет только скрипт страницы: тест сервера этого
не видит. Снимок рисуется здесь — выдуманный росчерк ручкой на листе с тенью, на тёмном столе.
"""

from __future__ import annotations

import math
from pathlib import Path

import pytest
from PIL import Image, ImageChops, ImageDraw, ImageFilter

from hospitality.platform.models import StaffRole
from tests.browser.chrome import Tab
from tests.browser.live import Live
from tests.test_staff_auth import PASSWORD, create_staff_user, unique_login

pytestmark = pytest.mark.browser

SIZE = (1600, 1200)
# Где на снимке росчерк: рамка обязана лечь вокруг него.
LEFT, TOP, RIGHT, BOTTOM = 500, 420, 1000, 620
FILE = "[data-photo-file]"
STATUS = "[data-sample-status]"
SAVE = "[data-pad-save]"
# Чернила и бумага в рисунке, который уйдёт на сервер: доля плотных и прозрачных точек, цвета.
RESULT = """(() => { const c = document.querySelector("[data-photo-result]");
  const d = c.getContext("2d").getImageData(0, 0, c.width, c.height).data;
  let ink = 0, empty = 0;
  for (let i = 3; i < d.length; i += 4) { if (d[i] > 200) ink += 1; if (d[i] < 20) empty += 1; }
  const all = d.length / 4;
  return { width: c.width, height: c.height, ink: ink / all, empty: empty / all }; })()"""


def _photo(path: Path, *, signed: bool = True, turn: int | None = None) -> str:
    """Лист на тёмном столе: слева светло, по диагонали — тень от телефона."""
    photo = Image.new("RGB", SIZE, (74, 50, 34))
    ImageDraw.Draw(photo).polygon(
        [(90, 60), (1520, 90), (1490, 1200), (120, 1200)], (232, 228, 218)
    )
    if signed:
        span = RIGHT - LEFT
        points = [
            (LEFT + span * t / 300, (TOP + BOTTOM) / 2 + (BOTTOM - TOP) / 2 * math.sin(t / 14))
            for t in range(301)
        ]
        ImageDraw.Draw(photo).line(points, fill=(28, 44, 120), width=7, joint="curve")
    shadow = Image.new("L", SIZE, 255)
    ImageDraw.Draw(shadow).polygon([(1600, 100), (1600, 1200), (300, 1200)], 120)
    shadow = shadow.filter(ImageFilter.GaussianBlur(60))
    photo = ImageChops.multiply(photo, Image.merge("RGB", (shadow, shadow, shadow)))
    exif = Image.Exif()
    if turn == 6:  # телефон держали боком: точки повёрнуты, а как смотреть — в метке
        photo = photo.transpose(Image.Transpose.ROTATE_90)
        exif[0x0112] = 6
    photo.save(path, "JPEG", quality=88, exif=exif)
    return str(path)


def _open_signature(tab: Tab, live: Live) -> None:
    """Новый сотрудник: образца ещё нет, поэтому пароль при сохранении не нужен."""
    login = unique_login()

    async def create() -> None:
        await create_staff_user(
            login, tenant_id=live.tenant_id, role=StaffRole.STAFF, display_name="Дана"
        )

    live.check(create)
    page = f"{live.base}/staff/{live.slug}"
    tab.forget(live.base)
    tab.goto(f"{page}/login")
    tab.type("#login", login)
    tab.type("#password", PASSWORD)
    tab.tap('button[type="submit"]')
    tab.wait('!location.pathname.endsWith("/login") && document.readyState === "complete"')
    tab.goto(f"{page}/memos/signature")
    _tap(tab, '[data-sample-way="photo"]')
    tab.wait("!document.querySelector('[data-way-box=\"photo\"]').hidden")


def _tap(tab: Tab, selector: str) -> None:
    """Сначала — на середину экрана: у края кнопку накрывает нижняя панель разделов."""
    tab.eval(f"document.querySelector('{selector}').scrollIntoView({{block: 'center'}}); 1")
    tab.tap(selector)


def _status(tab: Tab) -> str:
    text: str = tab.eval(f"document.querySelector('{STATUS}').textContent")
    return text


@pytest.mark.parametrize("turn", [None, 6])
def test_photo_with_a_shadow_becomes_a_clean_signature(
    tab: Tab, live: Live, tmp_path: Path, turn: int | None
) -> None:
    _open_signature(tab, live)
    tab.upload(FILE, _photo(tmp_path / "photo.jpg", turn=turn))
    tab.wait("!document.querySelector('[data-photo-edit]').hidden")
    assert _status(tab) == ""
    # Снимок стоит прямо и у повёрнутого: лист шире, чем выше.
    assert tab.eval("(() => { const s = document.querySelector('[data-photo-stage]');"
                    " return s.width > s.height; })()")  # fmt: skip

    made = tab.eval(RESULT)
    # Обрезано по росчерку, а не по листу: его форма, примерно 500 на 200 точек снимка.
    assert made["width"] / made["height"] == pytest.approx(
        (RIGHT - LEFT) / (BOTTOM - TOP), rel=0.12
    )
    # Чернила — линия, всё прочее прозрачно: ни тени, ни бумаги, ни стола.
    assert 0.03 < made["ink"] < 0.25 and made["empty"] > 0.7

    # Слабее очистка — линия не тоньше, чем при сильной.
    inks = []
    for clean in (0, 100):
        tab.eval(
            f"(() => {{ const r = document.querySelector('[data-photo-clean]'); r.value = {clean};"
            " r.dispatchEvent(new Event('input', { bubbles: true })); })()"
        )
        tab.sleep(0.4)
        inks.append(tab.eval(RESULT)["ink"])
    assert inks[0] >= inks[1] > 0.02

    _tap(tab, SAVE)
    tab.wait("document.querySelector('.memo-sample-photo img')")
    tab.wait("document.querySelector('.memo-sample-photo img').naturalWidth > 300")
    assert _status(tab) == "Образец сохранён."


def test_frame_is_moved_by_a_finger(tab: Tab, live: Live, tmp_path: Path) -> None:
    """Угол рамки тянут — в подпись попадает меньше; пустое место рамкой — отказ до отправки."""
    _open_signature(tab, live)
    tab.upload(FILE, _photo(tmp_path / "photo.jpg"))
    tab.wait("!document.querySelector('[data-photo-edit]').hidden")
    tab.eval("document.querySelector('[data-photo-stage]').scrollIntoView({block: 'center'}); 1")
    before = tab.eval(RESULT)
    box = tab.eval(
        "(() => { const r = document.querySelector('[data-photo-stage]').getBoundingClientRect();"
        " return { x: r.left, y: r.top, scale: r.width / 1600 }; })()"
    )

    def drag(start: tuple[float, float], end: tuple[float, float]) -> None:
        for kind, at in (("touchStart", start), ("touchMove", end), ("touchEnd", None)):
            points = (
                []
                if at is None
                else [{"x": box["x"] + at[0] * box["scale"], "y": box["y"] + at[1] * box["scale"]}]
            )
            tab.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": points})
        tab.sleep(0.4)

    drag((RIGHT, BOTTOM), (LEFT + (RIGHT - LEFT) / 2, BOTTOM))
    half = tab.eval(RESULT)
    assert half["width"] / half["height"] < 0.75 * before["width"] / before["height"]

    # За середину рамка переезжает целиком — на чистую бумагу.
    drag((LEFT + 120, (TOP + BOTTOM) / 2), (LEFT + 120, 1000))
    assert _status(tab).startswith("Подписи не видно.")
    _tap(tab, SAVE)
    assert _status(tab).startswith("Подписи не видно.")
    assert not tab.eval("Boolean(document.querySelector('[data-sample-redo]'))")


def test_what_is_not_a_signature_is_explained(tab: Tab, live: Live, tmp_path: Path) -> None:
    _open_signature(tab, live)
    _tap(tab, SAVE)
    assert _status(tab) == "Сначала выберите фото подписи."
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.7")
    tab.upload(FILE, str(pdf))
    tab.wait(f"document.querySelector('{STATUS}').textContent.startsWith('PDF')")
    assert "Загрузите фото или картинку" in _status(tab)
    heic = tmp_path / "photo.heic"
    heic.write_bytes(b"\0\0\0\x18ftypheic" + b"\0" * 64)
    tab.upload(FILE, str(heic))
    tab.wait(f"document.querySelector('{STATUS}').textContent.startsWith('Этот файл')")
    tab.upload(FILE, _photo(tmp_path / "blank.jpg", signed=False))
    tab.wait(f"document.querySelector('{STATUS}').textContent.startsWith('Не нашли')")
    _tap(tab, SAVE)
    assert _status(tab).startswith("Подписи не видно.")
