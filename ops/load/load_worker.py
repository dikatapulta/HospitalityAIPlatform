"""Воркер нагрузочного стенда (#1753): боевой `hospitality.worker` с подставной моделью."""

from __future__ import annotations

from ops.load.fake_model import install

from hospitality.worker import main

if __name__ == "__main__":
    install()
    main()
