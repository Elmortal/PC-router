#!/usr/bin/env bash
# PC-router: выполняется ВНУТРИ WSL (вызывается из windows\build-image.ps1).
# Синхронизирует репозиторий с Windows-пути в Linux-ФС (~pc-router-src, там
# сборка идёт заметно быстрее), при необходимости запускает мастер настройки
# в этой же консоли и собирает образ OpenWrt. Готовые .img.gz копирует назад
# в папку out\ рядом с репозиторием на Windows.
#
#   build-in-wsl.sh [--wizard] [--dry-run] [--version X.Y.Z] ...
#   любые аргументы, кроме --wizard, передаются в scripts/build-openwrt-image.sh
set -euo pipefail

FORCE_WIZARD=0
BUILD_ARGS=()
while [ $# -gt 0 ]; do
    case "$1" in
        --wizard) FORCE_WIZARD=1; shift ;;
        *) BUILD_ARGS+=("$1"); shift ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WIN_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
DEST="$HOME/pc-router-src"

echo "=== PC-router: сборка в WSL ==="
echo "Исходники Windows: $WIN_ROOT"
echo "Рабочая копия Linux: $DEST"

# --- зависимости (если чего-то нет) ---
missing=()
for c in python3 make curl tar zstd rsync sha256sum gzip perl awk; do
    command -v "$c" >/dev/null 2>&1 || missing+=("$c")
done
if [ "${#missing[@]}" -gt 0 ]; then
    echo "Ставлю отсутствующие пакеты: ${missing[*]}"
    if [ "$(id -u)" = "0" ]; then
        apt-get update -qq && apt-get install -y -qq python3 make curl tar zstd rsync perl gawk gzip coreutils ca-certificates xz-utils
    else
        sudo apt-get update -qq && sudo apt-get install -y -qq python3 make curl tar zstd rsync perl gawk gzip coreutils ca-certificates xz-utils
    fi
fi

# --- синхронизация в Linux-ФС ---
mkdir -p "$DEST"
rsync -a --delete \
    --exclude=.git/ --exclude=build/ --exclude=out/ --exclude=__pycache__/ \
    "$WIN_ROOT"/ "$DEST"/
cd "$DEST"

# --- мастер настройки, если конфига ещё нет (или запрошен --wizard) ---
if [ "$FORCE_WIZARD" = "1" ] || [ ! -f config.env ] || [ ! -f config.secrets.env ]; then
    echo "Запускаю мастер настройки (ответы вводятся прямо в этом окне)..."
    ./scripts/setup-wizard.sh
fi

# --- сборка образа ---
./scripts/build-openwrt-image.sh "${BUILD_ARGS[@]}"

# --- вернуть результат на Windows ---
WIN_OUT="$WIN_ROOT/out"
mkdir -p "$WIN_OUT"
copied=0
for f in out/pc-router-*.img.gz out/sha256sums.txt out/pc-router-summary.txt; do
    [ -f "$f" ] || continue
    cp -f "$f" "$WIN_OUT/"
    copied=$((copied + 1))
    echo "Скопировано на Windows: $WIN_OUT/$(basename "$f")"
done
if [ "$copied" = "0" ]; then
    echo "Готовых .img.gz нет (dry-run?) — в $WIN_OUT копировать нечего."
else
    echo
    echo "ГОТОВО. Дальше запишите образ на USB/диск из Windows — см. docs/WINDOWS.md:"
    echo "  Rufus или balenaEtcher: выбрать .img.gz и устройство, в Rufus — режим DD."
fi
