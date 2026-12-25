#!/usr/bin/env python3
"""PC-router (Debian-профиль): локальный сервер панели управления.

Отдаёт ту же страницу (openwrt/files/www/pc-router.html) и тот же JSON
(/cgi-bin/pc-router-status.cgi?--json), что и OpenWrt-профиль, но собирает
статус командами хоста Debian (ip, iw, docker, wg, dnsmasq leases).

Запуск:  python3 pc-router-panel.py [--host 0.0.0.0] [--port 80]
         python3 pc-router-panel.py --selftest   # только JSON в stdout

Переменные окружения: STORAGE_MOUNT, AP_SSID, STA_IFACE, AP_IFACE,
PCR_WG_CONF_FILE, PC_ROUTER_PANEL_HTML.
"""
import argparse
import json
import os
import re
import socket
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

STORAGE = os.environ.get("STORAGE_MOUNT", "/mnt/storage").rstrip("/") or "/"
WG_CONF = os.environ.get("PCR_WG_CONF_FILE", "/etc/wireguard/wg0.conf")
VPN_CLIENT_CONF = os.environ.get("PCR_VPN_CLIENT_CONF", "/etc/wireguard/pcrvpn.conf")
HOSTAPD_CONF = os.environ.get("PCR_HOSTAPD_CONF", "/etc/hostapd/pc-router.conf")
DNSMASQ_CONF = os.environ.get("PCR_DNSMASQ_CONF", "/etc/dnsmasq.d/pc-router.conf")
PCR_ADMIN_KEY = os.environ.get("PCR_ADMIN_KEY", "")
API_ACTIONS = {"wifi_apply", "wifi_restart", "dhcp_rescan", "lan_rescan", "vpn_restart"}
def _detect_sta():
    names = [p.name for p in sorted(Path("/sys/class/net").glob("wl*"))]
    for pref in ("wlo", "wlp"):
        for n in names:
            if n.startswith(pref):
                return n
    for n in names:
        if not re.search(r"ap\d", n):  # пропускаем виртуальный AP вида wlanap0
            return n
    return "wlan0"


STA_IFACE = os.environ.get("STA_IFACE") or _detect_sta()
def _detect_ap():
    env = os.environ.get("AP_IFACE", "")
    if env and Path(f"/sys/class/net/{env}").exists():
        return env
    for p in sorted(Path("/sys/class/net").glob("wl*")):
        if re.search(r"ap\d", p.name):  # виртуальный AP, созданный lan-up скриптом
            return p.name
    return env or "wlanap0"


AP_IFACE = _detect_ap()


def run_cmd(args, timeout=5):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return r.stdout or ""
    except Exception:
        return ""


def panel_html_path():
    cands = [
        os.environ.get("PC_ROUTER_PANEL_HTML", ""),
        "/opt/pc-router/pc-router.html",
        str(Path(__file__).resolve().parents[2] / "openwrt/files/www/pc-router.html"),
    ]
    for c in cands:
        if c and Path(c).is_file():
            return Path(c)
    return None


def first_ipv4():
    out = run_cmd(["hostname", "-I"])
    for tok in out.split():
        if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", tok) and not tok.startswith("127."):
            return tok
    return ""


def wan_info():
    dev = ""
    m = re.search(r"^default\s+via\s+\S+\s+dev\s+(\S+)", run_cmd(["ip", "route"]), re.M)
    if m:
        dev = m.group(1)
    ip = ""
    rx = tx = 0
    if dev:
        m2 = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)/", run_cmd(["ip", "-4", "addr", "show", dev]))
        if m2:
            ip = m2.group(1)
        for name in ("rx_bytes", "tx_bytes"):
            try:
                v = int(Path(f"/sys/class/net/{dev}/statistics/{name}").read_text().strip())
            except Exception:
                v = 0
            if name == "rx_bytes":
                rx = v
            else:
                tx = v
    return {"device": dev, "ip": ip, "rx_bytes": rx, "tx_bytes": tx}


def ap_ssid():
    v = os.environ.get("AP_SSID", "")
    if v:
        return v
    conf = Path("/etc/hostapd/pc-router.conf")
    try:
        for line in conf.read_text(errors="ignore").splitlines():
            if line.startswith("ssid="):
                return line[5:].strip()
    except Exception:
        pass
    return ""


def wifi_info():
    signal = ""
    uplink_ssid = ""
    link = run_cmd(["iw", "dev", STA_IFACE, "link"])
    m = re.search(r"signal:\s*(-?\d+)\s*dBm", link)
    if m:
        signal = m.group(1)
    m2 = re.search(r"^SSID:\s*(.+)$", link, re.M)
    if m2:
        uplink_ssid = m2.group(1).strip()
    clients = 0
    dump = run_cmd(["iw", "dev", AP_IFACE, "station", "dump"])
    if dump:
        clients = len(re.findall(r"^Station\s+[0-9a-fA-F:]+", dump, re.M))
    ap_up = False
    try:
        ap_up = Path(f"/sys/class/net/{AP_IFACE}/operstate").read_text().strip() == "up"
    except Exception:
        ap_up = Path(f"/sys/class/net/{AP_IFACE}").exists()
    return {"ap_ssid": ap_ssid(), "uplink_ssid": uplink_ssid, "signal_dbm": signal,
            "clients": clients, "ap_iface": AP_IFACE, "ap_up": bool(ap_up), "sta_iface": STA_IFACE}


def dhcp_clients():
    out = []
    for cand in ("/var/lib/misc/dnsmasq.leases", "/var/lib/dnsmasq/dnsmasq.leases"):
        p = Path(cand)
        if not p.is_file():
            continue
        for line in p.read_text(errors="ignore").splitlines():
            parts = line.split()
            if len(parts) >= 4 and re.fullmatch(r"\d+\.\d+\.\d+\.\d+", parts[2]):
                # dnsmasq пишет "*" для клиентов без имени — показываем пусто, не звёздочку
                out.append({"mac": parts[1], "ip": parts[2], "hostname": "" if parts[3] == "*" else parts[3]})
        break
    return out


def port_open(port, host="127.0.0.1", timeout=0.4):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def docker_containers():
    out = run_cmd(["docker", "ps", "--format", "{{.Names}}"], timeout=8)
    names = [ln.strip() for ln in out.splitlines() if ln.strip()]
    # docker ps может быть недоступен/пуст из контекста панели — дополняем пробой портов:
    # плитка «работает» важнее точного источника списка.
    if "homeassistant" not in names and port_open(8123):
        names.append("homeassistant")
    if "filebrowser" not in names and port_open(8082):
        names.append("filebrowser")
    return names


FRP_CONF = os.environ.get("PCR_FRP_CONF_FILE", "/etc/frp/frpc.toml")


def relay_info():
    """frp-релей Debian-профиля: конфиг пишет установщик в /etc/frp/frpc.toml
    (порядок прокси: сначала HA, затем панель — как в установщике)."""
    info = {"enabled": False, "server": "", "ha_remote_port": "", "panel_remote_port": ""}
    try:
        text = Path(FRP_CONF).read_text(errors="ignore")
    except Exception:
        return info
    info["enabled"] = True
    m = re.search(r'^\s*serverAddr\s*=\s*"([^"]+)"', text, re.M)
    if m:
        info["server"] = m.group(1)
    ports = re.findall(r"remotePort\s*=\s*(\d+)", text)
    if ports:
        info["ha_remote_port"] = ports[0]
    if len(ports) > 1:
        info["panel_remote_port"] = ports[1]
    return info


def vpn_info():
    conf = Path(WG_CONF)
    info = {"enabled": False, "initialized": False, "peers": 0, "port": "51820"}
    try:
        text = conf.read_text(errors="ignore")
    except Exception:
        return info
    info["enabled"] = True
    info["initialized"] = "PrivateKey" in text
    info["peers"] = len(re.findall(r"^\[Peer\]", text, re.M))
    m = re.search(r"ListenPort\s*=\s*(\d+)", text)
    if m:
        info["port"] = m.group(1)
    return info


def _unescape_mount(s):
    # /proc/mounts экранирует пробел/таб/перевод строки как \040 \011 \012, обратный слэш — как \\.
    return s.replace("\\040", " ").replace("\\011", "\t").replace("\\012", "\n").replace("\\\\", "\\")


def storage_info():
    mounted = False
    try:
        for line in Path("/proc/mounts").read_text(errors="ignore").splitlines():
            parts = line.split()
            if len(parts) >= 2 and _unescape_mount(parts[1]) == STORAGE:
                mounted = True
                break
    except Exception:
        pass
    usage = ""
    out = run_cmd(["df", "-h", STORAGE])
    for line in out.splitlines()[1:2]:
        f = line.split()
        if len(f) >= 5:
            usage = f"{f[2]}/{f[1]} used={f[4]}"
    return mounted, usage


def storage_entries(limit=24):
    """Верхний уровень хранилища для карточки «Хранилище» на панели."""
    out = []
    try:
        names = os.listdir(STORAGE)
    except Exception:
        return out

    def _isdir(n):
        try:
            return (Path(STORAGE) / n).is_dir()
        except Exception:
            return False

    visible = [n for n in names if not n.startswith(".")]
    visible.sort(key=lambda n: (0 if _isdir(n) else 1, n.lower()))
    for n in visible[:limit]:
        pth = Path(STORAGE) / n
        try:
            if pth.is_dir():
                out.append({"name": n, "dir": True, "size_bytes": 0})
            else:
                out.append({"name": n, "dir": False, "size_bytes": int(pth.stat().st_size)})
        except Exception:
            continue
    return out


def vpn_client_info():
    """VPN-клиент «для всей сети» (Debian-профиль): конфиг pcrvpn + поднят ли туннель."""
    enabled = Path(VPN_CLIENT_CONF).is_file()
    up = False
    if enabled:
        try:
            up = Path("/sys/class/net/pcrvpn/operstate").read_text().strip() == "up"
        except Exception:
            up = False
    return {"enabled": bool(enabled), "up": bool(up), "iface": "pcrvpn"}


def tailscale_running():
    """True только при реально поднятом туннеле (BackendState=Running).

    Просто установленный/запущенный tailscaled без входа в аккаунт (NeedsLogin)
    плиткой не показываем — домашний доступ через него ещё недоступен; для
    этого нужен `tailscale up` (установщик печатает ссылку при установке).
    """
    out = run_cmd(["tailscale", "status", "--json"], timeout=3)
    if not out:
        return False
    try:
        return json.loads(out).get("BackendState") == "Running"
    except Exception:
        return False


def _read_kv_file(path):
    """Ключ=значение из hostapd/dnsmasq-конфигов (без разбора секций)."""
    out = {}
    try:
        for line in Path(path).read_text(errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            out[k.strip()] = v.strip()
    except Exception:
        pass
    return out


def _iface_mtu(iface):
    if not iface:
        return None
    import re as _re
    m = _re.search(r"mtu\s+(\d+)", run_cmd(["ip", "-o", "link", "show", iface], timeout=3))
    return int(m.group(1)) if m else None


def network_info():
    """Подробная сеть: IP LAN, интерфейс точки доступа, MAC, MTU."""
    iface = AP_IFACE or ""
    mac = ""
    if iface:
        try:
            mac = Path(f"/sys/class/net/{iface}/address").read_text().strip()
        except Exception:
            mac = ""
    return {"lan_ip": os.environ.get("LAN_IP", "").strip() or first_ipv4() or "", "lan_iface": iface, "lan_mac": mac, "mtu": _iface_mtu(iface)}


def wifi_settings():
    """Настройки WiFi-точки из hostapd-конфига (пароль не отдаём — только факт его наличия)."""
    cfg = _read_kv_file(HOSTAPD_CONF)
    country = cfg.get("country_code", "")
    return {
        "ap_ssid": cfg.get("ssid", ""),
        "ap_password_set": bool(cfg.get("wpa_passphrase")),
        "ap_channel": cfg.get("channel", ""),
        "ap_hw_mode": cfg.get("hw_mode", ""),
        "ap_country": country if country else None,
        "exists": Path(HOSTAPD_CONF).is_file(),
    }


def dhcp_settings():
    """DHCP/DNS точки из конфига dnsmasq: пул адресов, время аренды, апстрим-DNS."""
    rng = None
    upstream = ""
    if Path(DNSMASQ_CONF).is_file():
        for line in Path(DNSMASQ_CONF).read_text(errors="replace").splitlines():
            line = line.strip()
            if line.startswith("dhcp-range="):
                parts = [x.strip() for x in line[len("dhcp-range="):].split(",")]
                rng = {"start": parts[0] if parts else "",
                       "end": parts[1] if len(parts) > 1 else "",
                       "netmask": parts[2] if len(parts) > 2 else "",
                       "lease": parts[3] if len(parts) > 3 else ""}
            elif line.startswith("server="):
                upstream = line.split("=", 1)[1].strip()
    return {"range": rng, "upstream_dns": upstream, "exists": Path(DNSMASQ_CONF).is_file()}


def build_status():
    # LAN_IP из окружения (пишет установщик) точнее hostname -I, где первым
    # может оказаться tailscale 100.x или docker-bridge адрес.
    lan_ip = os.environ.get("LAN_IP", "").strip() or first_ipv4()
    uptime = 0
    try:
        uptime = int(float(Path("/proc/uptime").read_text().split()[0]))
    except Exception:
        pass
    mounted, usage = storage_info()
    containers = docker_containers()
    wan = wan_info()
    traffic_totals = None
    if wan.get("device"):
        traffic_totals = {"rx_bytes": wan["rx_bytes"], "tx_bytes": wan["tx_bytes"]}
    return {
        "mode": "debian",
        "lan_ip": lan_ip,
        "hostname": socket.gethostname(),
        "storage": STORAGE,
        "storage_mounted": mounted,
        "uptime_seconds": uptime,
        "storage_usage": usage,
        "storage_entries": storage_entries(),
        "urls": {"home_assistant": f"http://{lan_ip}:8123", "filebrowser": f"http://{lan_ip}:8082"},
        "wan": wan,
        "wifi": wifi_info(),
        "clients": dhcp_clients(),
        "network": network_info(),
        "wifi_settings": wifi_settings(),
        "dhcp_settings": dhcp_settings(),
        "services": {
            "docker_containers": containers,
            "vpn": vpn_info(),
            "ddns": {"enabled": False, "domain": ""},
            "guest": {"enabled": False, "ssid": ""},
            "torrent": "transmission" in containers,
            "dlna": False,
            "traffic_stats": traffic_totals is not None and bool(traffic_totals["rx_bytes"] or traffic_totals["tx_bytes"]),
            "traffic_totals": traffic_totals,
            "upnp": False,
            "relay": relay_info(),
            "cloudflare_tunnel": Path(os.environ.get("PCR_CF_TOKEN_FILE", "/etc/cloudflared/token")).is_file()
            or Path(os.environ.get("PCR_CF_CONFIG_FILE", "/etc/cloudflared/config.yml")).is_file(),
            "tailscale": tailscale_running(),
            "vpn_client": vpn_client_info(),
        },
        "build": {"openwrt": "debian", "git_commit": "", "date": "", "tag": "debian-desktop"},
    }


def status_text(s):
    lines = [
        "PC-router (Debian-профиль) — статус",
        f"LAN IP: {s['lan_ip']}  Хост: {s['hostname']}",
        f"WAN: {s['wan']['device']} {s['wan']['ip']}  rx={s['wan']['rx_bytes']} tx={s['wan']['tx_bytes']}",
        f"Трафик с загрузки системы: ↓{s['wan']['rx_bytes']} Б ↑{s['wan']['tx_bytes']} Б",
        f"WiFi AP: {s['wifi']['ap_ssid'] or '—'}  клиентов: {s['wifi']['clients']}",
        f"DHCP-устройств: {len(s['clients'])}",
        f"LAN: {s['network']['lan_iface'] or '—'} IP={s['network']['lan_ip'] or '—'} MAC={s['network']['lan_mac'] or '—'} MTU={s['network']['mtu']}",
        f"WiFi-точка: канал={s['wifi_settings']['ap_channel'] or '—'} режим={s['wifi_settings']['ap_hw_mode'] or '—'} страна={s['wifi_settings']['ap_country'] or '—'} пароль={'да' if s['wifi_settings']['ap_password_set'] else 'нет'}",
        f"DHCP-пул: {s['dhcp_settings']['range'] or '—'} DNS={s['dhcp_settings']['upstream_dns'] or '—'}",
        f"Docker: {', '.join(s['services']['docker_containers']) or '—'}",
        f"VPN: enabled={s['services']['vpn']['enabled']} peers={s['services']['vpn']['peers']}",
        f"Хранилище {s['storage']}: mounted={s['storage_mounted']} {s['storage_usage']}",
    ]
    return "\n".join(lines) + "\n"


class Handler(BaseHTTPRequestHandler):
    def _run_service(self, action):
        """Применить действие панели фиксированным списком команд (без shell из запроса)."""
        import subprocess as _sp
        jobs = {
            "wifi_apply": [["systemctl", "restart", "hostapd.service"]],
            "wifi_restart": [["systemctl", "restart", "hostapd.service"]],
            "dhcp_rescan": [["systemctl", "restart", "dnsmasq.service"]],
            "lan_rescan": [["systemctl", "restart", "pc-router-lan.service"],
                           ["systemctl", "restart", "pc-router-firewall.service"]],
            "vpn_restart": [["systemctl", "restart", "pc-router-vpnclient.service"]],
        }
        out = ""
        ok = True
        for cmd in jobs.get(action, []):
            try:
                r = _sp.run(cmd, capture_output=True, text=True, timeout=60)
                out += (r.stdout or "") + (r.stderr or "")
                if r.returncode != 0:
                    ok = False
            except Exception as e:
                out += str(e)
                ok = False
        return ok, out[-800:]

    def _check_admin(self):
        """POST /api/* — только с ключом администратора (PCR_ADMIN_KEY, env юнита).

        Ключ генерирует установщик в /etc/pc-router/pc-router.env (0600) и передаёт
        панели через Environment юнита; фронт получает его из meta-тега, который
        панель подмешивает в отдаваемый HTML. Без ключа панель остаётся read-only.
        """
        if not PCR_ADMIN_KEY:
            return False
        import hmac as _hmac
        return _hmac.compare_digest(self.headers.get("X-PCR-Admin", ""), PCR_ADMIN_KEY)

    def _api_action(self, body):
        if not self._check_admin():
            self._send('{"ok":false,"error":"нужен ключ администратора панели (см. /etc/pc-router/pc-router.env)"}\n',
                       "application/json; charset=utf-8", 401)
            return
        action = body.get("action", "")
        if action not in API_ACTIONS:
            self._send('{"ok":false,"error":"неизвестное действие"}\n',
                       "application/json; charset=utf-8", 400)
            return
        ok, out = self._run_service(action)
        self._send(json.dumps({"ok": ok, "action": action, "output": out[-300:]}, ensure_ascii=False) + "\n",
                   "application/json; charset=utf-8")

    def do_POST(self):
        path = self.path.partition("?")[0]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            body = {}
        if path in ("/api/wifi", "/api/network"):
            self._api_action(body)
            return
        self._send("Not Found\n", "text/plain; charset=utf-8", 404)

    def log_message(self, fmt, *args):  # тише в журнал
        sys.stderr.write("[panel] %s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, body, ctype, code=200):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path == "/cgi-bin/pc-router-status.cgi":
            s = build_status()
            if "json" in query:
                self._send(json.dumps(s, ensure_ascii=False), "application/json; charset=utf-8")
            else:
                self._send(status_text(s), "text/plain; charset=utf-8")
            return
        if path in ("/", "/pc-router.html"):
            p = panel_html_path()
            if p is None:
                self._send("Панель не найдена (pc-router.html). Установите Debian-профиль: scripts/debian-desktop/install-router-desktop.sh\n", "text/plain; charset=utf-8", 404)
                return
            data = p.read_bytes()
            if PCR_ADMIN_KEY:
                meta = ('<meta name="pcr-admin" content="' + PCR_ADMIN_KEY + '">').encode()
                data = data.replace(b"</head>", meta + b"</head>", 1)
            self._send(data, "text/html; charset=utf-8")
            return
        self._send("Not Found\n", "text/plain; charset=utf-8", 404)


def main(argv=None):
    ap = argparse.ArgumentParser(description="PC-router: панель для Debian-профиля")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=80)
    ap.add_argument("--selftest", action="store_true", help="вывести JSON-статус и выйти")
    args = ap.parse_args(argv)
    if args.selftest:
        print(json.dumps(build_status(), ensure_ascii=False))
        return 0
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"PC-router panel (Debian) на http://{args.host}:{args.port}/pc-router.html", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
