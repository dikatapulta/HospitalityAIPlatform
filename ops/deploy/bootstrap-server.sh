#!/usr/bin/env bash
# Разовая подготовка чистого VPS под staging (Task 0006, FOUNDATION §10.11).
# Идемпотентен: повторный запуск ничего не ломает. Для Debian/Ubuntu.
# Полная процедура (создать сервер, ключи, секреты) — docs/runbooks/deploy.md.
#
#   sudo DEPLOY_USER=deploy ./bootstrap-server.sh
set -euo pipefail

DEPLOY_USER="${DEPLOY_USER:-deploy}"
DEPLOY_DIR="${DEPLOY_DIR:-/opt/hospitality}"

if [ "$(id -u)" -ne 0 ]; then
    echo "Запускать от root (sudo)." >&2
    exit 1
fi

echo "==> Ставлю Docker Engine + compose-плагин (официальный скрипт)..."
if ! command -v docker >/dev/null 2>&1; then
    curl -fsSL https://get.docker.com | sh
fi

echo "==> Ставлю age — шифрование бэкапов БД (issue #81, spec 0024)..."
# Без age бэкап не создаётся вовсе (fail-closed), поэтому ставим сразу при
# подготовке сервера. apt — основной путь (Ubuntu 24.04+/Debian 13+); если
# пакета нет, кладём статический бинарник из релиза (sha256 сверяется; хеш —
# для linux-amd64, на другой архитектуре `age --version` ниже упадёт заметно).
AGE_VERSION="1.3.1"
AGE_SHA256="bdc69c09cbdd6cf8b1f333d372a1f58247b3a33146406333e30c0f26e8f51377"
if ! command -v age >/dev/null 2>&1; then
    if ! (apt-get update -qq && apt-get install -y age); then
        echo "    apt-пакета age нет — ставлю статический бинарник v$AGE_VERSION..."
        tmp="$(mktemp -d)"
        curl -fsSL -o "$tmp/age.tgz" \
            "https://github.com/FiloSottile/age/releases/download/v$AGE_VERSION/age-v$AGE_VERSION-linux-amd64.tar.gz"
        echo "$AGE_SHA256  $tmp/age.tgz" | sha256sum -c -
        tar -xzf "$tmp/age.tgz" -C "$tmp"
        install -m 0755 "$tmp/age/age" /usr/local/bin/age
        rm -rf "$tmp"
    fi
fi
age --version

echo "==> Создаю пользователя деплоя '$DEPLOY_USER' (без пароля, только ключ)..."
if ! id "$DEPLOY_USER" >/dev/null 2>&1; then
    useradd --create-home --shell /bin/bash "$DEPLOY_USER"
fi
usermod -aG docker "$DEPLOY_USER"   # чтобы деплой работал с docker без sudo

echo "==> Готовлю каталог деплоя $DEPLOY_DIR..."
mkdir -p "$DEPLOY_DIR"
# Каталог бэкапов — до chown: иначе на новом сервере его может первым создать
# демон Docker (bind-mount алертера, если deploy.sh не дошёл до снимка) — с
# владельцем root, и backup.sh под deploy не запишет ни одного дампа (#289).
# 0755 — вход чужому uid алертера, как chmod o+rx в ops/backup/backup.sh.
# shellcheck disable=SC2174 # 0755 — только backups: $DEPLOY_DIR создан строкой выше
mkdir -p -m 0755 "$DEPLOY_DIR/backups"
chown -R "$DEPLOY_USER":"$DEPLOY_USER" "$DEPLOY_DIR"

echo "==> Базовый firewall (ufw): только SSH..."
# Порт приложения наружу не открываем: compose его не публикует, единственный
# вход — Cloudflare-туннель (deploy.md, A4b). delete — для сервера, который
# готовила прежняя версия скрипта с `ufw allow 8000/tcp` (#1028).
if command -v ufw >/dev/null 2>&1; then
    ufw allow OpenSSH || true
    ufw delete allow 8000/tcp >/dev/null 2>&1 || true
    yes | ufw enable || true
fi

echo "==> SSH: вход только по ключу..."
# Пароль выключаем, только когда у root уже есть ключ: иначе root больше не войдёт,
# а шаг A3 deploy.md кладёт ключ CI именно через root. Имя 10-… — раньше
# 50-cloud-init.conf образов провайдеров: у sshd побеждает первое значение.
SSHD_DROPIN_DIR="${SSHD_DROPIN_DIR:-/etc/ssh/sshd_config.d}"
ROOT_AUTHORIZED_KEYS="${ROOT_AUTHORIZED_KEYS:-/root/.ssh/authorized_keys}"
keys_only="$SSHD_DROPIN_DIR/10-keys-only.conf"
if ! command -v sshd >/dev/null 2>&1; then
    echo "    sshd не найден — пропускаю."
elif [ ! -s "$ROOT_AUTHORIZED_KEYS" ]; then
    echo "ВНИМАНИЕ: у root нет ключа ($ROOT_AUTHORIZED_KEYS) — вход по паролю НЕ выключен." >&2
    echo "    Положите свой публичный ключ туда и запустите скрипт снова." >&2
else
    mkdir -p "$SSHD_DROPIN_DIR"
    printf '%s\n' "# ops/deploy/bootstrap-server.sh: вход только по ключу" \
        "PasswordAuthentication no" > "$keys_only"
    if ! sshd -t; then
        rm -f "$keys_only"
        echo "sshd -t отверг настройки — файл убран, вход по паролю не выключен." >&2
        exit 1
    fi
    systemctl reload ssh 2>/dev/null || systemctl reload sshd
    # Вывод — сначала в переменную: под pipefail `grep -q` в конвейере закрыл бы его раньше
    # времени, и `sshd` с SIGPIPE читался бы как «пароль принимается».
    effective="$(sshd -T 2>/dev/null)" || effective=""
    if ! grep -qi '^passwordauthentication no$' <<<"$effective"; then
        echo "ВНИМАНИЕ: sshd всё ещё принимает пароль — проверьте, что /etc/ssh/sshd_config" >&2
        echo "    подключает каталог: строка Include /etc/ssh/sshd_config.d/*.conf." >&2
    fi
fi

cat <<EOF

==> Готово. Дальше (см. docs/runbooks/deploy.md):
    1) Положите публичный SSH-ключ CI в /home/$DEPLOY_USER/.ssh/authorized_keys
    2) В $DEPLOY_DIR создайте .env из ops/deploy/.env.staging.example и заполните секреты
       (не забудьте BACKUP_AGE_RECIPIENT — без него бэкапы не создаются, issue #81)
    3) Добавьте в GitHub секреты STAGING_SSH_HOST/USER/KEY — деплой активируется сам
EOF
