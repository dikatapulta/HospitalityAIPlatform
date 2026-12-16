# Образ приложения — один файл, две цели (P-12: один канонический способ).
#   base       — общий слой: зависимости рантайма + установленный пакет.
#   dev        — + dev-инструменты и --reload; используется docker-compose.yml (Task 0004).
#   production — самодостаточный образ без volume/reload; собирается в CI и катится
#                на staging (Task 0006). Это цель по умолчанию: `docker build` без
#                --target собирает production.
#
# Сборка dev: docker compose ... build app        (compose задаёт target: dev)
# Сборка prod: docker build -f ops/Dockerfile --target production .
#
# Оба CMD запускают uvicorn с --no-proxy-headers (issue #207): у uvicorn эта
# прослойка включена ПО УМОЛЧАНИЮ и подменяет адрес клиента значением из
# X-Forwarded-For, которое присылает кто угодно; настоящий адрес приложение
# берёт само из CF-Connecting-IP с проверкой соседа по сокету — почему именно
# так, написано в src/hospitality/shared/clientip.py. Флаг стоит в образе, а не
# только в ops/deploy/docker-compose.staging.yml, потому что command в compose
# переопределяет CMD целиком: любой запуск без такого override (локальный
# ops/docker-compose.yml, будущий прод) иначе поднялся бы с прослойкой.
#
# Базовый образ — тег и дайджест (#186): тег говорит человеку, что внутри,
# дайджест (`@sha256:…`) фиксирует ровно одну сборку этого тега. Голый тег
# `3.12-slim` Docker Hub пересобирает под тем же именем (новый Debian, патч
# Python), и каждая сборка CI молча брала, что лежит там в этот момент, —
# та же дыра, что ADR-026 закрыл для Python-пакетов. Новый дайджест приносит
# PR Dependabot (блок `docker` в .github/dependabot.yml); руками его не правят.
# Переход на другой минор Python — отдельный осознанный PR: тег здесь,
# `python-version` в .github/workflows/ci.yml и игнор в dependabot.yml
# меняются вместе (tests/test_docker_base_image_pin.py).
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS base
WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    UV_NO_CACHE=1
# Зависимости — строго по uv.lock (#305, ADR-026): в образе ровно те версии,
# что прошли CI, а не то, что лежало на PyPI в день сборки.
COPY pyproject.toml uv.lock ./
COPY ops/install-deps.sh ./ops/install-deps.sh
COPY src ./src
# Миграции — часть образа: деплой запускает `alembic upgrade head` в контейнере
# приложения (ops/deploy/deploy.sh, Task 0009) — БД staging не открыта наружу.
COPY alembic.ini ./
COPY alembic ./alembic
# Юридические тексты — часть образа: страница /legal/privacy отдаёт политику
# из docs/legal/privacy-policy.md в рантайме (spec 0029 §2), а на неё ссылается
# обязательный текст согласия гостя. Без этого COPY ссылка ведёт в 500.
COPY docs/legal ./docs/legal
# Каталог ошибок — часть образа: команда `hospitality.tools.incident` (spec 0097)
# запускается в контейнере на сервере и подставляет статьи кодов в черновик отчёта.
COPY docs/runbooks/errors.md ./docs/runbooks/errors.md
# Профили онбординга — часть образа: команда `hospitality.tools.onboard_tenant`
# (issue #123) запускается внутри контейнера на staging/проде и читает состав
# служб отеля из файла. Без этого COPY онбординг требовал бы заливки файла на
# сервер руками.
COPY ops/onboarding ./ops/onboarding
RUN ./ops/install-deps.sh runtime
# Проверки конфигурации — ДО запуска любой команды образа (issue #267):
# ENTRYPOINT прогоняет src/hospitality/preflight.py и лишь потом exec'ает CMD
# (или command из compose, который CMD переопределяет целиком). Без этого шага
# fail-fast ронял только рабочий процесс, а супервизор uvicorn (--reload у dev,
# до #53 и --workers у production) переживал смерть ребёнка и перезапускал его в
# цикле — контейнер числился живым. Подробности — в самом entrypoint.sh.
# ENTRYPOINT стоит в base: обе цели ниже наследуют его вместе со своим CMD.
COPY ops/entrypoint.sh ./ops/entrypoint.sh
RUN chmod 755 ./ops/entrypoint.sh
ENTRYPOINT ["/app/ops/entrypoint.sh"]

# --- dev: hot-reload для локальной среды ------------------------------------
# Установка editable + dev-зависимостей поверх base; исходники монтируются
# volume'ом (docker-compose.yml), поэтому --reload видит правки без пересборки.
FROM base AS dev
RUN ./ops/install-deps.sh dev
CMD ["uvicorn", "hospitality.app:app", "--reload", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"]

# --- production: то, что бежит на staging/проде -----------------------------
# Без volume и без --reload: код уже внутри образа (COPY + pip install в base).
# Непривилегированный пользователь — контейнер не работает от root.
FROM base AS production
# Каталог тома файлов (spec 0047, ADR-022) создаётся в образе с владельцем
# appuser: пустой именованный том при первом монтировании получает права
# каталога образа, иначе корень тома принадлежал бы root и приложение не
# смогло бы писать (/health/ready → file_storage: error).
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /var/lib/hospitality/files \
    && chown appuser:appuser /var/lib/hospitality/files \
    && chmod 700 /var/lib/hospitality/files
USER appuser
EXPOSE 8000
# Один процесс uvicorn, без --workers (issue #53, spec 0018 §2): реестр Prometheus
# живёт в памяти процесса, и при двух воркерах /metrics отдавал бы счётчики
# случайного из них — алертер видел бы половину 5xx. Второй воркер возвращается
# только вместе с multiprocess-реестром; держит это tests/test_single_uvicorn_process.py.
CMD ["uvicorn", "hospitality.app:app", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"]
