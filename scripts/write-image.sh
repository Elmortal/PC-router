#!/usr/bin/env bash
# PC-router: записать собранный образ OpenWrt на целевой диск/флешку.
#
#   sudo ./scripts/write-image.sh --image out/pc-router-...-combined-efi.img.gz --device /dev/sdX
#   ./scripts/write-image.sh --image ... --device /dev/sdX --dry-run   # только план
#
# ВНИМАНИЕ: образ занимает ВЕСЬ диск. Скрипт отказывается писать на диск,
# с которого смонтирован текущий корень, и требует ввести путь устройства вручную.
set -euo pipefail

IMAGE=""
DEVICE=""
DRY_RUN=0
ASSUME_YES=0

while [ $# -gt 0 ]; do
    case "$1" in
        --image) IMAGE="$2"; shift 2 ;;
        --device) DEVICE="$2"; shift 2 ;;
        --dry-run) DRY_RUN=1; shift ;;
        --yes) ASSUME_YES=1; shift ;;
        -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
        *) echo "Неизвестный аргумент: $1" >&2; exit 2 ;;
    esac
done

[ -n "$IMAGE" ] || { echo "Укажите --image <образ.img.gz>" >&2; exit 2; }
[ -n "$DEVICE" ] || { echo "Укажите --device /dev/sdX (целевой диск целиком, не раздел!)" >&2; exit 2; }
[ -f "$IMAGE" ] || { echo "Образ не найден: $IMAGE" >&2; exit 1; }
case "$IMAGE" in
    *.img.gz|*.img.xz|*.img) ;;
    *) echo "Ожидается образ .img/.img.gz/.img.xz, получено: $IMAGE" >&2; exit 2 ;;
esac
case "$DEVICE" in
    /dev/*) ;;
    *) echo "--device должен быть путём вида /dev/sdX: $DEVICE" >&2; exit 2 ;;
esac

echo "================================================================"
echo " PC-router: запись образа на диск"
echo "================================================================"
echo "Образ:   $IMAGE ($(du -h "$IMAGE" | awk '{print $1}'))"
echo "Устройство (будет стёрто полностью!): $DEVICE"
if [ -b "$DEVICE" ]; then
    lsblk -o NAME,SIZE,TYPE,MODEL,TRAN,SERIAL "$DEVICE" 2>/dev/null || lsblk "$DEVICE" 2>/dev/null || true
else
    echo "Устройство не является блочным устройством (или отсутствует): $DEVICE"
    [ "$DRY_RUN" = "1" ] || exit 1
fi

if [ "$DRY_RUN" = "1" ]; then
    echo "[dry-run] Будет выполнена команда вида:"
    case "$IMAGE" in
        *.gz) echo "  gzip -dc \"$IMAGE\" | sudo dd of=$DEVICE bs=4M conv=fsync status=progress" ;;
        *.xz) echo "  xz -dc \"$IMAGE\" | sudo dd of=$DEVICE bs=4M conv=fsync status=progress" ;;
        *)    echo "  sudo dd if=\"$IMAGE\" of=$DEVICE bs=4M conv=fsync status=progress" ;;
    esac
    exit 0
fi

# ── Проверки безопасности ─────────────────────────────────────────────────────
if [ "$(id -u)" != "0" ]; then
    echo "Нужны права root для записи на $DEVICE. Запустите: sudo $0 --image $IMAGE --device $DEVICE" >&2
    exit 1
fi
[ -b "$DEVICE" ] || { echo "Не блочное устройство: $DEVICE" >&2; exit 1; }

# Диск нельзя трогать, если с него смонтирован корень текущей системы
root_src="$(findmnt -n -o SOURCE --target / 2>/dev/null || awk '$2=="/"{print $1; exit}' /proc/mounts)"
case "$root_src" in
    "$DEVICE"|"$DEVICE"p[0-9]*|"$DEVICE"[0-9]*)
        echo "ОТКАЗ: $DEVICE — диск текущей системы (корень смонтирован с $root_src). Запись запрещена." >&2
        exit 1
        ;;
esac
# И вообще ничего смонтированного на нём не должно быть
mounted_dev="$(lsblk -ln -o MOUNTPOINT "$DEVICE" 2>/dev/null | grep -v '^$' || true)"
if [ -n "$mounted_dev" ]; then
    echo "ОТКАЗ: на $DEVICE есть смонтированные разделы:" >&2
    lsblk "$DEVICE" >&2 || true
    echo "Отмонтируйте их (umount) и повторите." >&2
    exit 1
fi

# Проверка sha256, если рядом лежит out/sha256sums.txt от сборщика
sumfile="$(dirname "$IMAGE")/sha256sums.txt"
if [ -f "$sumfile" ]; then
    expected="$(grep " $(basename "$IMAGE")\$" "$sumfile" 2>/dev/null | awk '{print $1}' || true)"
    if [ -n "$expected" ]; then
        actual="$(sha256sum "$IMAGE" | awk '{print $1}')"
        if [ "$expected" != "$actual" ]; then
            echo "ОТКАЗ: sha256 образа не совпадает с $sumfile" >&2
            exit 1
        fi
        echo "sha256 образа OK"
    fi
fi

# ── Подтверждение ─────────────────────────────────────────────────────────────
if [ "$ASSUME_YES" != "1" ]; then
    echo
    echo "ВНИМАНИЕ: все данные на $DEVICE будут УНИЧТОЖЕНЫ."
    read -r -p "Введите точно '$DEVICE' для подтверждения: " confirm || confirm=""
    if [ "$confirm" != "$DEVICE" ]; then
        echo "Подтверждение не совпало — отмена." >&2
        exit 2
    fi
fi

echo "Записываю образ на $DEVICE (не отключайте питание!)..."
case "$IMAGE" in
    *.gz) gzip -dc "$IMAGE" | dd of="$DEVICE" bs=4M conv=fsync status=progress ;;
    *.xz) xz -dc "$IMAGE" | dd of="$DEVICE" bs=4M conv=fsync status=progress ;;
    *)    dd if="$IMAGE" of="$DEVICE" bs=4M conv=fsync status=progress ;;
esac
sync
echo
echo "Готово. Теперь:"
echo "  1) Вытащите носитель и вставьте в целевой ПК (или оставьте диск в нём)."
echo "  2) Загрузитесь с него (UEFI-образ для UEFI, обычный — для BIOS/Legacy)."
echo "  3) Подключитесь кабелем к LAN-порту или к WiFi AP_SSID, откройте http://192.168.5.1/"
echo "  4) Дальше: README, раздел «Первый запуск»."
partprobe "$DEVICE" 2>/dev/null || true
