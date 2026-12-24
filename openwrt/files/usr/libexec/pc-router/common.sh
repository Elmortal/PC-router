#!/bin/sh
# PC-router: общая библиотека скриптов на устройстве (OpenWrt, busybox ash).
# Подключается: . /usr/libexec/pc-router/common.sh
# POSIX sh только: никаких массивов и printf -v.

PCR_ENV_FILE="/etc/pc-router/pc-router.env"
PCR_SECRETS_FILE="/etc/pc-router/secrets.env"

# Значения по умолчанию до загрузки pc-router.env
PC_ROUTER_MODE="${PC_ROUTER_MODE:-routed}"
TIME_ZONE="${TIME_ZONE:-Europe/Amsterdam}"
LAN_IP="${LAN_IP:-192.168.5.1}"
STORAGE_MOUNT="${STORAGE_MOUNT:-/mnt/storage}"
ENABLE_SAMBA="${ENABLE_SAMBA:-0}"
ENABLE_NFS="${ENABLE_NFS:-0}"
ENABLE_DLNA="${ENABLE_DLNA:-0}"
ENABLE_FILEBROWSER="${ENABLE_FILEBROWSER:-0}"
ENABLE_HOMEASSISTANT="${ENABLE_HOMEASSISTANT:-0}"
ENABLE_ZIGBEE2MQTT="${ENABLE_ZIGBEE2MQTT:-0}"

# Образы должны совпадать с docker-compose.yml в корне репозитория (это проверяют тесты).
PCR_HA_IMAGE="ghcr.io/home-assistant/home-assistant:stable"
PCR_FILEBROWSER_IMAGE="filebrowser/filebrowser:latest"
PCR_MOSQUITTO_IMAGE="eclipse-mosquitto:2"
PCR_ZIGBEE2MQTT_IMAGE="koenkk/zigbee2mqtt:latest"

# Внутреннее хранилище (fallback, если внешний диск не подключён/смонтирован).
PCR_FALLBACK_STORAGE="/opt/pc-router/storage"

pcr_load_env() {
    if [ -f "$PCR_ENV_FILE" ]; then
        # shellcheck disable=SC1090
        . "$PCR_ENV_FILE" 2>/dev/null || true
    fi
}

pcr_load_secrets() {
    if [ -f "$PCR_SECRETS_FILE" ]; then
        # shellcheck disable=SC1090
        . "$PCR_SECRETS_FILE" 2>/dev/null || true
    fi
}

pcr_log() {
    # pcr_log "текст" — в syslog и, при PCR_VERBOSE=1, в stdout
    local msg="$*"
    logger -t pc-router "$msg" 2>/dev/null || true
    [ "${PCR_VERBOSE:-0}" = "1" ] && echo "[pc-router] $msg"
    return 0
}

pcr_is_enabled() {
    # pcr_is_enabled ENABLE_HOMEASSISTANT
    local v=""
    eval "v=\${$1:-0}"
    [ "$v" = "1" ] || [ "$v" = "true" ] || [ "$v" = "yes" ]
}

pcr_storage_mounted() {
    # Истина, если STORAGE_MOUNT реально смонтирован (а не пустая папка в рутфсе)
    grep -q " ${STORAGE_MOUNT} " /proc/mounts 2>/dev/null
}

pcr_storage_base() {
    # Куда класть данные сервисов: внешний диск, если смонтирован, иначе fallback.
    if pcr_storage_mounted; then
        echo "$STORAGE_MOUNT"
    else
        echo "$PCR_FALLBACK_STORAGE"
    fi
}

pcr_ha_config_dir() {
    echo "$(pcr_storage_base)/homeassistant/config"
}

pcr_ensure_dirs() {
    local base
    base="$(pcr_storage_base)"
    mkdir -p "$base/homeassistant/config" \
             "$base/filebrowser/data" \
             "$base/zigbee2mqtt/data" \
             "$base/zigbee2mqtt/mqtt/data" \
             "$base/shared" \
             "$base/backups" 2>/dev/null || true
    if ! pcr_storage_mounted; then
        # fallback живёт во внутреннем overlay — папка хранилища обязана существовать,
        # иначе Samba будет отдавать пустой каталог рутфса.
        mkdir -p "$PCR_FALLBACK_STORAGE" 2>/dev/null || true
    fi
}

pcr_ensure_storage_user() {
    if ! id storage >/dev/null 2>&1; then
        adduser -D -H -s /bin/false storage 2>/dev/null || \
        adduser -D -H storage 2>/dev/null || true
    fi
    if id storage >/dev/null 2>&1; then
        chown -R storage:storage "$(pcr_storage_base)" 2>/dev/null || true
    fi
}

pcr_docker_ready() {
    command -v docker >/dev/null 2>&1 || return 1
    docker info >/dev/null 2>&1
}

pcr_wait_docker() {
    # Ждём dockerd до $1 секунд (по умолчанию 180), при необходимости стартуем его.
    local timeout="${1:-180}" elapsed=0
    if ! command -v docker >/dev/null 2>&1; then
        pcr_log "docker не установлен (пакет dockerd отсутствует в образе) — сервисы HA/FileBrowser недоступны"
        return 1
    fi
    while [ "$elapsed" -lt "$timeout" ]; do
        if pcr_docker_ready; then
            return 0
        fi
        if [ "$elapsed" -eq 0 ] && [ -x /etc/init.d/dockerd ]; then
            /etc/init.d/dockerd start 2>/dev/null || true
        fi
        sleep 5
        elapsed=$((elapsed + 5))
    done
    pcr_log "dockerd не поднялся за ${timeout}s (docker info см. вручную)"
    return 1
}

pcr_container_state() {
    # 0=нет, running, exited, paused... (пусто если docker недоступен)
    docker inspect -f '{{.State.Status}}' "$1" 2>/dev/null || true
}

pcr_ensure_container_running() {
    # pcr_ensure_container_running ИМЯ ; 0 если контейнер существует и запущен после вызова
    local name="$1" state
    state="$(pcr_container_state "$name")"
    [ -z "$state" ] && return 1
    if [ "$state" != "running" ]; then
        docker start "$name" >/dev/null 2>&1 || return 1
    fi
    [ "$(pcr_container_state "$name")" = "running" ]
}
