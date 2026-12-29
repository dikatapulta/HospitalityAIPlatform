# Канонические команды проекта (P-12: один способ сделать вещь).
# Порядок работы: make queue → make venv → make check

VENV := .venv
BIN := $(VENV)/bin

# Голый `make` создаёт окружение, как и до появления цели queue (она первая только для читаемости).
.DEFAULT_GOAL := venv

.PHONY: queue pool worktrees-clean later founder-review decisions venv lock check audit fmt test migrate seed incident dev dev-down dev-logs test-browser smoke smoke-staging backup-fetch backup-fetch-pilot deploy-staging

queue: ## С чего начинается сессия: очередь работ (docs/QUEUE.md) + живое состояние PR и issue
	./ops/queue.sh

pool: ## Пул окон: номера, турникет, заявки, вопросы диспетчеру (docs/QUEUE.md, «Пул окон»)
	./ops/pool.sh status

worktrees-clean: ## Копии репозитория в .claude/worktrees: что удалить и почему, без удаления (удалить — ops/pool.sh clean-worktrees --yes)
	./ops/pool.sh clean-worktrees

later: ## «Потом»: архив docs/LATER.md и записи docs/later/ по дате (одна находка — один файл)
	./ops/notebook.sh later

founder-review: ## Очередь основателя: архив docs/FOUNDER_REVIEW_QUEUE.md и записи docs/founder-review/ по дате
	./ops/notebook.sh founder-review

decisions: ## «Покажи решения» (#909): «красный» список docs/founder-review/ шапками (#1058 п. 2); ALL=1 — все непросмотренные целиком; SINCE=ГГГГ-ММ-ДД — с даты
	./ops/notebook.sh decisions $(if $(ALL),--all) $(SINCE)

venv: ## Создать окружение и установить зависимости — строго по uv.lock (ADR-026)
	python3 -m venv $(VENV)
	PYTHON=$(BIN)/python ./ops/install-deps.sh dev

lock: ## Пересобрать uv.lock после правки зависимостей в pyproject.toml; поднять одну — ARGS="--upgrade-package <имя>" (ADR-026)
	$(BIN)/python -m uv lock $(ARGS)

# Тесты в два процесса (#527): CI берёт по числу ядер, а здесь окна пула делят один Mac на 8 ГБ.
# Разбор JS (#1056) зовёт node из PATH (CI ставит Node 24); годность версии шаг проверяет сам.
# Покрытие изменённых строк (#1056 п. 6) — против origin/main, с незакоммиченным: свежесть
# origin/main — `git fetch origin`; в CI база — main, с которым PR сольётся.
check: ## Полная проверка: формат + линтер + границы импортов + типы + разбор JS и shell + тесты + покрытие изменённых строк (то же, что CI)
	$(BIN)/ruff format --check src tests alembic ops
	$(BIN)/ruff check src tests alembic ops
	$(BIN)/lint-imports
	$(BIN)/mypy
	$(BIN)/python -m hospitality.tools.js_check
	git ls-files -z '*.sh' | xargs -0 $(BIN)/shellcheck
	$(BIN)/pytest -n 2
	$(BIN)/coverage xml -q -o coverage.xml
	$(BIN)/diff-cover coverage.xml -c pyproject.toml --compare-branch=origin/main --show-uncovered

# Первая проверка — рантайм, то, что едет в образ; вторая — всё окружение с dev-инструментами.
# Что значит красная каждая — комментарий job `audit` в .github/workflows/ci.yml (#184);
# там же — причина и условие снятия каждого `--ignore-vuln`.
audit: ## Известные уязвимости в зависимостях: рантайм, затем всё окружение (то же, что job `audit` в CI; нужна сеть)
	$(BIN)/python -m uv export --locked --no-emit-project --format requirements-txt --quiet --output-file $(VENV)/runtime-requirements.txt
	$(BIN)/pip-audit --desc --disable-pip --require-hashes --ignore-vuln GHSA-rr9w-vmjp-9cg9 -r $(VENV)/runtime-requirements.txt
	$(BIN)/pip-audit --desc --skip-editable --ignore-vuln GHSA-rr9w-vmjp-9cg9

fmt: ## Автоформатирование кода
	$(BIN)/ruff format src tests alembic ops
	$(BIN)/ruff check --fix src tests alembic ops

test: ## Только тесты
	$(BIN)/pytest -n 2

migrate: ## Применить миграции БД к локальной среде (make dev должен быть поднят)
	$(BIN)/alembic upgrade head

seed: ## Создать демо-тенанта Demo Hotel и его категории заявок (идемпотентно; make dev и make migrate уже выполнены)
	$(BIN)/python -m hospitality.tools.seed

# На сервере та же команда идёт внутри контейнера app, логи — через вход (docs/runbooks/alerts.md).
incident: ## Хронология запроса и черновик отчёта по correlation id (spec 0097): ID=<id> LOGS="<файлы, .gz тоже>"; черновик — incident-<ID>.md
	@test -n "$(ID)" || { echo 'Нужен correlation id: make incident ID=<id> LOGS="<файлы логов>"' >&2; exit 2; }
	@$(BIN)/python -m hospitality.tools.incident '$(ID)' $(LOGS) > 'incident-$(ID).md' || { status=$$?; rm -f 'incident-$(ID).md'; exit $$status; }
	@cat 'incident-$(ID).md'

dev: ## Поднять локальную среду одной командой: Postgres+pgvector, Redis, приложение
	@test -f .env || cp .env.example .env
	docker compose -f ops/docker-compose.yml --env-file .env up -d --build

dev-down: ## Остановить локальную среду
	docker compose -f ops/docker-compose.yml --env-file .env down

dev-logs: ## Логи локальной среды
	docker compose -f ops/docker-compose.yml --env-file .env logs -f

test-browser: ## Страницы гостя и кабинета в headless Chrome (#1751, tests/browser; нужны Google Chrome и make dev)
	$(BIN)/pytest tests/browser -m browser --no-cov

smoke: ## Smoke бизнес-сценариев против локальной среды (Task 0019; нужны make dev+migrate+seed и ANTHROPIC_API_KEY в .env)
	$(BIN)/pytest tests/smoke -m smoke --no-cov --tb=no --no-header -rN -p no:warnings

smoke-staging: ## Тот же smoke против staging (STAGING_HOST в .env; секреты подтянутся по SSH)
	./ops/smoke-staging.sh

backup-fetch: ## Забрать свежий бэкап Postgres со staging в ./backups (offsite-копия, docs/runbooks/restore.md)
	./ops/backup/fetch.sh

backup-fetch-pilot: ## То же для гостевой копии пилота: в ~/necturn-pilot-backups, 14 суток; ставит агента забора раз в час (docs/runbooks/pilot-copy.md)
	./ops/backup/fetch.sh pilot

deploy-staging: ## Выкатить main на staging вручную (Task 0006; обычно деплой идёт сам при merge)
	gh workflow run ci.yml --ref main
