#!/bin/sh
# PC-router: управление Docker-контейнерами сервисов (Home Assistant,
# File Browser, MQTT, Zigbee2MQTT) на OpenWrt.
#
#   services.sh apply    — создать/запустить отсутствующие контейнеры (идемпотентно)
#   services.sh update   — подтянуть свежие образы и пересоздать контейнеры
#   services.sh status   — краткий статус контейнеров
#
# Контейнеры запускаются через `docker run`, а не compose: на OpenWrt это
# надёжнее, а эквивалентный docker-compose.yml в корне репозитория описывает
# те же сервисы для Debian/QEMU-вариантов. Имена/образы/порты сверяются тестами.
set -u
. /usr/libexec/pc-router/common.sh
pcr_load_env
pcr_load_secrets

MODE="${1:-apply}"

seed_ha_config() {
    local dir template
    dir="$(pcr_ha_config_dir)"
    mkdir -p "$dir"
    if [ ! -f "$dir/configuration.yaml" ]; then
        template="/etc/pc-router/homeassistant-configuration.yaml"
        if [ -f "$template" ]; then
            sed "s#__TIME_ZONE__#${TIME_ZONE:-Europe/Amsterdam}#g" "$template" > "$dir/configuration.yaml"
            pcr_log "Home Assistant: создана базовая configuration.yaml в $dir"
        else
            printf '%s\n' "default_config:" > "$dir/configuration.yaml"
            pcr_log "Home Assistant: шаблон не найден, создан минимальный configuration.yaml"
        fi
    fi
    # HA создаст остальные файлы сам при первом запуске (онбординг в веб-интерфейсе).
    return 0
}

seed_zigbee2mqtt_config() {
    local base dir serial
    base="$(pcr_storage_base)"
    dir="$base/zigbee2mqtt/data"
    mkdir -p "$dir" "$base/zigbee2mqtt/mqtt/config" "$base/zigbee2mqtt/mqtt/data"
    if [ ! -f "$base/zigbee2mqtt/mqtt/config/mosquitto.conf" ]; then
        cp /opt/pc-router/mosquitto/mosquitto.conf "$base/zigbee2mqtt/mqtt/config/mosquitto.conf" 2>/dev/null || true
    fi
    if [ ! -f "$dir/configuration.yaml" ]; then
        serial="/dev/ttyUSB0"
        # Предпочтительно стабильное имя by-id первого найденного координатора.
        local found
        found="$(ls /dev/serial/by-id/* 2>/dev/null | grep -i -E 'zigbee|cc253|cc265|sonoff|conbee|zbdongle|ttyzigbee' | head -n1 || true)"
        [ -n "$found" ] && serial="$found"
        cat > "$dir/configuration.yaml" <<EOF
homeassistant: true
permit_join: false
mqtt:
  server: mqtt://localhost:1883
  base_topic: zigbee2mqtt
serial:
  port: $serial
frontend:
  port: 8080
advanced:
  log_level: info
  # Канал Zigbee не должен совпадать с WiFi 2.4 ГГц (обычно 11/15/20/25).
  network_key:GENERATE
EOF
        # network_key/distributed key zigbee2mqtt генерирует сам при отсутствии ключей;
        # строку-заглушку выше заменяем комментарием, чтобы не мешать генерации.
        sed -i 's#.*network_key:GENERATE#  # (ключ сети сгенерирует Zigbee2MQTT)#' "$dir/configuration.yaml" 2>/dev/null || true
        pcr_log "Zigbee2MQTT: создана конфигурация (serial=$serial)"
    fi
    return 0
}

pull_if_missing() {
    # pull_if_missing ОБРАЗ [always]
    local image="$1" always="${2:-}"
    if [ "$always" = "always" ] || ! docker image inspect "$image" >/dev/null 2>&1; then
        pcr_log "docker pull $image (первое скачивание может занять несколько минут)..."
        docker pull "$image" || pcr_log "ОШИБКА: не удалось скачать $image"
    fi
}

start_homeassistant() {
    local dir state_file="/etc/pc-router/ha-volume-dir"
    dir="$(pcr_ha_config_dir)"
    seed_ha_config
    pull_if_missing "$PCR_HA_IMAGE" "$UPDATE_FLAG"
    # Лимит CPU контейнеру HA (если задан): защищает NAT от пиков recorder/обновлений
    # на слабых CPU. Пустая строка = без лимита; $ha_cpu_arg в docker run ниже
    # намеренно без кавычек (word splitting, ash-совместимо).
    ha_cpu_arg=""
    [ -n "${HA_CPU_LIMIT:-}" ] && ha_cpu_arg="--cpus=$HA_CPU_LIMIT"
    state="$(pcr_container_state homeassistant)"
    if [ -n "$state" ]; then
        # Если хранилище появилось позже и HA стартовал с fallback — мигрируем
        # конфигурацию на внешний диск и пересоздаём контейнер с новым volume.
        local prev=""
        [ -f "$state_file" ] && prev="$(cat "$state_file" 2>/dev/null || true)"
        if [ -n "$prev" ] && [ "$prev" != "$dir" ] && pcr_storage_mounted; then
            pcr_log "HA: миграция конфига $prev -> $dir"
            mkdir -p "$dir"
            cp -a "$prev/." "$dir/" 2>/dev/null || true
            docker rm -f homeassistant >/dev/null 2>&1 || true
            state=""
        fi
    fi
    if [ -z "$(pcr_container_state homeassistant)" ]; then
        pcr_log "HA: создаю контейнер (config=$dir, сеть host, порт 8123)..."
        docker run -d \
            --name homeassistant \
            --restart unless-stopped \
            --network host \
            --privileged \
            --hostname pc-router \
            -e "TZ=${TIME_ZONE:-Europe/Amsterdam}" \
            $ha_cpu_arg \
            -v "$dir:/config" \
            -v /run/dbus:/run/dbus:ro \
            -v /etc/localtime:/etc/localtime:ro \
            "$PCR_HA_IMAGE" || pcr_log "ОШИБКА: docker run homeassistant не удался"
    fi
    echo "$dir" > "$state_file" 2>/dev/null || true
    pcr_ensure_container_running homeassistant || pcr_log "ОШИБКА: контейнер homeassistant не запустился, см. docker logs homeassistant"
    return 0
}

start_filebrowser() {
    local base fb_db_dir suffix
    base="$(pcr_storage_base)"
    # БД File Browser — НЕ на внешнем диске, а во внутреннем каталоге:
    # образ работает пользователем uid1000 (USER user), а на exFAT/NTFS
    # sqlite и права не работают. Контейнер запускаем от root (--user 0:0),
    # чтобы гарантированно писать в корень хранилища любого владельца.
    fb_db_dir="$PCR_FALLBACK_STORAGE/filebrowser-data"
    mkdir -p "$fb_db_dir" "$base/filebrowser/data"
    if [ ! -f "$fb_db_dir/filebrowser.db" ]; then
        for suffix in "" "-wal" "-shm"; do
            if [ -f "$base/filebrowser/data/filebrowser.db$suffix" ]; then
                cp -a "$base/filebrowser/data/filebrowser.db$suffix" "$fb_db_dir/filebrowser.db$suffix" 2>/dev/null || true
            fi
        done
        [ -f "$fb_db_dir/filebrowser.db" ] && pcr_log "File Browser: БД мигрирована в $fb_db_dir"
    fi
    # Контейнер, созданный старой схемой (БД внутри хранилища), пересоздаём.
    if [ -n "$(pcr_container_state filebrowser)" ]; then
        if ! docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' filebrowser 2>/dev/null | grep -qx 'FB_DATABASE=/database/filebrowser.db'; then
            pcr_log "File Browser: пересоздаю контейнер с БД в $fb_db_dir (старая схема)"
            docker rm -f filebrowser >/dev/null 2>&1 || true
        fi
    fi
    pull_if_missing "$PCR_FILEBROWSER_IMAGE" "$UPDATE_FLAG"
    if [ -z "$(pcr_container_state filebrowser)" ]; then
        pcr_log "File Browser: создаю контейнер (порт 8082, корень=$base, БД=$fb_db_dir)..."
        docker run -d \
            --name filebrowser \
            --restart unless-stopped \
            --user 0:0 \
            -p 8082:80 \
            -e "FB_DATABASE=/database/filebrowser.db" \
            -v "$base:/srv" \
            -v "$fb_db_dir:/database" \
            "$PCR_FILEBROWSER_IMAGE" || pcr_log "ОШИБКА: docker run filebrowser не удался"
        # Небольшая пауза, чтобы БД успела создаться, затем пробуем задать админа
        # из secrets (лучшее усилие: если пользователь уже есть — пропускаем).
        sleep 3
        if [ -n "${FILEBROWSER_ADMIN_USER:-}" ] && [ -n "${FILEBROWSER_ADMIN_PASSWORD:-}" ] \
           && pcr_container_state filebrowser >/dev/null 2>&1; then
            docker exec filebrowser filebrowser --database /database/filebrowser.db \
                users add "$FILEBROWSER_ADMIN_USER" "$FILEBROWSER_ADMIN_PASSWORD" --perm.admin 2>/dev/null \
                || pcr_log "File Browser: готовый админ из secrets не применён (возможно, уже задан или БД занята) — создайте пользователя в веб-интерфейсе :8082"
        fi
    fi
    pcr_ensure_container_running filebrowser || pcr_log "ОШИБКА: контейнер filebrowser не запустился"
    return 0
}

start_mqtt_and_zigbee() {
    local base
    base="$(pcr_storage_base)"
    seed_zigbee2mqtt_config
    pull_if_missing "$PCR_MOSQUITTO_IMAGE" "$UPDATE_FLAG"
    if [ -z "$(pcr_container_state mosquitto)" ]; then
        docker run -d \
            --name mosquitto \
            --restart unless-stopped \
            --network host \
            -v "$base/zigbee2mqtt/mqtt/config/mosquitto.conf:/mosquitto/config/mosquitto.conf:ro" \
            -v "$base/zigbee2mqtt/mqtt/data:/mosquitto/data" \
            "$PCR_MOSQUITTO_IMAGE" || pcr_log "ОШИБКА: docker run mosquitto не удался"
    fi
    pcr_ensure_container_running mosquitto || true

    pull_if_missing "$PCR_ZIGBEE2MQTT_IMAGE" "$UPDATE_FLAG"
    if [ -z "$(pcr_container_state zigbee2mqtt)" ]; then
        docker run -d \
            --name zigbee2mqtt \
            --restart unless-stopped \
            --network host \
            --privileged \
            -e "TZ=${TIME_ZONE:-Europe/Amsterdam}" \
            -v "$base/zigbee2mqtt/data:/app/data" \
            "$PCR_ZIGBEE2MQTT_IMAGE" || pcr_log "ОШИБКА: docker run zigbee2mqtt не удался"
    fi
    pcr_ensure_container_running zigbee2mqtt || pcr_log "ОШИБКА: контейнер zigbee2mqtt не запустился (проверьте USB-координатор)"
    return 0
}

UPDATE_FLAG=""
case "$MODE" in
    status)
        for c in homeassistant filebrowser mosquitto zigbee2mqtt; do
            printf '%-14s %s\n' "$c" "$(pcr_container_state "$c")"
        done
        exit 0
        ;;
    update)
        UPDATE_FLAG="always"
        ;;
    apply) ;;
    *) echo "Использование: $0 apply|update|status" >&2; exit 2 ;;
esac

pcr_load_env
PCR_VERBOSE=1 pcr_ensure_dirs
pcr_ensure_storage_user

if ! pcr_wait_docker 180; then
    pcr_log "Docker недоступен — сервисы не запущены (повтор при следующем старте службы homeassistant)"
    exit 1
fi

if [ "$UPDATE_FLAG" = "always" ]; then
    # Пересоздание: образы уже подтянуты функциями pull_if_missing(...,always),
    # контейнеры сносим, чтобы подхватить новый образ.
    for c in homeassistant filebrowser mosquitto zigbee2mqtt; do
        docker rm -f "$c" >/dev/null 2>&1 || true
    done
fi

pcr_is_enabled ENABLE_FILEBROWSER && start_filebrowser
pcr_is_enabled ENABLE_HOMEASSISTANT && start_homeassistant
if pcr_is_enabled ENABLE_ZIGBEE2MQTT; then
    start_mqtt_and_zigbee
fi

pcr_log "Сервисы применены. HA: http://$(uci -q get network.lan.ipaddr 2>/dev/null || echo $LAN_IP):8123"
exit 0
