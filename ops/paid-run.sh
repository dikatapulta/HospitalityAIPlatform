#!/usr/bin/env bash
# Кошелёк платных прогонов модели (слово основателя 18.12.2026): мелкая проверка за деньги
# с баланса провайдера идёт без «да» на каждый прогон — в пределах недельного кошелька.
#
#   ops/paid-run.sh <потолок прогона, $> "<что проверяем и зачем>" -- <команда…>
#   ops/paid-run.sh status
#
# Правило — CLAUDE.md, «Платный прогон модели»; числа — здесь, там ссылка. Прогон идёт без
# вопроса, если его потолок не больше PAID_RUN_MAX_USD ($1) и сумма потолков этой недели
# (понедельник–воскресенье по часам Mac) вместе с ним не больше PAID_WEEK_USD ($10). Иначе
# скрипт отказывает кодом 3, и прогон идёт прежним порядком: план, цена, явное «да» основателя.
# Потолок называет окно по прайс-листу шлюза (MODEL_PRICING_USD_PER_MTOK) — это обещание:
# дошёл до него — остановился и отчитался, как и с названной основателю суммой.
#
# Принятый прогон — строкой в книге `платные-прогоны.local` в основной папке, рядом с журналом
# окон (под .gitignore): неделя, время, потолок, что, команда — через табуляцию. Строка пишется
# до запуска: упавший прогон тоже мог потратить. Тесты — tests/test_paid_run.py.

set -euo pipefail

WEEK_USD="${PAID_WEEK_USD:-10}"
RUN_MAX_USD="${PAID_RUN_MAX_USD:-1}"

die() { echo "paid-run: $*" >&2; exit 2; }

ledger_path() {
    if [ -n "${PAID_LEDGER:-}" ]; then echo "$PAID_LEDGER"; return 0; fi
    local common
    common="$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" || return 1
    echo "$(dirname "$common")/платные-прогоны.local"
}

week() { date '+%G-W%V'; } # неделя ISO: с понедельника

spent() { # книга неделя → сумма потолков недели
    if [ ! -f "$1" ]; then echo "0.00"; return 0; fi
    awk -F'\t' -v w="$2" '$1 == w { s += $3 } END { printf "%.2f\n", s + 0 }' "$1"
}

fits() { awk -v a="$1" -v b="$2" 'BEGIN { exit !(a + 0 <= b + 0) }'; } # a <= b

refuse() {
    echo "paid-run: $* — этот прогон только по явному «да» основателя: план, число вызовов и цена (CLAUDE.md, «Платный прогон модели»)" >&2
    exit 3
}

LEDGER="$(ledger_path)" || die "не нашёл основную папку репозитория для книги прогонов"

if [ "${1:-}" = status ]; then
    echo "Кошелёк платных прогонов: за неделю $(week) занято \$$(spent "$LEDGER" "$(week)") из \$${WEEK_USD}; один прогон — не дороже \$${RUN_MAX_USD}"
    if [ -f "$LEDGER" ]; then awk -F'\t' -v w="$(week)" '$1 == w { printf "  %s  $%s  %s\n", $2, $3, $4 }' "$LEDGER"; fi
    exit 0
fi

if [ $# -lt 4 ] || [ "$3" != -- ]; then
    die "использование: ops/paid-run.sh <потолок, \$> \"<что и зачем>\" -- <команда…>  |  ops/paid-run.sh status"
fi
ceiling="$1"
what="$(printf '%s' "$2" | tr '\t\n' '  ')"
shift 3
if [[ ! "$ceiling" =~ ^[0-9]+(\.[0-9]{1,2})?$ ]] || fits "$ceiling" 0; then
    die "потолок — число долларов больше нуля, например 0.35, а не «${ceiling}»"
fi
[ -n "$what" ] || die "назови, что проверяем и зачем: строка идёт в книгу прогонов"

if ! fits "$ceiling" "$RUN_MAX_USD"; then
    refuse "прогон с потолком \$${ceiling} дороже \$${RUN_MAX_USD}"
fi
now_week="$(week)"
used="$(spent "$LEDGER" "$now_week")"
total="$(awk -v a="$used" -v b="$ceiling" 'BEGIN { printf "%.2f", a + b }')"
if ! fits "$total" "$WEEK_USD"; then
    refuse "кошелёк недели: занято \$${used} из \$${WEEK_USD}, с этим прогоном вышло бы \$${total}"
fi

printf '%s\t%s\t%s\t%s\t%s\n' "$now_week" "$(date '+%Y-%m-%d %H:%M')" "$ceiling" "$what" \
    "$(printf '%s' "$*" | tr '\t\n' '  ' | cut -c1-200)" >>"$LEDGER"
echo "paid-run: принято — потолок \$${ceiling}, за неделю занято \$${total} из \$${WEEK_USD}; дошёл до потолка — остановись и отчитайся" >&2
"$@"
