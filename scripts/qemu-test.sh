#!/usr/bin/env bash
# PC-router: тест собранного образа в QEMU (x86_64) без физического ПК.
#
#   ./scripts/qemu-test.sh --preflight     # проверить, что qemu/python/curl есть
#   ./scripts/qemu-test.sh                 # загрузить образ, проверить LuCI/SSH/дашборд
#   ./scripts/qemu-test.sh --require-ha    # дополнительно дождаться HA (:8123)
#                                            # (первый docker pull в VM может занять 10+ мин)
#
# WiFi в QEMU не эмулируется: проверяются загрузка, Ethernet (virtio/e1000),
# веб-интерфейсы и службы. WiFi-конфиги проверяются генератором и тестами.
set -u

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK_DIR="$ROOT_DIR/build/qemu-test"
IMAGE=""
TIMEOUT="${QEMU_TIMEOUT:-240}"
REQUIRE_HA=0
SSH_PORT="${QEMU_SSH_PORT:-2222}"
HTTP_PORT="${QEMU_HTTP_PORT:-18080}"
HA_PORT="${QEMU_HA_PORT:-18123}"
FB_PORT="${QEMU_FB_PORT:-18082}"
MEMORY="${QEMU_MEMORY:-3072}"
CPUS="${QEMU_CPUS:-2}"

while [ $# -gt 0 ]; do
    case "$1" in
        --image) IMAGE="$2"; shift 2 ;;
        --timeout) TIMEOUT="$2"; shift 2 ;;
        --require-ha) REQUIRE_HA=1; shift ;;
        --preflight)
            ok=1
            for c in qemu-system-x86_64 python3 curl; do
                if command -v "$c" >/dev/null 2>&1; then echo "OK  $c"; else echo "НЕТ $c" >&2; ok=0; fi
            done
            if command -v qemu-system-x86_64 >/dev/null 2>&1; then
                if [ -w /dev/kvm ] && [ -r /dev/kvm ]; then echo "OK  /dev/kvm (ускорение доступно)"; else echo "WARN /dev/kvm недоступен — будет медленный TCG"; fi
            fi
            for img in "$ROOT_DIR"/out/pc-router-*combined*.img.gz; do
                [ -f "$img" ] && echo "OK  образ: $img"
            done
            [ "$ok" = "1" ] && exit 0 || { echo "Установите недостающее: sudo apt install qemu-system-x86 python3 curl"; exit 3; }
            ;;
        -h|--help) sed -n '2,15p' "$0"; exit 0 ;;
        *) echo "Неизвестный аргумент: $1" >&2; exit 2 ;;
    esac
done

command -v qemu-system-x86_64 >/dev/null 2>&1 || { echo "qemu-system-x86_64 не найден. Установка: sudo apt install qemu-system-x86" >&2; exit 3; }
command -v python3 >/dev/null 2>&1 || { echo "python3 не найден" >&2; exit 3; }
command -v curl >/dev/null 2>&1 || { echo "curl не найден" >&2; exit 3; }

if [ -z "$IMAGE" ]; then
    for cand in "$ROOT_DIR"/out/pc-router-*combined-efi.img.gz "$ROOT_DIR"/out/pc-router-*combined.img.gz "$ROOT_DIR"/out/*.img.gz; do
        [ -f "$cand" ] && { IMAGE="$cand"; break; }
    done
fi
[ -n "$IMAGE" ] && [ -f "$IMAGE" ] || {
    echo "Образ не найден. Сначала соберите: ./scripts/build-openwrt-image.sh" >&2
    echo "Или укажите: ./scripts/qemu-test.sh --image out/pc-router-....img.gz" >&2
    exit 1
}

mkdir -p "$WORK_DIR"
DISK="$WORK_DIR/disk.img"
SERIAL_LOG="$WORK_DIR/qemu-serial.log"
echo "Образ: $IMAGE"
case "$IMAGE" in
    *.img.gz) echo "Распаковываю в $DISK ..."; gzip -dc "$IMAGE" > "$DISK" ;;
    *.img.xz) xz -dc "$IMAGE" > "$DISK" ;;
    *.img)    cp "$IMAGE" "$DISK" ;;
    *) echo "Неподдерживаемый формат образа: $IMAGE" >&2; exit 2 ;;
esac

ACCEL="tcg"
[ -r /dev/kvm ] && [ -w /dev/kvm ] && ACCEL="kvm:tcg"

# Для *-efi образов нужен UEFI-firmware (OVMF): SeaBIOS EFI-загрузчик не запустит.
# Если OVMF на хосте нет, продолжаем по-старому и честно предупреждаем:
# BIOS-образ так загрузится, а EFI-образ в SeaBIOS, скорее всего, зависнет.
QEMU_EXTRA_ARGS=()
case "$IMAGE" in
    *efi*)
        OVMF_CODE=""
        for c in /usr/share/OVMF/OVMF_CODE_4M.fd /usr/share/OVMF/OVMF_CODE.fd \
                 /usr/share/edk2-ovmf/x64/OVMF_CODE.fd /usr/share/qemu-ovmf-x64/OVMF_CODE.fd; do
            if [ -e "$c" ]; then OVMF_CODE="$c"; break; fi
        done
        if [ -n "$OVMF_CODE" ]; then
            OVMF_VARS_SRC="${OVMF_CODE/CODE/VARS}"
            if [ -e "$OVMF_VARS_SRC" ]; then
                cp "$OVMF_VARS_SRC" "$WORK_DIR/OVMF_VARS.fd"
                QEMU_EXTRA_ARGS+=(
                    -drive "if=pflash,format=raw,readonly=on,file=$OVMF_CODE"
                    -drive "if=pflash,format=raw,file=$WORK_DIR/OVMF_VARS.fd"
                )
                echo "UEFI: OVMF $OVMF_CODE"
            else
                echo "WARN: для EFI-образа рядом с $OVMF_CODE не найден OVMF_VARS ($OVMF_VARS_SRC)"
            fi
        else
            echo "WARN: образ EFI, но OVMF на хосте не найден (sudo apt install ovmf) — SeaBIOS EFI-загрузчик не запустит"
        fi
        ;;
esac

echo "Запуск QEMU: accel=$ACCEL mem=${MEMORY}MB cpus=$CPUS"
echo "  ssh: -p $SSH_PORT | luci: http://127.0.0.1:$HTTP_PORT/ | HA: http://127.0.0.1:$HA_PORT/"
echo "Лог serial-порта: $SERIAL_LOG"

# snapshot=on: запись диска идёт во временный overlay, исходный disk.img не портится
qemu-system-x86_64 \
    -machine q35,accel="$ACCEL" \
    -cpu max \
    "${QEMU_EXTRA_ARGS[@]}" \
    -m "$MEMORY" -smp "$CPUS" \
    -drive "file=$DISK,format=raw,if=ide,snapshot=on" \
    -netdev "user,id=net0,hostfwd=tcp::${SSH_PORT}-:22,hostfwd=tcp::${HTTP_PORT}-:80,hostfwd=tcp::${HA_PORT}-:8123,hostfwd=tcp::${FB_PORT}-:8082" \
    -device e1000,netdev=net0 \
    -display none -serial "file:$SERIAL_LOG" -monitor none \
    > "$WORK_DIR/qemu-stdout.log" 2>&1 &
QEMU_PID=$!
cleanup() { kill "$QEMU_PID" 2>/dev/null || true; wait "$QEMU_PID" 2>/dev/null || true; }
trap cleanup EXIT INT TERM

wait_ssh_banner() {
    # wait_ssh_banner ПОРТ ТАЙМАУТ PID_QEMU — ждём именно SSH-баннер.
    # Просто TCP-connect к hostfwd-порту НЕ годится: slirp открывает его сразу
    # при старте QEMU, ещё до загрузки гостя, и connect проходит мгновенно.
    # Баннер "SSH-..." приходит только когда sshd в госте реально работает.
    python3 - "$1" "$2" "$3" <<'PYEOF'
import os, socket, sys, time
port, timeout, qemu_pid = int(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])
deadline = time.time() + timeout
while time.time() < deadline:
    try:
        os.kill(qemu_pid, 0)  # QEMU уже умер — ждать дальше бессмысленно
    except OSError:
        print("qemu exited prematurely", file=sys.stderr)
        sys.exit(2)
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=3) as s:
            s.settimeout(3)
            if s.recv(64).startswith(b"SSH-"):
                sys.exit(0)
    except OSError:
        pass
    time.sleep(2)
sys.exit(1)
PYEOF
}

echo "Ожидание SSH (порт $SSH_PORT, до ${TIMEOUT}s)..."
if ! wait_ssh_banner "$SSH_PORT" "$TIMEOUT" "$QEMU_PID"; then
    echo "ОШИБКА: SSH не поднялся за ${TIMEOUT}s (или завершился QEMU). Последние строки serial-лога:" >&2
    tail -n 60 "$SERIAL_LOG" >&2 2>/dev/null || true
    echo "--- qemu stdout/stderr ---" >&2
    tail -n 30 "$WORK_DIR/qemu-stdout.log" >&2 2>/dev/null || true
    exit 1
fi
echo "SSH отвечает (баннер получен)."

echo "Ожидание LuCI (http://127.0.0.1:$HTTP_PORT/)..."
luci_ok=0
# 300s, а не 120s: под TCG первая загрузка образа с uci-defaults и стартом
# служб может занимать заметно больше двух минут.
deadline=$((SECONDS + 300))
while [ "$SECONDS" -lt "$deadline" ]; do
    if ! kill -0 "$QEMU_PID" 2>/dev/null; then
        echo "ОШИБКА: QEMU завершился во время ожидания LuCI. stdout/stderr:" >&2
        tail -n 30 "$WORK_DIR/qemu-stdout.log" >&2 2>/dev/null || true
        exit 1
    fi
    code="$(curl -s -o /dev/null -w '%{http_code}' -m 5 "http://127.0.0.1:$HTTP_PORT/" 2>/dev/null || echo 000)"
    case "$code" in 200|302|301) luci_ok=1; break ;; esac
    sleep 3
done
if [ "$luci_ok" != "1" ]; then
    echo "ОШИБКА: LuCI не отвечает (последний HTTP-код: $code)" >&2
    tail -n 60 "$SERIAL_LOG" >&2 2>/dev/null || true
    echo "--- qemu stdout/stderr ---" >&2
    tail -n 30 "$WORK_DIR/qemu-stdout.log" >&2 2>/dev/null || true
    exit 1
fi
echo "LuCI отвечает (HTTP $code)."

dash="$(curl -s -m 10 "http://127.0.0.1:$HTTP_PORT/pc-router.html" 2>/dev/null || true)"
case "$dash" in
    *PC-router*) echo "Дашборд /pc-router.html отвечает." ;;
    *) echo "WARN: дашборд не содержит 'PC-router' (проверьте overlay в образе)" >&2 ;;
esac

if [ "$REQUIRE_HA" = "1" ]; then
    echo "Ожидание Home Assistant (:$HA_PORT, до ${TIMEOUT}s)..."
    ha_ok=0
    deadline=$((SECONDS + TIMEOUT))
    while [ "$SECONDS" -lt "$deadline" ]; do
        code="$(curl -s -o /dev/null -w '%{http_code}' -m 5 "http://127.0.0.1:$HA_PORT/" 2>/dev/null || echo 000)"
        case "$code" in 200|302|301) ha_ok=1; break ;; esac
        sleep 10
    done
    [ "$ha_ok" = "1" ] || { echo "ОШИБКА: HA не поднялся за ${TIMEOUT}s (первый запуск тянет образ — в TCG это долго)." >&2; exit 1; }
    echo "Home Assistant отвечает (HTTP $code)."
else
    code="$(curl -s -o /dev/null -w '%{http_code}' -m 3 "http://127.0.0.1:$HA_PORT/" 2>/dev/null || echo 000)"
    echo "HA сейчас: HTTP $code (при первом старте образ ещё может скачиваться; для строгой проверки используйте --require-ha)"
fi

echo
echo "SMOKE-ТЕСТ ПРОЙДЕН: SSH + LuCI (+ дашборд) работают в QEMU."
echo "Serial-лог: $SERIAL_LOG"
cleanup
trap - EXIT
exit 0
