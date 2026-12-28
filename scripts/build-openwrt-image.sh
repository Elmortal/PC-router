#!/usr/bin/env bash
# PC-router: сборка образа OpenWrt x86/64 под ваш ПК.
#
#   ./scripts/build-openwrt-image.sh                 # конфиг из config.env
#   ./scripts/build-openwrt-image.sh --version 24.10.6
#   ./scripts/build-openwrt-image.sh --wifi-chipset ath10k
#   ./scripts/build-openwrt-image.sh --dry-run       # ничего не качать/собирать
#
# Что делает:
#   1. Проверяет config.env/config.secrets.env генератором.
#   2. Генерирует UCI-конфиги (wireless/network/dhcp/firewall/samba) в overlay.
#   3. Скачивает официальный OpenWrt Image Builder, проверяет sha256.
#   4. Собирает combined (BIOS) и combined-efi (UEFI) образы со всеми пакетами:
#      WiFi AP+STA, Ethernet, USB-хранилище, Samba/NFS, Docker+HA, File Browser.
#   5. Копирует готовые .img.gz в out/ и печатает их sha256.
#
# Готовый образ записывается на диск/флешку scripts/write-image.sh — сборщик
# ничего не стирает сам.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$ROOT_DIR"

# 24.10.6+: в prereq ImageBuilder проверка 'install' принимает вывод uutils coreutils
# (Ubuntu 25.10+/GitHub-раннеры: `install --version` без слова GNU). В 24.10.2-24.10.5
# сборка на таких хостах падала на "Checking 'install'... failed".
OPENWRT_VERSION="${OPENWRT_VERSION:-24.10.6}"
CONFIG_FILE="$ROOT_DIR/config.env"
SECRETS_FILE="$ROOT_DIR/config.secrets.env"
OUT_DIR="$ROOT_DIR/out"
WORK_DIR="$ROOT_DIR/build/imagebuilder-work"
WIFI_CHIPSET="${WIFI_CHIPSET:-all}"
DRY_RUN=0
TARGETS="both"   # bios|uefi|both — builder в любом случае генерит оба файла

while [ $# -gt 0 ]; do
    case "$1" in
        --config) CONFIG_FILE="$2"; shift 2 ;;
        --secrets) SECRETS_FILE="$2"; shift 2 ;;
        --version) OPENWRT_VERSION="$2"; shift 2 ;;
        --out) OUT_DIR="$2"; shift 2 ;;
        --workdir) WORK_DIR="$2"; shift 2 ;;
        --wifi-chipset) WIFI_CHIPSET="$2"; shift 2 ;;
        --target) TARGETS="$2"; shift 2 ;;
        --dry-run) DRY_RUN=1; shift ;;
        -h|--help) sed -n '2,25p' "$0"; exit 0 ;;
        *) echo "Неизвестный аргумент: $1" >&2; exit 2 ;;
    esac
done

case "$TARGETS" in bios|uefi|both) ;; *) echo "--target должен быть bios|uefi|both" >&2; exit 2 ;; esac

echo "================================================================"
echo " PC-router: сборка образа OpenWrt $OPENWRT_VERSION (x86/64)"
echo "================================================================"

# ── Предусловия ────────────────────────────────────────────────────────────────
for cmd in python3 curl tar sha256sum; do
    command -v "$cmd" >/dev/null 2>&1 || { echo "Нужна команда: $cmd (установите: sudo apt install $cmd)" >&2; exit 1; }
done
if [ ! -f "$CONFIG_FILE" ] || [ ! -f "$SECRETS_FILE" ]; then
    echo "Нет конфигурации. Сначала запустите мастер:" >&2
    echo "  ./scripts/setup-wizard.sh" >&2
    exit 1
fi

echo "[1/5] Проверка конфигурации..."
python3 tools/generate_config.py --config "$CONFIG_FILE" --secrets "$SECRETS_FILE" --check

GEN_DIR="$WORK_DIR/rootfs-gen"
OVERLAY_DIR="$WORK_DIR/rootfs-overlay"
mkdir -p "$GEN_DIR" "$OVERLAY_DIR" "$OUT_DIR"

echo "[2/5] Генерация UCI-конфигов и сборка overlay образа..."
python3 tools/generate_config.py --config "$CONFIG_FILE" --secrets "$SECRETS_FILE" --out "$GEN_DIR" >/dev/null
rm -rf "$OVERLAY_DIR"
mkdir -p "$OVERLAY_DIR"
cp -a openwrt/files/. "$OVERLAY_DIR/"
cp -a "$GEN_DIR"/. "$OVERLAY_DIR/"

# Zapret (nfqws): статичный бинарник из исходников bol-van/zapret.
# В tarball релизов готового бинарника нет (только в release-asset'ах), поэтому
# собираем сами: gcc -static. Нужны хостовые либы: zlib1g-dev, libcap-dev, libmnl-dev,
# libnetfilter-queue-dev (в CI их ставит workflow; локально — при наличии).
# Бинарник кладётся всегда; служба zapret по умолчанию выключена и включается
# чекбоксом «трафик клиентов через nfqws» в панели. ZAPRET_REQUIRED=1 — упасть
# при неудаче (ставит CI), иначе — громкое предупреждение и образ без zapret.
ZAPRET_VERSION_PIN="${ZAPRET_VERSION:-v72.13}"
zapret_bin="$OVERLAY_DIR/opt/zapret/nfqws"
# Сборка nfqws (статичная). libnfnetlink-dev в Ubuntu не поставляет .a
# (только .so), поэтому статичный libnfnetlink собираем из исходников сами
# и подмешиваем абсолютным путём через LIBS_LINUX; у zlib/libmnl/
# libnetfilter_queue .a в dev-пакетах есть. Фsyslog сборки при ошибке
# дублируется в ::error:: — видно в аннотациях упавшего run'а в GitHub.
build_nfqws() {
    local work="$1" src_dir nf_a
    curl -fsSL -o "$work/libnfnetlink.tar.bz2" \
        "https://downloads.openwrt.org/sources/libnfnetlink-1.0.2.tar.bz2" || return 1
    tar -xjf "$work/libnfnetlink.tar.bz2" -C "$work" || return 1
    (cd "$work/libnfnetlink-1.0.2" && ./configure --enable-static --disable-shared >/dev/null 2>&1 \
        && make -j"$(nproc)" >/dev/null 2>&1) || return 1
    nf_a="$work/libnfnetlink-1.0.2/src/.libs/libnfnetlink.a"
    [ -f "$nf_a" ] || return 1
    src_dir="$(echo "$work"/zapret-*)"
    [ -d "$src_dir/nfq" ] || return 1
    if ! (cd "$src_dir" && CFLAGS="-static" LDFLAGS="-static" make -C nfq nfqws CC=gcc \
            LIBS_LINUX="-lz -lnetfilter_queue $nf_a -lmnl" > "$work/make.log" 2>&1); then
        echo "::error title=zapret-build::nfqws make failed, last lines:"
        tail -n 25 "$work/make.log" | sed 's/^/::error title=zapret-build::/'
        return 1
    fi
    echo "::notice title=zapret-build::nfqws built OK"
    return 0
}
if [ ! -x "$zapret_bin" ]; then
    zapret_cache="build/zapret-cache-$ZAPRET_VERSION_PIN"
    zapret_work_abs="$(pwd)/build/zapret-work"
    mkdir -p "$zapret_cache" build/zapret-work "$OVERLAY_DIR/opt/zapret/lists"
    rm -rf build/zapret-work/zapret-* build/zapret-work/libnfnetlink-1.0.2 2>/dev/null || true
    if [ -x "$zapret_cache/nfqws" ]; then
        install -m 0755 "$zapret_cache/nfqws" "$zapret_bin"
        [ -d "$zapret_cache/lists" ] && cp -a "$zapret_cache/lists/." "$OVERLAY_DIR/opt/zapret/lists/" 2>/dev/null || true
        echo "zapret: взят кэш $zapret_cache/nfqws"
    elif curl -fsSL -o build/zapret-work/src.tar.gz "https://codeload.github.com/bol-van/zapret/tar.gz/refs/tags/$ZAPRET_VERSION_PIN" \
        && tar -xzf build/zapret-work/src.tar.gz -C build/zapret-work \
        && build_nfqws "$zapret_work_abs"; then
        src_dir="$(echo build/zapret-work/zapret-*)"
        mkdir -p "$OVERLAY_DIR/opt/zapret"
        install -m 0755 "$src_dir/nfq/nfqws" "$zapret_bin"
        install -m 0755 "$src_dir/nfq/nfqws" "$zapret_cache/nfqws"
        [ -d "$src_dir/lists" ] && cp -a "$src_dir/lists" "$zapret_cache/lists" && cp -a "$src_dir/lists/." "$OVERLAY_DIR/opt/zapret/lists/" 2>/dev/null || true
        echo "zapret: nfqws ($ZAPRET_VERSION_PIN, static) собран и в образе"
    else
        echo "ВНИМАНИЕ: zapret (nfqws) не собран — в образе его не будет (нужны gcc, zlib1g-dev, libcap-dev, libmnl-dev, libnetfilter-queue-dev и сеть до github.com)" >&2
        [ "${ZAPRET_REQUIRED:-0}" = "1" ] && { echo "ZAPRET_REQUIRED=1: падаем, чтобы релиз не ушёл без zapret" >&2; exit 1; }
    fi
    rm -rf build/zapret-work
fi

# Intel AX211 (CNVi, iwlwifi-so-a0-gf-a0): в фиде 24.10 отдельного пакета прошивки НЕТ
# (пакет ax210 ставит файлы ty-*, а AX211 нужен именно so-*), а ядро 6.6 требует
# API 77..89. Без этих двух файлов у AX211 — «no suitable firmware found», нет ни
# одного wlan и `iwinfo` пуст. Кладём файлы в overlay из linux-firmware:
# источник 1 — kernel.org (cgit plain), источник 2 — Debian pool
# (firmware-iwlwifi .deb): с GitHub-раннеров kernel.org бывает недоступен.
# В релизной сборке AX211_FIRMWARE_REQUIRED=1 — без прошивки сборка падает.
mkdir -p "$OVERLAY_DIR/lib/firmware"
ax211_ucode="$OVERLAY_DIR/lib/firmware/iwlwifi-so-a0-gf-a0-89.ucode"
ax211_pnvm="$OVERLAY_DIR/lib/firmware/iwlwifi-so-a0-gf-a0.pnvm"
if [ ! -s "$ax211_ucode" ] || [ ! -s "$ax211_pnvm" ]; then
    ax211_ok=0
    ax211_diag="kernel.org: curl failed"
    ax211_base="https://git.kernel.org/pub/scm/linux/kernel/git/firmware/linux-firmware.git/plain"
    if curl -fsSL --retry 2 --connect-timeout 20 -o "$ax211_ucode" "$ax211_base/iwlwifi-so-a0-gf-a0-89.ucode" \
       && curl -fsSL --retry 2 --connect-timeout 20 -o "$ax211_pnvm" "$ax211_base/iwlwifi-so-a0-gf-a0.pnvm" \
       && [ "$(stat -c %s "$ax211_ucode" 2>/dev/null || echo 0)" -gt 100000 ]; then
        ax211_ok=1; ax211_diag="kernel.org"
    fi
    if [ "$ax211_ok" != "1" ]; then
        rm -f "$ax211_ucode" "$ax211_pnvm"
        # Путь к .deb берём из официального индекса Packages.gz (не гадаем по листингу пула):
        # trixie (non-free-firmware) → bookworm (non-free).
        for deb_idx in \
            "https://deb.debian.org/debian/dists/trixie/non-free-firmware/binary-amd64/Packages.gz" \
            "https://deb.debian.org/debian/dists/bookworm/non-free/binary-amd64/Packages.gz"; do
            deb_path=""
            for attempt in 1 2; do
                deb_path="$(curl -fsSL --retry 2 --connect-timeout 20 "$deb_idx" 2>/dev/null | gzip -dc 2>/dev/null | awk '/^Package: firmware-iwlwifi$/{f=1} f&&/^Filename: /{print $2; exit}' || true)"
                [ -n "$deb_path" ] && break
            done
            if [ -z "$deb_path" ]; then ax211_diag="${ax211_diag:+$ax211_diag; }debian index empty ($deb_idx)"; continue; fi
            if ! curl -fsSL --retry 2 --connect-timeout 20 -o /tmp/firmware-iwlwifi.deb "https://deb.debian.org/debian/$deb_path"; then
                ax211_diag="${ax211_diag:+$ax211_diag; }debian curl failed ($deb_path)"; continue
            fi
            deb_size="$(stat -c %s /tmp/firmware-iwlwifi.deb 2>/dev/null || echo 0)"
            rm -rf /tmp/iwlwifi-deb && mkdir -p /tmp/iwlwifi-deb
            if ! dpkg-deb -x /tmp/firmware-iwlwifi.deb /tmp/iwlwifi-deb 2>/tmp/iwlwifi-deb.log; then
                ax211_diag="${ax211_diag:+$ax211_diag; }debian dpkg-deb failed ($deb_path size=$deb_size): $(head -c 200 /tmp/iwlwifi-deb.log | tr '\n' ' ')"
                continue
            fi
            # Драйвер пробует API от старшей к младшей (77..89): годится любая so-a0-gf-a0-*.ucode, берём самую старшую.
            # Ищем find'ом по всему дереву: trixie кладёт прошивку в /usr/lib/firmware, bookworm — в /lib/firmware.
            ucode_src="$(find /tmp/iwlwifi-deb -name 'iwlwifi-so-a0-gf-a0-*.ucode' 2>/dev/null | sort -V | tail -1 || true)"
            pnvm_src="$(find /tmp/iwlwifi-deb -name 'iwlwifi-so-a0-gf-a0.pnvm' 2>/dev/null | head -1 || true)"
            so_listing="$(find /tmp/iwlwifi-deb -name 'iwlwifi-so-a0*' 2>/dev/null | head -c 300 | tr '\n' ' ' || true)"
            if [ -z "$ucode_src" ]; then
                ax211_diag="${ax211_diag:+$ax211_diag; }debian no so-a0-gf-a0 ucode in $deb_path (size=$deb_size); in package: $so_listing"
                continue
            fi
            if [ -z "$pnvm_src" ] || [ ! -e "$pnvm_src" ]; then
                ax211_diag="${ax211_diag:+$ax211_diag; }debian no pnvm in $deb_path; in package: $so_listing"
                continue
            fi
            if cp -L "$ucode_src" "$ax211_ucode" \
               && cp -L "$pnvm_src" "$ax211_pnvm" \
               && [ "$(stat -c %s "$ax211_ucode" 2>/dev/null || echo 0)" -gt 100000 ]; then
                ax211_ok=1; ax211_diag="debian $deb_path ($(basename "$ucode_src"))"; break
            fi
            ax211_diag="${ax211_diag:+$ax211_diag; }debian cp/size failed ($deb_path, src=$ucode_src)"
        done
    fi
    if [ "$ax211_ok" = "1" ]; then
        echo "AX211 прошивка (so-a0-gf-a0-89 + pnvm) положена в образ ($ax211_diag)"
        printf '::notice title=AX211::firmware downloaded into overlay from %s\n' "$ax211_diag"
    else
        rm -f "$ax211_ucode" "$ax211_pnvm"
        printf '::error title=AX211::AX211 firmware download FAILED (%s)\n' "$ax211_diag"
        echo "ВНИМАНИЕ: прошивка AX211 (iwlwifi-so-a0-gf-a0) не скачалась ни с kernel.org, ни из Debian pool — в образе её не будет, WiFi у AX211 не заработает" >&2
        [ "${AX211_FIRMWARE_REQUIRED:-0}" = "1" ] && { echo "AX211_FIRMWARE_REQUIRED=1: падаем, чтобы релиз не ушёл без AX211" >&2; exit 1; }
    fi
fi

# pc-router.env из генератора — источник правды по тогглам сервисов для сборки
set -a; # shellcheck disable=SC1090
. "$GEN_DIR/etc/pc-router/pc-router.env"; set +a

# Канонический HA-конфиг — в образ, с подстановкой часового пояса
mkdir -p "$OVERLAY_DIR/etc/pc-router"
sed "s#__TIME_ZONE__#${TIME_ZONE:-Europe/Amsterdam}#g" homeassistant/configuration.yaml \
    > "$OVERLAY_DIR/etc/pc-router/homeassistant-configuration.yaml"

# Информация о сборке — её читает pc-router-update --check/--system на устройстве
{
    echo "BUILD_OPENWRT_VERSION=$OPENWRT_VERSION"
    echo "BUILD_GIT_COMMIT=$(git rev-parse HEAD 2>/dev/null || echo unknown)"
    echo "BUILD_TAG=$(git describe --tags --exact-match 2>/dev/null || echo none)"
    echo "BUILD_DATE=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo "BUILD_PROFILE=generic"
    echo "BUILD_MODE=${PC_ROUTER_MODE:-unknown}"
} > "$OVERLAY_DIR/etc/pc-router/build-info.env"

# Права на исполняемые файлы в overlay (Image Builder копирует их как есть)
find "$OVERLAY_DIR/etc/init.d" "$OVERLAY_DIR/etc/uci-defaults" "$OVERLAY_DIR/usr/sbin" "$OVERLAY_DIR/usr/libexec" "$OVERLAY_DIR/usr/lib/cgi-bin" "$OVERLAY_DIR/etc/hotplug.d" -type f -exec chmod +x {} + 2>/dev/null || true
chmod 600 "$OVERLAY_DIR/etc/pc-router/secrets.env" 2>/dev/null || true

# ── Пакеты ────────────────────────────────────────────────────────────────────
# MUST: без них система не работает по назначению. Если Image Builder не найдёт
# такой пакет — сборка честно упадёт с объяснением.
MUST_PACKAGES=(
    block-mount blkid e2fsprogs dosfstools kmod-usb-storage kmod-usb-core
    kmod-fs-ext4 kmod-fs-vfat kmod-fs-exfat kmod-fs-ntfs3 kmod-nls-cp437 kmod-nls-iso8859-1
    usbutils lsblk hdparm ethtool iw iwinfo
    wpad-openssl luci-ssl
    kmod-e1000e kmod-8139cp kmod-r8169 kmod-igb kmod-igc kmod-e1000 kmod-bnx2
    kmod-br-netfilter kmod-veth
    jq curl ca-certificates
)
# OPTIONAL: если пакета нет в репозитории конкретной версии OpenWrt, сборка
# повторится без него и громко предупредит (см. retry ниже). Сюда же убран
# kmod-virtio-net: в 24.10.6 для x86/64 такого пакета нет (Unknown package) —
# virtio-драйверы в образе ядра x86/64 уже есть; на других версиях подтянется.
OPTIONAL_PACKAGES=(
    etherwake luci-app-wol kmod-nfnetlink-queue openvpn-openssl uhttpd-mod-ubus
    # Универсальность по радиокартам/портам сверх wifi_chipset из конфига:
    # современные ноутбуки/мини-ПК (Qualcomm ath11k, MediaTek MT7925,
    # Broadcom PCIe, Realtek USB/PCIe). Список — OPTIONAL: отсутствующий
    # в конкретной версии OpenWrt пакет сборка пропустит с предупреждением,
    # а не упадёт. Сетевые карты без igc/e1000e (Intel I225/I226 в мини-ПК
    # и старый e1000) — в MUST выше.
    kmod-ath11k kmod-ath11k-pci ath11k-firmware-qca6390 ath11k-firmware-qcn9074
    kmod-mt7925e kmod-mt7925-firmware
    kmod-brcmfmac brcmfmac-firmware-43602a1-pcie brcmfmac-firmware-4356-pcie brcmfmac-firmware-4373-pcie
    kmod-rtw88-8822bu kmod-rtw88-8821cu kmod-rtw88-8832bu kmod-tg3
    dockerd luci-app-dockerman docker-compose
    samba4-server luci-app-samba4
    avahi-daemon avahi-daemon-service-http avahi-utils
    smartmontools htop iperf3 dropbearconvert uhttpd-mod-cgi kmod-sched-bbr
    kmod-virtio-net
)
[ "${ENABLE_NFS:-0}" = "1" ] && OPTIONAL_PACKAGES+=(nfs-kernel-server luci-app-nfsd)
[ "${ENABLE_DLNA:-0}" = "1" ] && OPTIONAL_PACKAGES+=(minidlna luci-app-minidlna)
# Keenetic-подобные сервисы (пакеты — OPTIONAL: отсутствующие в фиде сборки версии
# будут пропущены с предупреждением в retry-цикле, а не уронят сборку).
# WireGuard нужен VPN-клиенту провайдера (интерфейс pcrvpn в панели) — пакеты
# в образе всегда; WireGuard-сервер для внешнего доступа убран (доступ извне — Tailscale).
OPTIONAL_PACKAGES+=(wireguard-tools kmod-wireguard luci-proto-wireguard)
# Пакеты DDNS — всегда в образе (маленькие): сервис включается конфигом сборки
# (ENABLE_DDNS=1) или вручную в LuCI на уже установленном роутере.
OPTIONAL_PACKAGES+=(ddns-scripts ddns-scripts-duckdns luci-app-ddns)
[ "${ENABLE_TORRENT:-0}" = "1" ] && OPTIONAL_PACKAGES+=(transmission-daemon luci-app-transmission)
[ "${ENABLE_TRAFFIC_STATS:-0}" = "1" ] && OPTIONAL_PACKAGES+=(nlbwmon luci-app-nlbwmon)
[ "${ENABLE_UPNP:-0}" = "1" ] && OPTIONAL_PACKAGES+=(miniupnpd luci-app-upnp)
[ "${ENABLE_RELAY:-0}" = "1" ] && OPTIONAL_PACKAGES+=(frpc)
[ "${ENABLE_TAILSCALE:-1}" = "1" ] && OPTIONAL_PACKAGES+=(tailscale)
[ "${ENABLE_ZIGBEE2MQTT:-0}" = "1" ] && OPTIONAL_PACKAGES+=(
    kmod-usb-serial kmod-usb-serial-cp210x kmod-usb-serial-ch341 kmod-usb-acm kmod-usb-serial-ftdi kmod-usb-serial-pl2303
)
# Замена урезанного wpad на полный (нужен AP+STA/WDS во всех режимах)
OPTIONAL_PACKAGES+=(-wpad-basic-openssl -wpad-basic-mbedtls -wpad-basic-wolfssl)

wifi_packages_for() {
    case "$1" in
        ath9k)   echo "kmod-ath9k kmod-ath9k-htc" ;;
        ath10k)  echo "kmod-ath10k ath10k-firmware-qca988x ath10k-firmware-qca9984 ath10k-firmware-qca4019 ath10k-firmware-qca6174 ath10k-firmware-qca9377" ;;
        mt76)    echo "kmod-mt7603 kmod-mt7615e kmod-mt76x2 kmod-mt7921e kmod-mt7921-firmware kmod-mt7922-firmware mt7622-firmware" ;;
        ax101)     echo "kmod-iwlwifi iwlwifi-firmware-ax101" ;;
        ax200)     echo "kmod-iwlwifi iwlwifi-firmware-ax200" ;;
        ax201)     echo "kmod-iwlwifi iwlwifi-firmware-ax201" ;;
        ax210)     echo "kmod-iwlwifi iwlwifi-firmware-ax210" ;;
        ax211)     echo "kmod-iwlwifi" ;;  # прошивка AX211 кладётся в overlay ниже (пакета в 24.10 нет)
        ax411)     echo "kmod-iwlwifi iwlwifi-firmware-ax411" ;;
        be200)     echo "kmod-iwlwifi iwlwifi-firmware-be200" ;;
        iwlwifi)   echo "kmod-iwlwifi iwlwifi-firmware-iwl3168 iwlwifi-firmware-iwl8265 iwlwifi-firmware-iwl9260 iwlwifi-firmware-iwl1000 iwlwifi-firmware-iwl105 iwlwifi-firmware-ax101 iwlwifi-firmware-ax200 iwlwifi-firmware-ax201 iwlwifi-firmware-ax210 iwlwifi-firmware-ax411 iwlwifi-firmware-be200" ;;
        rtw88)     echo "kmod-rtw88-8821ce kmod-rtw88-8723de kmod-rtw88-8822ce kmod-rtw89-8852ae" ;;
        all)     echo "kmod-ath9k kmod-ath9k-htc kmod-ath10k ath10k-firmware-qca988x ath10k-firmware-qca9984 ath10k-firmware-qca4019 ath10k-firmware-qca6174 ath10k-firmware-qca9377 kmod-mt7603 kmod-mt7615e kmod-mt76x2 kmod-mt7921e kmod-mt7921-firmware kmod-iwlwifi iwlwifi-firmware-iwl3168 iwlwifi-firmware-iwl8265 iwlwifi-firmware-iwl9260 iwlwifi-firmware-iwl1000 iwlwifi-firmware-iwl105 iwlwifi-firmware-ax101 iwlwifi-firmware-ax200 iwlwifi-firmware-ax201 iwlwifi-firmware-ax210 iwlwifi-firmware-ax411 iwlwifi-firmware-be200 kmod-rtw88-8821ce kmod-rtw88-8723de kmod-rtw88-8822ce" ;;
        *)       echo "$1" ;;  # явный список через пробел
    esac
}
WIFI_PACKAGES_STR="$(wifi_packages_for "$WIFI_CHIPSET")"
# shellcheck disable=SC2206
WIFI_PACKAGES=($WIFI_PACKAGES_STR)
# shellcheck disable=SC2206
ALL_PACKAGES=("${MUST_PACKAGES[@]}" "${WIFI_PACKAGES[@]}" "${OPTIONAL_PACKAGES[@]}" ${PACKAGES_EXTRA:-})

IB_TARBALL="openwrt-imagebuilder-${OPENWRT_VERSION}-x86-64.Linux-x86_64.tar.zst"
IB_URL_BASE="https://downloads.openwrt.org/releases/${OPENWRT_VERSION}/targets/x86/64"
IB_TARBALL_ALT="openwrt-imagebuilder-${OPENWRT_VERSION}-x86-64.Linux-x86_64.tar.xz"

echo "[3/5] Пакеты в образе:"
echo "  обязательные: ${#MUST_PACKAGES[@]}  wifi(${WIFI_CHIPSET}): ${#WIFI_PACKAGES[@]}  опциональные: ${#OPTIONAL_PACKAGES[@]}"
echo "  версия OpenWrt: $OPENWRT_VERSION  цели: $TARGETS"
echo "  ImageBuilder: $IB_URL_BASE/$IB_TARBALL"

if [ "$DRY_RUN" = "1" ]; then
    echo "[dry-run] Скачивание и сборка пропущены. Сгенерированный overlay: $OVERLAY_DIR"
    echo "[dry-run] Команда сборки будет примерно такой:"
    echo "  make -C <imagebuilder> image PROFILE=generic PACKAGES=\"${ALL_PACKAGES[*]}\" FILES=\"$OVERLAY_DIR\" ROOTFS_PARTSIZE=4096"
    exit 0
fi

# ── Скачивание Image Builder ──────────────────────────────────────────────────
echo "[3/5] Скачивание OpenWrt Image Builder $OPENWRT_VERSION..."
mkdir -p "$WORK_DIR/downloads"
cd "$WORK_DIR/downloads"
if [ ! -f "$IB_TARBALL" ] && [ ! -f "$IB_TARBALL_ALT" ]; then
    if ! curl -fL --progress-bar -o "$IB_TARBALL" "$IB_URL_BASE/$IB_TARBALL"; then
        echo "Не скачался .tar.zst вариант, пробую .tar.xz..." >&2
        curl -fL --progress-bar -o "$IB_TARBALL_ALT" "$IB_URL_BASE/$IB_TARBALL_ALT" || {
            echo "Скачивание Image Builder не удалось. Проверьте версию (--version, напр. 24.10.0) и интернет." >&2
            exit 1
        }
        IB_TARBALL="$IB_TARBALL_ALT"
    fi
fi
[ -f "$IB_TARBALL" ] || IB_TARBALL="$IB_TARBALL_ALT"
echo "Проверка sha256 по официальному sha256sums..."
curl -fsSL -o sha256sums "$IB_URL_BASE/sha256sums" || echo "  (sha256sums недоступен — проверяю только локальный хэш ниже)"
if grep -q " $IB_TARBALL\$" sha256sums 2>/dev/null; then
    expected="$(grep " $IB_TARBALL\$" sha256sums | awk '{print $1}')"
    actual="$(sha256sum "$IB_TARBALL" | awk '{print $1}')"
    if [ "$expected" != "$actual" ]; then
        echo "ОШИБКА: sha256 не совпал! expected=$expected actual=$actual" >&2
        exit 1
    fi
    echo "  sha256 OK"
else
    echo "  сверка по списку недоступна, локальный sha256: $(sha256sum "$IB_TARBALL" | awk '{print $1}')"
fi
cd "$ROOT_DIR"

BUILDER_DIR="$WORK_DIR/imagebuilder"
if [ ! -d "$BUILDER_DIR" ]; then
    echo "[4/5] Распаковка Image Builder..."
    mkdir -p "$BUILDER_DIR.src"
    case "$IB_TARBALL" in
        *.tar.zst)
            command -v zstd >/dev/null 2>&1 || { echo "Нужен zstd: sudo apt install zstd" >&2; exit 1; }
            tar --zstd -xf "$WORK_DIR/downloads/$IB_TARBALL" -C "$BUILDER_DIR.src" --strip-components=1
            ;;
        *.tar.xz) tar -xJf "$WORK_DIR/downloads/$IB_TARBALL" -C "$BUILDER_DIR.src" --strip-components=1 ;;
        *) echo "Неизвестный формат архива: $IB_TARBALL" >&2; exit 1 ;;
    esac
    rm -rf "$BUILDER_DIR"
    mv "$BUILDER_DIR.src" "$BUILDER_DIR"
else
    echo "[4/5] Image Builder уже распакован (удалите $BUILDER_DIR, чтобы пересобрать скачивание)"
fi

# ── Сборка с ретраями без отсутствующих опциональных пакетов ─────────────────
echo "[5/5] Сборка образов OpenWrt (может занять 5-15 минут при первом скачивании пакетов)..."
BIN_DIR="$WORK_DIR/bin"
mkdir -p "$BIN_DIR"
PACKAGES_STR="${ALL_PACKAGES[*]}"
attempt=0
while :; do
    attempt=$((attempt + 1))
    set +e
    make -C "$BUILDER_DIR" image \
        PROFILE=generic \
        PACKAGES="$PACKAGES_STR" \
        FILES="$OVERLAY_DIR" \
        BIN_DIR="$BIN_DIR" \
        ROOTFS_PARTSIZE=4096 \
        > "$WORK_DIR/build.log" 2>&1
    rc=$?
    set -e
    if [ "$rc" = "0" ]; then
        break
    fi
    echo "Сборка не удалась (попытка $attempt), хвост лога:" >&2
    tail -n 30 "$WORK_DIR/build.log" >&2 || true
    # Ищем имя отсутствующего пакета в выводе make/opkg (python3 надёжнее grep-цепочек)
    missing="$(python3 - "$WORK_DIR/build.log" <<'PYEOF'
import re, sys
text = open(sys.argv[1], errors="ignore").read()
patterns = [
    r"Unknown package '?(-?[A-Za-z0-9_.+\-]+)'?",
    r"No such package:?\s*'?(\-?[A-Za-z0-9_.+\-]+)'?",
    r"Cannot find package '?(-?[A-Za-z0-9_.+\-]+)'?",
    r"No package '?([A-Za-z0-9_.+\-]+)'? (?:found|available)",
    r"unable to select packages ([A-Za-z0-9_.+\-]+)",
    r"Package ([A-Za-z0-9_.+\-]+) is not available",
    r"Package '?([A-Za-z0-9_.+\-]+)'? not found",
    r"ERROR:.*\b([A-Za-z0-9_.+\-]+)\b.*not found",
]
for pat in patterns:
    m = re.search(pat, text, re.I)
    if m:
        print(m.group(1))
        break
PYEOF
)"
    if [ -z "$missing" ] || [ "$attempt" -ge 12 ]; then
        echo "Не удалось автоматически определить отсутствующий пакет. Полный лог: $WORK_DIR/build.log" >&2
        echo "Подсказка: уберите пакет из PACKAGES_EXTRA/списков в scripts/build-openwrt-image.sh или укажите --wifi-chipset точнее." >&2
        exit 1
    fi
    # MUST-пакеты не выбрасываем молча — это критично для работы роутера
    is_must=0
    for mp in "${MUST_PACKAGES[@]}"; do [ "$mp" = "$missing" ] && is_must=1; done
    if [ "$is_must" = "1" ]; then
        echo "ОШИБКА: отсутствует обязательный пакет '$missing' в репозитории OpenWrt $OPENWRT_VERSION. Сборка прервана." >&2
        exit 1
    fi
    echo "  Пакета '$missing' нет в этой версии OpenWrt — повторяю сборку без него."
    # Убрать токен (с пробелами или в начале/конце строки)
    PACKAGES_STR=" ${PACKAGES_STR} "
    PACKAGES_STR="${PACKAGES_STR// $missing / }"
    PACKAGES_STR="${PACKAGES_STR// -$missing / }"
    # обрезать пробелы по краям
    PACKAGES_STR="${PACKAGES_STR#"${PACKAGES_STR%%[! ]*}"}"
    PACKAGES_STR="${PACKAGES_STR%"${PACKAGES_STR##*[! ]}"}"
    ALL_PACKAGES=($PACKAGES_STR)
done

# ── Результаты ────────────────────────────────────────────────────────────────
echo
echo "Готовые образы:"
found=0
for img in "$BIN_DIR"/*combined*.img.gz; do
    [ -f "$img" ] || continue
    base="$(basename "$img")"
    case "$TARGETS:$base" in
        bios:*efi*) continue ;;
        uefi:*combined.img.gz) continue ;;
        *) : ;;
    esac
    cp "$img" "$OUT_DIR/pc-router-$base"
    (cd "$OUT_DIR" && sha256sum "pc-router-$base") >> "$OUT_DIR/sha256sums.txt"
    found=$((found + 1))
    echo "  $OUT_DIR/pc-router-$base ($(du -h "$img" | awk '{print $1}'))"
done
if [ "$found" = "0" ]; then
    echo "Образы не найдены в $BIN_DIR — смотрите лог: $WORK_DIR/build.log" >&2
    ls -R "$BIN_DIR" >&2 || true
    exit 1
fi
cp "$GEN_DIR/etc/pc-router/summary.txt" "$OUT_DIR/pc-router-summary.txt" 2>/dev/null || true
echo
echo "Следующий шаг — записать образ на диск/флешку целевого ПК (СТИРАЕТ данные на нём!):"
echo "  ./scripts/write-image.sh --image \"$OUT_DIR/$(ls "$OUT_DIR" | grep combined | head -n1)\" --device /dev/sdX"
echo "Подробно: README.md, раздел «Быстрый старт»."
