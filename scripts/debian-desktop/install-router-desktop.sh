#!/usr/bin/env bash
# PC-router: ДЕСКТОПНЫЙ профиль — Debian/Ubuntu + KDE Plasma на самом железе.
#
# Зачем: если нужен настоящий рабочий стол с монитором/мышью (как KDE на обычном
# ПК), а сетевые функции роутера — на этой же машине. OpenWrt-профиль для этого
# не подходит: в его фидах нет десктопных пакетов в принципе (см. docs/DESKTOP.md).
#
# Что ставит этот скрипт (идемпотентно, всё через переменные окружения):
#   * KDE Plasma + SDDM с автологином пользователя router и киоском панели
#     (Chromium на весь экран открывает локальную панель PC-router);
#   * маршрутизацию: nftables NAT (uplink = интерфейс по default route),
#     dnsmasq (LAN 192.168.5.0/24), hostapd (своя WiFi-точка),
#     NetworkManager — только для WiFi-аплинка (STA), если задан UPLINK_SSID;
#   * контейнеры HA/FileBrowser/Samba — существующим
#     scripts/install-debian-services.sh (FILEBROWSER_ADMIN_USER/PASSWORD
#     из окружения зададут вход в File Browser);
#   * Панель (scripts/debian-desktop/pc-router-panel.py, порт 80);
#     WireGuard-сервер не ставится — доступ извне только через Tailscale;
#   * релей по выбору: frp на вашем VPS (FRP_SERVER_ADDR), Cloudflare Tunnel
#     (токен или локальный). Tailscale включён по умолчанию (бесплатно, без
#     карты): ENABLE_TAILSCALE=0 — выключить, TAILSCALE_AUTHKEY — автовход;
#   * VPN-клиент для всей сети: VPN_CLIENT_CONF_FILE=/path/provider.conf —
#     весь трафик LAN/AP идёт в WireGuard-туннель pcrvpn
#     (NAT + kill-switch по умолчанию; VPN_CLIENT_KILLSWITCH=0 — без него);
#   * Zapret (nfqws) опционально: ENABLE_ZAPRET=1 — очередь в nftables только
#     для форвард-трафика клиентов (LAN/AP), стратегия — ZAPRET_ARGS.
#
# Запуск на целевом ПК (Debian 12 или новее, Ubuntu 24.04+):
#   sudo AP_SSID=PC-Router AP_PASSWORD=... UPLINK_SSID=MainRouter UPLINK_PASSWORD=... \
#        ./scripts/debian-desktop/install-router-desktop.sh
#   ./scripts/debian-desktop/install-router-desktop.sh --dry-run   # только план
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"
DRY_RUN=0
while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) DRY_RUN=1; shift ;;
        -h|--help) sed -n '2,30p' "$0"; exit 0 ;;
        *) echo "Неизвестный аргумент: $1" >&2; exit 2 ;;
    esac
done

AP_SSID="${AP_SSID:-PC-Router}"
AP_PASSWORD="${AP_PASSWORD:-}"
UPLINK_SSID="${UPLINK_SSID:-}"
UPLINK_PASSWORD="${UPLINK_PASSWORD:-}"
STA_IFACE="${STA_IFACE:-wlan0}"
AP_IFACE="${AP_IFACE:-wlanap0}"
LAN_IP="${LAN_IP:-192.168.5.1}"
LAN_NETMASK="${LAN_NETMASK:-255.255.255.0}"
STORAGE_PATH="${STORAGE_PATH:-/mnt/storage}"
TIME_ZONE="${TIME_ZONE:-Europe/Amsterdam}"
DESKTOP_USER="${DESKTOP_USER:-router}"
# Пароль пользователя рабочего стола (нужен для входа в TTY при проблемах с GUI;
# по умолчанию равен имени пользователя — смените после установки: passwd $DESKTOP_USER)
DESKTOP_PASSWORD="${DESKTOP_PASSWORD:-$DESKTOP_USER}"
WIFI_BAND="${WIFI_BAND:-5}"
# Regulatory-домен WiFi точки (hostapd country_code): для России — WIFI_COUNTRY=RU
WIFI_COUNTRY="${WIFI_COUNTRY:-NL}"
FRP_SERVER_ADDR="${FRP_SERVER_ADDR:-}"
FRP_SERVER_PORT="${FRP_SERVER_PORT:-7000}"
FRP_TOKEN="${FRP_TOKEN:-}"
FRP_REMOTE_HA_PORT="${FRP_REMOTE_HA_PORT:-18123}"
FRP_REMOTE_PANEL_PORT="${FRP_REMOTE_PANEL_PORT:-18080}"
FRP_VERSION="${FRP_VERSION:-0.62.1}"
CLOUDFLARE_TUNNEL_TOKEN="${CLOUDFLARE_TUNNEL_TOKEN:-}"
CLOUDFLARED_VERSION="${CLOUDFLARED_VERSION:-2024.12.2}"
CLOUDFLARE_CREDENTIALS_JSON="${CLOUDFLARE_CREDENTIALS_JSON:-}"
CLOUDFLARE_HOME_DOMAIN="${CLOUDFLARE_HOME_DOMAIN:-}"
CLOUDFLARE_PANEL_DOMAIN="${CLOUDFLARE_PANEL_DOMAIN:-}"
ENABLE_TAILSCALE="${ENABLE_TAILSCALE:-1}"
TAILSCALE_AUTHKEY="${TAILSCALE_AUTHKEY:-}"
TAILSCALE_HOSTNAME="${TAILSCALE_HOSTNAME:-pc-router}"
# Zapret (DPI-desync nfqws): выключен по умолчанию, бинарник качается с GitHub
# (форк bol-van/zapret), ZAPRET_ARGS — своя стратегия одной строкой.
ENABLE_ZAPRET="${ENABLE_ZAPRET:-0}"
ZAPRET_VERSION="${ZAPRET_VERSION:-master}"
ZAPRET_ARGS="${ZAPRET_ARGS:-}"
# VPN-клиент «для всей сети»: путь к WireGuard-конфигу провайдера (full-tunnel).
# Пусто = выключено. Конфиг обязан содержать [Interface]/[Peer]/Endpoint/AllowedIPs.
VPN_CLIENT_CONF_FILE="${VPN_CLIENT_CONF_FILE:-}"
VPN_CLIENT_KILLSWITCH="${VPN_CLIENT_KILLSWITCH:-1}"
PANEL_DIR="/opt/pc-router"
LAN_PREFIX="$(printf '%s' "$LAN_IP" | cut -d. -f1-3)"
while [ "$STORAGE_PATH" != "/" ]; do
    case "$STORAGE_PATH" in */) STORAGE_PATH="${STORAGE_PATH%/}" ;; *) break ;; esac
done

log() { echo "==> $*"; }
redact_secrets() { # $1 без значений секретов — для dry-run вывода (его часто прикладывают к багам)
    local s="$1" v
    local val
    for v in AP_PASSWORD UPLINK_PASSWORD DESKTOP_PASSWORD FRP_TOKEN CLOUDFLARE_TUNNEL_TOKEN CLOUDFLARE_CREDENTIALS_JSON TAILSCALE_AUTHKEY; do
        val="${!v}"
        # Короткие значения (напр. дефолтный пароль = имя пользователя "router")
        # не маскируем, иначе правим невинные слова вроде pc-router в выводе.
        if [ "${#val}" -ge 8 ]; then s="${s//"$val"/***}"; fi
    done
    printf '%s' "$s"
}
run() {
    if [ "$DRY_RUN" = "1" ]; then printf '+ %s\n' "$(redact_secrets "$*")"; else "$@"; fi
}
write_file() { # write_file PATH < content
    local path="$1" content
    content="$(cat)"
    if [ "$DRY_RUN" = "1" ]; then
        echo "[dry-run] write $path:"
        printf '%s\n' "$(redact_secrets "$content")" | sed 's/^/    /'
        return 0
    fi
    mkdir -p "$(dirname "$path")"
    printf '%s\n' "$content" > "$path"
}

# --- Валидация окружения: падаем ДО изменений с понятной ошибкой, а не молчащим hostapd ---
die() { echo "ОШИБКА: $*" >&2; exit 1; }
case "$DESKTOP_USER" in
    ''|*[!a-z0-9_-]*|[0-9]*) die "DESKTOP_USER='$DESKTOP_USER' недопустим (строчные буквы/цифры/_/-, не с цифры)" ;;
esac
case "$LAN_IP" in
    *[!0-9.]*|'') die "LAN_IP='$LAN_IP' — не IPv4-адрес" ;;
esac
[ "$(printf '%s' "$LAN_IP" | awk -F. '{print NF}')" = "4" ] || die "LAN_IP='$LAN_IP' — не IPv4-адрес"
[ "$LAN_NETMASK" = "255.255.255.0" ] || die "LAN_NETMASK='$LAN_NETMASK': десктопный профиль рассчитан на /24 (255.255.255.0)"
case "$ENABLE_TAILSCALE" in 0|1) ;; *) die "ENABLE_TAILSCALE='$ENABLE_TAILSCALE' должен быть 0 или 1" ;; esac
case "$ENABLE_ZAPRET" in 0|1) ;; *) die "ENABLE_ZAPRET='$ENABLE_ZAPRET' должен быть 0 или 1" ;; esac
case "$VPN_CLIENT_KILLSWITCH" in 0|1) ;; *) die "VPN_CLIENT_KILLSWITCH='$VPN_CLIENT_KILLSWITCH' должен быть 0 или 1" ;; esac
VPN_CLIENT_ENABLED=0
VPN_CLIENT_DNS=""
if [ -n "$VPN_CLIENT_CONF_FILE" ]; then
    [ -f "$VPN_CLIENT_CONF_FILE" ] || die "VPN_CLIENT_CONF_FILE='$VPN_CLIENT_CONF_FILE' не найден — укажите путь к WireGuard-конфигу провайдера (или оставьте пустым, чтобы выключить VPN-клиент)"
    for _need in '^\[Interface\]' '^PrivateKey' '^\[Peer\]' '^PublicKey' '^Endpoint' '^AllowedIPs' '^Address'; do
        grep -qE "$_need" "$VPN_CLIENT_CONF_FILE" || die "VPN_CLIENT_CONF_FILE: не хватает строки '$_need' — это не WireGuard-клиентский конфиг?"
    done
    VPN_CLIENT_ENABLED=1
    VPN_CLIENT_DNS="$(grep -E '^DNS' "$VPN_CLIENT_CONF_FILE" | head -n1 | cut -d= -f2- | tr -d ' ' | cut -d, -f1)"
    case "$VPN_CLIENT_DNS" in *[!0-9.]*|'') VPN_CLIENT_DNS="" ;; esac
fi
WIFI_COUNTRY="$(printf '%s' "$WIFI_COUNTRY" | tr '[:lower:]' '[:upper:]')"
case "$WIFI_COUNTRY" in
    [A-Z][A-Z]) ;;
    *) die "WIFI_COUNTRY='$WIFI_COUNTRY' должен быть кодом из двух букв (RU, NL, DE…)" ;;
esac
if [ -n "$AP_PASSWORD" ]; then
    len="$(printf '%s' "$AP_PASSWORD" | wc -c)"
    { [ "$len" -ge 8 ] && [ "$len" -le 63 ]; } || die "AP_PASSWORD длиной $len байт: WPA2 требует 8–63 — hostapd с таким паролем не запустится. Задайте длинный пароль или пустой для открытой сети."
fi
len="$(printf '%s' "$AP_SSID" | wc -c)"
[ "$len" -le 32 ] || die "AP_SSID длиннее 32 байт — больше не позволяет стандарт WiFi"

if [ "$DRY_RUN" != "1" ] && [ "$(id -u)" != "0" ]; then
    echo "Нужны права root. Запуск: sudo AP_SSID=... $0" >&2
    exit 1
fi

log "PC-router ДЕСКТОПНЫЙ профиль (Debian + KDE): AP=$AP_SSID LAN=$LAN_IP storage=$STORAGE_PATH user=$DESKTOP_USER dry-run=$DRY_RUN"

# ── 1. Пакеты ────────────────────────────────────────────────────────────────
log "[1/9] Пакеты: KDE Plasma, SDDM, Chromium, hostapd, dnsmasq, nftables, Docker, Samba, WireGuard-клиент"
if [ "${SKIP_APT:-0}" = "1" ]; then
    log "SKIP_APT=1: пропускаю установку пакетов (уже установлены в образе)"
else
    run apt-get update -qq
    run apt-get install -y kde-plasma-desktop sddm chromium network-manager hostapd dnsmasq nftables \
        docker.io curl ca-certificates samba wireguard-tools python3 iw jq util-linux
fi

# ── 2. Пользователь рабочего стола + автологин ───────────────────────────────
log "[2/9] Пользователь $DESKTOP_USER и автологин KDE"
if [ "$DRY_RUN" = "1" ]; then
    echo "+ useradd -m -s /bin/bash $DESKTOP_USER (если нет; пароль задаётся из DESKTOP_PASSWORD); группы: sudo,video,render,input,audio,docker"
else
    # Пароль задаём только новому пользователю или заблокированному аккаунту
    # (создан старым установщиком без пароля): повторный запуск НЕ должен
    # сбрасывать пароль, который пользователь сменил после установки.
    if id "$DESKTOP_USER" >/dev/null 2>&1; then
        if [ "$(passwd -S "$DESKTOP_USER" 2>/dev/null | awk '{print $2}')" = "L" ]; then
            printf '%s:%s\n' "$DESKTOP_USER" "$DESKTOP_PASSWORD" | chpasswd || true
            echo "Аккаунт $DESKTOP_USER был заблокирован — задан пароль: $DESKTOP_PASSWORD (смените: passwd $DESKTOP_USER)"
        fi
    else
        useradd -m -s /bin/bash "$DESKTOP_USER"
        printf '%s:%s\n' "$DESKTOP_USER" "$DESKTOP_PASSWORD" | chpasswd || true
        echo "Пароль пользователя $DESKTOP_USER: $DESKTOP_PASSWORD (смените: passwd $DESKTOP_USER)"
    fi
    usermod -aG sudo,video,render,input,audio,docker "$DESKTOP_USER" || true
fi
write_file /etc/sudoers.d/pc-router <<EOF
# PC-router desktop profile: пользователь рабочего стола может sudo без пароля
# (удобно для киоска дома; уберите файл, если нужна парольная защита sudo).
$DESKTOP_USER ALL=(ALL) NOPASSWD:ALL
EOF
run chmod 440 /etc/sudoers.d/pc-router
write_file /etc/sddm.conf.d/pc-router.conf <<EOF
[Autologin]
User=$DESKTOP_USER
Session=plasma
Relogin=false
EOF

# ── 3. Инaтерфейсы: uplink (default route), LAN, AP ──────────────────────────
UPLINK_IF="$(ip route 2>/dev/null | awk '/^default/{print $5; exit}')"
[ -n "$UPLINK_IF" ] || UPLINK_IF="eth0"
UPSTREAM_GW="$(ip route 2>/dev/null | awk '/^default/{print $3; exit}')"
[ -n "$UPSTREAM_GW" ] || UPSTREAM_GW="192.168.0.1"
case "$UPSTREAM_GW" in *[!0-9.]*|'') UPSTREAM_GW="192.168.0.1" ;; esac
# Ubuntu использует предсказуемые имена: enp*/eno*/ens* (PCI), enx* (USB), wl* (WiFi).
# Старый поиск только по eth* такие интерфейсы не находил (LAN ошибочно попадал
# на WiFi-аплинк wlo1). Ищем среди всех ethernet-имён, USB — последним.
LAN_IF=""
for n in /sys/class/net/enp* /sys/class/net/eno* /sys/class/net/ens* /sys/class/net/eth* /sys/class/net/enx*; do
    [ -e "$n" ] || continue
    b="$(basename "$n")"
    [ "$b" != "$UPLINK_IF" ] && LAN_IF="$b" && break
done
[ -n "$LAN_IF" ] || LAN_IF="$UPLINK_IF"
# STA-интерфейс: физический WiFi на Ubuntu — wlo*/wlp* (не wlan0 и НЕ виртуальный
# AP wlanap0, который создают прошлые запуски установщика: он тоже попадает под wl*).
if [ "$STA_IFACE" = "$AP_IFACE" ] || [ ! -e "/sys/class/net/$STA_IFACE" ]; then
    for pat in 'wlo*' 'wlp*' 'wl*'; do
        for n in /sys/class/net/$pat; do
            [ -e "$n" ] || continue
            b="$(basename "$n")"
            [ "$b" = "$AP_IFACE" ] && continue
            case "$b" in *ap[0-9]*) continue ;; esac
            STA_IFACE="$b"
            break 2
        done
    done
fi
# Имя phy радио (для lan-up: iw phy <name> interface add ...) — из sysfs STA-интерфейса.
PHY_NAME="phy0"
[ -r "/sys/class/net/$STA_IFACE/phy80211/name" ] && PHY_NAME="$(cat "/sys/class/net/$STA_IFACE/phy80211/name" 2>/dev/null || echo phy0)"
log "[3/9] Интерфейсы: uplink=$UPLINK_IF (шлюз $UPSTREAM_GW), LAN=$LAN_IF, STA=$STA_IFACE, AP=$AP_IFACE"
[ -e "/sys/class/net/$STA_IFACE" ] || log "ВНИМАНИЕ: STA-интерфейс $STA_IFACE не найден — WiFi-аплинк и точка доступа будут недоступны (проверьте STA_IFACE и радиокарту)"
if [ "$LAN_IF" = "$UPLINK_IF" ]; then
    log "ВНИМАНИЕ: сетевой Ethernet-интерфейс один — LAN-адрес $LAN_IP будет добавлен вторым адресом на $UPLINK_IF (адрес аплинка не сбрасывается). Для полноценного роутера нужна вторая сетевая карта или WiFi-аплинк."
fi

write_file /etc/sysctl.d/99-pc-router.conf <<EOF
net.ipv4.ip_forward=1
net.ipv6.conf.all.forwarding=1
EOF
run sysctl --system

write_file /usr/local/sbin/pc-router-lan-up.sh <<EOF
#!/bin/sh
# PC-router: виртуальный AP-интерфейс + адреса LAN (вызывается systemd-юнитом)
iw phy $PHY_NAME interface add $AP_IFACE type __ap 2>/dev/null || true
ip link set $AP_IFACE up 2>/dev/null || true
# Одна радиокарта: AP обязан работать на канале STA-подключения, иначе hostapd
# падает при старте (разные hw_mode/channel на одном радио драйвер не примет).
# Синхронизируем конфиг hostapd с фактическим каналом STA, если он подключён.
sta_info="\$(iw dev $STA_IFACE info 2>/dev/null)"
sta_ch="\$(printf '%s\n' "\$sta_info" | awk '/channel [0-9]+/{print \$2; exit}')"
sta_freq="\$(printf '%s\n' "\$sta_info" | awk '/channel [0-9]+ \(/{f=\$3; gsub(/[^0-9]/,"",f); print f; exit}')"
if [ -n "\$sta_ch" ]; then
    sed -i "s/^channel=.*/channel=\$sta_ch/" /etc/hostapd/pc-router.conf 2>/dev/null || true
    if [ -n "\$sta_freq" ] && [ "\$sta_freq" -lt 3000 ] 2>/dev/null; then
        sed -i "s/^hw_mode=.*/hw_mode=g/" /etc/hostapd/pc-router.conf 2>/dev/null || true
    elif [ -n "\$sta_freq" ]; then
        sed -i "s/^hw_mode=.*/hw_mode=a/" /etc/hostapd/pc-router.conf 2>/dev/null || true
    fi
fi
# Сбрасываем адреса LAN-интерфейса ТОЛЬКО если это не аплинк: иначе ПК потеряет интернет.
[ "$LAN_IF" != "$UPLINK_IF" ] && ip addr flush dev $LAN_IF 2>/dev/null || true
ip addr add $LAN_IP/24 dev $LAN_IF 2>/dev/null || true
ip addr add $LAN_IP/24 dev $AP_IFACE 2>/dev/null || true
ip link set $LAN_IF up 2>/dev/null || true
EOF
run chmod +x /usr/local/sbin/pc-router-lan-up.sh
write_file /etc/systemd/system/pc-router-lan.service <<EOF
[Unit]
Description=PC-router LAN interfaces (virtual AP + LAN addresses)
Before=hostapd.service dnsmasq.service
After=network-pre.target
Wants=network-pre.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/pc-router-lan-up.sh
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
EOF

# ── 3b. Zapret (nfqws) — опционально (ENABLE_ZAPRET=1) ───────────────────────
# Бинарник ставим ДО генерации файрвола: правила queue в nftables добавляем
# только если nfqws реально встал, иначе пакеты уйдут в несуществующую очередь
# и интернет клиентов ляжет. Очередь — только forward (клиенты LAN/AP/WG/
# Tailscale-подсети), собственный трафик роутера zapret не трогает.
ZAPRET_OK=0
ZAPRET_NFT=""
if [ "$ENABLE_ZAPRET" = "1" ]; then
    log "[3b/9] Zapret (nfqws): получение бинарника (реф. $ZAPRET_VERSION)"
    case "$ZAPRET_VERSION" in
        master|main) ZAPRET_REF="heads/$ZAPRET_VERSION" ;;
        *) ZAPRET_REF="tags/$ZAPRET_VERSION" ;;
    esac
    zapret_arch="$(uname -m)"
    case "$zapret_arch" in x86_64) zapret_arch="linux-x64" ;; aarch64|arm64) zapret_arch="linux-arm64" ;; *) zapret_arch="linux-x64" ;; esac
    if run curl -fsSL -o /tmp/zapret.tar.gz "https://github.com/bol-van/zapret/archive/refs/$ZAPRET_REF.tar.gz" \
       && run tar -xzf /tmp/zapret.tar.gz -C /tmp; then
        if [ "$DRY_RUN" = "1" ]; then
            echo "+ install -m 0755 /tmp/zapret-*/binaries/$zapret_arch/nfqws /opt/zapret/nfqws"
            ZAPRET_OK=1
        else
            ZAPRET_SRC_DIR=""
            for _zd in /tmp/zapret-*; do
                [ -d "$_zd/binaries" ] && { ZAPRET_SRC_DIR="$_zd"; break; }
            done
            ZAPRET_BIN=""
            for _cand in nfqws nfqws2; do
                if [ -n "$ZAPRET_SRC_DIR" ] && [ -f "$ZAPRET_SRC_DIR/binaries/$zapret_arch/$_cand" ]; then
                    ZAPRET_BIN="$_cand"; break
                fi
            done
            if [ -n "$ZAPRET_BIN" ]; then
                run mkdir -p /opt/zapret
                run install -m 0755 "$ZAPRET_SRC_DIR/binaries/$zapret_arch/$ZAPRET_BIN" /opt/zapret/nfqws
                [ -d "$ZAPRET_SRC_DIR/lists" ] && run cp -a "$ZAPRET_SRC_DIR/lists" /opt/zapret/lists || true
                [ -x /opt/zapret/nfqws ] && ZAPRET_OK=1
            fi
        fi
    fi
    if [ "$ZAPRET_OK" = "1" ]; then
        ZAPRET_NFT="        iifname { \"$LAN_IF\", \"$AP_IFACE\", \"tailscale0\" } oifname \"$UPLINK_IF\" tcp dport { 80, 443, 8080, 8443 } queue to 200
        iifname { \"$LAN_IF\", \"$AP_IFACE\", \"tailscale0\" } oifname \"$UPLINK_IF\" udp dport { 443, 50000, 50001 } queue to 200"
        # Стратегию не перезаписываем при повторном запуске, если пользователь
        # настроил /etc/zapret/nfqws.args вручную (явный ZAPRET_ARGS — перезаписывает).
        if [ -n "$ZAPRET_ARGS" ] || [ ! -f /etc/zapret/nfqws.args ]; then
            ZAPRET_DEFAULT_ARGS="--filter-tcp=80 --dpi-desync=fake,split2 --dpi-desync-autottl=2 --dpi-desync-fooling=md5sig --filter-tcp=443 --dpi-desync=fake,multisplit --dpi-desync-split-seqovl=652 --dpi-desync-fooling=md5sig --dpi-desync-fake-tls-mod=none --filter-udp=443 --dpi-desync=fake --dpi-desync-repeats=6 --dpi-desync-fooling=md5sig --filter-udp=50000-50010 --dpi-desync=fake --dpi-desync-delay=2"
            write_file /etc/zapret/nfqws.args <<EOF2
${ZAPRET_ARGS:-$ZAPRET_DEFAULT_ARGS}
EOF2
        fi
        write_file /etc/systemd/system/pc-router-zapret.service <<EOF
[Unit]
Description=PC-router Zapret (nfqws DPI desync, queue 200)
After=network-online.target pc-router-firewall.service
Wants=network-online.target
Requires=pc-router-firewall.service

[Service]
ExecStart=/opt/zapret/nfqws --qnum=200 @/etc/zapret/nfqws.args
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
        run systemctl enable pc-router-zapret.service
        run systemctl restart pc-router-zapret.service || log "ВНИМАНИЕ: zapret не запустился — см. journalctl -u pc-router-zapret -n 20; стратегия: /etc/zapret/nfqws.args"
    else
        log "ВНИМАНИЕ: Zapret не установлен (скачивание/бинарник недоступны) — правила queue НЕ добавляю, интернет клиентов не страдает. Позже повторите установку с ENABLE_ZAPRET=1."
    fi
fi

# ── 4. Файрвол/NAT (nftables) ─────────────────────────────────────────────────
# VPN-клиент для всей сети: NAT в туннель + форвард только в туннель
# (kill-switch: прямой выход клиентов в аплинк запрещён, чтобы трафик не тёк мимо VPN).
VPN_NAT_NFT=""
VPN_FWD_NFT="        iifname { \"$LAN_IF\", \"$AP_IFACE\", \"tailscale0\" } accept"
if [ "$VPN_CLIENT_ENABLED" = "1" ]; then
    VPN_NAT_NFT="        oifname \"pcrvpn\" masquerade"
    VPN_FWD_NFT="        iifname { \"$LAN_IF\", \"$AP_IFACE\", \"tailscale0\" } oifname \"pcrvpn\" accept"
    if [ "$VPN_CLIENT_KILLSWITCH" = "1" ]; then
        VPN_FWD_NFT="$VPN_FWD_NFT
        iifname { \"$LAN_IF\", \"$AP_IFACE\", \"tailscale0\" } oifname \"$UPLINK_IF\" drop"
    else
        VPN_FWD_NFT="$VPN_FWD_NFT
        iifname { \"$LAN_IF\", \"$AP_IFACE\", \"tailscale0\" } accept"
    fi
fi
log "[4/9] nftables: NAT на $UPLINK_IF, форвард из LAN/AP/VPN"
write_file /etc/nftables.d/pc-router.nft <<EOF
table ip pcrouter {
    chain postrouting {
        type nat hook postrouting priority 100; policy accept;
        oifname "$UPLINK_IF" masquerade
$VPN_NAT_NFT
    }
    chain forward {
        type filter hook forward priority 0; policy drop;
        ct state established,related accept
$ZAPRET_NFT
$VPN_FWD_NFT
    }
    chain input {
        type filter hook input priority 0; policy drop;
        iif "lo" accept
        ct state established,related accept
        ip protocol icmp accept
        iifname "$UPLINK_IF" udp dport 68 accept
        iifname { "$LAN_IF", "$AP_IFACE", "tailscale0" } udp dport { 53, 67 } accept
        iifname { "$LAN_IF", "$AP_IFACE", "tailscale0" } tcp dport { 22, 80, 443, 445, 8123, 8082, 9091 } accept
    }
}
EOF
write_file /etc/systemd/system/pc-router-firewall.service <<EOF
[Unit]
Description=PC-router firewall/NAT (nftables)
After=network-pre.target
Wants=network-pre.target

[Service]
Type=oneshot
ExecStart=/usr/sbin/nft -f /etc/nftables.d/pc-router.nft
ExecStop=/usr/sbin/nft delete table ip pcrouter
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
EOF

# ── 5. DHCP/DNS (dnsmasq) + WiFi-точка (hostapd), аплинк WiFi (NM) ───────────
log "[5/9] dnsmasq + hostapd (AP $AP_SSID), аплинк $STA_IFACE"
DNS_UPSTREAM="${VPN_CLIENT_DNS:-$UPSTREAM_GW}"
write_file /etc/dnsmasq.d/pc-router.conf <<EOF
$([ "$LAN_IF" != "$UPLINK_IF" ] && printf 'interface=%s\n' "$LAN_IF")interface=$AP_IFACE
bind-interfaces
domain=lan
local=/lan/
dhcp-range=$LAN_PREFIX.100,$LAN_PREFIX.249,255.255.255.0,12h
server=$DNS_UPSTREAM
EOF
if [ "$WIFI_BAND" = "5" ]; then HW_MODE="a"; CHANNEL="36"; else HW_MODE="g"; CHANNEL="6"; fi
if [ -n "$AP_PASSWORD" ]; then
    WPA_LINES="wpa=2
wpa_passphrase=$AP_PASSWORD
wpa_key_mgmt=WPA-PSK"
else
    WPA_LINES="wpa=0"
    echo "ВНИМАНИЕ: AP_PASSWORD пуст — точка доступа открытая (без пароля)."
fi
write_file /etc/hostapd/pc-router.conf <<EOF
interface=$AP_IFACE
driver=nl80211
ssid=$AP_SSID
country_code=$WIFI_COUNTRY
hw_mode=$HW_MODE
channel=$CHANNEL
ieee80211n=1
wmm_enabled=1
$WPA_LINES
EOF
write_file /etc/default/hostapd <<EOF
DAEMON_CONF="/etc/hostapd/pc-router.conf"
EOF
# На чистой Ubuntu/Debian юниты hostapd (и иногда dnsmasq) могут быть masked
# (симлинк на /dev/null): enable тогда падает с "Unit ... is masked" — снимаем маску.
run systemctl unmask hostapd dnsmasq
run systemctl enable hostapd dnsmasq

# STA-интерфейс НИКОГДА не должен попадать в unmanaged: иначе в KDE пропадёт WiFi.
UNMANAGED_LIST="interface-name:$AP_IFACE"
if [ "$LAN_IF" != "$STA_IFACE" ] && [ "$LAN_IF" != "$AP_IFACE" ]; then
    UNMANAGED_LIST="$UNMANAGED_LIST;interface-name:$LAN_IF"
fi
write_file /etc/NetworkManager/conf.d/pc-router.conf <<EOF
[keyfile]
unmanaged-devices=$UNMANAGED_LIST
EOF
if [ -n "$UPLINK_SSID" ]; then
    if [ -n "$UPLINK_PASSWORD" ]; then
        run nmcli connection delete pc-router-uplink || true
        run nmcli connection add type wifi con-name pc-router-uplink ifname "$STA_IFACE" ssid "$UPLINK_SSID" \
            wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$UPLINK_PASSWORD" \
            || log "ВНИМАНИЕ: не удалось создать NM-подключение pc-router-uplink для STA=$STA_IFACE — подключение к главной WiFi можно сделать вручную в KDE (менеджер сетей)"
    else
        run nmcli connection delete pc-router-uplink || true
        run nmcli connection add type wifi con-name pc-router-uplink ifname "$STA_IFACE" ssid "$UPLINK_SSID" \
            || log "ВНИМАНИЕ: не удалось создать NM-подключение pc-router-uplink для STA=$STA_IFACE — подключение к главной WiFi можно сделать вручную в KDE (менеджер сетей)"
    fi
    run nmcli connection modify pc-router-uplink ipv4.method auto wifi.powersave 2 connection.autoconnect yes || true
fi

# ── 6. Контейнеры HA/FileBrowser + Samba (существующий установщик) ───────────
log "[6/9] Контейнеры и Samba (scripts/install-debian-services.sh)"
run bash "$ROOT_DIR/scripts/install-debian-services.sh" --storage "$STORAGE_PATH" --timezone "$TIME_ZONE" \
    || log "ВНИМАНИЕ: шаг контейнеров (HA/FileBrowser) не завершился — проверьте сеть/docker и повторите: sudo bash scripts/install-debian-services.sh --storage $STORAGE_PATH --timezone $TIME_ZONE"

# ── 7. Среда роутера + VPN-клиент для всей сети ────────────────────────────
log "[7/9] Среда роутера (pc-router.env)"
run mkdir -p /usr/libexec/pc-router /etc/pc-router
run cp "$ROOT_DIR/openwrt/files/usr/libexec/pc-router/common.sh" /usr/libexec/pc-router/common.sh
write_file /etc/pc-router/pc-router.env <<EOF
PC_ROUTER_MODE='debian'
LAN_IP='$LAN_IP'
LAN_NETMASK='$LAN_NETMASK'
UPLINK_SUBNET='$UPSTREAM_GW/24'
STORAGE_MOUNT='$STORAGE_PATH'
ENABLE_DDNS='0'
# Полный слепок конфигурации для веб-панели (раздел «Сеть» правит эти же файлы;
# секреты — пароли WiFi/аплинка — сюда НЕ пишем, только факты наличия).
AP_SSID='$AP_SSID'
UPLINK_SSID='$UPLINK_SSID'
WIFI_COUNTRY='$WIFI_COUNTRY'
TIME_ZONE='$TIME_ZONE'
ENABLE_TAILSCALE='$ENABLE_TAILSCALE'
TAILSCALE_HOSTNAME='$TAILSCALE_HOSTNAME'
ENABLE_ZAPRET='$ENABLE_ZAPRET'
VPN_CLIENT_ENABLED='$VPN_CLIENT_ENABLED'
VPN_CLIENT_KILLSWITCH='$VPN_CLIENT_KILLSWITCH'
EOF

# VPN-клиент для всей сети («VPN раздаётся всем»): туннель pcrvpn, весь
# клиентский трафик LAN/AP уходит в него (NAT и маршруты — шаг 4), DNS клиентов — из конфига туннеля (шаг 5).
if [ "$VPN_CLIENT_ENABLED" = "1" ]; then
    log "[7/9] VPN-клиент для всей сети: туннель pcrvpn из $VPN_CLIENT_CONF_FILE"
    grep -qE '^AllowedIPs.*0\.0\.0\.0/0' "$VPN_CLIENT_CONF_FILE" || log "ВНИМАНИЕ: AllowedIPs в конфиге без 0.0.0.0/0 — через туннель пойдёт только часть трафика. Для «VPN всем» скачайте у провайдера full-tunnel WireGuard-конфиг."
    # Копируем без Pre/PostUp и Table: wg-quick не должен выполнять чужие скрипты
    # от root, а маршруты туннеля обязаны ставиться (иначе Table=off их отключит).
    if [ "$DRY_RUN" = "1" ]; then
        echo "+ grep -vE '^(PreUp|PostUp|PreDown|PostDown|Table)' $VPN_CLIENT_CONF_FILE > /etc/wireguard/pcrvpn.conf (chmod 600)"
    else
        grep -vE '^(PreUp|PostUp|PreDown|PostDown|Table)' "$VPN_CLIENT_CONF_FILE" > /etc/wireguard/pcrvpn.conf && chmod 600 /etc/wireguard/pcrvpn.conf
    fi
    write_file /etc/systemd/system/pc-router-vpnclient.service <<EOF
[Unit]
Description=PC-router VPN client gateway (all LAN traffic via WireGuard tunnel pcrvpn)
After=network-online.target pc-router-firewall.service
Wants=network-online.target
Requires=pc-router-firewall.service

[Service]
Type=oneshot
ExecStart=/usr/bin/wg-quick up pcrvpn
ExecStop=/usr/bin/wg-quick down pcrvpn
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
EOF
    run systemctl enable pc-router-vpnclient.service
    run systemctl restart pc-router-vpnclient.service || log "ВНИМАНИЕ: VPN-туннель не поднялся — см. journalctl -u pc-router-vpnclient -n 30; проверка: wg-quick strip pcrvpn"
fi

# ── 8. Релей (KeenDNS-аналог): свой VPS (frp) ИЛИ Cloudflare Tunnel (без VPS) ──
if [ -n "$FRP_SERVER_ADDR" ]; then
    log "[8/9] frpc-релей -> $FRP_SERVER_ADDR:$FRP_SERVER_PORT"
    arch="$(uname -m)"
    case "$arch" in x86_64) arch="amd64" ;; aarch64|arm64) arch="arm64" ;; i386|i686) arch="386" ;; esac
    FRP_TOKEN_ESC="$(printf '%s' "$FRP_TOKEN" | sed 's/\\/\\\\/g; s/"/\\"/g')"
    run curl -fsSL -o /tmp/frp.tar.gz "https://github.com/fatedier/frp/releases/download/v${FRP_VERSION}/frp_${FRP_VERSION}_linux_${arch}.tar.gz"
    run tar -xzf /tmp/frp.tar.gz -C /tmp
    run install -m 0755 "/tmp/frp_${FRP_VERSION}_linux_${arch}/frpc" /usr/local/bin/frpc
    write_file /etc/frp/frpc.toml <<EOF
serverAddr = "$FRP_SERVER_ADDR"
serverPort = $FRP_SERVER_PORT
auth.method = "token"
auth.token = "$FRP_TOKEN_ESC"

[[proxies]]
name = "pcrouter-ha"
type = "tcp"
localIP = "127.0.0.1"
localPort = 8123
remotePort = $FRP_REMOTE_HA_PORT

[[proxies]]
name = "pcrouter-panel"
type = "tcp"
localIP = "127.0.0.1"
localPort = 80
remotePort = $FRP_REMOTE_PANEL_PORT
EOF
    run chmod 600 /etc/frp/frpc.toml
    write_file /etc/systemd/system/pc-router-frpc.service <<EOF
[Unit]
Description=PC-router frpc relay client (own VPS)
After=network-online.target pc-router-panel.service
Wants=network-online.target

[Service]
ExecStart=/usr/local/bin/frpc -c /etc/frp/frpc.toml
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
    run systemctl enable pc-router-frpc
    run systemctl restart pc-router-frpc || log "ВНИМАНИЕ: frpc не перезапустился — см. journalctl -u pc-router-frpc -n 20"
elif [ -n "$CLOUDFLARE_CREDENTIALS_JSON" ]; then
    echo "  Cloudflare (local): https://$CLOUDFLARE_HOME_DOMAIN -> HA · https://$CLOUDFLARE_PANEL_DOMAIN -> панель (DNS-маршруты создаются `cloudflared tunnel route dns` на вашем ПК)"
fi
cf_arch="$(uname -m)"; case "$cf_arch" in x86_64) cf_arch="amd64" ;; aarch64|arm64) cf_arch="arm64" ;; esac
if [ -n "$CLOUDFLARE_TUNNEL_TOKEN" ]; then
    log "[8/9] Cloudflare Tunnel (KeenDNS-аналог без VPS): маршруты home.* -> :8123 задаются в Zero Trust"
    if ! run curl -fsSL -o /tmp/cloudflared "https://github.com/cloudflare/cloudflared/releases/download/${CLOUDFLARED_VERSION}/cloudflared-linux-$cf_arch"; then
        run curl -fsSL -o /tmp/cloudflared "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-$cf_arch"
    fi
    run chmod +x /tmp/cloudflared
    run install -m 0755 /tmp/cloudflared /usr/local/bin/cloudflared
    run mkdir -p /etc/cloudflared
    write_file /etc/cloudflared/token <<EOF
$CLOUDFLARE_TUNNEL_TOKEN
EOF
    run chmod 600 /etc/cloudflared/token
    write_file /etc/systemd/system/pc-router-cloudflared.service <<EOF
[Unit]
Description=PC-router Cloudflare Tunnel client
After=network-online.target pc-router-panel.service
Wants=network-online.target

[Service]
ExecStart=/bin/sh -c 'exec /usr/local/bin/cloudflared tunnel --no-autoupdate run --token "\$(cat /etc/cloudflared/token)"'
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
    run systemctl enable pc-router-cloudflared
    run systemctl restart pc-router-cloudflared || log "ВНИМАНИЕ: cloudflared не перезапустился — см. journalctl -u pc-router-cloudflared -n 20"
elif [ -n "$CLOUDFLARE_CREDENTIALS_JSON" ]; then
    log "[8/9] Cloudflare Tunnel локальный (без Zero Trust): $CLOUDFLARE_HOME_DOMAIN -> :8123, $CLOUDFLARE_PANEL_DOMAIN -> :80"
    if ! run curl -fsSL -o /tmp/cloudflared "https://github.com/cloudflare/cloudflared/releases/download/${CLOUDFLARED_VERSION}/cloudflared-linux-$cf_arch"; then
        run curl -fsSL -o /tmp/cloudflared "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-$cf_arch"
    fi
    run chmod +x /tmp/cloudflared
    run install -m 0755 /tmp/cloudflared /usr/local/bin/cloudflared
    # TunnelID достаём из credentials JSON (python3 в пакете уже есть)
    CF_TID="$(printf '%s' "$CLOUDFLARE_CREDENTIALS_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("TunnelID",""))' 2>/dev/null || true)"
    [ -n "$CF_TID" ] || { echo "CLOUDFLARE_CREDENTIALS_JSON не парсится или нет TunnelID" >&2; exit 1; }
    run mkdir -p /etc/cloudflared
    write_file "/etc/cloudflared/$CF_TID.json" <<EOF
$CLOUDFLARE_CREDENTIALS_JSON
EOF
    run chmod 600 "/etc/cloudflared/$CF_TID.json"
    write_file /etc/cloudflared/config.yml <<EOF
tunnel: $CF_TID
credentials-file: /etc/cloudflared/$CF_TID.json
no-autoupdate: true
ingress:
  - hostname: $CLOUDFLARE_HOME_DOMAIN
    service: http://localhost:8123
  - hostname: $CLOUDFLARE_PANEL_DOMAIN
    service: http://localhost:80
  - service: http_status:404
EOF
    write_file /etc/systemd/system/pc-router-cloudflared.service <<EOF
[Unit]
Description=PC-router Cloudflare Tunnel client (local mode)
After=network-online.target pc-router-panel.service
Wants=network-online.target

[Service]
ExecStart=/usr/local/bin/cloudflared tunnel --config /etc/cloudflared/config.yml run $CF_TID
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
    run systemctl enable pc-router-cloudflared
    run systemctl restart pc-router-cloudflared || log "ВНИМАНИЕ: cloudflared не перезапустился — см. journalctl -u pc-router-cloudflared -n 20"
fi
# Tailscale включён ПО УМОЛЧАНИЮ (бесплатно, без карты и без VPS) и ставится
# независимо от выбранного выше релея; выключение: ENABLE_TAILSCALE=0.
# Сбои установки/входа НЕ прерывают установщик: панель и остальные сервисы
# важнее, а Tailscale всегда можно поднять одной командой позже.
if [ "$ENABLE_TAILSCALE" != "0" ]; then
    log "[8/9] Tailscale (по умолчанию включён): MagicDNS-имя $TAILSCALE_HOSTNAME"
    # В готовом образе Tailscale уже установлен при сборке (см.
    # scripts/build-debian-image.sh) — не ходим в сеть и не ждём apt на
    # первой загрузке. На голом Debian без tailscale ставим как раньше.
    if command -v tailscale >/dev/null 2>&1; then
        log "Tailscale уже установлен — пропускаю загрузку установщика"
    fi
    if command -v tailscale >/dev/null 2>&1 || run sh -c 'curl -fsSL https://tailscale.com/install.sh | sh'; then
        run systemctl enable --now tailscaled || log "ВНИМАНИЕ: tailscaled не запустился — см. journalctl -u tailscaled -n 20"
        if [ -n "$TAILSCALE_AUTHKEY" ]; then
            run mkdir -p /etc/tailscale
            write_file /etc/tailscale/authkey <<EOF
$TAILSCALE_AUTHKEY
EOF
            run chmod 600 /etc/tailscale/authkey
            run tailscale up --hostname="$TAILSCALE_HOSTNAME" --accept-dns=false --accept-routes=false --ssh=false --advertise-routes="$LAN_PREFIX.0/24" --authkey="$TAILSCALE_AUTHKEY" \
                || log "ВНИМАНИЕ: вход Tailscale по authkey не удался (ключ истёк/неверен?) — вручную: sudo tailscale up --hostname=$TAILSCALE_HOSTNAME --accept-dns=false --accept-routes=false --ssh=false --advertise-routes=$LAN_PREFIX.0/24"
        else
            # Без authkey вход интерактивный: запускаем его ограниченно по времени
            # (ссылка для входа появится в выводе), чтобы установщик не завис.
            log "Tailscale: войдите по ссылке, которая появится ниже (или позже: sudo tailscale up --hostname=$TAILSCALE_HOSTNAME)"
            run timeout 25 tailscale up --hostname="$TAILSCALE_HOSTNAME" --accept-dns=false --accept-routes=false --ssh=false --advertise-routes="$LAN_PREFIX.0/24" || true
        fi
        echo "Маршруты $LAN_PREFIX.0/24 одобрите в админке Tailscale: Machines -> $TAILSCALE_HOSTNAME -> Edit route approval"
        echo "Tailscale: имя $TAILSCALE_HOSTNAME.<tailnet>.ts.net (MagicDNS) с приложения Tailscale на телефоне/ПК"
    else
        log "ВНИМАНИЕ: не удалось установить Tailscale (нет интернета?) — позже: curl -fsSL https://tailscale.com/install.sh | sudo sh; sudo tailscale up --hostname=$TAILSCALE_HOSTNAME"
    fi
else
    log "[8/9] Tailscale выключен (ENABLE_TAILSCALE=0)"
fi

# ── 9. Панель + киоск KDE ────────────────────────────────────────────────────
log "[9/9] Панель (порт 80) и автозапуск киоска в KDE"
run mkdir -p "$PANEL_DIR"
run cp "$SCRIPT_DIR/pc-router-panel.py" "$PANEL_DIR/pc-router-panel.py"
run cp "$ROOT_DIR/openwrt/files/www/pc-router.html" "$PANEL_DIR/pc-router.html"
# Версия панели/repo — для кнопки «Обновить» в веб-морде (git describe; без git — dev).
PCR_VERSION_VALUE="$(git -C "$ROOT_DIR" describe --tags --always 2>/dev/null | sed 's/^v//' || true)"
[ -n "$PCR_VERSION_VALUE" ] || PCR_VERSION_VALUE="dev"
write_file "$PANEL_DIR/VERSION" <<EOF
$PCR_VERSION_VALUE
EOF
systemd_escape() { printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\"/g; s/\$/\$\$/g'; }
# Ключ администратора для кнопок панели (POST /api/*): генерируем один раз,
# храним в том же 0600 env-файле; при повторных запусках не меняем, если уже есть.
PCR_ADMIN_KEY_VALUE=""
if [ -f /etc/pc-router/pc-router.env ]; then
    PCR_ADMIN_KEY_VALUE="$(grep -E '^PCR_ADMIN_KEY=' /etc/pc-router/pc-router.env 2>/dev/null | head -n1 | cut -d"'" -f2 || true)"
fi
if [ -z "$PCR_ADMIN_KEY_VALUE" ]; then
    PCR_ADMIN_KEY_VALUE="$(openssl rand -hex 16 2>/dev/null || head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')"
    if [ "$DRY_RUN" = "1" ]; then
        echo "+ echo \"PCR_ADMIN_KEY='<генерируется>'\" >> /etc/pc-router/pc-router.env (chmod 0600)"
    else
        echo "PCR_ADMIN_KEY='$PCR_ADMIN_KEY_VALUE'" >> /etc/pc-router/pc-router.env
        chmod 0600 /etc/pc-router/pc-router.env
    fi
fi
write_file /etc/systemd/system/pc-router-panel.service <<EOF
[Unit]
Description=PC-router panel (Debian profile)
After=network-online.target docker.service

[Service]
Environment="STORAGE_MOUNT=$(systemd_escape "$STORAGE_PATH")"
Environment="LAN_IP=$(systemd_escape "$LAN_IP")"
Environment="AP_SSID=$(systemd_escape "$AP_SSID")"
Environment="STA_IFACE=$(systemd_escape "$STA_IFACE")"
Environment="AP_IFACE=$(systemd_escape "$AP_IFACE")"
Environment="PC_ROUTER_PANEL_HTML=$(systemd_escape "$PANEL_DIR/pc-router.html")"
Environment="PCR_ADMIN_KEY=$(systemd_escape "$PCR_ADMIN_KEY_VALUE")"
Environment="PCR_ENV_FILE=/etc/pc-router/pc-router.env"
Environment="PCR_REPO_DIR=$(systemd_escape "$ROOT_DIR")"
Environment="PCR_VERSION=$(systemd_escape "$PCR_VERSION_VALUE")"
Environment="PCR_VERSION_FILE=$PANEL_DIR/VERSION"
ExecStart=/usr/bin/python3 $PANEL_DIR/pc-router-panel.py --host 0.0.0.0 --port 80
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
run systemctl daemon-reload
run systemctl enable pc-router-lan.service pc-router-firewall.service pc-router-panel.service hostapd dnsmasq
# Применяем конфиги сразу при повторном запуске (не только после reboot):
run systemctl restart pc-router-lan.service || log "ВНИМАНИЕ: pc-router-lan не перезапустился — см. journalctl -u pc-router-lan -n 20"
run systemctl restart pc-router-firewall.service || log "ВНИМАНИЕ: файрвол не перезапустился — см. journalctl -u pc-router-firewall -n 20"
run systemctl restart hostapd dnsmasq || log "ВНИМАНИЕ: hostapd/dnsmasq не перезапустились — см. journalctl -u hostapd -u dnsmasq -n 30"
run systemctl restart pc-router-panel.service || log "ВНИМАНИЕ: панель не перезапустилась — см. journalctl -u pc-router-panel -n 20"

USER_HOME="$(getent passwd "$DESKTOP_USER" 2>/dev/null | cut -d: -f6 || true)"
[ -n "$USER_HOME" ] || USER_HOME="/home/$DESKTOP_USER"
# Киоск-враппер ждёт панель (первый запуск настраивается в фоне) и читает
# актуальный LAN_IP из env — автозапуск не зависит от того, успел ли
# provisioner к моменту открытия сессии.
run install -m 0755 "$SCRIPT_DIR/pc-router-kiosk.sh" /usr/local/bin/pc-router-kiosk.sh
write_file "$USER_HOME/.config/autostart/pc-router-panel.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=PC-router panel
Comment=Локальная панель роутера на весь экран (KDE-киоск)
Exec=/usr/local/bin/pc-router-kiosk.sh
X-GNOME-Autostart-enabled=true
EOF
if [ "$DRY_RUN" != "1" ]; then
    chown -R "$DESKTOP_USER:$DESKTOP_USER" "$USER_HOME/.config/autostart" 2>/dev/null || true
fi

log "Готово. Перезагрузите ПК: KDE откроется сразу (автологин $DESKTOP_USER) с панелью роутера."
echo "  Панель:      http://$LAN_IP/pc-router.html (и на самом мониторе — киоском)"
echo "  LuCI нет:    настройки сети — KDE NetworkManager + файлы в /etc (см. docs/DESKTOP.md)"
echo "  HA:          http://$LAN_IP:8123   Файлы: http://$LAN_IP:8082"
echo "  Доступ извне: Tailscale (WireGuard-сервер не используется)"
if [ "$VPN_CLIENT_ENABLED" = "1" ]; then
    echo "  VPN всем:    туннель pcrvpn для всех устройств LAN/WiFi (wg show pcrvpn; kill-switch=$VPN_CLIENT_KILLSWITCH)"
fi
if [ "$ENABLE_ZAPRET" = "1" ]; then
    echo "  Zapret:      systemctl status pc-router-zapret; стратегия — /etc/zapret/nfqws.args (своя — ZAPRET_ARGS при установке)"
fi
if [ -n "$FRP_SERVER_ADDR" ]; then
    echo "  Релей frp:   HA http://$FRP_SERVER_ADDR:$FRP_REMOTE_HA_PORT · панель http://$FRP_SERVER_ADDR:$FRP_REMOTE_PANEL_PORT"
fi
if [ -n "$CLOUDFLARE_TUNNEL_TOKEN" ]; then
    echo "  Cloudflare:  маршруты home.example.com -> http://localhost:8123 и panel.example.com -> http://localhost:80 задайте в Zero Trust (Networks -> Tunnels)"
fi
echo "  WiFi в KDE: если настройки WiFi не появились — sudo systemctl restart NetworkManager (unmanaged-devices применяется только так или после перезагрузки)"
echo "  File Browser: вход admin/admin при первом запуске (или FILEBROWSER_ADMIN_USER из окружения) — смените пароль"
echo "  Внимание: пользователь $DESKTOP_USER имеет sudo без пароля (см. /etc/sudoers.d/pc-router)."
