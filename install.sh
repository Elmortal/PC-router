#!/usr/bin/env bash
# PC-router: единый вход.
#
#   ./install.sh detect [--json]        — диагностика железа целевого ПК
#   ./install.sh wizard                 — мастер настройки (config.env/secrets)
#   ./install.sh build [--dry-run] ...  — собрать образ OpenWrt (scripts/build-openwrt-image.sh)
#   ./install.sh write --image ... --device ...   — записать образ на диск (ОСТОРОЖНО)
#   ./install.sh qemu [--require-ha]    — тест образа в QEMU
#   ./install.sh desktop ...            — Debian/KDE-профиль поверх УЖЕ установленной
#                                         Debian 12 / Ubuntu 24.04 (scripts/debian-desktop/)
#   ./install.sh debian-services ...    — fallback: только Docker-сервисы на Debian/Ubuntu
#
# Полная инструкция для установки на OpenWrt — README.md, для Debian-профиля —
# docs/DESKTOP.md.
set -eu
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cmd="${1:-help}"

case "$cmd" in
    detect) shift; exec "$ROOT_DIR/scripts/detect-hardware.sh" "$@" ;;
    wizard) shift; exec "$ROOT_DIR/scripts/setup-wizard.sh" "$@" ;;
    build) shift; exec "$ROOT_DIR/scripts/build-openwrt-image.sh" "$@" ;;
    write) shift; exec "$ROOT_DIR/scripts/write-image.sh" "$@" ;;
    qemu) shift; exec "$ROOT_DIR/scripts/qemu-test.sh" "$@" ;;
    desktop) shift; exec "$ROOT_DIR/scripts/debian-desktop/install-router-desktop.sh" "$@" ;;
    debian-services) shift; exec "$ROOT_DIR/scripts/install-debian-services.sh" "$@" ;;
    test)
        cd "$ROOT_DIR"
        python3 -m unittest discover -s tests -v
        ;;
    help|-h|--help)
        echo "PC-router — OpenWrt или Debian/KDE-роутер + NAS + Home Assistant на старом ПК."
        echo
        echo "Команды:"
        echo "  ./install.sh detect [--json]"
        echo "  ./install.sh wizard"
        echo "  ./install.sh build [--dry-run]"
        echo "  ./install.sh write --image out/*.img.gz --device /dev/sdX"
        echo "  ./install.sh qemu [--require-ha]"
        echo "  ./install.sh desktop [--dry-run]              # Debian/KDE на уже установленной Debian/Ubuntu"
        echo "  ./install.sh debian-services [--dry-run]      # только сервисы на Debian/Ubuntu"
        echo "  ./install.sh test"
        echo
        echo "Из Windows (PowerShell): .\\windows\\build-image.ps1 — сборка в WSL; .\\windows\\qemu-test.ps1 — тест в QEMU; см. docs/WINDOWS.md"
        echo
        echo "Быстрый старт (см. README.md):"
        echo "  ./install.sh detect && ./install.sh wizard && ./install.sh build"
        echo "  sudo ./install.sh write --image out/pc-router-...img.gz --device /dev/sdX"
        ;;
    *)
        echo "Неизвестная команда: $cmd (см. ./install.sh help)" >&2
        exit 2
        ;;
esac
