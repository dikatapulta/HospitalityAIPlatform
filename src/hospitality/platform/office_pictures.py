"""Картинки Word и Excel для просмотра (spec 0077 §5.2, #1911, #1926): каждая собрана заново WebP,
одна часть файла — одна картинка, сколько бы раз на неё ни ссылались. Потолки — у `office_view`.

Исполняется только в дочернем процессе песочницы (`office_view.read_office`).
"""

from __future__ import annotations

from typing import Final

from hospitality.platform.file_content import FileRejectedError, reencode_image
from hospitality.platform.office_parts import OfficeParts, TooBigError
from hospitality.platform.office_view import IMAGES_MAX_BYTES, MAX_IMAGES

# Лист A4 на экране — около 800 точек; вдвое больше — для чётких мелких надписей на снимке.
_IMAGE_SIDE_PX: Final = 1600
_IMAGE_SOURCE_MAX_BYTES: Final = 20 * 1024 * 1024
EMU_PER_PX: Final = 9525


class Pictures:
    def __init__(self, parts: OfficeParts) -> None:
        self._parts = parts
        self.images: list[bytes] = []
        self._places: dict[str, int | None] = {}  # часть → место среди картинок

    def place(self, part: str) -> int | None:
        """Место картинки среди собранных; формат не показать (WMF, EMF) или части нет — None."""
        if part not in self._places:
            self._places[part] = self._store(part)
        return self._places[part]

    def _store(self, part: str) -> int | None:
        try:
            data = self._parts.read(part, _IMAGE_SOURCE_MAX_BYTES)
            if data is None:
                return None
            image = reencode_image(data, _IMAGE_SIDE_PX, method=2)
        except FileRejectedError:
            return None
        self.images.append(image)
        if len(self.images) > MAX_IMAGES or sum(map(len, self.images)) > IMAGES_MAX_BYTES:
            raise TooBigError("too many pictures")
        return len(self.images) - 1
