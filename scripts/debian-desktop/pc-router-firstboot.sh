#!/bin/bash
# PC-router (готовый Debian-образ): применение профиля при ПЕРВОЙ загрузке.
#
# Запускается systemd-юнитом pc-router-firstboot.service до SDDM. Пакеты уже
# стоят в образе (SKIP_APT=1), установщик только определяет железо этого ПК
# (интерфейсы, радио) и пишет конфиги служб. При неудаче маркер не ставится —
# скрипт повторится при следующей загрузке. Лог: /var/log/pc-router-firstboot.log
#
# Необязательная настройка ДО первой загрузки: файл /etc/pc-router/firstboot.env
# может содержать UPLINK_SSID=/UPLINK_PASSWORD= для WiFi-аплинка. Без них
# предполагается кабель; WiFi-аплинк потом подключается из KDE (трей сети).
set -u
MARKER=/etc/pc-router/.provisioned
LOG=/var/log/pc-router-firstboot.log
[ -e "$MARKER" ] && exit 0
mkdir -p /etc/pc-router
ENV_FILE=/etc/pc-router/firstboot.env
[ -f "$ENV_FILE" ] && . "$ENV_FILE"
export AP_SSID="${AP_SSID:-PC-Router}"
export AP_PASSWORD="${AP_PASSWORD:-pcrouter-default-pass}"
export UPLINK_SSID="${UPLINK_SSID:-}"
export UPLINK_PASSWORD="${UPLINK_PASSWORD:-}"
export SKIP_APT=1
export STORAGE_PATH="${STORAGE_PATH:-/mnt/storage}"

provision() {
    echo "=== pc-router-firstboot: начало ==="
    # WiFi-аплинк (если задан): поднять соединение ДО установщика, чтобы
    # определение uplink-интерфейса по default route было верным. Сам
    # установщик потом пересоздаст это подключение с правильным ifname.
    if [ -n "$UPLINK_SSID" ]; then
        systemctl start NetworkManager 2>/dev/null || true
        sleep 2
        nmcli connection delete pc-router-uplink >/dev/null 2>&1 || true
        if [ -n "$UPLINK_PASSWORD" ]; then
            nmcli connection add type wifi con-name pc-router-uplink ssid "$UPLINK_SSID" \
                wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$UPLINK_PASSWORD" || true
        else
            nmcli connection add type wifi con-name pc-router-uplink ssid "$UPLINK_SSID" || true
        fi
        nmcli connection modify pc-router-uplink connection.autoconnect yes 2>/dev/null || true
        nmcli connection up pc-router-uplink 2>/dev/null || true
        for _ in $(seq 1 24); do
            ip route 2>/dev/null | grep -q '^default' && break
            sleep 5
        done
    fi
    /opt/pc-router/scripts/debian-desktop/install-router-desktop.sh
}

provision >>"$LOG" 2>&1
rc=$?
if [ "$rc" -eq 0 ]; then
    touch "$MARKER"
    echo "pc-router-firstboot: профиль применён (лог: $LOG)" >>"$LOG"
else
    echo "pc-router-firstboot: ОШИБКА rc=$rc — повторится при следующей загрузке (лог: $LOG)" >>"$LOG"
fi
exit 0
