#!/usr/bin/env bash
# PC-router: интерактивный мастер настройки.
#
#   ./scripts/setup-wizard.sh
#       Спрашивает параметры и пишет config.env + config.secrets.env (0600),
#       затем проверяет конфигурацию генератором.
#
#   UPLINK_SSID=Main UPLINK_PASSWORD=... AP_PASSWORD=... ./scripts/setup-wizard.sh --yes
#       Неинтерактивно: значения берутся из окружения / существующих файлов /
#       значений по умолчанию. Удобно для CI и автоматизации (см. tests/).
#
# Флаги: --config PATH  --secrets PATH  --yes
set -eu

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
CONFIG_FILE="$ROOT_DIR/config.env"
SECRETS_FILE="$ROOT_DIR/config.secrets.env"
NONINTERACTIVE=0

while [ $# -gt 0 ]; do
    case "$1" in
        --config) CONFIG_FILE="$2"; shift 2 ;;
        --secrets) SECRETS_FILE="$2"; shift 2 ;;
        --yes|-y) NONINTERACTIVE=1; shift ;;
        -h|--help)
            echo "Использование: $0 [--config config.env] [--secrets config.secrets.env] [--yes]"
            exit 0 ;;
        *) echo "Неизвестный аргумент: $1" >&2; exit 2 ;;
    esac
done

# Значения по умолчанию (переопределяются существующими файлами и окружением)
PC_ROUTER_MODE="${PC_ROUTER_MODE:-routed}"
TIME_ZONE="${TIME_ZONE:-Europe/Amsterdam}"
WIFI_COUNTRY="${WIFI_COUNTRY:-NL}"
LAN_IP="${LAN_IP:-192.168.5.1}"
LAN_NETMASK="${LAN_NETMASK:-255.255.255.0}"
LAN_DHCP_START="${LAN_DHCP_START:-100}"
LAN_DHCP_LIMIT="${LAN_DHCP_LIMIT:-150}"
LAN_GATEWAY="${LAN_GATEWAY:-192.168.0.1}"
UPLINK_SUBNET="${UPLINK_SUBNET:-192.168.0.0/24}"
UPLINK_CHANNEL="${UPLINK_CHANNEL:-auto}"
UPLINK_BAND="${UPLINK_BAND:-auto}"
ENABLE_FLOW_OFFLOADING="${ENABLE_FLOW_OFFLOADING:-1}"
CPU_GOVERNOR="${CPU_GOVERNOR:-performance}"
DISABLE_WIFI_POWERSAVE="${DISABLE_WIFI_POWERSAVE:-1}"
HA_CPU_LIMIT="${HA_CPU_LIMIT:-}"
UPDATE_GITHUB_REPO="${UPDATE_GITHUB_REPO:-Elmortal/PC-router}"
ETH_LAN="${ETH_LAN:-eth0}"
ETH_WAN="${ETH_WAN:-}"
AP_SSID="${AP_SSID:-PC-Router}"
UPLINK_SSID="${UPLINK_SSID:-}"
WIFI_RADIO_FOR_AP="${WIFI_RADIO_FOR_AP:-radio0}"
WIFI_RADIO_FOR_STA="${WIFI_RADIO_FOR_STA:-radio0}"
WIFI_BAND="${WIFI_BAND:-5}"
WIFI_CHANNEL="${WIFI_CHANNEL:-auto}"
WIFI_HTMODE="${WIFI_HTMODE:-auto}"
STORAGE_DEVICE="${STORAGE_DEVICE:-auto}"
STORAGE_MOUNT="${STORAGE_MOUNT:-/mnt/storage}"
ENABLE_SAMBA="${ENABLE_SAMBA:-1}"
ENABLE_NFS="${ENABLE_NFS:-0}"
ENABLE_DLNA="${ENABLE_DLNA:-0}"
ENABLE_FILEBROWSER="${ENABLE_FILEBROWSER:-1}"
ENABLE_HOMEASSISTANT="${ENABLE_HOMEASSISTANT:-1}"
ENABLE_ZIGBEE2MQTT="${ENABLE_ZIGBEE2MQTT:-0}"
UPLINK_PASSWORD="${UPLINK_PASSWORD:-}"
AP_PASSWORD="${AP_PASSWORD:-}"
ROOT_PASSWORD="${ROOT_PASSWORD:-}"
SAMBA_USER="${SAMBA_USER:-storage}"
SAMBA_PASSWORD="${SAMBA_PASSWORD:-}"
FILEBROWSER_ADMIN_USER="${FILEBROWSER_ADMIN_USER:-admin}"
FILEBROWSER_ADMIN_PASSWORD="${FILEBROWSER_ADMIN_PASSWORD:-}"

# Подхватить ранее сохранённые значения (безопасно: файлы пишем через %q)
load_existing() {
    local f="$1"
    [ -f "$f" ] || return 0
    # shellcheck disable=SC1090
    set -a; . "$f" 2>/dev/null || true; set +a
}
# Существующие файлы НЕ должны затирать явно переданные через окружение —
# поэтому окружение мы уже сохранили выше, а load_existing применяем только
# для ключей, которые в окружении пусты. Упрощение: грузим файлы до вопросов,
# но значения из окружения восстанавливаем после.
ENV_KEPT="$(env | grep -E '^(PC_ROUTER_MODE|TIME_ZONE|LAN_IP|LAN_GATEWAY|UPLINK_SUBNET|UPLINK_CHANNEL|UPLINK_BAND|UPLINK_SSID|UPLINK_PASSWORD|AP_SSID|AP_PASSWORD|ROOT_PASSWORD|SAMBA_USER|SAMBA_PASSWORD|FILEBROWSER_ADMIN_USER|FILEBROWSER_ADMIN_PASSWORD|ETH_LAN|ETH_WAN|WIFI_BAND|WIFI_RADIO_FOR_AP|WIFI_RADIO_FOR_STA|STORAGE_DEVICE|STORAGE_MOUNT|ENABLE_SAMBA|ENABLE_NFS|ENABLE_DLNA|ENABLE_FILEBROWSER|ENABLE_HOMEASSISTANT|ENABLE_ZIGBEE2MQTT|ENABLE_FLOW_OFFLOADING|CPU_GOVERNOR|DISABLE_WIFI_POWERSAVE|HA_CPU_LIMIT|UPDATE_GITHUB_REPO)=' || true)"
if [ -f "$CONFIG_FILE" ]; then load_existing "$CONFIG_FILE"; fi
if [ -f "$SECRETS_FILE" ]; then load_existing "$SECRETS_FILE"; fi
if [ -n "$ENV_KEPT" ]; then eval "$ENV_KEPT"; fi

ask() {
    # ask VAR "Вопрос" "значение по умолчанию"
    local __var="$1" __prompt="$2" __default="$3" __answer=""
    if [ "$NONINTERACTIVE" -eq 1 ]; then
        printf -v "$__var" '%s' "$(eval "printf '%s' \"\${$__var:-$__default}\"")"
        return 0
    fi
    read -r -p "$__prompt [$__default]: " __answer || __answer=""
    printf -v "$__var" '%s' "${__answer:-$__default}"
}

ask_secret() {
    # ask_secret VAR "Вопрос" — с подтверждением, до 3 попыток
    local __var="$1" __prompt="$2" __p1="" __p2="" __try=0
    if [ "$NONINTERACTIVE" -eq 1 ]; then
        return 0  # значение уже в переменной (окружение/существующий файл)
    fi
    while [ $__try -lt 3 ]; do
        __try=$((__try + 1))
        read -r -s -p "$__prompt: " __p1 || __p1=""
        echo
        if [ -z "$__p1" ]; then printf -v "$__var" '%s' ""; return 0; fi
        read -r -s -p "Повторите: " __p2 || __p2=""
        echo
        if [ "$__p1" = "$__p2" ]; then printf -v "$__var" '%s' "$__p1"; return 0; fi
        echo "Пароли не совпали, попробуйте ещё раз." >&2
    done
    echo "Не удалось ввести совпадающий пароль." >&2
    return 1
}

ask_yesno() {
    # ask_yesno VAR "Вопрос" default(1/0)
    local __var="$1" __prompt="$2" __default="$3" __ans="" __cur
    __cur="$(eval "printf '%s' \"\${$__var:-}\"")"
    if [ "$NONINTERACTIVE" -eq 1 ]; then
        [ -n "$__cur" ] || printf -v "$__var" '%s' "$__default"
        return 0
    fi
    local __hint="y/n"
    [ "$__default" = "1" ] && __hint="Y/n"
    [ "$__default" = "0" ] && __hint="y/N"
    read -r -p "$__prompt [$__hint]: " __ans || __ans=""
    case "$(printf '%s' "$__ans" | tr '[:upper:]' '[:lower:]')" in
        y|yes) printf -v "$__var" '%s' "1" ;;
        n|no) printf -v "$__var" '%s' "0" ;;
        "") printf -v "$__var" '%s' "$__default" ;;
        *) printf -v "$__var" '%s' "$__default" ;;
    esac
}

echo "=== PC-router: мастер настройки ==="
echo "Файлы будут записаны в:"
echo "  $CONFIG_FILE"
echo "  $SECRETS_FILE (режим 0600)"
echo "Советы по железу: сначала запустите ./scripts/detect-hardware.sh"
echo

if [ "$NONINTERACTIVE" -eq 0 ]; then
    echo "Режим работы:"
    echo "  1) routed  — WiFi с главного роутера + NAT, своя сеть 192.168.5.x (рекомендуется)"
    echo "  2) bridged — мост в главную сеть (нужен WDS на главном роутере)"
    echo "  3) wired   — главный канал по кабелю, WiFi AP раздаётся дальше"
    read -r -p "Выбор [1]: " choice || choice=""
    case "${choice:-1}" in
        1) PC_ROUTER_MODE="routed" ;;
        2) PC_ROUTER_MODE="bridged" ;;
        3) PC_ROUTER_MODE="wired" ;;
        *) PC_ROUTER_MODE="routed" ;;
    esac
fi

# Подгонка под основной роутер владельца 192.168.0.1 / 192.168.0.0/24:
# в bridged управляющий IP обязан быть свободным адресом той же подсети.
if [ "$PC_ROUTER_MODE" = "bridged" ]; then
    if [ "${LAN_IP:-}" = "192.168.5.1" ]; then
        LAN_IP="192.168.0.2"
        echo "Режим bridged: управляющий IP по умолчанию 192.168.0.2 (сеть главного роутера 192.168.0.0/24, шлюз 192.168.0.1)"
    fi
    [ -n "${LAN_GATEWAY:-}" ] || LAN_GATEWAY="192.168.0.1"
    [ -n "${UPLINK_SUBNET:-}" ] || UPLINK_SUBNET="192.168.0.0/24"
fi

ask TIME_ZONE "Часовой пояс Home Assistant" "$TIME_ZONE"
ask LAN_IP "IP этого роутера в его LAN" "$LAN_IP"
if [ "$PC_ROUTER_MODE" = "bridged" ] && [ "$NONINTERACTIVE" -eq 0 ]; then
    echo "Для bridged: LAN_IP должен быть свободным адресом в подсети главного роутера."
    ask LAN_GATEWAY "IP главного роутера (шлюз; пусто — управляющий IP алиасом)" "${LAN_GATEWAY:-192.168.0.1}"
fi
if [ "$NONINTERACTIVE" -eq 0 ]; then
    ask UPLINK_SUBNET "Подсеть главного роутера" "${UPLINK_SUBNET:-192.168.0.0/24}"
fi
ask ETH_LAN "Ethernet-порт LAN (куда подключать устройства кабелем)" "$ETH_LAN"
if [ "$PC_ROUTER_MODE" = "wired" ]; then
    ask ETH_WAN "Ethernet-порт WAN (кабель от главного роутера)" "${ETH_WAN:-eth1}"
fi
if [ "$PC_ROUTER_MODE" != "wired" ]; then
    ask UPLINK_SSID "SSID главного роутера (WiFi-аплинк)" "$UPLINK_SSID"
    ask_secret UPLINK_PASSWORD "Пароль главного роутера (WiFi)"
fi
ask AP_SSID "SSID точки доступа этого ПК" "$AP_SSID"
ask_secret AP_PASSWORD "Пароль точки доступа этого ПК (минимум 8 символов)"
case "${WIFI_BAND:-5}" in
    5|2.4|auto) : ;;
    *) WIFI_BAND="5" ;;
esac
if [ "$NONINTERACTIVE" -eq 0 ]; then
    ask WIFI_BAND "Диапазон AP: 5, 2.4 или auto" "$WIFI_BAND"
    echo "Если WiFi-карта одна — оставьте radio0/radio0. Если карт две (USB-аплинк) — STA укажите radio1."
    ask WIFI_RADIO_FOR_STA "Радио аплинка (STA)" "$WIFI_RADIO_FOR_STA"
    if [ "$PC_ROUTER_MODE" != "wired" ]; then
        ask UPLINK_CHANNEL "Канал главного роутера (auto или номер; при одной карте важен)" "${UPLINK_CHANNEL:-auto}"
        if [ "${WIFI_RADIO_FOR_STA:-radio0}" != "${WIFI_RADIO_FOR_AP:-radio0}" ]; then
            ask UPLINK_BAND "Диапазон аплинка (вторая карта): 5, 2.4 или auto" "${UPLINK_BAND:-auto}"
        fi
    fi
fi
ask_secret ROOT_PASSWORD "Пароль root для OpenWrt (LuCI/SSH; пусто — зададите при первом входе)"
ask_yesno ENABLE_SAMBA "Включить Samba (файловый доступ к внешнему диску)" "1"
if [ "$ENABLE_SAMBA" = "1" ]; then
    ask SAMBA_USER "Пользователь Samba" "$SAMBA_USER"
    ask_secret SAMBA_PASSWORD "Пароль Samba (пусто — гостевой доступ на запись)"
fi
ask_yesno ENABLE_FILEBROWSER "Включить File Browser (управление диском через веб, порт 8082)" "1"
if [ "$ENABLE_FILEBROWSER" = "1" ]; then
    ask FILEBROWSER_ADMIN_USER "Администратор File Browser" "$FILEBROWSER_ADMIN_USER"
    ask_secret FILEBROWSER_ADMIN_PASSWORD "Пароль администратора File Browser (пусто — создадите при первом входе)"
fi
ask_yesno ENABLE_HOMEASSISTANT "Включить Home Assistant (умный дом, порт 8123)" "1"
ask_yesno ENABLE_FLOW_OFFLOADING "Скорость: fast-path NAT (flow offloading)" "1"
ask CPU_GOVERNOR "Губернатор CPU (performance — быстрее, powersave — экономичнее)" "${CPU_GOVERNOR:-performance}"
if [ "$ENABLE_HOMEASSISTANT" = "1" ] && [ "$NONINTERACTIVE" -eq 0 ]; then
    ask HA_CPU_LIMIT "Лимит CPU контейнеру Home Assistant, напр. 1.5 (пусто — без лимита)" "${HA_CPU_LIMIT:-}"
fi
if [ "$NONINTERACTIVE" -eq 0 ]; then
    ask UPDATE_GITHUB_REPO "GitHub-репозиторий обновлений (owner/repo)" "${UPDATE_GITHUB_REPO:-Elmortal/PC-router}"
fi
ask_yesno ENABLE_ZIGBEE2MQTT "Включить Zigbee2MQTT + MQTT (нужен USB Zigbee-координатор)" "0"
ask_yesno ENABLE_NFS "Включить NFS-шаринг хранилища" "0"
ask_yesno ENABLE_DLNA "Включить DLNA (медиа с диска на телевизоры)" "0"

# --- запись файлов (значения через %q — безопасно для source и для глаз) ---
{
    echo "# Сгенерировано scripts/setup-wizard.sh — не секретная часть конфигурации"
    for k in PC_ROUTER_MODE TIME_ZONE WIFI_COUNTRY LAN_IP LAN_GATEWAY UPLINK_SUBNET UPLINK_CHANNEL UPLINK_BAND ENABLE_FLOW_OFFLOADING CPU_GOVERNOR DISABLE_WIFI_POWERSAVE HA_CPU_LIMIT UPDATE_GITHUB_REPO LAN_NETMASK LAN_DHCP_START LAN_DHCP_LIMIT \
             ETH_LAN ETH_WAN AP_SSID UPLINK_SSID WIFI_RADIO_FOR_AP WIFI_RADIO_FOR_STA \
             WIFI_BAND WIFI_CHANNEL WIFI_HTMODE STORAGE_DEVICE STORAGE_MOUNT \
             ENABLE_SAMBA ENABLE_NFS ENABLE_DLNA ENABLE_FILEBROWSER ENABLE_HOMEASSISTANT ENABLE_ZIGBEE2MQTT; do
        printf '%s=%q\n' "$k" "${!k:-}"
    done
} > "$CONFIG_FILE"

{
    echo "# СЕКРЕТЫ PC-router — chmod 600, НЕ коммитить!"
    for k in UPLINK_PASSWORD AP_PASSWORD ROOT_PASSWORD SAMBA_USER SAMBA_PASSWORD \
             FILEBROWSER_ADMIN_USER FILEBROWSER_ADMIN_PASSWORD; do
        printf '%s=%q\n' "$k" "${!k:-}"
    done
} > "$SECRETS_FILE"
chmod 600 "$SECRETS_FILE"

echo
echo "Записано:"
echo "  $CONFIG_FILE"
echo "  $SECRETS_FILE"

# --- проверка генератором ---
if command -v python3 >/dev/null 2>&1; then
    echo
    echo "--- Проверка конфигурации ---"
    if python3 "$ROOT_DIR/tools/generate_config.py" --config "$CONFIG_FILE" --secrets "$SECRETS_FILE" --check; then
        echo "OK. Следующий шаг: ./scripts/build-openwrt-image.sh"
    else
        echo "Конфигурация НЕ прошла проверку — исправьте значения выше и запустите мастер снова." >&2
        exit 2
    fi
else
    echo "python3 не найден — проверка пропущена (на машине сборки она обязательна)." >&2
fi
