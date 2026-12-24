#!/usr/bin/env bash
# PC-router: определение железа ПК ДО прошивки.
# Запустите на целевом компьютере (установленная ОС или Live USB):
#   ./scripts/detect-hardware.sh            — человекочитаемый отчёт
#   ./scripts/detect-hardware.sh --json     — JSON (нужен python3)
# Отчёт нужен, чтобы корректно заполнить ETH_LAN/ETH_WAN и радио в config.env.
set -u

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MODE="${1:-human}"

human_report() {
    echo "================================================================"
    echo " PC-router: диагностика железа"
    echo "================================================================"
    echo
    echo "--- Процессор / память ---"
    if [ -r /proc/cpuinfo ]; then
        grep -m1 "model name" /proc/cpuinfo | sed 's/^/  CPU: /' || true
    fi
    if command -v free >/dev/null 2>&1; then
        free -h | sed -n '2p' | sed 's/^/  RAM: /' || true
    fi
    echo "  Архитектура: $(uname -m)  (нужен x86_64)"
    echo
    echo "--- Сетевые интерфейсы (/sys/class/net) ---"
    local found_eth=0 found_wifi=0 n drv mac state phy
    for n in /sys/class/net/*; do
        [ -e "$n" ] || continue
        n="$(basename "$n")"
        [ "$n" = "lo" ] && continue
        mac="$(cat "/sys/class/net/$n/address" 2>/dev/null || echo '?')"
        state="$(cat "/sys/class/net/$n/operstate" 2>/dev/null || echo '?')"
        if [ -L "/sys/class/net/$n/device/driver" ]; then
            drv="$(basename "$(readlink "/sys/class/net/$n/device/driver")")"
        else
            drv="virtual"
        fi
        if [ -e "/sys/class/net/$n/phy80211" ]; then
            phy="$(basename "$(readlink "/sys/class/net/$n/phy80211" 2>/dev/null)" 2>/dev/null || echo '?')"
            echo "  $n  WiFi phy=$phy driver=$drv mac=$mac state=$state"
            found_wifi=$((found_wifi + 1))
        else
            echo "  $n  Ethernet driver=$drv mac=$mac state=$state"
            found_eth=$((found_eth + 1))
        fi
    done
    [ "$found_eth" -eq 0 ] && echo "  (Ethernet не найден)"
    [ "$found_wifi" -eq 0 ] && echo "  (WiFi не найден — AP/STA раздавать нечем, нужен USB/PCIe адаптер)"
    echo
    echo "--- WiFi-радио (phy) и диапазоны ---"
    if [ -d /sys/class/ieee80211 ]; then
        local p
        for p in /sys/class/ieee80211/phy*; do
            [ -e "$p" ] || continue
            p="$(basename "$p")"
            if command -v iw >/dev/null 2>&1; then
                if iw phy "$p" info 2>/dev/null | grep -q "5180 MHz"; then
                    echo "  $p: есть 5 ГГц"
                else
                    echo "  $p: только 2.4 ГГц (или iw не показал 5 ГГц)"
                fi
            else
                echo "  $p: диапазоны неизвестны (нет iw; поставьте iw или проверьте в LuCI)"
            fi
        done
    fi
    echo
    echo "--- Диски и разделы (lsblk) ---"
    if command -v lsblk >/dev/null 2>&1; then
        lsblk -o NAME,SIZE,TYPE,FSTYPE,MOUNTPOINT,MODEL,TRAN 2>/dev/null | sed 's/^/  /' || true
    elif [ -r /proc/partitions ]; then
        sed 's/^/  /' /proc/partitions
    else
        echo "  (lsblk недоступен)"
    fi
    echo
    echo "--- USB: Zigbee/Z-Wave координаторы и внешние диски ---"
    if [ -d /dev/serial/by-id ]; then
        ls -l /dev/serial/by-id 2>/dev/null | sed 's/^/  /' || true
    else
        echo "  (/dev/serial/by-id нет — Zigbee-координатор не подключён)"
    fi
    if command -v lsusb >/dev/null 2>&1; then
        lsusb | sed 's/^/  /'
    fi
    echo
    echo "--- Выводы для config.env ---"
    echo "  Ethernet портов: $found_eth -> ETH_LAN=eth0$( [ "$found_eth" -ge 2 ] && echo ", второй можно ETH_WAN=eth1 (режим wired)")"
    if [ "$found_wifi" -ge 1 ]; then
        echo "  WiFi радио: $found_wifi -> одна карта: WIFI_RADIO_FOR_AP=radio0 WIFI_RADIO_FOR_STA=radio0"
        [ "$found_wifi" -eq 1 ] && echo "      ВНИМАНИЕ: нужен драйвер с AP+STA одновременно (Atheros/Mediatek ок, Intel часто нет)."
    fi
    echo "  Внешний диск для STORAGE_DEVICE: выберите раздел с данными (не системный!)."
    echo
    echo "Полный отчёт для вставки в config.env: $ROOT_DIR/config.env (см. scripts/setup-wizard.sh)"
}

json_report() {
    if ! command -v python3 >/dev/null 2>&1; then
        echo '{"error":"python3 required for --json"}' >&2
        return 127
    fi
    python3 - <<'PY'
import json, os, subprocess, sys, glob

def read(p, default=""):
    try:
        with open(p) as f: return f.read().strip()
    except Exception:
        return default

interfaces = []
for path in sorted(glob.glob("/sys/class/net/*")):
    name = os.path.basename(path)
    if name == "lo": continue
    drv_path = os.path.join(path, "device", "driver")
    driver = os.path.basename(os.readlink(drv_path)) if os.path.islink(drv_path) else "virtual"
    phy = None
    phy_path = os.path.join(path, "phy80211")
    if os.path.exists(phy_path) and os.path.islink(phy_path):
        phy = os.path.basename(os.readlink(phy_path))
    interfaces.append({
        "name": name, "driver": driver,
        "mac": read(os.path.join(path, "address")),
        "operstate": read(os.path.join(path, "operstate")),
        "wireless_phy": phy,
        "is_wifi": phy is not None,
    })

radios = []
for path in sorted(glob.glob("/sys/class/ieee80211/phy*")):
    name = os.path.basename(path)
    has_5g = None
    try:
        out = subprocess.run(["iw","phy",name,"info"], capture_output=True, text=True, timeout=10).stdout
        has_5g = "5180 MHz" in out
    except Exception:
        pass
    drv_path = os.path.join(path, "device", "driver")
    driver = os.path.basename(os.readlink(drv_path)) if os.path.islink(drv_path) else ""
    radios.append({"phy": name, "driver": driver, "has_5ghz": has_5g})

disks = []
try:
    out = subprocess.run(["lsblk","-J","-o","NAME,SIZE,TYPE,FSTYPE,MOUNTPOINT,MODEL,TRAN"],
                         capture_output=True, text=True, timeout=15).stdout
    disks = json.loads(out).get("blockdevices", [])
except Exception:
    disks = []

serial = []
if os.path.isdir("/dev/serial/by-id"):
    for p in sorted(glob.glob("/dev/serial/by-id/*")):
        serial.append({"id": os.path.basename(p), "target": os.readlink(p) if os.path.islink(p) else p})

eth = [i for i in interfaces if not i["is_wifi"]]
wifi = [i for i in interfaces if i["is_wifi"]]
report = {
    "arch": os.uname().machine,
    "interfaces": interfaces,
    "ethernet": eth,
    "wifi_interfaces": wifi,
    "radios": radios,
    "disks": disks,
    "usb_serial_by_id": serial,
    "suggested_config": {
        "ETH_LAN": eth[0]["name"] if eth else "eth0",
        "ETH_WAN": eth[1]["name"] if len(eth) >= 2 else "",
        "WIFI_RADIO_FOR_AP": "radio0" if radios else "radio0",
        "WIFI_RADIO_FOR_STA": "radio1" if len(radios) >= 2 else "radio0",
        "WIFI_BAND": "5" if any(r.get("has_5ghz") for r in radios) else "2.4",
        "warnings": (
            ["Одна WiFi-карта: нужен драйвер с одновременным AP+STA"] if len(radios) == 1 else
            [] if len(radios) >= 2 else ["WiFi не найдено — без адаптера AP/STA невозможны"]
        ),
    },
}
print(json.dumps(report, ensure_ascii=False, indent=2))
PY
}

case "$MODE" in
    --json|json) json_report ;;
    -h|--help|help)
        echo "Использование: $0 [--json]"
        echo "  без аргументов — человекочитаемый отчёт; --json — JSON (нужен python3)"
        ;;
    human|"") human_report ;;
    *) echo "Неизвестный аргумент: $MODE (см. $0 --help)" >&2; exit 2 ;;
esac
