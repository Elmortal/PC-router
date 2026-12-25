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
import base64
import io
import shutil
import tarfile
import threading
import time
import urllib.request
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
PCR_ENV_FILE = os.environ.get("PCR_ENV_FILE", "/etc/pc-router/pc-router.env")
NFT_FILE = os.environ.get("PCR_NFT_FILE", "/etc/nftables.d/pc-router.nft")
LAN_UP_SCRIPT = os.environ.get("PCR_LAN_UP", "/usr/local/sbin/pc-router-lan-up.sh")
ZAPRET_ARGS_FILE = os.environ.get("PCR_ZAPRET_ARGS", "/etc/zapret/nfqws.args")
ZAPRET_BIN = os.environ.get("PCR_ZAPRET_BIN", "/opt/zapret/nfqws")
PANEL_DEST_DIR = os.environ.get("PCR_PANEL_DEST_DIR", str(Path(__file__).resolve().parent))
VPN_BIN_DEST = os.environ.get("PCR_VPN_BIN_DEST", "/usr/local/sbin/pc-router-vpn")
COMMON_DEST = os.environ.get("PCR_COMMON_DEST", "/usr/libexec/pc-router/common.sh")
VPN_APP_DIR = os.environ.get("PCR_VPN_APP_DIR", "/opt/vpn-provider")
VPNAPP_UNIT = os.environ.get("PCR_VPNAPP_UNIT", "/etc/systemd/system/pc-router-vpnapp.service")
UPLINK_NM_FILE = os.environ.get("PCR_UPLINK_NM_FILE",
                                "/etc/NetworkManager/system-connections/pc-router-uplink")
ROUTES_FILE = os.environ.get("PCR_ROUTES_FILE", "/etc/pc-router/static-routes.txt")
ROUTES_SCRIPT = os.environ.get("PCR_ROUTES_SCRIPT", "/usr/local/sbin/pc-router-routes.sh")
ROUTES_UNIT = os.environ.get("PCR_ROUTES_UNIT", "/etc/systemd/system/pc-router-routes.service")
CONTAINER_ALLOWLIST = {"homeassistant", "home-assistant", "filebrowser", "mosquitto",
                       "zigbee2mqtt", "transmission"}
try:
    UPDATE_RESTART_DELAY = float(os.environ.get("PCR_UPDATE_DELAY", "1.5"))
except Exception:
    UPDATE_RESTART_DELAY = 1.5
API_ACTIONS = {"wifi_apply", "wifi_restart", "dhcp_rescan", "lan_rescan", "vpn_restart",
               "wol", "container_restart", "reboot", "poweroff"}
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


def _read_text(path):
    try:
        return Path(path).read_text(errors="replace")
    except Exception:
        return ""


def _atomic_write(path, text, mode=0o644):
    """Записать файл целиком через temp+rename (конфиги не остаются полупустыми)."""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp-pcr")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    try:
        os.chmod(tmp, mode)
    except Exception:
        pass
    os.replace(tmp, path)


def _atomic_write_bytes(path, data, mode=0o644):
    """Как _atomic_write, но для бинарных данных (бинарники VPN-клиентов)."""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp-pcr")
    with open(tmp, "wb") as f:
        f.write(data)
    try:
        os.chmod(tmp, mode)
    except Exception:
        pass
    os.replace(tmp, path)


def _env_value(raw):
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
        raw = raw[1:-1]
    return raw.replace("'\\''", "'")


def read_env_file():
    """Слепок конфига установщика (/etc/pc-router/pc-router.env), KEY='value'."""
    out = {}
    for line in _read_text(PCR_ENV_FILE).splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        out[k.strip()] = _env_value(v)
    return out


def set_env_value(key, value):
    """Обновить одну строку KEY='value' в env-файле (создать при отсутствии)."""
    path = Path(PCR_ENV_FILE)
    esc = str(value).replace("'", "'\\''")
    new_line = "%s='%s'" % (key, esc)
    lines = _read_text(path).splitlines()
    for i, line in enumerate(lines):
        if line.strip().startswith(key + "="):
            lines[i] = new_line
            break
    else:
        lines.append(new_line)
    _atomic_write(path, "\n".join(lines) + "\n", 0o600)


def _lan_ip():
    """IP LAN: сначала env-файл (его правит панель), затем юнит, затем hostname -I."""
    return (read_env_file().get("LAN_IP", "").strip()
            or os.environ.get("LAN_IP", "").strip()
            or first_ipv4() or "")


def _exec(cmds, timeout=60):
    """Выполнить список фиксированных команд; вернуть (все_успешны, вывод)."""
    ok = True
    out = ""
    for cmd in cmds:
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            out += (r.stdout or "") + (r.stderr or "")
            if r.returncode != 0:
                ok = False
        except Exception as e:
            out += str(e)
            ok = False
    return ok, out[-800:]


def _kv_bool(cfg, key, default=False):
    v = cfg.get(key)
    if v is None:
        return default
    return v.strip() in ("1", "true", "yes", "on")


def _kv_int(cfg, key):
    try:
        return int(cfg.get(key, ""))
    except Exception:
        return None


def _uplink_ssid():
    """SSID аплинка: из NM-подключения pc-router-uplink, иначе из активного iw link."""
    s = run_cmd(["nmcli", "-t", "-g", "802-11-wireless.ssid", "connection", "show", "pc-router-uplink"], timeout=4).strip().splitlines()
    if s and s[0].strip():
        return s[0].strip()
    try:
        return wifi_info().get("uplink_ssid") or ""
    except Exception:
        return ""


def _uplink_password_set():
    v = run_cmd(["nmcli", "-t", "-g", "802-11-wireless-security.psk", "connection", "show", "pc-router-uplink"], timeout=4).strip()
    return bool(v) and set(v) != {"*"}


def _killswitch_state(nft_text):
    """True — клиентский форвард только в туннель; False — есть прямой accept; None — VPN-клиента нет."""
    if '"pcrvpn"' not in nft_text:
        return None
    if re.search(r'oifname\s+"[^"]+"\s+drop', nft_text):
        return True
    return False


def effective_settings():
    """Все текущие настройки из реальных конфигов (секретов нет — только *_set флаги)."""
    env = read_env_file()
    ws = wifi_settings()
    ds = dhcp_settings()
    ni = network_info()
    hc = _read_kv_file(HOSTAPD_CONF)
    nft_text = _read_text(NFT_FILE)
    tz = run_cmd(["timedatectl", "show", "-p", "Timezone", "--value"], timeout=3).strip().splitlines()
    return {
        "lan_ip": _lan_ip(),
        "lan_mac": ni["lan_mac"], "lan_iface": ni["lan_iface"], "mtu": ni["mtu"],
        "ap_ssid": ws["ap_ssid"] or env.get("AP_SSID", ""),
        "ap_password_set": ws["ap_password_set"],
        "ap_channel": ws["ap_channel"], "ap_hw_mode": ws["ap_hw_mode"],
        "ap_country": ws["ap_country"] or env.get("WIFI_COUNTRY") or None,
        "ap_hidden": _kv_bool(hc, "ignore_broadcast_ssid"),
        "ap_max_sta": _kv_int(hc, "max_num_sta"),
        "ap_wmm": _kv_bool(hc, "wmm_enabled", True),
        "dhcp_range": ds["range"], "upstream_dns": ds["upstream_dns"],
        "dns_servers": parse_dns_servers(_read_text(DNSMASQ_CONF)),
        "dhcp_hosts": parse_dhcp_hosts(_read_text(DNSMASQ_CONF)),
        "static_routes": parse_static_routes(_read_text(ROUTES_FILE)),
        "port_forwards": parse_port_forwards(nft_text),
        "blocked_macs": parse_blocked_macs(nft_text),
        "uplink_ssid": _uplink_ssid(),
        "uplink_password_set": _uplink_password_set(),
        "zapret_installed": Path(ZAPRET_BIN).is_file(),
        "zapret_args": _read_text(ZAPRET_ARGS_FILE),
        "zapret_queue": "queue to 200" in nft_text,
        "vpn_client": vpn_client_info(),
        "vpn_killswitch": _killswitch_state(nft_text),
        "tailscale_enabled": env.get("ENABLE_TAILSCALE", "1") == "1",
        "timezone": (tz[0].strip() if tz and tz[0].strip() else env.get("TIME_ZONE", "")),
        "hostname": socket.gethostname(),
        "storage_mount": env.get("STORAGE_MOUNT", ""),
    }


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
    return {"lan_ip": _lan_ip(), "lan_iface": iface, "lan_mac": mac, "mtu": _iface_mtu(iface)}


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
    lan_ip = _lan_ip()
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
        "panel_api": True,
        "version": panel_version(),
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


# ── Настройки из панели (POST /api/settings) ─────────────────────────────────
# Всё, что раньше требовало огромной команды установщика, правится здесь:
# значения применяются в ТЕ ЖЕ файлы, которые пишет установщик
# (hostapd/dnsmasq/env-слепок/nft/zapret-args/pcrvpn.conf), секреты наружу
# не отдаются. Валидация — полная и ДО любых записей: битый запрос ничего не меняет.

_IPV4_RE = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$")
_LEASE_RE = re.compile(r"^(\d+[smhdw]|\d+|infinite)$")
_MAC_RE = re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")
_COUNTRY_RE = re.compile(r"^[A-Z]{2}$")
_TZ_RE = re.compile(r"^[A-Za-z0-9_+\-]+(/[A-Za-z0-9_+\-]+){0,2}$")
_HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
_CHANNELS_5G = {36, 40, 44, 48, 52, 56, 60, 64, 100, 104, 108, 112, 116, 120, 124,
                128, 132, 136, 140, 144, 149, 153, 157, 161, 165, 169, 173, 177,
                181, 185, 189, 193, 197, 201, 205, 209}
_VPN_REQUIRED = [r"^\[Interface\]", r"^PrivateKey", r"^\[Peer\]", r"^PublicKey",
                 r"^Endpoint", r"^AllowedIPs", r"^Address"]


def _valid_ipv4(s):
    m = _IPV4_RE.match(s or "")
    return bool(m) and all(int(x) <= 255 for x in m.groups())


def _ip_int(s):
    a = [int(x) for x in s.split(".")]
    return (a[0] << 24) | (a[1] << 16) | (a[2] << 8) | a[3]


def _printable(v, lo, hi):
    return isinstance(v, str) and lo <= len(v) <= hi and all(32 <= ord(c) <= 126 for c in v)


def _set_kv_lines(text, updates):
    """key=value в конфиге: заменить существующие, удалить None, добавить новые в конец."""
    seen = set()
    out = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            if k in updates:
                seen.add(k)
                if updates[k] is not None:
                    out.append("%s=%s" % (k, updates[k]))
                continue
        out.append(line)
    for k, v in updates.items():
        if k not in seen and v is not None:
            out.append("%s=%s" % (k, v))
    return "\n".join(out) + "\n"


def sanitize_vpn_conf(text):
    """Убрать Pre/PostUp/PostDown/Table из WireGuard-конфига (как установщик)."""
    drop = ("PreUp", "PostUp", "PreDown", "PostDown", "Table")
    kept = []
    for line in str(text).splitlines():
        s = line.strip()
        if any(s.startswith(k + "=") or s.startswith(k + " =") for k in drop):
            continue
        kept.append(line.rstrip())
    return "\n".join(kept).strip() + "\n"


def _nft_client_set(text):
    m = re.search(r"iifname\s*\{([^}]*)\}", text)
    return m.group(1).strip() if m else None


def _nft_uplink_if(text):
    m = re.search(r'oifname\s+"([^"]+)"\s+masquerade', text)
    return m.group(1) if m else None


def set_zapret_queue(text, on):
    """Включить/выключить queue-правила zapret в forward-цепочке nft-конфига."""
    lines = [l for l in text.splitlines() if "queue to 200" not in l]
    if not on:
        return "\n".join(lines) + "\n"
    s = _nft_client_set(text)
    up = _nft_uplink_if(text)
    if not s or not up:
        return text
    q = ['        iifname { %s } oifname "%s" tcp dport { 80, 443, 8080, 8443 } queue to 200' % (s, up),
         '        iifname { %s } oifname "%s" udp dport { 443, 50000, 50001 } queue to 200' % (s, up)]
    out = []
    in_fwd = False
    inserted = False
    for line in lines:
        out.append(line)
        if "chain forward" in line:
            in_fwd = True
        elif in_fwd and not inserted and "ct state established,related accept" in line:
            out.extend(q)
            inserted = True
            in_fwd = False
    return "\n".join(out) + "\n"


def set_killswitch(text, on):
    """Kill-switch: клиентский трафик только в туннель pcrvpn (on) или прямой выход разрешён."""
    lines = text.splitlines()
    idx = next((i for i, l in enumerate(lines) if '"pcrvpn"' in l and "accept" in l), None)
    if idx is None:
        return text
    s = _nft_client_set(text)
    up = _nft_uplink_if(text)
    if not s or not up:
        return text
    nxt = idx + 1
    if nxt >= len(lines):
        return text
    following = lines[nxt]
    if '"pcrvpn"' in following:
        return text
    if on and re.search(r'iifname\s*\{[^}]*\}\s+accept\s*$', following.strip()):
        lines[nxt] = '        iifname { %s } oifname "%s" drop' % (s, up)
    elif not on and re.search(r'oifname\s+"[^"]+"\s+drop\s*$', following.strip()):
        lines[nxt] = '        iifname { %s } accept' % s
    return "\n".join(lines) + "\n"


def validate_settings(st):
    """Полная валидация запроса настроек ДО любых записей. {поле: ошибка}."""
    errs = {}
    def bad(k, msg):
        errs[k] = msg
    cur_hw = _read_kv_file(HOSTAPD_CONF).get("hw_mode", "g")
    lan_now = st.get("lan_ip") if _valid_ipv4(st.get("lan_ip", "")) else _lan_ip()

    for f in ("ap_hidden", "ap_open", "ap_wmm", "zapret_queue", "killswitch",
              "vpn_enabled", "tailscale_enabled"):
        if f in st and not isinstance(st[f], bool):
            bad(f, "должно быть true/false")
    if "ap_ssid" in st:
        v = st["ap_ssid"]
        if not isinstance(v, str) or not v.strip() or len(v.encode("utf-8")) > 32 or any(ord(c) < 32 for c in v):
            bad("ap_ssid", "SSID: от 1 до 32 байт, без управляющих символов")
    if st.get("ap_password") and not _printable(st["ap_password"], 8, 63):
        bad("ap_password", "Пароль WiFi: 8–63 печатных символа ASCII (пусто — не менять)")
    if "uplink_ssid" in st:
        v = st["uplink_ssid"]
        if not isinstance(v, str) or not v.strip() or len(v.encode("utf-8")) > 32 or any(ord(c) < 32 for c in v):
            bad("uplink_ssid", "SSID аплинка: от 1 до 32 байт")
    if st.get("uplink_password") and not _printable(st["uplink_password"], 8, 63):
        bad("uplink_password", "Пароль аплинка: 8–63 печатных символа ASCII (пусто — не менять)")

    ch = st.get("ap_channel")
    ch_i = None
    if ch is not None:
        try:
            ch_i = int(ch)
        except Exception:
            bad("ap_channel", "канал должен быть числом")
    hw = st.get("ap_hw_mode", cur_hw)
    if "ap_hw_mode" in st and st["ap_hw_mode"] not in ("g", "a"):
        bad("ap_hw_mode", "режим: g (2,4 ГГц) или a (5 ГГц)")
    if ch_i is not None:
        if not (1 <= ch_i <= 14 or ch_i in _CHANNELS_5G):
            bad("ap_channel", "несуществующий канал WiFi")
        elif hw == "g" and ch_i > 14:
            bad("ap_channel", "канал 5 ГГц при режиме g (2,4 ГГц)")
        elif hw == "a" and ch_i < 36:
            bad("ap_channel", "канал 2,4 ГГц при режиме a (5 ГГц)")
    if "ap_country" in st and not _COUNTRY_RE.match(str(st["ap_country"])):
        bad("ap_country", "страна: две заглавные буквы, напр. RU или NL")
    if "ap_max_sta" in st:
        try:
            ms = int(st["ap_max_sta"])
            if not (0 <= ms <= 2007):
                bad("ap_max_sta", "0 (без ограничения) или 1–2007")
        except Exception:
            bad("ap_max_sta", "должно быть числом")

    for f in ("pool_start", "pool_end"):
        if f in st and not _valid_ipv4(st[f]):
            bad(f, "невалидный IPv4-адрес")
    if _valid_ipv4(st.get("pool_start", "")) and _valid_ipv4(st.get("pool_end", "")):
        a, b = _ip_int(st["pool_start"]), _ip_int(st["pool_end"])
        if a > b:
            bad("pool_end", "конец пула меньше начала")
        if lan_now and _valid_ipv4(lan_now):
            pref = lan_now.rsplit(".", 1)[0]
            if not (st["pool_start"].startswith(pref + ".") and st["pool_end"].startswith(pref + ".")):
                bad("pool_start", "пул должен быть в подсети LAN (%s.0/24)" % pref)
    if "lease" in st and not _LEASE_RE.match(str(st["lease"])):
        bad("lease", "время аренды вида 12h, 7d, 30m или infinite")
    if st.get("upstream_dns") and not _valid_ipv4(st["upstream_dns"]):
        bad("upstream_dns", "невалидный IPv4 DNS-сервера")
    if "lan_ip" in st and not _valid_ipv4(st["lan_ip"]):
        bad("lan_ip", "невалидный IPv4-адрес роутера")

    if st.get("zapret_args"):
        v = st["zapret_args"]
        if not isinstance(v, str) or "\x00" in v or len(v) > 8192:
            bad("zapret_args", "стратегия: текст до 8192 символов без NUL")
    if st.get("zapret_queue") and not Path(ZAPRET_BIN).is_file():
        bad("zapret_queue", "zapret не установлен (переустановите профиль с ENABLE_ZAPRET=1)")
    if st.get("vpn_conf"):
        body = str(st["vpn_conf"])
        missing = [p for p in _VPN_REQUIRED if not re.search(p, body, re.M)]
        if missing:
            bad("vpn_conf", "не WireGuard-конфиг: не хватает строк %s" % ", ".join(missing))
    if st.get("killswitch") and '"pcrvpn"' not in _read_text(NFT_FILE):
        bad("killswitch", "VPN-клиент не установлен (нет туннеля pcrvpn в файрволе)")
    if "timezone" in st:
        v = str(st["timezone"])
        if not _TZ_RE.match(v) or ".." in v:
            bad("timezone", "часовый пояс вида Europe/Moscow")
    if "hostname" in st and not _HOST_RE.match(str(st["hostname"])):
        bad("hostname", "имя хоста: буквы/цифры/дефис, до 63 символов")
    if "dns_servers" in st:
        v = st["dns_servers"]
        if not isinstance(v, list) or len(v) > 8 or any(not _valid_ipv4(x) for x in v):
            bad("dns_servers", "DNS-серверы: список до 8 валидных IPv4-адресов")
    if "dhcp_hosts" in st:
        v = st["dhcp_hosts"]
        if not isinstance(v, list) or len(v) > 128:
            bad("dhcp_hosts", "резервации: список до 128 записей")
        else:
            seen_m, seen_i = set(), set()
            for h in v:
                if not isinstance(h, dict):
                    bad("dhcp_hosts", "каждая резервация — объект {mac, ip, name}"); break
                mac = str(h.get("mac") or "").lower(); ip = str(h.get("ip") or ""); nm = str(h.get("name") or "")
                if not _MAC_RE.match(mac):
                    bad("dhcp_hosts", "невалидный MAC: %s" % mac); break
                if not _valid_ipv4(ip):
                    bad("dhcp_hosts", "невалидный IP: %s" % ip); break
                if nm and not _HOST_RE.match(nm):
                    bad("dhcp_hosts", "невалидное имя: %s" % nm); break
                if mac in seen_m or ip in seen_i:
                    bad("dhcp_hosts", "дублирующиеся MAC/IP в резервациях"); break
                if lan_now and _valid_ipv4(lan_now) and not ip.startswith(lan_now.rsplit(".", 1)[0] + "."):
                    bad("dhcp_hosts", "IP резервации вне подсети LAN"); break
                seen_m.add(mac); seen_i.add(ip)
    if "static_routes" in st:
        v = st["static_routes"]
        if not isinstance(v, list) or len(v) > 64:
            bad("static_routes", "маршруты: список до 64 записей")
        else:
            seen = set()
            for r in v:
                if not isinstance(r, dict):
                    bad("static_routes", "каждый маршрут — объект {network, prefix, gateway, device}"); break
                net = str(r.get("network") or ""); gw = str(r.get("gateway") or ""); dev = str(r.get("device") or "")
                try:
                    pref = int(r.get("prefix"))
                except Exception:
                    pref = -1
                if not _valid_ipv4(net) or not _valid_ipv4(gw):
                    bad("static_routes", "невалидные сеть/шлюз маршрута"); break
                if not (0 <= pref <= 32):
                    bad("static_routes", "префикс маршрута: 0-32"); break
                if dev and not re.match(r"^[A-Za-z0-9_.\-]{1,15}$", dev):
                    bad("static_routes", "невалидное имя интерфейса: %s" % dev); break
                if (net, pref) in seen:
                    bad("static_routes", "дублирующийся маршрут %s/%d" % (net, pref)); break
                seen.add((net, pref))
    if "port_forwards" in st:
        v = st["port_forwards"]
        if not isinstance(v, list) or len(v) > 64:
            bad("port_forwards", "пробросы портов: список до 64 записей")
        else:
            seen = set()
            for f in v:
                if not isinstance(f, dict):
                    bad("port_forwards", "каждый проброс — объект {proto, wan_port, lan_ip, lan_port}"); break
                proto = str(f.get("proto") or ""); lip = str(f.get("lan_ip") or "")
                try:
                    wp = int(f.get("wan_port")); lp = int(f.get("lan_port"))
                except Exception:
                    wp = lp = -1
                if proto not in ("tcp", "udp", "both"):
                    bad("port_forwards", "протокол: tcp, udp или both"); break
                if not (1 <= wp <= 65535 and 1 <= lp <= 65535):
                    bad("port_forwards", "порты: 1-65535"); break
                if not _valid_ipv4(lip):
                    bad("port_forwards", "невалидный LAN IP: %s" % lip); break
                if lan_now and _valid_ipv4(lan_now) and not lip.startswith(lan_now.rsplit(".", 1)[0] + "."):
                    bad("port_forwards", "LAN IP проброса вне подсети LAN"); break
                if (proto, wp) in seen:
                    bad("port_forwards", "дублирующийся проброс %s/%d" % (proto, wp)); break
                seen.add((proto, wp))
    if "blocked_macs" in st:
        v = st["blocked_macs"]
        if (not isinstance(v, list) or len(v) > 256
                or any(not _MAC_RE.match(str(x)) for x in v)):
            bad("blocked_macs", "блокировка: список MAC-адресов (вид aa:bb:cc:dd:ee:ff)")
    return errs


def _restart(unit):
    return _exec([["systemctl", "restart", unit]])


# ── Файлы конфигурации: каждый файл — отдельный пункт настроек ─────────────
CFG_MASK = "••••••••"
CFG_MAX_BYTES = 256 * 1024
_SECRET_ENV_KEYS = ("PASSWORD", "SECRET", "TOKEN", "_KEY")


def config_file_defs():
    """Реестр файлов конфигов, доступных в настройках (только известные пути панели)."""
    return [
        {"id": "hostapd", "label": "Wi-Fi точка доступа", "path": HOSTAPD_CONF,
         "kind": "hostapd", "mode": 0o644, "unit": "hostapd.service",
         "hint": "«Сохранить и применить» перезапустит hostapd."},
        {"id": "dnsmasq", "label": "DHCP и DNS клиентам", "path": DNSMASQ_CONF,
         "kind": "dnsmasq", "mode": 0o644, "unit": "dnsmasq.service",
         "hint": "«Сохранить и применить» перезапустит dnsmasq."},
        {"id": "nft", "label": "Файрвол (nftables)", "path": NFT_FILE,
         "kind": "nft", "mode": 0o644, "unit": "pc-router-firewall.service",
         "hint": "Синтаксис проверяется через nft -c. Блоки проброса портов "
                 "и блокировки панель ведёт сама — не удаляйте их маркеры."},
        {"id": "zapret", "label": "Zapret: аргументы nfqws", "path": ZAPRET_ARGS_FILE,
         "kind": "zapret", "mode": 0o644, "unit": "pc-router-zapret.service",
         "hint": "«Сохранить и применить» перезапустит pc-router-zapret."},
        {"id": "routes", "label": "Статические маршруты", "path": ROUTES_FILE,
         "kind": "routes", "mode": 0o644, "unit": None,
         "hint": "Формат строки: сеть/префикс via шлюз [dev интерфейс]. "
                 "«Сохранить и применить» сразу проведёт маршруты в систему."},
        {"id": "wg0", "label": "WireGuard сервер (wg0)", "path": WG_CONF,
         "kind": "wg", "mode": 0o600, "unit": "wg-quick@wg0.service",
         "hint": "Приватные ключи показываются маской. «Сохранить и применить» "
                 "перезапустит wg-quick@wg0."},
        {"id": "pcrvpn", "label": "VPN для всей сети (pcrvpn)", "path": VPN_CLIENT_CONF,
         "kind": "wg", "mode": 0o600, "unit": "pc-router-vpnclient.service",
         "hint": "Приватные ключи показываются маской. «Сохранить и применить» "
                 "перезапустит VPN-клиента."},
        {"id": "env", "label": "Среда роутера (pc-router.env)", "path": PCR_ENV_FILE,
         "kind": "env", "mode": 0o600, "unit": None,
         "hint": "Пароли и ключи показываются маской и при сохранении "
                 "восстанавливаются. Применяется при следующем запуске "
                 "установщика или перезапуске панели."},
        {"id": "nm-uplink", "label": "Wi-Fi вышестоящей сети (NetworkManager)",
         "path": UPLINK_NM_FILE, "kind": "nm", "mode": 0o600, "unit": None,
         "hint": "Пароль Wi-Fi показан маской. Применится при следующем "
                 "запуске установщика."},
    ]


def _cfg_def(fid):
    for d in config_file_defs():
        if d["id"] == fid:
            return d
    return None


def _cfg_line_secret(kind, line):
    """(ключ, старт_значения, значение) для секретной строки, иначе None."""
    pats = {
        "env": r"^(\s*)([A-Za-z_][A-Za-z0-9_]*)(\s*=\s*)(.*)$",
        "hostapd": r"^(\s*)(wpa_passphrase)(\s*=\s*)(.*)$",
        "wg": r"^(\s*)(PrivateKey|PresharedKey)(\s*=\s*)(.*)$",
        "nm": r"^(\s*)(psk)(\s*=\s*)(.*)$",
    }
    pat = pats.get(kind)
    if not pat:
        return None
    m = re.match(pat, line)
    if not m:
        return None
    if kind == "env" and not any(k in m.group(2).upper() for k in _SECRET_ENV_KEYS):
        return None
    return m.group(2), m.start(4), m.group(4)


def _cfg_mask(content, kind):
    """Секреты → CFG_MASK (значения не отдаём даже администратору в явном виде)."""
    if not content or kind not in ("env", "hostapd", "wg", "nm"):
        return content
    out = []
    for line in content.splitlines():
        s = _cfg_line_secret(kind, line)
        out.append(line[:s[1]] + CFG_MASK if s else line)
    return "\n".join(out) + ("\n" if content.endswith("\n") else "")


def _cfg_unmask(content, original, kind):
    """В присланном тексте вернуть оригиналы на местах масок; вернуть (текст, замечания)."""
    if kind not in ("env", "hostapd", "wg", "nm") or not original:
        return content, []
    pool = {}
    for line in original.splitlines():
        s = _cfg_line_secret(kind, line)
        if s and s[2] != CFG_MASK:
            pool.setdefault(s[0], []).append(s[2])
    notes = []
    out = []
    for line in content.splitlines():
        s = _cfg_line_secret(kind, line)
        if s and s[2] == CFG_MASK:
            vals = pool.get(s[0], [])
            if vals:
                line = line[:s[1]] + vals.pop(0)
            else:
                line = line[:s[1]]
                notes.append("значение %s восстановить не удалось — очищено" % s[0])
        out.append(line)
    return "\n".join(out) + ("\n" if content.endswith("\n") else ""), notes


def _cfg_validate_text(d, content):
    """Текстовая проверка до записи; вернуть текст ошибки или None."""
    if len(content.encode("utf-8", "replace")) > CFG_MAX_BYTES:
        return "файл слишком большой (лимит %d КБ)" % (CFG_MAX_BYTES // 1024)
    kind = d["kind"]
    if kind not in ("routes", "zapret") and not content.strip():
        return "пустой файл сохранять нельзя"
    if kind == "env":
        for i, line in enumerate(content.splitlines(), 1):
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", s):
                return "строка %d: ожидается КЛЮЧ=значение" % i
    if kind == "routes":
        cand = [l for l in content.splitlines()
                if l.strip() and not l.strip().startswith("#")]
        if len(parse_static_routes(content)) != len(cand):
            return "есть строки не в формате «сеть/префикс via шлюз»"
    if kind == "wg" and "[Interface]" not in content:
        return "в WireGuard-конфиге нет секции [Interface]"
    return None


def _cfg_syntax_check(d, path):
    """Проверить синтаксис временным файлом; вернуть ошибку или None."""
    cmds = {
        "nft": ["nft", "-c", "-f", path],
        "dnsmasq": ["dnsmasq", "--test", "--conf-file=" + path],
        "hostapd": ["hostapd", "-t", path],
    }
    cmd = cmds.get(d["kind"])
    if not cmd:
        return None
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    except Exception:
        return None  # бинаря нет в системе — пропускаем, проверит сам сервис
    if r.returncode != 0:
        return ((r.stderr or r.stdout or "проверка не пройдена")[-400:]).strip()
    return None


def _cfg_apply(d):
    if d["kind"] == "routes":
        if Path(ROUTES_SCRIPT).is_file():
            ok, out = _exec([[ROUTES_SCRIPT]])
            return {"ok": ok, "output": out[-400:]}
        return {"ok": False,
                "output": "скрипт маршрутов ещё не установлен: сначала сохраните "
                          "маршруты формой выше"}
    if d["unit"]:
        ok, out = _restart(d["unit"])
        return {"ok": ok, "output": out[-400:]}
    return {"ok": True, "output": "применится позже (см. подсказку этого файла)"}


def save_config_file(fid, content, apply_flag):
    """Сохранить (и при apply_flag — применить) файл конфига; (код, словарь)."""
    d = _cfg_def(fid)
    if d is None:
        return 404, {"ok": False, "error": "неизвестный файл конфигурации"}
    path = Path(d["path"])
    original = _read_text(str(path)) if path.is_file() else ""
    content, notes = _cfg_unmask(content, original, d["kind"])
    err = _cfg_validate_text(d, content)
    if err:
        return 400, {"ok": False, "error": err}
    tmp = str(path) + ".tmp-pcr"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(content)
    except Exception as e:
        return 400, {"ok": False, "error": "не удалось записать временный файл: %s" % e}
    err = _cfg_syntax_check(d, tmp)
    if err:
        try:
            os.remove(tmp)
        except Exception:
            pass
        return 400, {"ok": False, "error": "проверка синтаксиса не пройдена: " + err}
    backup = None
    if path.is_file():
        backup = str(path) + ".bak-panel"
        try:
            shutil.copyfile(str(path), backup)
        except Exception:
            backup = None
            notes.append("бэкап предыдущей версии создать не удалось")
    mode = d["mode"]
    if path.is_file():
        try:
            mode = path.stat().st_mode & 0o777  # не ослабляем права существующего файла
        except Exception:
            pass
    os.replace(tmp, path)
    try:
        os.chmod(path, mode)
    except Exception:
        pass
    result = {"ok": True, "id": fid, "path": str(path), "backup": backup}
    if notes:
        result["notes"] = notes
    if apply_flag:
        result["applied"] = _cfg_apply(d)
    return 200, result


def config_files_payload():
    files = []
    for d in config_file_defs():
        p = Path(d["path"])
        info = {"id": d["id"], "label": d["label"], "path": str(p), "kind": d["kind"],
                "hint": d["hint"], "apply": bool(d["unit"] or d["kind"] == "routes"),
                "exists": p.is_file(), "size": 0, "mtime": None, "content": ""}
        if p.is_file():
            try:
                st = p.stat()
                info["size"] = st.st_size
                info["mtime"] = int(st.st_mtime)
            except Exception:
                pass
            info["content"] = _cfg_mask(_read_text(str(p)), d["kind"])
        files.append(info)
    return files


def _write_nft(text):
    """Проверить nft -c (если nft есть) и атомарно заменить конфиг файрвола."""
    tmp = NFT_FILE + ".tmp-pcr"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    try:
        r = subprocess.run(["nft", "-c", "-f", tmp], capture_output=True, text=True, timeout=15)
        if r.returncode != 0:
            try:
                os.remove(tmp)
            except Exception:
                pass
            return False, ((r.stderr or r.stdout or "nft -c failed")[-400:])
    except Exception:
        pass  # nft нет в системе — пропускаем проверку, применит сам файрвол-сервис
    os.replace(tmp, NFT_FILE)
    return True, ""


def apply_wifi(st):
    updates = {}
    if "ap_ssid" in st:
        updates["ssid"] = st["ap_ssid"].strip()
    if "ap_country" in st:
        updates["country_code"] = st["ap_country"]
    if "ap_channel" in st:
        updates["channel"] = str(int(st["ap_channel"]))
    if "ap_hw_mode" in st:
        updates["hw_mode"] = st["ap_hw_mode"]
    if "ap_hidden" in st:
        updates["ignore_broadcast_ssid"] = "1" if st["ap_hidden"] else None
    if "ap_max_sta" in st:
        v = int(st["ap_max_sta"])
        updates["max_num_sta"] = str(v) if v > 0 else None
    if "ap_wmm" in st:
        updates["wmm_enabled"] = "1" if st["ap_wmm"] else "0"
    if st.get("ap_open"):
        updates["wpa"] = "0"
        updates["wpa_passphrase"] = None
        updates["wpa_key_mgmt"] = None
    elif st.get("ap_password"):
        updates["wpa"] = "2"
        updates["wpa_passphrase"] = st["ap_password"]
        updates["wpa_key_mgmt"] = "WPA-PSK"
    _atomic_write(HOSTAPD_CONF, _set_kv_lines(_read_text(HOSTAPD_CONF), updates))
    if "ap_ssid" in st:
        set_env_value("AP_SSID", st["ap_ssid"].strip())
    if "ap_country" in st:
        set_env_value("WIFI_COUNTRY", st["ap_country"])
    return _restart("hostapd.service")


def apply_dhcp(st):
    cur = dhcp_settings()["range"] or {}
    text = _read_text(DNSMASQ_CONF)
    changed = False
    if any(k in st for k in ("pool_start", "pool_end", "lease")):
        start = st.get("pool_start", cur.get("start", ""))
        end = st.get("pool_end", cur.get("end", ""))
        mask = st.get("pool_netmask", cur.get("netmask", "255.255.255.0"))
        lease = st.get("lease", cur.get("lease", "12h"))
        text = _set_kv_lines(text, {"dhcp-range": "%s,%s,%s,%s" % (start, end, mask, lease)})
        changed = True
    if "dns_servers" in st:
        servers = [s for s in (st.get("dns_servers") or []) if s]
        text = _set_multi_kv(text, "server", servers)
        changed = True
    elif st.get("upstream_dns"):
        text = _set_multi_kv(text, "server", [st["upstream_dns"]])
        changed = True
    if "dhcp_hosts" in st:
        values = []
        for h in (st.get("dhcp_hosts") or []):
            v = "%s,%s" % (str(h.get("mac", "")).lower(), h.get("ip", ""))
            if h.get("name"):
                v += "," + str(h["name"])
            values.append(v)
        text = _set_multi_kv(text, "dhcp-host", values)
        changed = True
    if changed:
        _atomic_write(DNSMASQ_CONF, text)
    return _restart("dnsmasq.service")


def apply_lan(st):
    new_ip = str(st["lan_ip"])
    text = _read_text(LAN_UP_SCRIPT)
    new_text, n = re.subn(r"(ip addr add )\d+\.\d+\.\d+\.\d+(/24)", r"\g<1>%s/24" % new_ip, text)
    if n == 0:
        return False, "pc-router-lan-up.sh не найден или не содержит ip addr add"
    _atomic_write(LAN_UP_SCRIPT, new_text, 0o755)
    set_env_value("LAN_IP", new_ip)
    out = ""
    ok_all = True
    if not any(k in st for k in ("pool_start", "pool_end")):
        prefix = ".".join(new_ip.split(".")[:3])
        ok2, out2 = apply_dhcp({"pool_start": prefix + ".100", "pool_end": prefix + ".249"})
        ok_all = ok_all and ok2
        out += out2
    ok, out2 = _exec([["systemctl", "restart", "pc-router-lan.service"],
                      ["systemctl", "restart", "pc-router-firewall.service"]])
    return (ok_all and ok), out + out2


def apply_uplink(st):
    cmds = [["nmcli", "connection", "modify", "pc-router-uplink",
             "802-11-wireless.ssid", st["uplink_ssid"].strip()]]
    if st.get("uplink_password"):
        cmds.append(["nmcli", "connection", "modify", "pc-router-uplink",
                     "802-11-wireless-security.psk", st["uplink_password"]])
    cmds.append(["nmcli", "connection", "up", "pc-router-uplink"])
    return _exec(cmds, timeout=45)


def apply_zapret(st):
    outs = []
    ok_all = True
    if st.get("zapret_args"):
        _atomic_write(ZAPRET_ARGS_FILE, str(st["zapret_args"]).rstrip() + "\n")
        ok, out = _restart("pc-router-zapret.service")
        ok_all = ok_all and ok
        outs.append(out)
    if "zapret_queue" in st:
        set_env_value("ENABLE_ZAPRET", "1" if st["zapret_queue"] else "0")
        text = _read_text(NFT_FILE)
        new = set_zapret_queue(text, bool(st["zapret_queue"]))
        if new != text:
            wok, wout = _write_nft(new)
            outs.append(wout)
            if wok:
                ok, out = _restart("pc-router-firewall.service")
                ok_all = ok_all and ok
                outs.append(out)
            else:
                ok_all = False
    return ok_all, "".join(outs)


def apply_vpn(st):
    outs = []
    ok_all = True
    if st.get("vpn_conf"):
        _atomic_write(VPN_CLIENT_CONF, sanitize_vpn_conf(st["vpn_conf"]), 0o600)
        set_env_value("VPN_CLIENT_ENABLED", "1")
    if "killswitch" in st:
        set_env_value("VPN_CLIENT_KILLSWITCH", "1" if st["killswitch"] else "0")
        text = _read_text(NFT_FILE)
        new = set_killswitch(text, bool(st["killswitch"]))
        if new != text:
            wok, wout = _write_nft(new)
            outs.append(wout)
            if wok:
                ok, out = _restart("pc-router-firewall.service")
                ok_all = ok_all and ok
                outs.append(out)
            else:
                ok_all = False
    if "vpn_enabled" in st:
        set_env_value("VPN_CLIENT_ENABLED", "1" if st["vpn_enabled"] else "0")
        if st["vpn_enabled"]:
            cmds = [["systemctl", "enable", "pc-router-vpnclient.service"],
                    ["systemctl", "start", "pc-router-vpnclient.service"]]
        else:
            cmds = [["systemctl", "disable", "--now", "pc-router-vpnclient.service"]]
        ok, out = _exec(cmds)
        ok_all = ok_all and ok
        outs.append(out)
    elif st.get("vpn_conf"):
        ok, out = _restart("pc-router-vpnclient.service")
        ok_all = ok_all and ok
        outs.append(out)
    return ok_all, "".join(outs)


def apply_tailscale(st):
    if st["tailscale_enabled"]:
        set_env_value("ENABLE_TAILSCALE", "1")
        return _exec([["systemctl", "enable", "--now", "tailscaled.service"]])
    set_env_value("ENABLE_TAILSCALE", "0")
    return _exec([["systemctl", "disable", "--now", "tailscaled.service"]])


def apply_system(st):
    outs = []
    ok_all = True
    if "timezone" in st:
        set_env_value("TIME_ZONE", st["timezone"])
        ok, out = _exec([["timedatectl", "set-timezone", str(st["timezone"])]])
        ok_all = ok_all and ok
        outs.append(out)
    if "hostname" in st:
        ok, out = _exec([["hostnamectl", "set-hostname", str(st["hostname"])]])
        ok_all = ok_all and ok
        outs.append(out)
    return ok_all, "".join(outs)


def apply_settings(st):
    plan = [
        ("lan", ("lan_ip",), apply_lan),
        ("dhcp", ("pool_start", "pool_end", "lease", "upstream_dns", "dns_servers", "dhcp_hosts"), apply_dhcp),
        ("routes", ("static_routes",), apply_routes),
        ("portfwd", ("port_forwards",), apply_portfwd),
        ("blocked", ("blocked_macs",), apply_blocked),
        ("wifi", ("ap_ssid", "ap_password", "ap_open", "ap_channel", "ap_hw_mode",
                  "ap_country", "ap_hidden", "ap_max_sta", "ap_wmm"), apply_wifi),
        ("uplink", ("uplink_ssid", "uplink_password"), apply_uplink),
        ("zapret", ("zapret_args", "zapret_queue"), apply_zapret),
        ("vpn", ("vpn_conf", "killswitch", "vpn_enabled"), apply_vpn),
        ("tailscale", ("tailscale_enabled",), apply_tailscale),
        ("system", ("timezone", "hostname"), apply_system),
    ]
    results = {}
    known = set()
    for _, keys, _fn in plan:
        known.update(keys)
    for name, keys, fn in plan:
        if any(k in st for k in keys):
            try:
                ok, out = fn(st)
            except Exception as e:
                ok, out = False, str(e)
            results[name] = {"ok": bool(ok), "output": str(out)[-400:]}
    ignored = sorted(set(st) - known)
    if ignored:
        results["_ignored"] = {"ok": True, "output": "неизвестные поля проигнорированы: " + ", ".join(ignored)}
    return results


# ── Версия и обновление из веб-панели ────────────────────────────────────────
_VERSION_CACHE = [None]


def _repo_dir():
    """Каталог git-клона PC-router (для самообновления и версии)."""
    d = os.environ.get("PCR_REPO_DIR", "").strip()
    if d:
        return d
    try:
        for cand in sorted(Path("/home").glob("*/PC-router")):
            if (cand / ".git").exists():
                return str(cand)
    except Exception:
        pass
    return None


def _version_tuple(v):
    m = re.match(r"v?(\d+)\.(\d+)\.(\d+)", str(v or ""))
    return tuple(int(x) for x in m.groups()) if m else None


def panel_version():
    """Текущая версия: env PCR_VERSION → файл VERSION → git describe → 'dev' (кэш)."""
    if _VERSION_CACHE[0]:
        return _VERSION_CACHE[0]
    v = os.environ.get("PCR_VERSION", "").strip()
    if not v:
        vf = os.environ.get("PCR_VERSION_FILE", "")
        if vf:
            lines = _read_text(vf).strip().splitlines()
            if lines and lines[0].strip():
                v = lines[0].strip()
    if not v:
        repo = _repo_dir()
        if repo:
            v = run_cmd(["git", "-C", repo, "describe", "--tags", "--always"], timeout=5).strip().lstrip("v")
    _VERSION_CACHE[0] = v or "dev"
    return _VERSION_CACHE[0]


def _latest_release_tag():
    """Новых тег релиза: GitHub API, фолбэк — ls-remote теги origin."""
    try:
        req = urllib.request.Request(
            "https://api.github.com/repos/Elmortal/PC-router/releases/latest",
            headers={"User-Agent": "pc-router-panel"})
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        tag = data.get("tag_name")
        if tag:
            return tag
    except Exception:
        pass
    repo = _repo_dir()
    if repo:
        out = run_cmd(["git", "-C", repo, "ls-remote", "--tags", "origin"], timeout=20)
        tags = []
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 2:
                tag = parts[1].rsplit("/", 1)[-1]
                if _version_tuple(tag) and not tag.endswith("^{}"):
                    tags.append(tag)
        if tags:
            return sorted(tags, key=_version_tuple)[-1]
    return None


def _update_available(cur, latest):
    if not latest:
        return False
    ct, lt = _version_tuple(cur), _version_tuple(latest)
    if ct and lt:
        return lt > ct
    return latest.lstrip("v") != str(cur).lstrip("v")


def _api_update_check(self):
    if not self._check_admin():
        self._send('{"ok":false,"error":"нужен ключ администратора панели"}\n',
                   "application/json; charset=utf-8", 401)
        return
    cur = panel_version()
    latest = _latest_release_tag()
    self._send(json.dumps({"ok": True, "current": cur, "latest": latest,
                           "update_available": _update_available(cur, latest)},
                          ensure_ascii=False) + "\n", "application/json; charset=utf-8")


def _api_update(self):
    """Самообновление панели из git: fetch + ff-pull + копирование runtime-файлов
    + отложенный рестарт панели. Системные изменения после этого — повторным
    запуском установщика (честно указано в ответе и в UI)."""
    if not self._check_admin():
        self._send('{"ok":false,"error":"нужен ключ администратора панели"}\n',
                   "application/json; charset=utf-8", 401)
        return
    repo = _repo_dir()
    if not repo or not Path(repo, ".git").exists():
        self._send(json.dumps({"ok": False, "error": "git-репозиторий PC-router не найден (PCR_REPO_DIR)"},
                              ensure_ascii=False) + "\n", "application/json; charset=utf-8", 400)
        return
    before = run_cmd(["git", "-C", repo, "describe", "--tags", "--always"], timeout=10).strip().lstrip("v") or panel_version()
    ok, out = _exec([["git", "-C", repo, "fetch", "--tags", "origin"]], timeout=180)
    if not ok:
        self._send(json.dumps({"ok": False, "step": "fetch", "output": out[-600:]}, ensure_ascii=False) + "\n",
                   "application/json; charset=utf-8")
        return
    ok, out = _exec([["git", "-C", repo, "pull", "--ff-only", "origin", "main"]], timeout=180)
    if not ok:
        self._send(json.dumps({"ok": False, "step": "pull", "output": out[-600:]},
                              ensure_ascii=False) + "\n", "application/json; charset=utf-8")
        return
    after = run_cmd(["git", "-C", repo, "describe", "--tags", "--always"], timeout=10).strip().lstrip("v") or before
    dest = Path(PANEL_DEST_DIR)
    mapping = [
        ("scripts/debian-desktop/pc-router-panel.py", dest / "pc-router-panel.py", 0o644),
        ("openwrt/files/www/pc-router.html", dest / "pc-router.html", 0o644),
        ("openwrt/files/usr/sbin/pc-router-vpn", Path(VPN_BIN_DEST), 0o755),
        ("openwrt/files/usr/libexec/pc-router/common.sh", Path(COMMON_DEST), 0o755),
    ]
    copied = []
    errors = []
    for rel, dst, mode in mapping:
        src = Path(repo) / rel
        if not src.is_file():
            errors.append("%s: нет в репозитории" % rel)
            continue
        try:
            _atomic_write(dst, src.read_text(errors="replace"), mode)
            copied.append(str(dst))
        except Exception as e:
            errors.append("%s -> %s: %s" % (rel, dst, e))
    try:
        _atomic_write(dest / "VERSION", after + "\n", 0o644)
    except Exception as e:
        errors.append("VERSION: %s" % e)
    _VERSION_CACHE[0] = after

    def _restart_self():
        time.sleep(UPDATE_RESTART_DELAY)
        _exec([["systemctl", "restart", "pc-router-panel.service"]])

    threading.Thread(target=_restart_self, daemon=True).start()
    self._send(json.dumps({"ok": True, "from": before, "to": after, "copied": copied, "errors": errors,
                           "note": "Файлы панели обновлены, панель перезапустится через пару секунд. "
                                   "Системные изменения (пакеты, файрвол, сервисы) примените повторным "
                                   "запуском установщика."}, ensure_ascii=False) + "\n",
               "application/json; charset=utf-8")


# ── VPN провайдера из .tar.gz архива («для роутеров») ───────────────────────
# Провайдеры (в т.ч. vpnus-стиля) отдают роутерный архив: WireGuard .conf,
# OpenVPN .ovpn с сертификатами или готовый бинарник клиента. Панель безопасно
# разархивирует (без линков и выхода за каталог), классифицирует содержимое и
# ставит то, что умеет: WG-конфиг → туннель pcrvpn; OVPN → сервис openvpn;
# ELF-бинарник (+необязательный .args) → сервис pc-router-vpnapp.
# Скрипты install*.sh и чужие юниты НЕ выполняем и НЕ ставим автоматически.

ARCHIVE_MAX_BYTES = 32 * 1024 * 1024
ARCHIVE_MAX_MEMBER = 64 * 1024 * 1024
ARCHIVE_MAX_MEMBERS = 200


def _systemd_args(text):
    """Аргументы из .args-файла → строка для ExecStart (systemd-экранирование)."""
    out = []
    for tok in str(text).split():
        q = tok.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
        out.append('"%s"' % q)
    return " ".join(out)


def inspect_vpn_archive(data):
    """Разобрать архив, классифицировать содержимое. ValueError — пользователю."""
    if len(data) > ARCHIVE_MAX_BYTES:
        raise ValueError("архив больше 32 МБ — загрузите файл поменьше")
    try:
        tf = tarfile.open(fileobj=io.BytesIO(data), mode="r:*")
    except Exception as e:
        raise ValueError("файл не читается как tar/tar.gz архив: %s" % e)
    members = tf.getmembers()
    if len(members) > ARCHIVE_MAX_MEMBERS:
        raise ValueError("в архиве слишком много файлов (>%d)" % ARCHIVE_MAX_MEMBERS)
    wg, ovpn, bins, scripts, units = [], [], [], [], []
    certs, texts = {}, {}
    for m in members:
        from pathlib import PurePosixPath
        parts = PurePosixPath(m.name.replace("\\", "/")).parts
        if m.name.startswith("/") or ".." in parts:
            raise ValueError("опасный путь в архиве: %s" % m.name)
        if m.issym() or m.islnk():
            raise ValueError("ссылки в архиве запрещены: %s" % m.name)
        if not m.isfile():
            continue
        if m.size > ARCHIVE_MAX_MEMBER:
            raise ValueError("файл в архиве больше 64 МБ: %s" % m.name)
        low = m.name.lower()
        base = parts[-1] if parts else m.name
        if low.endswith(".conf") and m.size <= 262144:
            content = tf.extractfile(m).read().decode("utf-8", "replace")
            if all(re.search(pat, content, re.M) for pat in _VPN_REQUIRED):
                wg.append((m.name, content))
        elif low.endswith(".ovpn") and m.size <= 1048576:
            ovpn.append((m.name, tf.extractfile(m).read()))
        elif low.endswith((".crt", ".key", ".pem", ".ca", ".cert", ".pkcs12")) and m.size <= 262144:
            certs[base] = tf.extractfile(m).read()
        elif low.endswith(".sh"):
            scripts.append(m.name)
        elif low.endswith(".service"):
            units.append(m.name)
        elif m.mode & 0o111 and m.size > 0:
            bins.append((m.name, tf.extractfile(m).read()))
        elif low.endswith((".args", ".txt")) and m.size <= 65536:
            texts[base] = tf.extractfile(m).read().decode("utf-8", "replace")
    return {"wg": wg, "ovpn": ovpn, "bins": bins, "scripts": scripts,
            "units": units, "certs": certs, "texts": texts}


def _write_vpnapp_unit(exec_line):
    Path(VPNAPP_UNIT).parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(VPNAPP_UNIT, (
        "[Unit]\n"
        "Description=PC-router VPN provider app (installed from uploaded archive)\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "ExecStart=%s\n"
        "Restart=always\n"
        "RestartSec=5\n\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n" % exec_line), 0o644)


def install_vpn_archive(data):
    """Установить VPN из архива провайдера; вернуть отчёт для UI."""
    info = inspect_vpn_archive(data)
    if not info["wg"] and not info["ovpn"] and not info["bins"]:
        seen = (["WG: " + ",".join(n for n, _ in info["wg"])] +
                ["OVPN: " + ",".join(n for n, _ in info["ovpn"])] +
                ["бинарники: " + ",".join(n for n, _ in info["bins"])] +
                ["скрипты: " + ",".join(info["scripts"])] +
                ["юниты: " + ",".join(info["units"])])
        raise ValueError("в архиве нет ни WireGuard-конфига, ни OpenVPN-конфига, ни исполняемого бинарника. "
                         "Найдено: " + "; ".join(s for s in seen if s.split(": ", 1)[-1]))
    report = {"found": {"wireguard": [n for n, _ in info["wg"]],
                        "openvpn": [n for n, _ in info["ovpn"]],
                        "binaries": [n for n, _ in info["bins"]],
                        "scripts": info["scripts"], "units": info["units"]},
              "installed": []}
    if info["wg"]:
        name, content = sorted(info["wg"])[0]
        Path(VPN_CLIENT_CONF).parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(VPN_CLIENT_CONF, sanitize_vpn_conf(content), 0o600)
        set_env_value("VPN_CLIENT_ENABLED", "1")
        ok, out = _restart("pc-router-vpnclient.service")
        report["installed"].append({"type": "wireguard", "file": name, "ok": bool(ok), "output": out[-300:]})
    if info["ovpn"]:
        name, blob = sorted(info["ovpn"])[0]
        appdir = Path(VPN_APP_DIR)
        appdir.mkdir(parents=True, exist_ok=True)
        conf_path = appdir / Path(name.replace("\\", "/")).name
        _atomic_write(conf_path, blob.decode("utf-8", "replace"), 0o644)
        for cname, cblob in sorted(info["certs"].items()):
            _atomic_write(appdir / cname, cblob.decode("utf-8", "replace"), 0o644)
        openvpn_bin = shutil.which("openvpn")
        apt_note = ""
        if not openvpn_bin:
            ok_apt, out_apt = _exec([["apt-get", "install", "-y", "openvpn"]], timeout=300)
            apt_note = "пакет openvpn установлен" if ok_apt else "НЕ удалось установить пакет openvpn (apt): " + out_apt[-200:]
            openvpn_bin = shutil.which("openvpn") or "/usr/sbin/openvpn"
        _write_vpnapp_unit("%s --config %s" % (openvpn_bin, conf_path))
        ok, out = _exec([["systemctl", "enable", "pc-router-vpnapp.service"],
                         ["systemctl", "restart", "pc-router-vpnapp.service"]])
        report["installed"].append({"type": "openvpn", "file": name, "ok": bool(ok),
                                    "output": (apt_note + " " + out)[-400:]})
    elif info["bins"]:
        def _score(item):
            n = item[0].lower()
            if "client" in n:
                return 0
            if "vpn" in n:
                return 1
            return 2
        name, blob = sorted(info["bins"], key=lambda it: (_score(it), -len(it[1])))[0]
        base = Path(name.replace("\\", "/")).name
        appdir = Path(VPN_APP_DIR)
        appdir.mkdir(parents=True, exist_ok=True)
        bin_path = appdir / base
        _atomic_write_bytes(bin_path, blob, 0o755)
        args_text = ""
        for key in (base + ".args", "args.txt"):
            if key in info["texts"]:
                args_text = info["texts"][key]
                break
        if not args_text:
            for key in sorted(info["texts"]):
                if key.endswith(".args"):
                    args_text = info["texts"][key]
                    break
        exec_line = str(bin_path) + (" " + _systemd_args(args_text) if args_text.strip() else "")
        _write_vpnapp_unit(exec_line)
        ok, out = _exec([["systemctl", "enable", "pc-router-vpnapp.service"],
                         ["systemctl", "restart", "pc-router-vpnapp.service"]])
        report["installed"].append({"type": "binary", "file": name, "ok": bool(ok), "output": out[-300:]})
    if info["scripts"]:
        report["note_scripts"] = ("В архиве есть скрипты (%s) — автоматически они НЕ запускаются "
                                  "(безопасность). Если провайдер требует именно их, выполните установку "
                                  "вручную по SSH." % ", ".join(info["scripts"]))
    if info["units"]:
        report["note_units"] = ("В архиве есть systemd-юниты (%s) — автоматически не ставятся; "
                                "панель сгенерировала свой юнит под фактический бинарник/конфиг."
                                % ", ".join(info["units"]))
    return report


def _api_vpn_archive(self, body):
    if not self._check_admin():
        self._send('{"ok":false,"error":"нужен ключ администратора панели"}\n',
                   "application/json; charset=utf-8", 401)
        return
    b64 = (body or {}).get("archive_b64") or ""
    try:
        data = base64.b64decode(b64, validate=True)
    except Exception:
        self._send('{"ok":false,"error":"невалидные данные архива (base64)"}\n',
                   "application/json; charset=utf-8", 400)
        return
    try:
        report = install_vpn_archive(data)
    except ValueError as e:
        self._send(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False) + "\n",
                   "application/json; charset=utf-8", 400)
        return
    except Exception as e:
        self._send(json.dumps({"ok": False, "error": "ошибка установки: %s" % e}, ensure_ascii=False) + "\n",
                   "application/json; charset=utf-8", 500)
        return
    self._send(json.dumps({"ok": True, "report": report}, ensure_ascii=False) + "\n",
               "application/json; charset=utf-8")


# ── Готовая команда полного обновления системы (для терминала) ──────────────
def _shq(v):
    """Значение в одиночных кавычках для shell (вложенные кавычки экранируем)."""
    return "'" + str(v).replace("'", "'\\''") + "'"


def _uplink_password_from_nm():
    """Пароль аплинка из keyfile NetworkManager (панель работает root-ом)."""
    m = re.search(r"(?m)^psk=(.+)$", _read_text(UPLINK_NM_FILE))
    return m.group(1).strip() if m else ""


def system_update_command():
    """Полная команда обновления из терминала, собранная из ТЕКУЩЕЙ конфигурации:
    пользователю остаётся только вставить её целиком — набирать руками нечего.
    Пароли подставляются из живых конфигов (hostapd / NM-keyfile); если какой-то
    прочитать не удалось — честный плейсхолдер + подсказка в notes."""
    env = read_env_file()
    notes = []
    repo = _repo_dir() or "~/PC-router"
    parts = []
    ap_ssid = env.get("AP_SSID") or wifi_settings().get("ap_ssid") or "PC-Router"
    parts.append("AP_SSID=" + _shq(ap_ssid))
    ap_pw = _read_kv_file(HOSTAPD_CONF).get("wpa_passphrase", "")
    if ap_pw:
        parts.append("AP_PASSWORD=" + _shq(ap_pw))
    else:
        notes.append("Пароль WiFi-точки не задан (открытая сеть) — AP_PASSWORD в команду не добавлен.")
    up_ssid = _uplink_ssid() or env.get("UPLINK_SSID", "")
    if up_ssid:
        parts.append("UPLINK_SSID=" + _shq(up_ssid))
    up_pw = _uplink_password_from_nm()
    if up_pw:
        parts.append("UPLINK_PASSWORD=" + _shq(up_pw))
        notes.append("Пароли подставлены из текущих конфигов роутера. Команду видите только вы "
                     "(нужен ключ администратора панели) — не показывайте экран посторонним.")
    elif up_ssid:
        parts.append("UPLINK_PASSWORD='ваш-пароль'")
        notes.append("Замените 'ваш-пароль' на пароль от основной сети перед запуском "
                     "(прочитать его из NetworkManager не удалось).")
    lan_ip = _lan_ip()
    if lan_ip:
        parts.append("LAN_IP=" + _shq(lan_ip))
    if env.get("TIME_ZONE"):
        parts.append("TIME_ZONE=" + _shq(env["TIME_ZONE"]))
    if env.get("WIFI_COUNTRY"):
        parts.append("WIFI_COUNTRY=" + _shq(env["WIFI_COUNTRY"]))
    if env.get("STORAGE_MOUNT") and env["STORAGE_MOUNT"] != "/mnt/storage":
        parts.append("STORAGE_PATH=" + _shq(env["STORAGE_MOUNT"]))
    parts.append("ENABLE_TAILSCALE=" + _shq(env.get("ENABLE_TAILSCALE", "1")))
    if Path(ZAPRET_BIN).is_file() or env.get("ENABLE_ZAPRET") == "1":
        parts.append("ENABLE_ZAPRET=1")
    if Path(VPN_CLIENT_CONF).is_file():
        parts.append("VPN_CLIENT_CONF_FILE=" + _shq(VPN_CLIENT_CONF))
    cmd = ("cd %s && git pull --ff-only && sudo %s "
           "./scripts/debian-desktop/install-router-desktop.sh" % (_shq(repo), " ".join(parts)))
    notes.append("Команда обновит код из git и пере-запустит установщик с вашей текущей "
                 "конфигурацией (пароли, сеть, VPN, Zapret — всё как сейчас).")
    return {"command": cmd, "notes": notes}


def _api_system_command(self):
    if not self._check_admin():
        self._send('{"ok":false,"error":"нужен ключ администратора панели"}\n',
                   "application/json; charset=utf-8", 401)
        return
    self._send(json.dumps({"ok": True, **system_update_command()}, ensure_ascii=False) + "\n",
               "application/json; charset=utf-8")


# ── Продвинутые настройки сети (уровень выше LuCI) ──────────────────────────
def _set_multi_kv(text, key, values):
    """Заменить все строки key= на заданный список значений (повторяющиеся ключи)."""
    out = []
    inserted = False
    for line in text.splitlines():
        if line.strip().startswith(key + "="):
            if not inserted:
                out.extend("%s=%s" % (key, v) for v in values)
                inserted = True
            continue
        out.append(line)
    if not inserted:
        out.extend("%s=%s" % (key, v) for v in values)
    return "\n".join(out) + "\n"


def parse_dns_servers(text):
    return [l.strip()[len("server="):].strip() for l in text.splitlines()
            if l.strip().startswith("server=") and l.strip()[len("server="):].strip()]


def parse_dhcp_hosts(text):
    hosts = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("dhcp-host="):
            parts = [x.strip() for x in s[len("dhcp-host="):].split(",")]
            if not parts or not parts[0]:
                continue
            ip = next((x for x in parts[1:] if _valid_ipv4(x)), "")
            name = next((x for x in parts[1:] if x and not _valid_ipv4(x)), "")
            hosts.append({"mac": parts[0], "ip": ip, "name": name})
    return hosts


def parse_blocked_macs(text):
    m = re.search(r"# pc-router-blocked-begin\n(.*?)# pc-router-blocked-end", text, re.S)
    if not m:
        return []
    return re.findall(r"ether saddr\s+([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})\s+drop", m.group(1))


def set_blocked_block(text, macs):
    """Управляемый блок ether-drop в forward-цепочке (перед established-accept)."""
    t = re.sub(r" *# pc-router-blocked-begin\n.*? *# pc-router-blocked-end\n", "", text, flags=re.S)
    if not macs:
        return t if t.endswith("\n") else t + "\n"
    block = ["        # pc-router-blocked-begin"]
    seen = set()
    for mm in macs:
        low = str(mm).lower()
        if low not in seen:
            seen.add(low)
            block.append("        ether saddr %s drop" % low)
    block.append("        # pc-router-blocked-end")
    out = []
    in_fwd = False
    done = False
    for line in t.splitlines():
        if not done and in_fwd and "ct state established,related accept" in line:
            out.extend(block)
            done = True
        out.append(line)
        if "chain forward" in line:
            in_fwd = True
    return "\n".join(out) + "\n"


def parse_port_forwards(text):
    merged = {}
    order = []
    for proto, wan, ip, lan in re.findall(
            r'iifname\s+"[^"]+"\s+(tcp|udp)\s+dport\s+(\d+)\s+dnat to\s+([\d.]+):(\d+)', text):
        key = (wan, ip, lan)
        if key not in merged:
            merged[key] = {"proto": proto, "wan_port": int(wan), "lan_ip": ip, "lan_port": int(lan)}
            order.append(key)
        elif merged[key]["proto"] != proto:
            merged[key]["proto"] = "both"
    return [merged[k] for k in order]


def set_portfwd_block(text, fwds):
    """Управляемые блоки проброса портов: nat-prerouting цепочка + forward accept."""
    up = _nft_uplink_if(text)
    t = re.sub(r" *# pc-router-portfwd-begin\n.*? *# pc-router-portfwd-end\n", "", text, flags=re.S)
    t = re.sub(r" *# pc-router-portfwd-fwd-begin\n.*? *# pc-router-portfwd-fwd-end\n", "", t, flags=re.S)
    if not fwds or not up:
        return t if t.endswith("\n") else t + "\n"
    nat_lines, fwd_lines = [], []
    for f in fwds:
        protos = ["tcp", "udp"] if f["proto"] == "both" else [f["proto"]]
        for pp in protos:
            nat_lines.append('        iifname "%s" %s dport %d dnat to %s:%d'
                             % (up, pp, int(f["wan_port"]), f["lan_ip"], int(f["lan_port"])))
            fwd_lines.append("        ip daddr %s %s dport %d accept"
                             % (f["lan_ip"], pp, int(f["lan_port"])))
    nat_block = (["    # pc-router-portfwd-begin",
                  "    chain portfwd_prerouting {",
                  "        type nat hook prerouting priority dstnat; policy accept;"]
                 + nat_lines + ["    }", "    # pc-router-portfwd-end"])
    fwd_block = (["        # pc-router-portfwd-fwd-begin"] + fwd_lines
                 + ["        # pc-router-portfwd-fwd-end"])
    out = []
    done_nat = False
    done_fwd = False
    in_fwd = False
    for line in t.splitlines():
        if not done_nat and "chain postrouting" in line:
            out.extend(nat_block)
            done_nat = True
        if not done_fwd and in_fwd and "ct state established,related accept" in line:
            out.extend(fwd_block)
            done_fwd = True
        out.append(line)
        if "chain forward" in line:
            in_fwd = True
    return "\n".join(out) + "\n"


def parse_static_routes(text):
    routes = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = re.match(r"^(\d+\.\d+\.\d+\.\d+)/(\d+)\s+via\s+(\d+\.\d+\.\d+\.\d+)(?:\s+dev\s+(\S+))?$", s)
        if m:
            routes.append({"network": m.group(1), "prefix": int(m.group(2)),
                           "gateway": m.group(3), "device": m.group(4) or ""})
    return routes


def format_route(r):
    s = "%s/%d via %s" % (r["network"], int(r["prefix"]), r["gateway"])
    if r.get("device"):
        s += " dev %s" % r["device"]
    return s


def ensure_routes_unit():
    """Скрипт + юнит статических маршрутов (создаём один раз при первом применении)."""
    Path(ROUTES_SCRIPT).parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(ROUTES_SCRIPT,
                  "#!/bin/sh\n# PC-router: статические маршруты (правит панель)\n"
                  "while read -r l; do\n  case \"$l\" in ''|'#'*) continue;; esac\n"
                  "  ip route replace $l || true\ndone < %s\n" % ROUTES_FILE, 0o755)
    Path(ROUTES_UNIT).parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(ROUTES_UNIT,
                  "[Unit]\nDescription=PC-router static routes\nAfter=network-online.target\n"
                  "Wants=network-online.target\n\n[Service]\nType=oneshot\n"
                  "ExecStart=/bin/sh %s\nRemainAfterExit=yes\n\n"
                  "[Install]\nWantedBy=multi-user.target\n" % ROUTES_SCRIPT, 0o644)
    _exec([["systemctl", "daemon-reload"], ["systemctl", "enable", "pc-router-routes.service"]])


def apply_routes(st):
    new_routes = st.get("static_routes") or []
    old_routes = parse_static_routes(_read_text(ROUTES_FILE))
    Path(ROUTES_FILE).parent.mkdir(parents=True, exist_ok=True)
    body = "\n".join(format_route(r) for r in new_routes)
    _atomic_write(ROUTES_FILE, (body + "\n") if body else "# пока нет статических маршрутов\n", 0o644)
    ensure_routes_unit()
    new_keys = {(r["network"], int(r["prefix"])) for r in new_routes}
    cmds = [["ip", "route", "del", "%s/%d" % (r["network"], int(r["prefix"]))]
            for r in old_routes if (r["network"], int(r["prefix"])) not in new_keys]
    ok, out = _exec(cmds)
    ok2, out2 = _exec([["/bin/sh", ROUTES_SCRIPT]])
    return (ok and ok2), out + out2


def apply_portfwd(st):
    text = _read_text(NFT_FILE)
    new = set_portfwd_block(text, st.get("port_forwards") or [])
    if new == text:
        return True, ""
    wok, wout = _write_nft(new)
    if not wok:
        return False, wout
    return _restart("pc-router-firewall.service")


def apply_blocked(st):
    text = _read_text(NFT_FILE)
    new = set_blocked_block(text, st.get("blocked_macs") or [])
    if new == text:
        return True, ""
    wok, wout = _write_nft(new)
    if not wok:
        return False, wout
    return _restart("pc-router-firewall.service")


def send_wol(mac):
    """Magic packet Wake-on-LAN бродкастом в LAN (исходный адрес — IP роутера)."""
    hexmac = str(mac).replace(":", "").lower()
    if not re.fullmatch(r"[0-9a-f]{12}", hexmac):
        raise ValueError("невалидный MAC")
    packet = bytes([0xFF] * 6) + bytes.fromhex(hexmac) * 16
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        src = _lan_ip()
        if src:
            try:
                s.bind((src, 0))
            except Exception:
                pass
        s.sendto(packet, ("255.255.255.255", 9))
    finally:
        s.close()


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
        if action == "wol":
            mac = str(body.get("mac") or "")
            if not _MAC_RE.match(mac):
                self._send(json.dumps({"ok": False, "action": action, "error": "невалидный MAC"}, ensure_ascii=False) + "\n",
                           "application/json; charset=utf-8", 400)
                return
            try:
                send_wol(mac)
                ok, out = True, "Wake-on-LAN пакет отправлен на %s" % mac
            except Exception as e:
                ok, out = False, str(e)
            self._send(json.dumps({"ok": ok, "action": action, "output": out}, ensure_ascii=False) + "\n",
                       "application/json; charset=utf-8")
            return
        if action == "container_restart":
            name = str(body.get("container") or "")
            if name not in (CONTAINER_ALLOWLIST | set(docker_containers())):
                self._send(json.dumps({"ok": False, "action": action, "error": "неизвестный контейнер"}, ensure_ascii=False) + "\n",
                           "application/json; charset=utf-8", 400)
                return
            ok, out = _exec([["docker", "restart", name]], timeout=90)
            self._send(json.dumps({"ok": ok, "action": action, "output": out[-300:]}, ensure_ascii=False) + "\n",
                       "application/json; charset=utf-8")
            return
        if action in ("reboot", "poweroff"):
            def _later():
                time.sleep(1.0)
                _exec([["systemctl", action]])
            threading.Thread(target=_later, daemon=True).start()
            self._send(json.dumps({"ok": True, "action": action, "output": "выполняю %s через секунду" % action}, ensure_ascii=False) + "\n",
                       "application/json; charset=utf-8")
            return
        ok, out = self._run_service(action)
        self._send(json.dumps({"ok": ok, "action": action, "output": out[-300:]}, ensure_ascii=False) + "\n",
                   "application/json; charset=utf-8")

    def _api_settings(self, body=None):
        if not self._check_admin():
            self._send('{"ok":false,"error":"нужен ключ администратора панели"}\n',
                       "application/json; charset=utf-8", 401)
            return
        if body is None:
            self._send(json.dumps({"ok": True, "settings": effective_settings()},
                                   ensure_ascii=False) + "\n", "application/json; charset=utf-8")
            return
        st = body.get("settings")
        if not isinstance(st, dict):
            self._send('{"ok":false,"error":"ожидался объект settings"}\n',
                       "application/json; charset=utf-8", 400)
            return
        errs = validate_settings(st)
        if errs:
            self._send(json.dumps({"ok": False, "errors": errs}, ensure_ascii=False) + "\n",
                       "application/json; charset=utf-8", 400)
            return
        results = apply_settings(st)
        self._send(json.dumps({"ok": True, "applied": results}, ensure_ascii=False) + "\n",
                   "application/json; charset=utf-8")

    def _api_config_files(self, body=None, fid=None):
        if not self._check_admin():
            self._send('{"ok":false,"error":"нужен ключ администратора панели"}\n',
                       "application/json; charset=utf-8", 401)
            return
        if fid is None and body is None:
            self._send(json.dumps({"ok": True, "files": config_files_payload()},
                                   ensure_ascii=False) + "\n",
                       "application/json; charset=utf-8")
            return
        content = body.get("content") if isinstance(body, dict) else None
        if not isinstance(content, str):
            self._send('{"ok":false,"error":"ожидался текст content"}\n',
                       "application/json; charset=utf-8", 400)
            return
        code, payload = save_config_file(fid, content, bool(body.get("apply")))
        self._send(json.dumps(payload, ensure_ascii=False) + "\n",
                   "application/json; charset=utf-8", code)

    def do_POST(self):
        path = self.path.partition("?")[0]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            body = {}
        if path == "/api/settings":
            self._api_settings(body)
            return
        if path.startswith("/api/config-files/"):
            self._api_config_files(body, path.rsplit("/", 1)[-1])
            return
        if path == "/api/update":
            _api_update(self)
            return
        if path == "/api/vpn-archive":
            _api_vpn_archive(self, body)
            return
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
        if path == "/api/settings":
            self._api_settings()
            return
        if path == "/api/update-check":
            _api_update_check(self)
            return
        if path == "/api/system-command":
            _api_system_command(self)
            return
        if path == "/api/config-files":
            self._api_config_files()
            return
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
