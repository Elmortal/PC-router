#!/bin/sh
# PC-router: одноразовый `tailscale up` после старта tailscaled.
# Вызывается из /etc/init.d/pc-router-tailscale (procd-инстанс без respawn).
# Аргумент $1 — каталог с бинарниками. Параметры берутся из /etc/pc-router/pc-router.env
# (TAILSCALE_HOSTNAME) и файлов /etc/tailscale/{authkey,advertise-routes}.
set -u

DIR="${1:-/usr/bin}"
TS="$DIR/tailscale"
SOCK=/var/run/tailscale/tailscaled.sock
AUTHKEY_FILE=/etc/tailscale/authkey
ROUTES_FILE=/etc/tailscale/advertise-routes
ENV_FILE=/etc/pc-router/pc-router.env

# Ждём сокет tailscaled (до ~60 с)
waited=0
while [ ! -S "$SOCK" ] && [ "$waited" -lt 60 ]; do
    sleep 2
    waited=$((waited + 2))
done
[ -S "$SOCK" ] || { logger -t pc-router-tailscale "tailscaled не поднял сокет $SOCK за 60 с"; exit 1; }

hostname="pc-router"
if [ -r "$ENV_FILE" ]; then
    v="$(sed -n "s/^TAILSCALE_HOSTNAME=//p" "$ENV_FILE" | head -n1 | tr -d "'\" \r")"
    [ -n "$v" ] && hostname="$v"
fi

routes=""
[ -f "$ROUTES_FILE" ] && routes="$(tr -d ' \r\n' < "$ROUTES_FILE" 2>/dev/null)"

set -- "$TS" up --hostname="$hostname" --accept-dns=false --accept-routes=false --ssh=false
[ -n "$routes" ] && set -- "$@" --advertise-routes="$routes"

authkey=""
[ -f "$AUTHKEY_FILE" ] && authkey="$(tr -d ' \r\n' < "$AUTHKEY_FILE" 2>/dev/null)"
if [ -n "$authkey" ]; then
    set -- "$@" --authkey="$authkey"
    logger -t pc-router-tailscale "tailscale up по authkey (hostname=$hostname, routes=${routes:-none})"
else
    logger -t pc-router-tailscale "tailscale up без authkey (hostname=$hostname, routes=${routes:-none}) — URL входа появится ниже в логе"
fi

# URL-подтверждение интерактивного входа tailscale печатает сам; не падаем при ошибке.
"$@" 2>&1 | while IFS= read -r line; do
    logger -t pc-router-tailscale "$line"
done
exit 0
