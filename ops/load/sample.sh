#!/usr/bin/env bash
# Замеры нагрузочного стенда (#1753) раз в 10 с, строкой JSON: память и процессор
# контейнеров, соединения с базой, очередь воркера. Запускает ops/load/run.sh.
set -uo pipefail

OUT=$1
while true; do
    now=$(date +%s)
    stats=$(docker stats --no-stream --format '{{.Name}} {{.MemUsage}} {{.CPUPerc}}' 2>/dev/null |
        awk '$1 ~ /^necturn-load-/ {gsub(/%/, "", $5); printf "%s\"%s\": {\"mem\": \"%s\", \"cpu\": %s}", sep, $1, $2, $5; sep=", "}')
    db=$(docker exec necturn-load-db-1 psql -U hospitality -d hospitality -At -F ' ' -c "
        select
          (select count(*) from pg_stat_activity where datname = 'hospitality'),
          (select count(*) from pg_stat_activity where datname = 'hospitality' and state = 'active'),
          (select count(*) from pg_stat_activity where datname = 'hospitality' and state like 'idle in transaction%'
             and now() - state_change > interval '1 second'),
          (select count(*) from outbox_events where processed_at is null and dead_lettered_at is null),
          coalesce((select extract(epoch from now() - min(occurred_at))::int from outbox_events
                    where processed_at is null and dead_lettered_at is null
                      and coalesce(next_attempt_at, occurred_at) <= now()), 0),
          (select count(*) from outbox_events where dead_lettered_at is not null)
    " 2>/dev/null)
    # Кто держит транзакцию без дела дольше секунды — последний запрос этой транзакции.
    docker exec necturn-load-db-1 psql -U hospitality -d hospitality -At -c "
        select $now, extract(epoch from now() - xact_start)::int, left(regexp_replace(query, '\s+', ' ', 'g'), 160)
        from pg_stat_activity where datname = 'hospitality' and state like 'idle in transaction%'
          and now() - state_change > interval '1 second'" >>"${OUT%.jsonl}-idle-tx.txt" 2>/dev/null
    read -r conns active idle_tx pending oldest dead <<<"${db:-0 0 0 0 0 0}"
    printf '{"at": %s, "containers": {%s}, "db_conns": %s, "db_active": %s, "db_idle_tx": %s, "outbox_pending": %s, "outbox_oldest_s": %s, "outbox_dead": %s}\n' \
        "$now" "$stats" "${conns:-0}" "${active:-0}" "${idle_tx:-0}" "${pending:-0}" "${oldest:-0}" "${dead:-0}" >>"$OUT"
    sleep 10
done
