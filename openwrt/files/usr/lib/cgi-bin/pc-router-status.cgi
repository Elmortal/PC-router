#!/bin/sh
# PC-router: CGI статуса для панели http://<LAN_IP>/pc-router.html
# Доступен только из LAN (uhttpd слушает LAN-интерфейсы; WAN-зона firewall
# входящие на роутер не пропускает, кроме явно разрешённых сервисов).
printf 'Content-Type: text/plain; charset=utf-8\r\nCache-Control: no-store\r\n\r\n'
exec /usr/sbin/pc-router-status 2>&1
