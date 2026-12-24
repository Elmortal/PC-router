#!/bin/sh
# PC-router: CGI статуса для панели http://<LAN_IP>/pc-router.html
#   без параметров  — текстовый статус (pc-router-status)
#   ?--json         — JSON (pc-router-status --json) для графической панели
# Доступен только из LAN (uhttpd слушает LAN-интерфейсы; WAN-зона firewall
# входящие на роутер не пропускает, кроме явно разрешённых сервисов).
CT='text/plain; charset=utf-8'
case "${QUERY_STRING:-}" in
    *json*) CT='application/json; charset=utf-8' ;;
esac
printf 'Content-Type: %s\r\nCache-Control: no-store\r\n\r\n' "$CT"
case "${QUERY_STRING:-}" in
    *json*) exec /usr/sbin/pc-router-status --json 2>&1 ;;
    *)      exec /usr/sbin/pc-router-status 2>&1 ;;
esac
