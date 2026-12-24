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
ENABLE_FLOW_OFFLOADING="${ENABLE_FLOW_OFFLOADING:-1}"
CPU_GOVERNOR="${CPU_GOVERNOR:-performance}"
DISABLE_WIFI_POWERSAVE="${DISABLE_WIFI_POWERSAVE:-1}"
HA_CPU_LIMIT="${HA_CPU_LIMIT:-}"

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
             "$PCR_FALLBACK_STORAGE/filebrowser-data" \
             "$base/zigbee2mqtt/data" \
             "$base/zigbee2mqtt/mqtt/data" \
             "$base/shared" \
             "$base/backups" \
             "$base/torrents" \
             "$base/torrents/.incomplete" \
             "$base/.transmission" 2>/dev/null || true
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


pcr_apply_performance_tuning() {
    # Тюнинг скорости при загрузке. Каждая операция best-effort (|| true) —
    # на железе без cpufreq/iw/ethtool просто пропускается.
    local changed=""

    # 1) CPU governor: performance снимает просадки NAT на слабых CPU при
    #    кратковременных всплесках (обновление HA, торрент в LAN и т.п.).
    if [ -n "${CPU_GOVERNOR:-}" ] && [ "${CPU_GOVERNOR}" != "none" ]; then
        local govf
        for govf in /sys/devices/system/cpu/cpufreq/policy*/scaling_governor; do
            [ -w "$govf" ] || continue
            echo "$CPU_GOVERNOR" > "$govf" 2>/dev/null && changed="${changed} governor=$CPU_GOVERNOR" || true
        done
    fi

    # 2) WiFi: энергосбережение станции — главный источник "плывущей" задержки
    #    и просадок скорости у репитера. Выключаем на всех phy + runtime PM.
    if [ "${DISABLE_WIFI_POWERSAVE:-0}" = "1" ]; then
        local phy_path phy_name
        for phy_path in /sys/class/ieee80211/phy*; do
            [ -e "$phy_path" ] || continue
            phy_name="$(basename "$phy_path")"
            if command -v iw >/dev/null 2>&1; then
                iw phy "$phy_name" set power_save off >/dev/null 2>&1 && changed="${changed} ${phy_name}:nosave" || true
            fi
            # power/control=on означает "устройство всегда включено" (без autosuspend)
            [ -w "$phy_path/device/power/control" ] && echo on > "$phy_path/device/power/control" 2>/dev/null || true
        done
    fi

    # 3) Ethernet: GRO/GSO/TSO включают пакетную обработку (меньше прерываний
    #    на каждый пакет -> выше NAT-throughput на слабых CPU).
    if command -v ethtool >/dev/null 2>&1; then
        local net_path net_name
        for net_path in /sys/class/net/*; do
            [ -e "$net_path/phy80211" ] && continue
            net_name="$(basename "$net_path")"
            [ "$net_name" = "lo" ] && continue
            ethtool -K "$net_name" gro on gso on tso on >/dev/null 2>&1 || true
        done
        changed="${changed} gro/gso/tso:on"
    fi

    # 4) Conntrack и TCP: таблица соединений не должна быть узким местом
    #    при многих одновременных соединениях; BBR — если ядро умеет.
    [ -w /proc/sys/net/netfilter/nf_conntrack_max ] && echo 65536 > /proc/sys/net/netfilter/nf_conntrack_max 2>/dev/null || true
    [ -w /proc/sys/net/ipv4/tcp_moderate_rcvbuf ] && echo 1 > /proc/sys/net/ipv4/tcp_moderate_rcvbuf 2>/dev/null || true
    [ -w /proc/sys/net/core/netdev_max_backlog ] && echo 5000 > /proc/sys/net/core/netdev_max_backlog 2>/dev/null || true
    if [ -r /proc/sys/net/ipv4/tcp_available_congestion_control ]; then
        if grep -qw bbr /proc/sys/net/ipv4/tcp_available_congestion_control 2>/dev/null; then
            [ -w /proc/sys/net/ipv4/tcp_congestion_control ] && echo bbr > /proc/sys/net/ipv4/tcp_congestion_control 2>/dev/null || true
            changed="${changed} tcp:bbr"
        fi
    fi
    # Расширенное окно autotuning TCP (большие потоки по WiFi с джиттером)
    if [ -w /proc/sys/net/ipv4/tcp_rmem ]; then
        echo "4096 131072 16777216" > /proc/sys/net/ipv4/tcp_rmem 2>/dev/null || true
        echo "4096 131072 16777216" > /proc/sys/net/ipv4/tcp_wmem 2>/dev/null || true
    fi

    pcr_log "Тюнинг производительности применён:${changed}"
    return 0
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

# --- Загрузка релизов с GitHub (общее для pc-router-update и pc-router-install-to-disk) ---
pcr_http_get() {
    # pcr_http_get URL OUTFILE
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL -o "$2" "$1"
    elif command -v wget >/dev/null 2>&1; then
        wget -q -O "$2" "$1"
    else
        echo "Нужен curl или wget для скачивания с GitHub" >&2
        return 1
    fi
}

pcr_http_get_stdout() {
    # pcr_http_get_stdout URL
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL -H "Accept: application/vnd.github+json" -H "User-Agent: pc-router" "$1"
    elif command -v wget >/dev/null 2>&1; then
        wget -q -O - "$1"
    else
        echo "Нужен curl или wget" >&2
        return 1
    fi
}

pcr_verify_sha256() {
    # pcr_verify_sha256 FILE SUMSFILE — 0 если строка для имени файла есть и совпала; 2 если строки нет
    local file="$1" sums="$2" base expected actual
    base="$(basename "$file")"
    expected="$(awk -v f="$base" '$2==f || $2=="*"f {print $1; exit}' "$sums" 2>/dev/null || true)"
    [ -n "$expected" ] || return 2
    actual="$(sha256sum "$file" 2>/dev/null | awk '{print $1}')"
    [ "$actual" = "$expected" ]
}

# pcr_github_latest_asset РЕПО PATTERN_JSON_FILTER
# Запрашивает последний релиз, выставляет глобалы:
#   PCR_REL_TAG, PCR_ASSET_NAME, PCR_ASSET_URL, PCR_ASSET_SIZE, PCR_SUMS_URL, PCR_REL_JSON
# Возврат 1 при недоступности GitHub/отсутствии ассета (причина — в stderr).
pcr_github_latest_asset() {
    local repo="$1" pattern="$2"
    command -v jq >/dev/null 2>&1 || { echo "Нужен jq: opkg install jq" >&2; return 1; }
    case "$repo" in
        */*) ;;
        *) echo "Некорректный репозиторий обновлений: $repo (нужен owner/repo)" >&2; return 1 ;;
    esac
    PCR_REL_JSON="$(pcr_http_get_stdout "https://api.github.com/repos/$repo/releases/latest" 2>/dev/null || true)"
    [ -n "$PCR_REL_JSON" ] || { echo "GitHub недоступен (нет интернета у роутера?)" >&2; return 1; }
    PCR_REL_TAG="$(printf '%s' "$PCR_REL_JSON" | jq -r '.tag_name // empty')"
    [ -n "$PCR_REL_TAG" ] || { echo "GitHub не вернул tag_name (релиз ещё не опубликован?)" >&2; return 1; }
    PCR_ASSET_NAME="$(printf '%s' "$PCR_REL_JSON" | jq -r --arg p "$pattern" '.assets[] | select(.name | contains($p)) | .name' | head -n1)"
    PCR_ASSET_URL="$(printf '%s' "$PCR_REL_JSON" | jq -r --arg p "$pattern" '.assets[] | select(.name | contains($p)) | .browser_download_url' | head -n1)"
    PCR_ASSET_SIZE="$(printf '%s' "$PCR_REL_JSON" | jq -r --arg p "$pattern" '.assets[] | select(.name | contains($p)) | .size' | head -n1)"
    PCR_SUMS_URL="$(printf '%s' "$PCR_REL_JSON" | jq -r '.assets[] | select(.name=="sha256sums.txt") | .browser_download_url' | head -n1)"
    if [ -z "$PCR_ASSET_NAME" ] || [ -z "$PCR_ASSET_URL" ]; then
        echo "В релизе $PCR_REL_TAG нет образа *$pattern*. Доступные ассеты:" >&2
        printf '%s' "$PCR_REL_JSON" | jq -r '.assets[].name' >&2 2>/dev/null || true
        return 1
    fi
    if [ -z "$PCR_SUMS_URL" ]; then
        echo "В релизе $PCR_REL_TAG нет sha256sums.txt — отказываюсь качать без проверки целостности." >&2
        return 1
    fi
    return 0
}
