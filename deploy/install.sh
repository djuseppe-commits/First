#!/usr/bin/env bash
# Установка бота на сервер. Запускать от root на самом сервере:
#   git clone https://github.com/djuseppe-commits/First.git /opt/mirror
#   bash /opt/mirror/deploy/install.sh
# Скрипт идемпотентен: повторный запуск обновляет зависимости и юниты.
set -euo pipefail

APP_DIR=${APP_DIR:-/opt/mirror}
STATE_DIR=${STATE_DIR:-/var/lib/mirror}
APP_USER=${APP_USER:-mirror}

if [[ $EUID -ne 0 ]]; then
    echo "Запускать от root: sudo bash $0" >&2
    exit 1
fi

command -v python3 >/dev/null || { echo "Нужен python3 (3.9+)" >&2; exit 1; }

if ! id -u "$APP_USER" >/dev/null 2>&1; then
    useradd --system --home-dir "$APP_DIR" --shell /usr/sbin/nologin "$APP_USER"
    echo "Создан системный пользователь $APP_USER"
fi

install -d -o "$APP_USER" -g "$APP_USER" -m 750 "$STATE_DIR"

python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install --quiet --upgrade pip
"$APP_DIR/.venv/bin/pip" install --quiet -r "$APP_DIR/requirements.txt"

if [[ ! -f "$APP_DIR/.env" ]]; then
    cp "$APP_DIR/.env.example" "$APP_DIR/.env"
    echo "Создан $APP_DIR/.env — впишите ключи ДО первого запуска"
fi
# Ключи читает только сервисный пользователь
chown "$APP_USER:$APP_USER" "$APP_DIR/.env"
chmod 600 "$APP_DIR/.env"
chown -R "$APP_USER:$APP_USER" "$APP_DIR"

install -m 644 "$APP_DIR/deploy/mirror-watch.service" /etc/systemd/system/
install -m 644 "$APP_DIR/deploy/mirror-run.service" /etc/systemd/system/
systemctl daemon-reload

cat <<MSG

Готово. Дальше:
  1. Впишите ключи:      nano $APP_DIR/.env      (chmod 600, владелец $APP_USER)
  2. Проверьте доступ:   sudo -u $APP_USER $APP_DIR/.venv/bin/python -m mirror positions
  3. Слежение за MEXC:   systemctl enable --now mirror-watch
     Логи:               journalctl -u mirror-watch -f
  4. Торговля (позже, после обкатки в DRY_RUN и на testnet):
                         systemctl enable --now mirror-run

Обновление кода:
  cd $APP_DIR && git pull && systemctl restart mirror-watch
MSG
