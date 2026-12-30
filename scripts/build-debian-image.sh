#!/usr/bin/env bash
# PC-router: сборка ГОТОВОГО загрузочного Debian-образа (KDE на мониторе).
#
# Что получается: pc-router-debian-<release>-x86-64.img.zst — GPT-диск
# (BIOS-boot 1M + EFI 512M + корень ext4) с предустановленной системой:
# Debian <release>, KDE Plasma + SDDM-автологин пользователя router,
# Chromium-киоск панели, hostapd/dnsmasq/nftables, Docker (HA/FileBrowser),
# Samba, предустановленный Tailscale, прошивки ВСЕХ популярных WiFi/видео
# чипсетов (Intel/Realtek/Atheros/MediaTek/Broadcom) и микрокоды CPU.
# Загрузка: UEFI (подписанная цепочка shim→GRUB при наличии пакетов
# shim-signed/grub-efi-amd64-signed — работает с включённым Secure Boot)
# И legacy BIOS (GRUB в MBR + bios_grub-раздел). Запись — как OpenWrt-образ:
# распаковать и `dd` на диск/флешку. При ПЕРВОЙ загрузке юнит
# pc-router-firstboot применяет десктопный профиль к железу именно этого ПК
# (scripts/debian-desktop/install-router-desktop.sh с SKIP_APT=1: пакеты уже
# в образе, сеть/интерфейсы определяются в рантайме) — в ФОНЕ, не блокируя
# экран входа. В образ кладётся полный репозиторий с .git (очищенным от
# кред раннера): кнопка «Обновить» в панели работает, настройки не сбрасывает.
#
# Запуск на GitHub-раннере — .github/workflows/build-debian-image.yml.
# Локально: sudo bash scripts/build-debian-image.sh [--dry-run]
#   --debian-release trixie   (по умолчанию)
#   --size 12G                (размер дискового образа; влезает в флешку 16 ГБ)
#   --out out --workdir build/debian-image
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEBIAN_RELEASE="${DEBIAN_RELEASE:-trixie}"
DISK_SIZE="${DISK_SIZE:-12G}"
OUT_DIR="out"
WORK_DIR="build/debian-image"
DRY_RUN=0
while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) DRY_RUN=1; shift ;;
        --debian-release) DEBIAN_RELEASE="$2"; shift 2 ;;
        --size) DISK_SIZE="$2"; shift 2 ;;
        --out) OUT_DIR="$2"; shift 2 ;;
        --workdir) WORK_DIR="$2"; shift 2 ;;
        -h|--help) sed -n '2,24p' "$0"; exit 0 ;;
        *) echo "Неизвестный аргумент: $1" >&2; exit 2 ;;
    esac
done

ROOT_UUID="11111111-2222-4333-8444-555555555555"
EFI_VOLID="20261228"
EFI_UUID="${EFI_VOLID:0:4}-${EFI_VOLID:4:4}"
EFI_BYTES=$((512 * 1024 * 1024))
IMG_NAME="pc-router-debian-${DEBIAN_RELEASE}-x86-64.img"

ok() { printf '::notice title=DEBIANIMG::%s\n' "$1"; echo "==> $1"; }

if [ "$DRY_RUN" = "1" ]; then
    echo "[dry-run] debootstrap $DEBIAN_RELEASE -> $WORK_DIR/rootfs (components: main,contrib,non-free,non-free-firmware)"
    echo "[dry-run] chroot: apt install kde-plasma-desktop sddm chromium network-manager hostapd dnsmasq nftables docker.io samba firmware-{iwlwifi,realtek,atheros,mediatek,brcm80211,misc-nonfree,linux-nonfree} intel/amd-microcode, Tailscale ..."
    echo "[dry-run] chroot: пользователь router + автологин SDDM, локали ru_RU/en_US, enable sddm/NetworkManager/ssh/dnsmasq/hostapd/docker/pc-router-firstboot"
    echo "[dry-run] ПОЛНАЯ копия репозитория (+.git без кредов раннера) -> /opt/pc-router; pc-router-firstboot.sh/unit -> образ"
    echo "[dry-run] mkfs.ext4 (-d rootfs, UUID=$ROOT_UUID) + EFI (shim→signed GRUB если есть, иначе grub-mkimage) + BIOS GRUB (i386-pc) + GPT bios/EFI/root ($DISK_SIZE) -> $OUT_DIR/$IMG_NAME"
    echo "[dry-run] zstd -19 -> $OUT_DIR/$IMG_NAME.zst (если >1950M — split на части по 1900M)"
    exit 0
fi

[ "$(id -u)" = "0" ] || { echo "Нужен root (debootstrap/mount): sudo bash $0" >&2; exit 1; }
for cmd in debootstrap grub-mkimage mmd mcopy mkfs.vfat mkfs.ext4 sgdisk zstd numfmt; do
    command -v "$cmd" >/dev/null 2>&1 || { printf '::error title=DEBIANIMG::missing host tool: %s\n' "$cmd"; echo "Не хватает инструмента на хосте: $cmd" >&2; exit 1; }
done

trap 'rc=$?; [ "$rc" -ne 0 ] && printf "::error title=DEBIANIMG::build failed rc=%s\n" "$rc"; exit "$rc"' ERR

ROOTFS="$WORK_DIR/rootfs"
LOGDIR="$WORK_DIR/logs"
mkdir -p "$OUT_DIR" "$LOGDIR"
cleanup_mounts() {
    local d
    for d in dev/pts dev sys proc; do
        mountpoint -q "$ROOTFS/$d" 2>/dev/null && umount "$ROOTFS/$d" 2>/dev/null || true
    done
}
trap cleanup_mounts EXIT

# --- 1. Базовая система debootstrap -------------------------------------------
rm -rf "$ROOTFS"
mkdir -p "$ROOTFS"
echo "==> debootstrap $DEBIAN_RELEASE..."
if ! debootstrap --arch=amd64 \
        --components=main,contrib,non-free,non-free-firmware \
        --include=systemd,udev,sudo,openssh-server,linux-image-amd64,firmware-iwlwifi,locales,ca-certificates,curl \
        "$DEBIAN_RELEASE" "$ROOTFS" http://deb.debian.org/debian \
        >"$LOGDIR/debootstrap.log" 2>&1; then
    tail -30 "$LOGDIR/debootstrap.log" || true
    echo "debootstrap упал — см. $LOGDIR/debootstrap.log" >&2
    exit 1
fi
ok "debootstrap $DEBIAN_RELEASE done"

# --- 2. Монтирования для chroot + resolv.conf ---------------------------------
for d in proc sys dev dev/pts; do
    [ "$d" = "dev/pts" ] && mount -t devpts devpts "$ROOTFS/dev/pts" || mount --bind "/$d" "$ROOTFS/$d"
done
[ -f /etc/resolv.conf ] && cp -L /etc/resolv.conf "$ROOTFS/etc/resolv.conf" || true

# --- 3. Репозиторий и firstboot-файлы в образ ---------------------------------
# Кладём ПОЛНУЮ рабочую копию репозитория (с .git): установленные из образа
# файлы должны обновляться кнопкой «Обновить» в веб-панели (git pull в
# /opt/pc-router), а не только копией отдельных файлов. Креды раннера из
# .git/config (actions/checkout держит токен extraheader) тщательно вычищаем
# и возвращаем origin на публичный https — иначе токен уехал бы в образ.
rm -rf "$ROOTFS/opt/pc-router"
mkdir -p "$ROOTFS/opt/pc-router"
tar --exclude='./build' --exclude='./out' --exclude='./__pycache__' \
    --exclude='*/__pycache__' --exclude='./.arena' \
    -cf - -C "$ROOT_DIR" . | tar -xf - -C "$ROOTFS/opt/pc-router"
if [ -e "$ROOTFS/opt/pc-router/.git" ]; then
    if [ -f "$ROOTFS/opt/pc-router/.git/config" ]; then
        sed -i -E '/extraheader|x-access-token|AUTHORIZATION:/Id' \
            "$ROOTFS/opt/pc-router/.git/config" || true
        git -C "$ROOTFS/opt/pc-router" remote set-url origin \
            https://github.com/Elmortal/PC-router.git 2>/dev/null || true
        git -C "$ROOTFS/opt/pc-router" config --unset-all \
            http.https://github.com/.extraheader 2>/dev/null || true
    fi
else
    echo "::warning title=DEBIANIMG::в копии репозитория нет .git — автообновление из панели будет недоступно"
fi
install -m 0755 "$ROOT_DIR/scripts/debian-desktop/pc-router-firstboot.sh" "$ROOTFS/usr/local/sbin/pc-router-firstboot.sh"
install -m 0644 "$ROOT_DIR/scripts/debian-desktop/pc-router-firstboot.service" "$ROOTFS/etc/systemd/system/pc-router-firstboot.service"
ok "repo files copied to /opt/pc-router"

# --- 4. Кастомизация в chroot ---------------------------------------------------
cat > "$ROOTFS/tmp/pc-router-customize.sh" <<'CUSTOMIZE_EOF'
#!/bin/bash
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
echo "customize-phase: apt main (KDE/сервисы)"
apt-get install -y --no-install-recommends \
    kde-plasma-desktop sddm chromium network-manager hostapd dnsmasq nftables \
    docker.io curl ca-certificates samba wireguard-tools python3 iw jq util-linux \
    firmware-iwlwifi \
    openssh-server sudo locales
echo "customize-phase: apt firmware+microcode (универсальные)"
# intel-microcode без preseed лицензии падает в postinst даже в
# noninteractive (debconf-вопрос «принимаете ли лицензию») — это роняло
# совместную apt-транзакцию v1.13 с первого раза. Принимаем заранее.
printf 'intel-microcode intel-microcode/license select true\n' | debconf-set-selections || true
# Отдельная транзакция: сбой одного postinst/пакета из универсального набора
# не должен ронять всю сборку образа (базовый набор выше уже встал).
if apt-get install -y --no-install-recommends \
    firmware-realtek firmware-atheros firmware-mediatek \
    firmware-brcm80211 firmware-libertas firmware-zd1211 firmware-carl9170 \
    firmware-misc-nonfree firmware-linux-nonfree \
    firmware-amd-graphics firmware-intel-graphics firmware-intel-misc \
    intel-microcode amd64-microcode; then
    echo "customize-phase: firmware+microcode OK"
else
    echo "customize-phase: firmware+microcode FAILED"
    echo "ВНИМАНИЕ: универсальные прошивки/микрокоды не встали полностью — пробую починить зависимости" >&2
    apt-get install -f -y || true
fi
echo "customize-phase: initramfs"
# Микрокод подхватывается early-initramfs только после пересборки initrd
update-initramfs -u -k all >/dev/null 2>&1 || true
echo "customize-phase: tailscale"
# Tailscale ставим В ОБРАЗ (бинарник+юнит): первая загрузка не должна
# зависеть от сети ради установки. Ошибка загрузки — не фатальна для образа:
# установщик профиля повторит установку сам, если появится сеть.
if curl -fsSL https://tailscale.com/install.sh | sh >/tmp/tailscale-install.log 2>&1; then
    systemctl enable tailscaled >/dev/null 2>&1 || true
    echo "customize-phase: tailscale OK"
else
    echo "customize-phase: tailscale FAILED"
    echo "ВНИМАНИЕ: установка Tailscale в образ не удалась (см. /tmp/tailscale-install.log) — повторит установщик профиля" >&2
fi
# Локали: русская (интерфейс пользователя образа) + английская
sed -i 's/^# *en_US.UTF-8 UTF-8/en_US.UTF-8 UTF-8/; s/^# *ru_RU.UTF-8 UTF-8/ru_RU.UTF-8 UTF-8/' /etc/locale.gen
locale-gen en_US.UTF-8 ru_RU.UTF-8
update-locale LANG=ru_RU.UTF-8
ln -sf /usr/share/zoneinfo/Europe/Amsterdam /etc/localtime
# Пользователь рабочего стола + автологин (установщик при первой загрузке повторит)
id router >/dev/null 2>&1 || useradd -m -s /bin/bash router
echo 'router:router' | chpasswd
usermod -aG sudo,video,render,input,audio,docker router || true
printf 'router ALL=(ALL) NOPASSWD:ALL\n' > /etc/sudoers.d/pc-router
chmod 440 /etc/sudoers.d/pc-router
mkdir -p /etc/sddm.conf.d
printf '[Autologin]\nUser=router\nSession=plasma\nRelogin=false\n' > /etc/sddm.conf.d/pc-router.conf
echo pc-router > /etc/hostname
printf '127.0.0.1 localhost\n127.0.1.1 pc-router\n' > /etc/hosts
mkdir -p /etc/pc-router
# Пустой override: значения по умолчанию заданы в pc-router-firstboot.sh.
# Для WiFi-аплинка с первой загрузки допишите сюда UPLINK_SSID=/UPLINK_PASSWORD=.
: > /etc/pc-router/firstboot.env
systemctl enable sddm NetworkManager ssh dnsmasq hostapd docker pc-router-firstboot.service 2>/dev/null || true
# Сброс размера: кэши apt, документация, логи
apt-get clean
rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/*.deb
rm -rf /usr/share/man /usr/share/info
find /usr/share/doc -type f ! -iname 'copyright*' -delete 2>/dev/null || true
find /usr/share/doc -mindepth 1 -type d -empty -delete 2>/dev/null || true
rm -f /var/log/*.log /var/log/*.gz 2>/dev/null || true
journalctl --vacuum-size=10M >/dev/null 2>&1 || true
echo "customize done"
CUSTOMIZE_EOF
echo "==> chroot customize (пакеты KDE/Chromium/Docker — несколько минут)..."
if ! chroot "$ROOTFS" /bin/bash /tmp/pc-router-customize.sh >"$LOGDIR/customize.log" 2>&1; then
    tail -40 "$LOGDIR/customize.log" || true
    echo "chroot customize упал — см. $LOGDIR/customize.log" >&2
    exit 1
fi
rm -f "$ROOTFS/tmp/pc-router-customize.sh"
: > "$ROOTFS/etc/resolv.conf" 2>/dev/null || true
ok "chroot customize done"
# Результат универсальных фаз — в аннотации сборки (иначе тихий guard
# в customize мог бы маскировать невставшие прошивки/Tailscale).
for phase in "firmware+microcode" "tailscale"; do
    if grep -q "customize-phase: $phase OK" "$LOGDIR/customize.log" 2>/dev/null; then
        ok "customize phase OK: $phase"
    elif grep -q "customize-phase: $phase FAILED" "$LOGDIR/customize.log" 2>/dev/null; then
        printf '::warning title=DEBIANIMG::customize phase FAILED: %s (см. customize.log)\n' "$phase"
        grep -aE 'E:|dpkg: error|trying to overwrite|Unable|broken packages|Conflicts|Depends:|not installable|license|License' "$LOGDIR/customize.log" 2>/dev/null \
            | tail -20 | while IFS= read -r _line || [ -n "$_line" ]; do
                  printf '::error title=DEBIANIMG-%s::%s\n' "$phase" "${_line}"; done || true
    else
        printf '::warning title=DEBIANIMG::customize phase marker missing: %s\n' "$phase"
    fi
done

# --- 5. fstab + grub.cfg ---------------------------------------------------------
cat > "$ROOTFS/etc/fstab" <<EOF
UUID=$ROOT_UUID / ext4 defaults,noatime 0 1
UUID=$EFI_UUID /boot/efi vfat defaults,umask=0077 0 2
EOF
KERNEL_NAME="$(basename "$(ls "$ROOTFS"/boot/vmlinuz-* 2>/dev/null | sort -V | tail -1)")"
INITRD_NAME="$(basename "$(ls "$ROOTFS"/boot/initrd.img-* 2>/dev/null | sort -V | tail -1)")"
[ -n "$KERNEL_NAME" ] && [ -n "$INITRD_NAME" ] || { echo "В rootfs нет ядра/initrd ($KERNEL_NAME/$INITRD_NAME)" >&2; exit 1; }
mkdir -p "$ROOTFS/boot/grub"
cat > "$ROOTFS/boot/grub/grub.cfg" <<EOF
set timeout=5
set default=0
insmod part_gpt
insmod ext2
insmod fat
menuentry "PC-router (Debian + KDE)" {
    search --fs-uuid $ROOT_UUID --set=root
    linux /boot/$KERNEL_NAME root=UUID=$ROOT_UUID ro quiet console=tty0 console=ttyS0
    initrd /boot/$INITRD_NAME
}
EOF
cleanup_mounts
trap - EXIT
ok "fstab/grub.cfg written (kernel=$KERNEL_NAME)"

# --- 6. Файловые образы разделов -------------------------------------------------
DISK_BYTES="$(numfmt --from=iec "$DISK_SIZE")"
BIOS_BYTES=$((1024 * 1024))
BIOS_SECTORS=$((BIOS_BYTES / 512))
EFI_START=$((2048 + BIOS_SECTORS))
ROOT_BYTES=$((DISK_BYTES - EFI_BYTES - BIOS_BYTES - 2097152))
EFI_SECTORS=$((EFI_BYTES / 512))
ROOT_START=$((EFI_START + EFI_SECTORS))
ROOT_SECTORS=$((ROOT_BYTES / 512))

truncate -s "$ROOT_BYTES" "$WORK_DIR/root.img"
if ! mkfs.ext4 -F -d "$ROOTFS" -U "$ROOT_UUID" -L PCROUTER_ROOT "$WORK_DIR/root.img" >"$LOGDIR/mkfs-root.log" 2>&1; then
    tail -20 "$LOGDIR/mkfs-root.log" || true
    echo "mkfs.ext4 root failed — см. $LOGDIR/mkfs-root.log" >&2
    exit 1
fi
ok "root.ext4 created"
# Освобождаем место на раннере: rootfs больше не нужна (root.img уже записан).
rm -rf "$ROOTFS"

printf 'search --fs-uuid %s --set=root\nset prefix=($root)/boot/grub\nconfigfile $prefix/grub.cfg\n' "$ROOT_UUID" \
    > "$WORK_DIR/grub-early.cfg"
if ! grub-mkimage -O x86_64-efi -o "$WORK_DIR/BOOTX64.EFI" -c "$WORK_DIR/grub-early.cfg" \
    -p '(hd0,gpt3)/boot/grub' part_gpt fat ext2 linux normal configfile search search_fs_uuid \
    >"$LOGDIR/grub-mkimage.log" 2>&1; then
    tail -20 "$LOGDIR/grub-mkimage.log" || true
    echo "grub-mkimage failed — см. $LOGDIR/grub-mkimage.log" >&2
    exit 1
fi
ok "BOOTX64.EFI created"

# Подписанная EFI-цепочка для Secure Boot (Debian: Microsoft-signed shim +
# Debian-signed GRUB; пакеты shim-signed и grub-efi-amd64-signed на хосте
# ставит workflow). Находим файлы, если есть: BOOTX64.EFI становится shim,
# подписанный grubx64.efi кладём рядом — и в EFI/BOOT, и в EFI/debian
# (подписанный монолитный GRUB ищет grub.cfg в EFI/debian). Нет пакетов —
# остаёмся с неподписанным GRUB и честно предупреждаем: с включённым
# Secure Boot такой образ не стартует.
SIGNED_SHIM=""
SIGNED_GRUB=""
for cand in /usr/lib/shim/shimx64.efi.signed /usr/lib/shim/shimx64.efi; do
    [ -r "$cand" ] && { SIGNED_SHIM="$cand"; break; }
done
for cand in /usr/lib/grub/x86_64-efi-signed/grubx64.efi.signed \
            /usr/lib/grub/x86_64-efi-signed/grubx64.efi; do
    [ -r "$cand" ] && { SIGNED_GRUB="$cand"; break; }
done
if [ -n "$SIGNED_SHIM" ] && [ -n "$SIGNED_GRUB" ]; then
    cp "$WORK_DIR/BOOTX64.EFI" "$WORK_DIR/BOOTX64.UNSIGNED.EFI"
    cp "$SIGNED_SHIM" "$WORK_DIR/BOOTX64.EFI"
    cp "$SIGNED_SHIM" "$WORK_DIR/shimx64.efi"
    cp "$SIGNED_GRUB" "$WORK_DIR/grubx64.efi"
    ok "signed EFI chain (shim + signed GRUB) prepared"
else
    printf '::warning title=DEBIANIMG::signed EFI loader not found on host (shim-signed/grub-efi-amd64-signed) — Secure Boot PCs may refuse this image\n'
fi

truncate -s "$EFI_BYTES" "$WORK_DIR/efi.img"
if ! mkfs.vfat -F 32 -n EFI -i "$EFI_VOLID" "$WORK_DIR/efi.img" >"$LOGDIR/mkfs-efi.log" 2>&1; then
    tail -20 "$LOGDIR/mkfs-efi.log" || true
    echo "mkfs.vfat failed — см. $LOGDIR/mkfs-efi.log" >&2
    exit 1
fi
mmd -i "$WORK_DIR/efi.img" ::/EFI ::/EFI/BOOT ::/EFI/debian
mcopy -i "$WORK_DIR/efi.img" "$WORK_DIR/BOOTX64.EFI" ::/EFI/BOOT/BOOTX64.EFI
# Ранний grub.cfg: подписанный GRUB ищет его в EFI/debian, shim-цепочка —
# рядом с собой. Кладём в оба места (ранее он был только вмонтирован в EFI).
mcopy -i "$WORK_DIR/efi.img" "$WORK_DIR/grub-early.cfg" ::/EFI/debian/grub.cfg
mcopy -i "$WORK_DIR/efi.img" "$WORK_DIR/grub-early.cfg" ::/EFI/BOOT/grub.cfg
if [ -f "$WORK_DIR/shimx64.efi" ] && [ -f "$WORK_DIR/grubx64.efi" ]; then
    mcopy -i "$WORK_DIR/efi.img" "$WORK_DIR/shimx64.efi" ::/EFI/BOOT/shimx64.efi
    mcopy -i "$WORK_DIR/efi.img" "$WORK_DIR/shimx64.efi" ::/EFI/debian/shimx64.efi
    mcopy -i "$WORK_DIR/efi.img" "$WORK_DIR/grubx64.efi" ::/EFI/BOOT/grubx64.efi
    mcopy -i "$WORK_DIR/efi.img" "$WORK_DIR/grubx64.efi" ::/EFI/debian/grubx64.efi
fi
ok "EFI image created"

# --- 7. GPT-диск -------------------------------------------------------------------
truncate -s "$DISK_BYTES" "$WORK_DIR/disk.img"
if ! sgdisk --clear \
    --new=1:2048:+1MiB --typecode=1:EF02 --change-name=1:BIOS_BOOT \
    --new=2:4096:+512MiB --typecode=2:EF00 --change-name=2:EFI \
    --new=3:0:0 --typecode=3:8300 --change-name=3:PCROUTER_ROOT \
    "$WORK_DIR/disk.img" >"$LOGDIR/sgdisk.log" 2>&1; then
    tail -20 "$LOGDIR/sgdisk.log" || true
    echo "sgdisk failed — см. $LOGDIR/sgdisk.log" >&2
    exit 1
fi
ok "GPT table written"
dd if="$WORK_DIR/efi.img" of="$WORK_DIR/disk.img" bs=512 seek="$EFI_START" conv=notrunc status=none
dd if="$WORK_DIR/root.img" of="$WORK_DIR/disk.img" bs=512 seek="$ROOT_START" conv=notrunc status=none
rm -f "$WORK_DIR/root.img" "$WORK_DIR/efi.img"
# Legacy BIOS: boot.img в MBR (440 байт кода) + core.img со сектора 1 —
# в bios_grub-раздел (1 МиБ). Пакет grub-pc-bin на хосте ставит workflow;
# нет файлов — образ останется UEFI-only с предупреждением.
if [ -r /usr/lib/grub/i386-pc/boot.img ]; then
    if ! grub-mkimage -O i386-pc -o "$WORK_DIR/core.img" \
        -p '(hd0,gpt3)/boot/grub' \
        part_gpt biosdisk ext2 linux normal configfile search search_fs_uuid \
        >"$LOGDIR/grub-mkimage-bios.log" 2>&1; then
        tail -20 "$LOGDIR/grub-mkimage-bios.log" || true
        echo "grub-mkimage (i386-pc) failed — см. $LOGDIR/grub-mkimage-bios.log" >&2
        exit 1
    fi
    CORE_BYTES="$(stat -c %s "$WORK_DIR/core.img")"
    if [ "$CORE_BYTES" -gt $((BIOS_BYTES - 512)) ]; then
        echo "core.img ($CORE_BYTES байт) не влезает в bios_grub-раздел ($BIOS_BYTES)" >&2
        exit 1
    fi
    dd if=/usr/lib/grub/i386-pc/boot.img of="$WORK_DIR/disk.img" bs=440 count=1 conv=notrunc status=none
    dd if="$WORK_DIR/core.img" of="$WORK_DIR/disk.img" bs=512 seek=1 conv=notrunc status=none
    ok "BIOS boot (GRUB i386-pc) installed"
else
    printf '::warning title=DEBIANIMG::grub-pc-bin not found on host (/usr/lib/grub/i386-pc/boot.img) — image is UEFI-only\n'
fi
ok "GPT disk assembled"

# --- 8. Сжатие (+ split, если больше лимита ассета GitHub 2 GiB) -------------------
echo "==> zstd -19 (несколько минут)..."
if ! zstd -19 -T0 -q -f "$WORK_DIR/disk.img" -o "$OUT_DIR/$IMG_NAME.zst" >"$LOGDIR/zstd.log" 2>&1; then
    tail -20 "$LOGDIR/zstd.log" || true
    echo "zstd failed — см. $LOGDIR/zstd.log" >&2
    exit 1
fi
rm -f "$WORK_DIR/disk.img"
ok "zstd compression done"
IMG_SIZE="$(stat -c %s "$OUT_DIR/$IMG_NAME.zst")"
if [ "$IMG_SIZE" -gt $((1950 * 1024 * 1024)) ]; then
    echo "Образ больше лимита ассета GitHub — режу на части по 1900M"
    split -b 1900M -d -a 2 "$OUT_DIR/$IMG_NAME.zst" "$OUT_DIR/$IMG_NAME.zst.part-"
    rm -f "$OUT_DIR/$IMG_NAME.zst"
    (cd "$OUT_DIR" && sha256sum "$IMG_NAME".zst.part-* > sha256sums-debian.txt)
    ok "image ready (split): $(ls "$OUT_DIR"/"$IMG_NAME".zst.part-* | tr '\n' ' ')"
else
    (cd "$OUT_DIR" && sha256sum "$IMG_NAME.zst" > sha256sums-debian.txt)
    ok "image ready: $IMG_NAME.zst ($IMG_SIZE bytes)"
fi
printf '::notice title=DEBIANIMG::done %s debian=%s\n' "$IMG_NAME" "$DEBIAN_RELEASE"
