#!/usr/bin/env bash
# PC-router: FALLBACK-установщик только Docker-сервисов на Debian/Ubuntu.
#
# Основной путь установки — OpenWrt-образ (scripts/build-openwrt-image.sh):
# именно он делает ПК роутером. Этот скрипт полезен, если вы НЕ хотите
# стирать ОС, а уже работающий Linux должен крутить Home Assistant,
# File Browser и шаринг диска. Сетевые/WiFi функции хоста он НЕ настраивает.
#
#   sudo ./scripts/install-debian-services.sh --storage /mnt/storage
#   ./scripts/install-debian-services.sh --dry-run      # только сгенерировать юниты
#
# Флаги: --storage PATH  --timezone TZ  --enable-zigbee  --no-samba  --dry-run
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STORAGE_PATH="${STORAGE_PATH:-/mnt/storage}"
TIME_ZONE="${TIME_ZONE:-Europe/Amsterdam}"
ENABLE_ZIGBEE=0
ENABLE_SAMBA=1
DRY_RUN=0
UNIT_DIR="/etc/systemd/system"
OUT_DIR="$ROOT_DIR/build/debian-services"

while [ $# -gt 0 ]; do
    case "$1" in
        --storage) [ $# -ge 2 ] || { echo "--storage требует путь" >&2; exit 2; }; STORAGE_PATH="$2"; shift 2 ;;
        --timezone) [ $# -ge 2 ] || { echo "--timezone требует значение" >&2; exit 2; }; TIME_ZONE="$2"; shift 2 ;;
        --enable-zigbee) ENABLE_ZIGBEE=1; shift ;;
        --no-samba) ENABLE_SAMBA=0; shift ;;
        --dry-run) DRY_RUN=1; shift ;;
        -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
        *) echo "Неизвестный аргумент: $1" >&2; exit 2 ;;
    esac
done

# Путь хранилища — абсолютный и без завершающего слэша: иначе ломаются
# systemd-юниты, Samba и проверка смонтированности в панели.
case "$STORAGE_PATH" in
    /*) ;;
    *) STORAGE_PATH="$PWD/$STORAGE_PATH" ;;
esac
while [ "$STORAGE_PATH" != "/" ]; do
    case "$STORAGE_PATH" in */) STORAGE_PATH="${STORAGE_PATH%/}" ;; *) break ;; esac
done

# База File Browser живёт НЕ на внешнем диске, а в локальном каталоге хоста:
# на exFAT/NTFS sqlite работать не умеет (блокировки), а каталог, созданный
# root'ом, недоступен пользователю uid1000, под которым работает образ
# (USER user в Dockerfile) — контейнер падал в crash-loop. Старая БД из
# $STORAGE_PATH/filebrowser/data при этом мигрируется копированием.
FB_DB_HOST="${FB_DB_HOST:-/var/lib/pc-router/filebrowser}"

HA_IMAGE="ghcr.io/home-assistant/home-assistant:stable"
FB_IMAGE="filebrowser/filebrowser:latest"
MQTT_IMAGE="eclipse-mosquitto:2"
Z2M_IMAGE="koenkk/zigbee2mqtt:latest"
HA_CONFIG="$STORAGE_PATH/homeassistant/config"
HA_CPU_LIMIT="${HA_CPU_LIMIT:-}"

gen_units() {
    local dest="$1"
    local ha_cpu_arg=""
    [ -n "$HA_CPU_LIMIT" ] && ha_cpu_arg="--cpus=$HA_CPU_LIMIT"
    mkdir -p "$dest"
    cat > "$dest/pc-router-homeassistant.service" <<EOF
[Unit]
Description=PC-router Home Assistant
After=network-online.target docker.service
Wants=network-online.target
Requires=docker.service

[Service]
User=root
ExecStartPre=-/usr/bin/docker rm -f homeassistant
ExecStart=/usr/bin/docker run --rm --name homeassistant --network host --privileged $ha_cpu_arg --hostname pc-router -e TZ=$TIME_ZONE -v $HA_CONFIG:/config -v /run/dbus:/run/dbus:ro -v /etc/localtime:/etc/localtime:ro $HA_IMAGE
ExecStop=/usr/bin/docker stop homeassistant
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

    cat > "$dest/pc-router-filebrowser.service" <<EOF
[Unit]
Description=PC-router File Browser (storage web UI, :8082)
After=network-online.target docker.service
Wants=network-online.target
Requires=docker.service

[Service]
User=root
ExecStartPre=-/usr/bin/docker rm -f filebrowser
ExecStartPre=/bin/mkdir -p $FB_DB_HOST
ExecStart=/usr/bin/docker run --rm --name filebrowser --user 0:0 -p 8082:80 -e FB_DATABASE=/database/filebrowser.db -v $STORAGE_PATH:/srv -v $FB_DB_HOST:/database $FB_IMAGE
ExecStop=/usr/bin/docker stop filebrowser
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

    if [ "$ENABLE_ZIGBEE" = "1" ]; then
        cat > "$dest/pc-router-mosquitto.service" <<EOF
[Unit]
Description=PC-router MQTT broker
After=docker.service
Requires=docker.service

[Service]
User=root
ExecStartPre=-/usr/bin/docker rm -f mosquitto
ExecStart=/usr/bin/docker run --rm --name mosquitto --network host -v $STORAGE_PATH/zigbee2mqtt/mqtt/config/mosquitto.conf:/mosquitto/config/mosquitto.conf:ro -v $STORAGE_PATH/zigbee2mqtt/mqtt/data:/mosquitto/data $MQTT_IMAGE
ExecStop=/usr/bin/docker stop mosquitto
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
        cat > "$dest/pc-router-zigbee2mqtt.service" <<EOF
[Unit]
Description=PC-router Zigbee2MQTT
After=pc-router-mosquitto.service docker.service
Requires=pc-router-mosquitto.service docker.service

[Service]
User=root
ExecStartPre=-/usr/bin/docker rm -f zigbee2mqtt
ExecStart=/usr/bin/docker run --rm --name zigbee2mqtt --network host --privileged -e TZ=$TIME_ZONE -v $STORAGE_PATH/zigbee2mqtt/data:/app/data $Z2M_IMAGE
ExecStop=/usr/bin/docker stop zigbee2mqtt
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
    fi
}

seed_configs() {
    # Только если конфигураций ещё нет — существующие не затираем.
    mkdir -p "$HA_CONFIG" "$FB_DB_HOST" \
             "$STORAGE_PATH/zigbee2mqtt/data" "$STORAGE_PATH/zigbee2mqtt/mqtt/config" "$STORAGE_PATH/zigbee2mqtt/mqtt/data"
    chown 1000:1000 "$FB_DB_HOST" 2>/dev/null || true
    # Миграция старой БД File Browser (раньше лежала внутри хранилища).
    if [ ! -f "$FB_DB_HOST/filebrowser.db" ]; then
        for suffix in "" "-wal" "-shm"; do
            if [ -f "$STORAGE_PATH/filebrowser/data/filebrowser.db$suffix" ]; then
                cp -a "$STORAGE_PATH/filebrowser/data/filebrowser.db$suffix" "$FB_DB_HOST/filebrowser.db$suffix" 2>/dev/null || true
            fi
        done
        [ -f "$FB_DB_HOST/filebrowser.db" ] && echo "БД File Browser мигрирована в $FB_DB_HOST"
    fi
    if [ ! -f "$HA_CONFIG/configuration.yaml" ]; then
        sed "s#__TIME_ZONE__#$TIME_ZONE#g" "$ROOT_DIR/homeassistant/configuration.yaml" > "$HA_CONFIG/configuration.yaml"
        echo "Создан $HA_CONFIG/configuration.yaml из шаблона репозитория"
    fi
    if [ "$ENABLE_ZIGBEE" = "1" ] && [ ! -f "$STORAGE_PATH/zigbee2mqtt/mqtt/config/mosquitto.conf" ]; then
        cp "$ROOT_DIR/openwrt/files/opt/pc-router/mosquitto/mosquitto.conf" "$STORAGE_PATH/zigbee2mqtt/mqtt/config/mosquitto.conf"
    fi
    if [ "$ENABLE_ZIGBEE" = "1" ] && [ ! -f "$STORAGE_PATH/zigbee2mqtt/data/configuration.yaml" ]; then
        cat > "$STORAGE_PATH/zigbee2mqtt/data/configuration.yaml" <<'EOF'
homeassistant: true
permit_join: false
mqtt:
  server: mqtt://localhost:1883
  base_topic: zigbee2mqtt
serial:
  port: /dev/ttyUSB0
frontend:
  port: 8080
advanced:
  log_level: info
EOF
        echo "Создан конфигурация Zigbee2MQTT (проверьте serial.port!)"
    fi
}

if [ "$DRY_RUN" = "1" ]; then
    echo "[dry-run] Генерирую systemd-юниты в $OUT_DIR (storage=$STORAGE_PATH tz=$TIME_ZONE zigbee=$ENABLE_ZIGBEE samba=$ENABLE_SAMBA)"
    gen_units "$OUT_DIR"
    ls -1 "$OUT_DIR"
    echo "[dry-run] Реальная установка дополнительно выполнит:"
    echo "  apt-get install -y docker.io curl ca-certificates samba"
    echo "  mkdir -p $HA_CONFIG ... ; systemctl enable --now pc-router-homeassistant pc-router-filebrowser"
    exit 0
fi

if [ "$(id -u)" != "0" ]; then
    echo "Нужны права root. Запустите: sudo $0 --storage $STORAGE_PATH" >&2
    exit 1
fi
command -v apt-get >/dev/null 2>&1 || { echo "Этот скрипт — для Debian/Ubuntu (не найден apt-get). Для OpenWrt используйте образ." >&2; exit 1; }

echo "=== PC-router (Debian fallback): установка сервисов ==="
echo "Хранилище: $STORAGE_PATH"
if [ "${SKIP_APT:-0}" = "1" ]; then
    echo "SKIP_APT=1: пакеты уже установлены — пропускаю apt"
else
    apt-get update
    pkgs="docker.io curl ca-certificates"
    [ "$ENABLE_SAMBA" = "1" ] && pkgs="$pkgs samba"
    # shellcheck disable=SC2086
    apt-get install -y $pkgs
fi
systemctl enable --now docker

if [ -d "$STORAGE_PATH" ] && ! grep -q " $STORAGE_PATH " /proc/mounts 2>/dev/null; then
    echo "ВНИМАНИЕ: $STORAGE_PATH не является точкой монтирования — данные будут на системном диске."
    echo "Примонтируйте диск в $STORAGE_PATH (fstab), затем перезапустите: systemctl restart pc-router-homeassistant pc-router-filebrowser"
fi
seed_configs
gen_units "$UNIT_DIR"
systemctl daemon-reload
# restart (а не enable --now): на повторном запуске применяет свежие юниты
# к уже работающим контейнерам. Ошибка старта не фатальна: сервисы сами
# перезапускаются по Restart=always, а точную причину покажет журнал.
systemctl enable pc-router-filebrowser.service
systemctl restart pc-router-filebrowser.service || echo "ВНИМАНИЕ: File Browser не стартовал сразу — см. journalctl -u pc-router-filebrowser -n 30"
systemctl enable pc-router-homeassistant.service
systemctl restart pc-router-homeassistant.service || echo "ВНИМАНИЕ: Home Assistant не стартовал сразу — см. journalctl -u pc-router-homeassistant -n 30"
if [ "$ENABLE_ZIGBEE" = "1" ]; then
    systemctl enable pc-router-mosquitto.service pc-router-zigbee2mqtt.service
    systemctl restart pc-router-mosquitto.service pc-router-zigbee2mqtt.service || echo "ВНИМАНИЕ: MQTT/Zigbee2MQTT не стартовали сразу — см. journalctl -u pc-router-mosquitto -n 30"
fi

# Админ File Browser из окружения (если заданы FILEBROWSER_ADMIN_USER/PASSWORD):
# сервер создаёт БД при первом старте, затем добавляем пользователя. Если БД
# уже существовала (миграция или старый логин) — users add честно не применится,
# пароль тогда меняется в веб-интерфейсе; по умолчанию вход admin/admin.
if [ -n "${FILEBROWSER_ADMIN_USER:-}" ] && [ -n "${FILEBROWSER_ADMIN_PASSWORD:-}" ]; then
    echo "File Browser: жду готовности :8082 и создаю пользователя $FILEBROWSER_ADMIN_USER..."
    for _ in $(seq 1 15); do curl -fs -o /dev/null http://127.0.0.1:8082/ 2>/dev/null && break; sleep 2; done
    if docker exec filebrowser filebrowser --database /database/filebrowser.db \
           users add "$FILEBROWSER_ADMIN_USER" "$FILEBROWSER_ADMIN_PASSWORD" --perm.admin >/dev/null 2>&1; then
        echo "File Browser: пользователь $FILEBROWSER_ADMIN_USER создан."
    else
        echo "File Browser: пользователь из окружения НЕ создан (возможно, уже существует или БД занята)."
        echo "Вход по умолчанию: admin / admin — смените пароль в веб-интерфейсе http://192.168.5.1:8082"
    fi
fi

if [ "$ENABLE_SAMBA" = "1" ]; then
    mkdir -p /etc/samba
    cat > /etc/samba/pc-router.conf <<EOF
[storage]
  path = $STORAGE_PATH
  browseable = yes
  writable = yes
  guest ok = yes
  create mask = 0664
  directory mask = 0775
EOF
    grep -q "pc-router.conf" /etc/samba/smb.conf 2>/dev/null || echo "include = /etc/samba/pc-router.conf" >> /etc/samba/smb.conf
    systemctl enable --now smbd nmbd 2>/dev/null || systemctl restart smbd 2>/dev/null || true
    echo "Samba: \\\\$(hostname -s)\\storage (гостевой доступ на запись — только доверенная LAN; для пароля используйте OpenWrt-вариант)"
fi

host_ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
echo
echo "Готово:"
echo "  Home Assistant: http://${host_ip:-<IP-хоста>}:8123"
echo "  File Browser:   http://${host_ip:-<IP-хоста>}:8082"
[ "$ENABLE_ZIGBEE" = "1" ] && echo "  Zigbee2MQTT UI: http://${host_ip:-<IP-хоста>}:8080"
echo "Логи: journalctl -u pc-router-homeassistant -f"
echo "File Browser: первый вход admin/admin (смените пароль!), БД: $FB_DB_HOST/filebrowser.db"
