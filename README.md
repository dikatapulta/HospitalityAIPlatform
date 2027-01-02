# AI Hospitality Platform

[![CI](https://github.com/dikatapulta/HospitalityAIPlatform/actions/workflows/ci.yml/badge.svg)](https://github.com/dikatapulta/HospitalityAIPlatform/actions/workflows/ci.yml)

Мультитенантная SaaS-платформа, где AI является основным интерфейсом взаимодействия гостей отеля, персонала и внутренних сервисов. Это не чат-бот: чат — лишь один из каналов, ядро — оркестрация гостиничных процессов.

## Документация (читать в этом порядке)

1. [CLAUDE.md](CLAUDE.md) — точка входа для LLM-разработчиков: карта проекта и обязательные правила.
2. [FOUNDATION.md](FOUNDATION.md) — инженерная конституция (Architecture Freeze v1).
3. [PROJECT_EXECUTION_PLAN.md](PROJECT_EXECUTION_PLAN.md) — генеральный план строительства (фазы 0–6).
4. [PHASE0.md](PHASE0.md) — Phase 0 (Walking Skeleton, закрыта 23.07.2026), задачи 0001–0020.
5. [docs/GLOSSARY.md](docs/GLOSSARY.md) — единый словарь терминов.
6. [docs/adr/](docs/adr/) — архитектурные решения.

## Быстрый старт

```bash
make venv    # создать окружение и установить зависимости
make check   # формат + линтер + границы импортов + типы + разбор JS и shell + тесты и покрытие (то же, что CI)
```

Требуется Python 3.12+.

## Локальная среда (Docker)

```bash
make dev       # поднять Postgres+pgvector, Redis и контейнер приложения (docker compose)
make smoke     # бизнес-сценарии с живой моделью — платно, по правилу о платных прогонах (CLAUDE.md, «Правила работы»; цена — spec 0019)
make dev-down  # остановить среду
```

Требуется Docker + Docker Compose. Настройки — в `.env` (создаётся из `.env.example` автоматически при первом `make dev`); секреты в репозитории не хранятся (FOUNDATION §11).

После `make dev` приложение доступно на `http://localhost:8000`; `curl http://localhost:8000/health/ready` возвращает 200 и JSON-статусы Postgres/Redis (Task 0005).

## Staging и деплой

Merge в `main` → зелёный CI → изменение автоматически на staging (Task 0006);
merge из одних документов staging не трогает (#1057).
Деплой — рутина: собирается production-образ, пушится в GHCR, катится на VPS по SSH,
после чего прогоняется post-deploy smoke (`/health/ready`).

```bash
make deploy-staging   # выкатить main вручную (обычно не нужно — деплой идёт сам)
```

Поднять staging с нуля, откат, диагностика — [docs/runbooks/deploy.md](docs/runbooks/deploy.md).
Секреты (GitHub Secrets + `.env` на сервере) — [docs/runbooks/secrets.md](docs/runbooks/secrets.md).
Подключить отель (тенант, службы, сроки, телефон ресепшена) — [docs/runbooks/tenant-onboarding.md](docs/runbooks/tenant-onboarding.md).
Публичная страница necturn.com (`site/`, Cloudflare Pages, отдельно от приложения) — [docs/runbooks/public-site.md](docs/runbooks/public-site.md).
Пока секреты VPS не заданы, deploy-job грациозно пропускается — `main` не краснеет.

## Структура

```
src/hospitality/          # корневой пакет (имя "platform" без корня конфликтует со stdlib)
├── platform/             # kernel: тенанты, RBAC, аудит, конфигурация
├── shared/               # kernel: логирование, ошибки, события, БД
├── modules/              # доменные модули (requests, guests, ...)
├── ai/                   # композиционный слой: gateway, orchestrator, tools
├── channels/             # композиционный слой: telegram, whatsapp, email
└── integrations/         # адаптеры портов (opera, kaspi, google_maps, ...)
```

Направления зависимостей и правила границ: FOUNDATION.md §5.1, правило R-5. Границы проверяет import-linter (контракты в `pyproject.toml`, секция `[tool.importlinter]`) — нарушение слоёв не проходит CI.

## Статус

Phase 0 (Walking Skeleton) закрыта 23.07.2026 — [PHASE0.md](PHASE0.md). Сейчас — **пилот**: гости живут на платформе с 30.09.2026; что с Gate B (предпилотным закаливанием) — [PROJECT_EXECUTION_PLAN.md](PROJECT_EXECUTION_PLAN.md), раздел «Мост Phase 0 → Phase 1»; задачи — в issues майлстоуна «Пилот: первый отель». **Что делать следующим — [docs/QUEUE.md](docs/QUEUE.md)** или `make queue`: единственная очередь работ.
