# shellcheck shell=bash
# Mac не спит, пока работает пул и он на зарядке (слово основателя 18.12.2026). За 16–18.12 пул
# простоял 28 часов из 60, потому что Mac спал: 8 засыпаний из 12 — закрытая крышка, 3 — простой
# (`pmset -g log`). Подключается из ops/pool.sh после ops/pool-spawn.sh и ops/pool-supervise.sh.
# Тесты — tests/test_pool_awake.py.
#
# За сном следит отдельный процесс — сторож сна (`ops/pool.sh _awake`). Его запускает сторож
# окон, если он ещё не идёт; живёт он, пока живо окно-диспетчер, и от сети и хода сторожа окон
# не зависит: зависший запрос к GitHub не должен мешать вернуть сон, когда пул остановлен. Два слоя:
#   простой — `caffeinate -s`, пока сторож сна жив: система не засыпает сама. Флаг -s действует
#             только на зарядке. Разрешений не требует.
#   крышка  — `pmset -a disablesleep 1`: с ним Mac не засыпает и с закрытой крышкой. Нужен root,
#             поэтому основатель один раз даёт правило sudo ровно на две команды
#             (ops/pool-founder-setup.sh). Нет правила — работает только первый слой.
# Запрет сна включается только на зарядке: питание сторож сна смотрит раз в AWAKE_INTERVAL_SEC.
# На батарее он ничего не меняет (слово основателя 29.12.2026, #1905): запрет, который поставил
# сам основатель, остаётся. Остаётся и запрет, поставленный на зарядке: сняли с неё при
# работающем пуле — Mac не уснёт и в сумке, пока сон не вернут командой
# `sudo pmset -a disablesleep 0`. Питание не определилось — тоже ничего не меняется. Диспетчер
# ушёл — запрет снят, сторож сна выходит.
# Настройка pmset переживает перезагрузку: её снимает при каждой загрузке Mac служба из разового
# шага основателя (ops/pool-founder-setup.sh), а без неё — первый же вызов ops/pool.sh, когда
# пул не работает. Действует только в настоящей папке пула (или с POOL_AWAKE=1): тесты и пробы
# с другой POOL_DIR настройку Mac не трогают.

AWAKE="${POOL_AWAKE:-}"
if [ -z "$AWAKE" ]; then
    if [ "$POOL_DIR" = /tmp/necturn-windows ]; then AWAKE=1; else AWAKE=0; fi
fi
PMSET="${POOL_PMSET_BIN:-/usr/bin/pmset}"
AWAKE_SUDO="${POOL_AWAKE_SUDO-sudo -n}" # тесты дают пустую строку: фейк без sudo
AWAKE_INTERVAL_SEC="${POOL_AWAKE_INTERVAL_SEC:-10}"
AWAKE_TICKS="${POOL_AWAKE_TICKS:-}" # пусто — пока жив диспетчер (тесты дают число ходов)
AWAKE_PID="$POOL_DIR/awake.pid"

awake_on() { [ "$AWAKE" = 1 ] && [ -x "$PMSET" ]; }

awake_power() { # ac | battery | unknown
    local out
    out="$("$PMSET" -g batt 2>/dev/null)" || { echo unknown; return 0; }
    case "$out" in
    *"AC Power"*) echo ac ;;
    *"Battery Power"*) echo battery ;;
    *) echo unknown ;;
    esac
}

awake_disabled() { # 0 — сон сейчас запрещён настройкой disablesleep
    local out
    out="$("$PMSET" -g 2>/dev/null)" || return 1
    [ "$(awk '$1 == "SleepDisabled" { print $2 }' <<<"$out")" = 1 ]
}

awake_allowed() { # правило sudo основателя на месте
    if [ -z "$AWAKE_SUDO" ]; then return 0; fi
    sudo -n -l "$PMSET" -a disablesleep 1 >/dev/null 2>&1
}

# shellcheck disable=SC2086 # AWAKE_SUDO — «sudo -n» двумя словами или пусто
awake_set() { $AWAKE_SUDO "$PMSET" -a disablesleep "$1" >/dev/null 2>&1; }

awake_lid_closed() {
    local out
    out="$(ioreg -r -k AppleClamshellState -d 4 2>/dev/null)" || return 1
    case "$out" in *'"AppleClamshellState" = Yes'*) return 0 ;; esac
    return 1
}

# Пул остановлен — сон снова разрешён. На батарее с закрытой крышкой — усыпить сразу; на зарядке
# не усыплять: основатель может работать с внешним монитором при закрытой крышке.
awake_release() {
    awake_disabled || return 0
    awake_set 0 || return 0
    if [ "$(awake_power)" = battery ] && awake_lid_closed; then
        "$PMSET" sleepnow >/dev/null 2>&1 || true
    fi
}

awake_tick() { # ход сторожа сна: на зарядке — не спать и с закрытой крышкой, иначе ничего не менять
    [ "$(awake_power)" = ac ] || return 0
    if ! awake_disabled; then awake_set 1 || true; fi
}

awake_hold() { # старт сторожа окон: поднять сторожа сна, если его нет
    awake_on || return 0
    if alive "$(cat "$AWAKE_PID" 2>/dev/null || true)"; then return 0; fi
    detach bash "$SELF" _awake
}

cmd_awake_watch() { # внутренняя: сторож сна — пока жив диспетчер
    awake_on || return 0
    local ticks=0
    printf '%s\n' "$$" >"$AWAKE_PID"
    if command -v caffeinate >/dev/null 2>&1; then
        (caffeinate -s -w "$$" </dev/null >/dev/null 2>&1 &)
    fi
    while dispatcher_alive; do
        awake_tick
        ticks=$((ticks + 1))
        if [ -n "$AWAKE_TICKS" ] && [ "$ticks" -ge "$AWAKE_TICKS" ]; then break; fi
        sleep "$AWAKE_INTERVAL_SEC"
    done
    if ! dispatcher_alive; then awake_release; fi
    rm -f "$AWAKE_PID"
}

awake_fix() { # любой вызов ops/pool.sh: пул не работает, а сон запрещён — вернуть
    awake_on || return 0
    if dispatcher_alive; then return 0; fi # сторожа сна поднимет сторож окон — не усыплять под пулом
    awake_release
}

awake_status() { # строка make pool; на батарее — что есть на деле, чей бы ни был запрет
    awake_on || return 0
    if [ "$(awake_power)" = battery ]; then
        if awake_disabled; then
            echo "    сон Mac: на батарее, не засыпает и с закрытой крышкой; вернуть сон: sudo pmset -a disablesleep 0"
        else
            echo "    сон Mac: на батарее, засыпает как обычно"
        fi
    elif ! awake_allowed; then
        echo "    сон Mac: на зарядке не засыпает сам, но закрытая крышка усыпляет — один раз: bash ops/pool-founder-setup.sh"
    else
        echo "    сон Mac: на зарядке — пул не засыпает, крышку можно закрывать"
    fi
}
