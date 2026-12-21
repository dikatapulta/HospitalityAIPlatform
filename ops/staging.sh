#!/usr/bin/env bash
# Staging безголовым окнам пула — через ограничитель (#1656, правило 12 плана исполнения).
#
#   ops/staging.sh status                    сервисы staging: docker compose ps
#   ops/staging.sh logs <сервис> [строк]     журнал сервиса: последние строки (200, не больше 5000)
#   ops/staging.sh env                       имена переменных .env staging — без значений
#   ops/staging.sh set <ИМЯ> <значение>      записать в .env переменную, которая не секрет
#   ops/staging.sh apply                     применить .env: docker compose up -d --wait
#   ops/staging.sh tool <модуль> [аргументы] python -m hospitality.tools.<модуль> в контейнере app
#
# Копия отеля с данными живых гостей стоит на том же сервере, под тем же пользователем SSH
# (docs/runbooks/pilot-copy.md, «Что это и где живёт»). Поэтому границу держит этот скрипт,
# а не классификатор: окну разрешён только он (ops/pool-worker-settings.json). Каждая команда
# на сервере начинается с `cd /opt/hospitality` и называет проект и compose-файл staging явно —
# ни каталог копии, ни её проект, тома, туннель и бэкапы отсюда не назвать. Команд на весь
# сервер (prune, volume rm, перезагрузка) в перечне нет. Всё, что приходит от окна, сверяется
# с белым списком символов, а аргументы `tool` уходят в одинарных кавычках: в команду сервера
# они попадают данными, не кодом.
#
# Секреты вводит только основатель: имя с KEY, TOKEN, SECRET, PASS, DSN, URL и подобными — отказ;
# имя пути (_FILE, _DIR, _PATH) — отказ: путь можно навести на файлы копии (туннель, бэкапы);
# COMPOSE_* — отказ: COMPOSE_PROJECT_NAME увёл бы деплой staging на проект копии; *_MEM_LIMIT /
# *_CPUS — отказ: память сервера общая с копией. Антивирус на staging не включает никто — ни
# COMPOSE_PROFILES, ни VIRUS_SCAN_BACKEND и CLAMAV_*: ClamAV берёт 1,2–2,4 ГБ (pilot-copy.md,
# «Документы гостя для АВР»), он — на сервере гостиницы (#1406, слово основателя 18.12, PR #1669).
# *BUDGET* и SENTRY_ENVIRONMENT — отказ: потолок трат
# модели и метка алертов staging. `tool` идёт с пустыми ключами провайдеров модели: платный
# прогон — только ops/paid-run.sh. `set` и `apply` ждут замок деплоя (.deploy.lock, #286): .env переписывает
# и деплой из CI.
#
# Коды выхода: 2 — отказ или ошибка вызова (на сервер ничего не ушло); иначе — код команды
# на сервере. Тесты — tests/test_staging_script.py (поддельный ssh исполняет команду в tmp).

set -euo pipefail

STAGING_DIR=/opt/hospitality
COMPOSE="docker compose -p hospitality -f docker-compose.staging.yml --env-file .env"
LOCK="flock -w 600 .deploy.lock"
# Ключи провайдеров модели — пустыми в `tool`: без ключа шлюз не платит (Mock). Новый провайдер
# в docker-compose.staging.yml — строка здесь; сверку держит тест.
NO_PAID_KEYS="-e ANTHROPIC_API_KEY= -e OPENAI_API_KEY="
LOGS_DEFAULT=200
LOGS_MAX=5000

refuse() {
    echo "staging.sh: отказ — $*" >&2
    exit 2
}

usage() {
    sed -n '3,9p' "$0" | sed 's/^# \{0,1\}//' >&2
    exit 2
}

# Причина отказа для имени переменной; пусто — имя можно писать.
name_refusal() {
    local name="$1"
    if [[ ! "$name" =~ ^[A-Z][A-Z0-9_]{0,63}$ ]]; then
        echo "имя переменной — латиница в верхнем регистре, цифры и _, а не «${name}»"
    elif [[ "$name" == COMPOSE_PROFILES || "$name" == VIRUS_SCAN_BACKEND || "$name" == CLAMAV_* ]]; then
        echo "${name}: антивирус на staging не включается — только на сервере гостиницы вместе с вложениями (#1406, слово основателя 18.12)"
    elif [[ "$name" =~ (KEY|TOKEN|SECRET|PASS|PWD|DSN|URL|CRED|PRIVATE|AUTH|CERT|SALT) ]]; then
        echo "${name} — секрет или адрес с секретом: значение вводит только основатель"
    elif [[ "$name" =~ _(FILE|DIR|PATH)$ ]]; then
        echo "${name} — путь на сервере: его можно навести на файлы копии отеля, только окно с человеком"
    elif [[ "$name" == COMPOSE_* || "$name" == DOCKER_* ]]; then
        echo "${name} меняет сам docker compose (проект, файлы, профили сервисов) — только окно с человеком"
    elif [[ "$name" =~ _(MEM_LIMIT|CPUS)$ ]]; then
        echo "${name} — ресурсы сервера, общего с копией отеля: только окно с человеком"
    elif [[ "$name" == *BUDGET* ]]; then
        echo "${name} — потолок трат модели на staging: только окно с человеком (платный прогон окна — ops/paid-run.sh)"
    elif [ "$name" = SENTRY_ENVIRONMENT ]; then
        echo "SENTRY_ENVIRONMENT отличает алерты staging от алертов копии отеля — только окно с человеком"
    elif [ "$name" = APP_IMAGE ]; then
        echo "APP_IMAGE пишет деплой: образ staging меняет выкладка из CI"
    fi
}

value_refusal() {
    local value="$1"
    if [ "${#value}" -gt 200 ]; then
        echo "значение длиннее 200 символов"
    elif [[ ! "$value" =~ ^[A-Za-z0-9._,:@%+=/-]*$ ]]; then
        echo "в значении только латиница, цифры и . _ , : @ % + = / - (кавычка, пробел, \$, перевод строки — нельзя)"
    elif [[ "$value" == /* || "$value" == *..* || "$value" == *hospitality-pilot* ]]; then
        echo "значение похоже на путь на сервере — его можно навести на файлы копии отеля"
    fi
}

# Аргумент для shell сервера: в одинарных кавычках, ' внутри — как '\''.
quote() {
    local q="'\\''"
    printf "'%s'" "${1//\'/$q}"
}

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
action="${1:-}"
[ $# -gt 0 ] && shift

# Сначала — вся проверка входа: отказ не должен открывать соединение.
case "$action" in
status | env | apply)
    [ $# -eq 0 ] || usage
    ;;
logs)
    [ $# -ge 1 ] && [ $# -le 2 ] || usage
    service="$1"
    lines="${2:-$LOGS_DEFAULT}"
    [[ "$service" =~ ^[a-z][a-z0-9_-]{0,30}$ ]] || refuse "сервис — имя из docker-compose.staging.yml (app, worker, db…), а не «${service}»"
    [[ "$lines" =~ ^[1-9][0-9]{0,3}$ ]] && [ "$lines" -le "$LOGS_MAX" ] ||
        refuse "строк — число от 1 до ${LOGS_MAX}, а не «${lines}»"
    ;;
set)
    [ $# -eq 2 ] || usage
    name="$1"
    value="$2"
    why="$(name_refusal "$name")"
    [ -z "$why" ] || refuse "$why"
    why="$(value_refusal "$value")"
    [ -z "$why" ] || refuse "$why"
    ;;
tool)
    [ $# -ge 1 ] || usage
    module="$1"
    shift
    [[ "$module" =~ ^[a-z][a-z0-9_]{0,63}$ ]] ||
        refuse "модуль — имя файла из src/hospitality/tools без .py (seed, staff_bootstrap…), а не «${module}»"
    [ -f "$ROOT/src/hospitality/tools/${module}.py" ] ||
        refuse "в src/hospitality/tools нет ${module}.py"
    args=""
    for arg in "$@"; do
        [[ "$arg" != *[[:cntrl:]]* ]] || refuse "в аргументе — перевод строки или другой управляющий символ"
        args+=" $(quote "$arg")"
    done
    ;;
*)
    usage
    ;;
esac

# Адрес и ключ staging — из .env основной папки: в копии окна пула его нет.
main_dir="$ROOT"
if common="$(git -C "$ROOT" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)"; then
    main_dir="$(dirname "$common")"
fi
cd "$main_dir"
STAGING_SSH_BATCH="${STAGING_SSH_BATCH:-1}" # без человека у терминала: ни пароля, ни вечного ожидания
# shellcheck source=ops/staging-ssh-lib.sh
source "$ROOT/ops/staging-ssh-lib.sh"

on_staging() { # команда сервера — только внутри каталога staging
    staging_ssh "cd $STAGING_DIR && $1" </dev/null
}

case "$action" in
status)
    on_staging "$COMPOSE ps --all"
    ;;
logs)
    on_staging "$COMPOSE logs --no-color --timestamps --tail $lines $service"
    ;;
env)
    # Сервер отдаёт имя и 1/0 — задано ли значение; значения не покидают сервер.
    on_staging "awk -F= '/^[A-Za-z_][A-Za-z0-9_]*=/ { print \$1, (length(\$0) > length(\$1) + 1) }' .env" |
        while read -r var filled; do
            note=""
            [ "$filled" = 1 ] || note="  (пусто)"
            [ -z "$(name_refusal "$var")" ] || note+="  — секрет, путь или деплой: set откажет"
            echo "${var}${note}"
        done
    ;;
set)
    # Как деплой: копия с правами .env (cp -p), правка, подмена одним mv — под замком деплоя.
    on_staging "$LOCK sh -c 'cp -p .env .env.staging-sh && { grep -v \"^$name=\" .env || true; echo \"$name=$value\"; } > .env.staging-sh && mv .env.staging-sh .env'"
    echo "staging.sh: ${name} записано в .env staging; в силу — ops/staging.sh apply" >&2
    ;;
apply)
    on_staging "$LOCK $COMPOSE up -d --wait --wait-timeout 120"
    ;;
tool)
    on_staging "$COMPOSE exec -T $NO_PAID_KEYS app python -m hospitality.tools.${module}${args}"
    ;;
esac
