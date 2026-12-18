#!/usr/bin/env bash
# Разовая настройка Mac основателя (слово основателя 18.12.2026, правило 12 плана). Запускает
# основатель сам, один раз, в «Терминале» из папки репозитория: `bash ops/pool-founder-setup.sh`
# — спросит пароль Mac. Сессии эти шаги недоступны: право от имени системы и собственные
# разрешения Claude Code меняет только человек. Повторный запуск ничего не портит.
#
# Шаг 1 — Mac не засыпает на зарядке с закрытой крышкой, пока работает пул. Пулу даётся право
#   на две команды от имени системы: запретить и вернуть сон (`pmset -a disablesleep 1` и
#   `… 0`; ops/pool-awake.sh). Остальные команды sudo по-прежнему спрашивают пароль.
#   Заодно ставится служба загрузки: при каждом включении Mac она возвращает сон — запрет
#   переживает перезагрузку, и после ночного обновления macOS Mac иначе не уснул бы в сумке.
#   Отменить: `sudo rm /etc/sudoers.d/necturn-pool /Library/LaunchDaemons/com.necturn.pool-sleep-reset.plist`.
# Шаг 2 — окну с человеком staging без вопроса. В `~/.claude/settings.json` дописываются три
#   правила защитному классификатору Claude Code: что на сервере staging, а что копия отеля;
#   на staging — можно, кроме секретов; копия отеля и команды на весь сервер — только с «да»
#   основателя. Прежний файл остаётся рядом с окончанием `.bak-necturn`.
#   Отменить: вернуть файл из копии.
# `bash ops/pool-founder-setup.sh automode <файл>` — только шаг 2 над названным файлом,
# `… plist` — печать службы загрузки: тесты (tests/test_pool_founder_setup.py).

set -euo pipefail

automode() { # файл настроек Claude Code
    python3 - "$1" <<'PY'
import json
import shutil
import sys
from pathlib import Path

MARK = "Necturn 18.12.2026"
RULES = {
    "environment": (
        f"{MARK}: in the repository dikatapulta/HospitalityAIPlatform one server hosts two stacks. "
        "Staging — directory /opt/hospitality, compose project `hospitality`, staging.necturn.com — "
        "holds synthetic data only. The hotel's guest copy — directory /home/deploy/hospitality-pilot, "
        "compose project `hospitality-pilot`, app.necturn.com, with its volumes, tunnel and backups — "
        "holds live guest data and counts as production"
    ),
    "allow": (
        f"{MARK} (founder's word, rule 12 of PROJECT_EXECUTION_PLAN.md): in a session with a human — "
        "not a headless pool window — reading and changing the staging stack over ssh is allowed "
        "without asking: .env switches that are not secrets, test data and test accounts, restarts "
        "and redeploys inside /opt/hospitality"
    ),
    "soft_deny": (
        f"{MARK} (founder's word): only with the founder's explicit yes — anything on the hotel's "
        "guest copy (/home/deploy/hospitality-pilot, containers and volumes named hospitality-pilot*), "
        "any server-wide command on that server (docker system prune, docker volume rm, reboot), and "
        "writing secret values (keys, tokens, passwords) anywhere"
    ),
}

path = Path(sys.argv[1])
data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
auto = data.setdefault("autoMode", {})
changed = False
for section, rule in RULES.items():
    # Без "$defaults" список заменяет встроенный целиком — пропали бы запреты по умолчанию.
    rules = auto.setdefault(section, ["$defaults"])
    if not any(MARK in existing for existing in rules):
        rules.append(rule)
        changed = True
if not changed:
    print("Шаг 2: правила staging уже записаны — ничего не менял.")
    sys.exit(0)
if path.exists():
    shutil.copy2(path, path.with_name(path.name + ".bak-necturn"))
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(f"Шаг 2: правила staging записаны в {path}. Действуют в окнах, открытых после этого.")
PY
}

boot_plist() { # служба загрузки: вернуть сон при каждом включении Mac
    cat <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.necturn.pool-sleep-reset</string>
    <key>ProgramArguments</key>
    <array>
        <string>/usr/bin/pmset</string>
        <string>-a</string>
        <string>disablesleep</string>
        <string>0</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
</dict>
</plist>
PLIST
}

if [ "${1:-}" = plist ]; then
    boot_plist
    exit 0
fi
if [ "${1:-}" = automode ]; then
    [ $# -eq 2 ] || { echo "использование: ops/pool-founder-setup.sh automode <файл настроек>" >&2; exit 2; }
    automode "$2"
    exit 0
fi

target=/etc/sudoers.d/necturn-pool
user="${SUDO_USER:-$USER}"
if [[ ! "$user" =~ ^[a-z_][a-z0-9_-]*$ ]]; then
    echo "Имя пользователя Mac «${user}» не подходит для правила sudo — покажи это сообщение окну Claude." >&2
    exit 2
fi

tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT
printf '%s\n' "${user} ALL=(root) NOPASSWD: /usr/bin/pmset -a disablesleep 0, /usr/bin/pmset -a disablesleep 1" >"$tmp"

echo "Шаг 1: нужен пароль Mac. Пулу даётся право только на две команды — запретить и вернуть сон."
# Проверка до установки: файл с ошибкой в /etc/sudoers.d ломает sudo целиком.
sudo visudo -cf "$tmp" >/dev/null
sudo install -o root -g wheel -m 0440 "$tmp" "$target"
boot_plist >"$tmp"
sudo install -o root -g wheel -m 0644 "$tmp" /Library/LaunchDaemons/com.necturn.pool-sleep-reset.plist
if sudo -n -l /usr/bin/pmset -a disablesleep 1 >/dev/null 2>&1; then
    echo "Шаг 1: готово. Пока работает пул и Mac на зарядке, он не уснёт и с закрытой крышкой (make pool, строка «сон Mac»)."
else
    echo "Шаг 1: правило записано, но не действует — покажи это сообщение окну Claude." >&2
    exit 1
fi

automode "$HOME/.claude/settings.json"
echo "Всё. Больше этот скрипт запускать не нужно."
