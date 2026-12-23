#!/usr/bin/env bash
# Нагрузочный прогон на локальном стенде (#1753) — запускается руками, в CI не ставится.
#
#   ops/load/run.sh                 # сборка образа, стенд, данные, прогон 25 минут, отчёт
#   LOAD_MINUTES=3 ops/load/run.sh  # короткая проба сценариев
#   LOAD_KEEP=1 ops/load/run.sh     # стенд не гасить после прогона и ошибки (посмотреть руками)
#   LOAD_RAMP="2 3 4 6" ops/load/run.sh  # после прогона — лестница: опросы в N раз чаще,
#                                        # по LOAD_RAMP_MINUTES (3) минуты на ступень
#
# Только локально: проект compose `necturn-load`, свои порты и тома в памяти. Сервер отеля
# и staging этот скрипт не трогает, модель подставная — платных вызовов нет. Mac: прогон
# занимает docker почти целиком, рядом — не больше одного окна пула.
# Итоги — в $LOAD_OUT (по умолчанию /tmp/necturn-load): report.md, samples.jsonl,
# client.json; что значат числа — ops/load/README.md.
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/../.." && pwd)
OUT=${LOAD_OUT:-/tmp/necturn-load}
MINUTES=${LOAD_MINUTES:-25}
IMAGE=necturn-load-app:local
mkdir -p "$OUT"
rm -f "$OUT"/ramp-*.json "$OUT"/ramp-*.log  # ступени прошлого прогона отчёт принял бы за свои
chmod 777 "$OUT"  # контейнеры пишут сюда от своего пользователя (uid 10001)
ENV_FILE="$OUT/stand.env"
if [ ! -f "$ENV_FILE" ]; then
    # Значения одноразового стенда: случайные, живут в /tmp, нигде больше не нужны.
    (
        umask 077
        {
            echo "POSTGRES_USER=hospitality"
            echo "POSTGRES_PASSWORD=$(openssl rand -hex 16)"
            echo "POSTGRES_DB=hospitality"
            echo "SERVICE_TOKEN=$(openssl rand -hex 16)"
            echo "FILE_ENCRYPTION_KEY=$(openssl rand -base64 32)"
            echo "APP_IMAGE=$IMAGE"
            echo "CLOUDFLARED_CREDS_FILE=/dev/null"  # туннеля у стенда нет, файл требует строка compose
        } >"$ENV_FILE"
    )
fi

compose() {
    LOAD_OUT="$OUT" docker compose -p necturn-load \
        --project-directory "$ROOT/ops/deploy" --env-file "$ENV_FILE" \
        -f "$ROOT/ops/deploy/docker-compose.staging.yml" \
        -f "$ROOT/ops/load/docker-compose.load.yml" "$@"
}

sql() {
    compose exec -T db psql -U hospitality -d hospitality -At -c "$1"
}

# Стенд гаснет и при ошибке посреди прогона: иначе он держит память docker на Mac.
SAMPLER=
cleanup() {
    [ -z "$SAMPLER" ] || kill "$SAMPLER" 2>/dev/null || true
    compose logs --no-color app worker >"$OUT/containers.log" 2>&1 || true
    [ "${LOAD_KEEP:-0}" = 1 ] || compose down --remove-orphans
}
trap cleanup EXIT

if [ "${LOAD_SKIP_BUILD:-0}" != 1 ]; then
    echo "==> Образ $IMAGE (цель production, как у копии)"
    docker build -q -f "$ROOT/ops/Dockerfile" --target production -t "$IMAGE" "$ROOT" >/dev/null
fi

echo "==> Стенд: база, Redis, поддельный Telegram"
compose up -d --wait db redis telegram
echo "==> Миграции и данные"
compose run --rm --no-deps app alembic upgrade head
compose run --rm --no-deps -e SENTRY_ENVIRONMENT=dev app python -m hospitality.tools.seed
compose run --rm --no-deps app python -m ops.load.seed_load --out /load-out/seed.json
compose up -d --wait app worker

echo "==> Замеры каждые 10 с → $OUT/samples.jsonl"
: >"$OUT/samples.jsonl"
"$ROOT/ops/load/sample.sh" "$OUT/samples.jsonl" &
SAMPLER=$!

echo "==> Прогон: $MINUTES мин"
compose run --rm --no-deps loadclient --seed /load-out/seed.json --minutes "$MINUTES" \
    --out /load-out/client.json --base-url http://app:8000 --telegram-url http://telegram:8081

# Ступень лестницы — два клиента по половине нагрузки: один процесс Python упирается
# в ядро около 250 опросов в секунду, и выше мерил бы себя, а не app.
for factor in ${LOAD_RAMP:-}; do
    echo "==> Лестница: опросы ×$factor"
    half=$(awk "BEGIN {print $factor / 2}")
    clients=()
    for part in a b; do
        compose run --rm --no-deps loadclient --seed /load-out/seed.json --steady \
            --poll-factor "$half" --minutes "${LOAD_RAMP_MINUTES:-3}" \
            --out "/load-out/ramp-$factor-$part.json" --base-url http://app:8000 \
            --telegram-url http://telegram:8081 >"$OUT/ramp-$factor-$part.log" 2>&1 &
        clients+=($!)
    done
    wait "${clients[@]}"  # не голый wait: он ждал бы и сборщик замеров
done
kill "$SAMPLER" 2>/dev/null || true

echo "==> Сверка по базе"
sql "select substring(summary from 'LT-[0-9]+') from service_requests where summary ~ 'LT-[0-9]+'" >"$OUT/tags.txt"
sql "select substring(idempotency_key from 9) from messages where idempotency_key like 'web:msg:%'" >"$OUT/msg_keys.txt"
sql "select client_order_key from room_service_orders" >"$OUT/orders.txt"
{
    echo "requests_total $(sql 'select count(*) from service_requests')"
    echo "outbox_pending $(sql 'select count(*) from outbox_events where processed_at is null and dead_lettered_at is null')"
    echo "outbox_dead $(sql 'select count(*) from outbox_events where dead_lettered_at is not null')"
    echo "memos_approved $(sql "select count(*) from memos where status = 'approved'")"
    echo "llm_calls $(sql 'select count(*) from llm_call_log')"
} >"$OUT/db.txt"

python3 "$ROOT/ops/load/report.py" "$OUT" >"$OUT/report.md"
echo "==> Отчёт: $OUT/report.md"
