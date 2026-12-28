#!/bin/sh
# PC-router: запуск киоска панели на мониторе.
#
# Ждёт готовности локальной панели (порт 80), затем открывает Chromium
# во весь экран. Нужно потому, что автозапуск KDE-сессии может обогнать
# первую настройку (provisioner идёт в фоне): без ожидания киоск
# показывал бы «страница недоступна». LAN_IP читаем из живого env-файла
# роутера — смена адреса LAN в панели сразу применится при следующем входе.
set -u

LAN_IP="192.168.5.1"
ENV_FILE="${PCR_ENV_FILE:-/etc/pc-router/pc-router.env}"
if [ -f "$ENV_FILE" ]; then
    v="$(sed -n "s/^LAN_IP=['\"]\?\([^'\"]*\)['\"]\?$/\1/p" "$ENV_FILE" | head -n1)"
    [ -n "$v" ] && LAN_IP="$v"
fi

# Подождать панель на localhost (она слушает 0.0.0.0:80 после установки профиля).
for _ in $(seq 1 120); do
    if curl -fsS -o /dev/null "http://127.0.0.1/pc-router.html" 2>/dev/null; then
        break
    fi
    sleep 5
done

exec chromium --kiosk --noerrdialogs --disable-infobars "http://$LAN_IP/pc-router.html"
