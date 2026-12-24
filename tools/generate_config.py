#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PC-router: генератор конфигураций OpenWrt из config.env + config.secrets.env.

Один и тот же генератор используется:
  * при сборке образа OpenWrt (scripts/build-openwrt-image.sh) — результаты
    кладутся в overlay образа;
  * мастером настройки (scripts/setup-wizard.sh --check) — проверка до записи;
  * модульными тестами (tests/test_generate_config.py).

Режимы сети:
  routed  — STA-аплинк на главный роутер, NAT, своя подсеть LAN (по умолчанию).
  bridged — STA(WDS)+AP(WDS)+Ethernet в одном мосте, IP выдаёт главный роутер.
  wired   — кабель WAN (ETH_WAN) приоритетнее WiFi STA, AP+LAN за NAT.

Секреты (пароли WiFi/root/samba/filebrowser) попадают ТОЛЬКО в отдельный
файл out/etc/pc-router/secrets.env (рекомендуемый режим 0600) и в сгенерированные
UCI-конфигурации WiFi (OpenWrt хранит ключи там же — как в штатном LuCI).
В summary/README они не печатаются.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import sys
from pathlib import Path

VALID_MODES = ("routed", "bridged", "wired")

DEFAULTS = {
    "PC_ROUTER_MODE": "routed",
    "TIME_ZONE": "Europe/Amsterdam",
    "WIFI_COUNTRY": "NL",
    "LAN_IP": "192.168.5.1",
    "LAN_NETMASK": "255.255.255.0",
    "LAN_DHCP_START": "100",
    "LAN_DHCP_LIMIT": "150",
    "ETH_LAN": "eth0",
    "ETH_WAN": "",
    "AP_SSID": "PC-Router",
    "UPLINK_SSID": "",
    "WIFI_RADIO_FOR_AP": "radio0",
    "WIFI_RADIO_FOR_STA": "radio0",
    "WIFI_BAND": "5",
    "WIFI_CHANNEL": "auto",
    "WIFI_HTMODE": "auto",
    "STORAGE_DEVICE": "auto",
    "STORAGE_MOUNT": "/mnt/storage",
    "ENABLE_SAMBA": "0",
    "ENABLE_NFS": "0",
    "ENABLE_DLNA": "0",
    "ENABLE_FILEBROWSER": "0",
    "ENABLE_HOMEASSISTANT": "0",
    "ENABLE_ZIGBEE2MQTT": "0",
    # Основной роутер владельца: 192.168.0.1 / 192.168.0.0/24 (менять его адрес НЕ нужно)
    "UPLINK_CHANNEL": "auto",
    "UPLINK_SUBNET": "192.168.0.0/24",
    "LAN_GATEWAY": "192.168.0.1",
    "UPLINK_BAND": "auto",
    # Скорость: fast-path NAT, губернатор CPU, WiFi без энергосбережения, лимит CPU контейнеру HA
    "ENABLE_FLOW_OFFLOADING": "1",
    "CPU_GOVERNOR": "performance",
    "DISABLE_WIFI_POWERSAVE": "1",
    "HA_CPU_LIMIT": "",
    "UPDATE_GITHUB_REPO": "Elmortal/PC-router",
    # --- Удалённый доступ и сервисы в стиле Keenetic ---
    # WireGuard VPN-сервер включён по умолчанию; ключи генерируются на устройстве
    # при первом запуске (pc-router-vpn init), в образ ключи НЕ вшиваются.
    "ENABLE_VPN": "1",
    "VPN_PORT": "51820",
    "VPN_SUBNET": "10.66.0.0/24",
    # DDNS для стабильного адреса извне (DuckDNS или свой update_url). По умолчанию выкл:
    # нужен домен/токен (DDNS_TOKEN — секрет). См. docs/REMOTE_ACCESS.md.
    "ENABLE_DDNS": "0",
    "DDNS_DOMAIN": "",
    "DDNS_PROVIDER": "duckdns",
    "DDNS_UPDATE_URL": "",
    # Гостевая WiFi-сеть (изолирована: только интернет, без доступа к LAN). routed/wired.
    "ENABLE_GUEST_WIFI": "0",
    "GUEST_SSID": "PC-Router-Guest",
    "GUEST_IP": "192.168.6.1",
    "GUEST_NETMASK": "255.255.255.0",
    # Торрент-клиент Transmission (как у Keenetic): качает в <storage>/torrents.
    "ENABLE_TORRENT": "0",
    # Статистика трафика по устройствам (nlbwmon) — страница в LuCI.
    "ENABLE_TRAFFIC_STATS": "1",
    # UPnP (miniupnpd) на LAN.
    "ENABLE_UPNP": "0",
    # KeenDNS-аналог: frpc-клиент к собственному релею frp на вашем VPS.
    # Даёт доступ к HA/панели по порту VPS даже без публичного IP провайдера
    # (CGNAT не помеха: соединение исходящее). См. docs/REMOTE_ACCESS.md.
    "ENABLE_RELAY": "0",
    "FRP_SERVER_ADDR": "",
    "FRP_SERVER_PORT": "7000",
    "FRP_REMOTE_HA_PORT": "18123",
    "FRP_REMOTE_PANEL_PORT": "18080",
    # KeenDNS-аналог БЕЗ VPS: Cloudflare Tunnel. Токен туннеля из Zero Trust —
    # в секретах; маршруты home.example.com -> localhost:8123 настраиваются
    # в dashboard Cloudflare (туннель удалённо управляемый).
    "ENABLE_CLOUDFLARE": "0",
    # Локальный режим Cloudflare Tunnel (без Zero Trust и без карты): публичные
    # домены маршрутов; credentials JSON туннеля — в секретах
    # (CLOUDFLARE_CREDENTIALS_JSON). Если вместо этого задан токен — туннель
    # удалённо управляемый из Zero Trust dashboard (режим remote).
    "CLOUDFLARE_HOME_DOMAIN": "",
    "CLOUDFLARE_PANEL_DOMAIN": "",
    # Tailscale (полностью бесплатный Personal-план, без карты и без VPS):
    # mesh-VPN, MagicDNS-имя <hostname>.<tailnet>.ts.net. Authkey — в секретах
    # (необязателен: без него `tailscale up` печатает URL для входа из лога).
    # ADVERTISE_ROUTES: пусто = LAN-подсеть автоматически (режим routed),
    # "none" = маршруты не анонсировать, иначе явный список CIDR через запятую.
    "ENABLE_TAILSCALE": "1",
    "TAILSCALE_HOSTNAME": "pc-router",
    "TAILSCALE_ADVERTISE_ROUTES": "",
    # --- секреты ---
    "UPLINK_PASSWORD": "",
    "AP_PASSWORD": "",
    "ROOT_PASSWORD": "",
    "SAMBA_USER": "storage",
    "SAMBA_PASSWORD": "",
    "FILEBROWSER_ADMIN_USER": "admin",
    "FILEBROWSER_ADMIN_PASSWORD": "",
    "GUEST_PASSWORD": "",
    "DDNS_TOKEN": "",
    "FRP_TOKEN": "",
    "CLOUDFLARE_TUNNEL_TOKEN": "",
    "CLOUDFLARE_CREDENTIALS_JSON": "",
    "TAILSCALE_AUTHKEY": "",
}

SECRET_KEYS = (
    "UPLINK_PASSWORD",
    "AP_PASSWORD",
    "ROOT_PASSWORD",
    "SAMBA_PASSWORD",
    "FILEBROWSER_ADMIN_PASSWORD",
    "GUEST_PASSWORD",
    "DDNS_TOKEN",
    "FRP_TOKEN",
    "CLOUDFLARE_TUNNEL_TOKEN",
    "CLOUDFLARE_CREDENTIALS_JSON",
    "TAILSCALE_AUTHKEY",
)

HA_IMAGE = "ghcr.io/home-assistant/home-assistant:stable"
FILEBROWSER_IMAGE = "filebrowser/filebrowser:latest"
MOSQUITTO_IMAGE = "eclipse-mosquitto:2"
ZIGBEE2MQTT_IMAGE = "koenkk/zigbee2mqtt:latest"


class ConfigError(ValueError):
    pass


def parse_env_file(path: Path) -> dict:
    """Минимальный парсер KEY=VALUE: комментарии #, пустые строки, кавычки."""
    out = {}
    if not path.exists():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        # комментарии в конце незакавыченных значений не обрабатываем:
        # пароль может содержать # — и это его право.
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key] = value
    return out


def load_config(main_path: Path | None, secrets_path: Path | None) -> dict:
    cfg = dict(DEFAULTS)
    if main_path:
        cfg.update(parse_env_file(main_path))
    if secrets_path:
        cfg.update(parse_env_file(secrets_path))
    # Секреты могли случайно попасть и в основной файл — всё равно не теряем.
    return cfg


def truthy(v: str) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def uci_quote(value) -> str:
    """Экранирование значения для UCI: одинарные кавычки внутри удваиваем нельзя —
    в UCI строки в одинарных кавычках, кавычку заменяем на \\' стиль OpenWrt."""
    s = str(value).replace("\\", "\\\\").replace("'", "\\'")
    return "'" + s + "'"


def shell_quote(value) -> str:
    return "'" + str(value).replace("'", "'\\''") + "'"


def validate(cfg: dict, *, require_upyplink_secret: bool = True) -> list:
    """Возвращает список ошибок. Пустой список = конфигурация пригодна к сборке."""
    errors = []
    mode = cfg.get("PC_ROUTER_MODE", "routed")
    if mode not in VALID_MODES:
        errors.append(f"PC_ROUTER_MODE должен быть одним из {VALID_MODES}, получено {mode!r}")

    # LAN IP / маска / DHCP-пул
    try:
        lan_ip = ipaddress.ip_address(cfg["LAN_IP"])
        net = ipaddress.ip_network(f"{cfg['LAN_IP']}/{cfg['LAN_NETMASK']}", strict=False)
        if lan_ip != net.network_address and lan_ip not in net:
            errors.append("LAN_IP не принадлежит подсети LAN_NETMASK")
        if str(net.network_address) == cfg["LAN_IP"] or str(net.broadcast_address) == cfg["LAN_IP"]:
            errors.append("LAN_IP совпадает с адресом сети или broadcast")
    except ValueError as e:
        errors.append(f"Некорректные LAN_IP/LAN_NETMASK: {e}")
        net = None
    try:
        start = int(cfg["LAN_DHCP_START"])
        limit = int(cfg["LAN_DHCP_LIMIT"])
        if start < 1 or limit < 1 or start + limit > 254:
            errors.append("DHCP-пул выходит за пределы подсети /24 (проверьте START/LIMIT)")
    except (TypeError, ValueError):
        errors.append("LAN_DHCP_START/LAN_DHCP_LIMIT должны быть числами")

    # WiFi-имена и пароли (WPA2 требует длину ключа от 8 до 63 символов)
    if not cfg.get("AP_SSID"):
        errors.append("Не задан AP_SSID (имя WiFi-точки этого ПК)")
    if mode in ("routed", "bridged") and not cfg.get("UPLINK_SSID"):
        errors.append("Не задан UPLINK_SSID (WiFi главного роутера) — без него аплинк не заработает")
    ap_pw = cfg.get("AP_PASSWORD", "")
    if not ap_pw:
        errors.append("AP_PASSWORD пуст: задан WPA2 (psk2), без пароля точка доступа не поднимется. Задайте пароль >= 8 символов в config.secrets.env")
    elif not (8 <= len(ap_pw) <= 63):
        errors.append(f"AP_PASSWORD должен быть 8..63 символов (WPA2), сейчас {len(ap_pw)}")
    up_pw = cfg.get("UPLINK_PASSWORD", "")
    if require_upyplink_secret and cfg.get("UPLINK_SSID") and up_pw and not (8 <= len(up_pw) <= 63):
        errors.append(f"UPLINK_PASSWORD должен быть 8..63 символов (WPA2), сейчас {len(up_pw)}")

    band = str(cfg.get("WIFI_BAND", "5")).strip().lower()
    if band not in ("5", "2.4", "2g", "5g", "auto"):
        errors.append(f"WIFI_BAND должен быть 5, 2.4 или auto, получено {band!r}")
    channel = str(cfg.get("WIFI_CHANNEL", "auto")).strip().lower()
    if channel != "auto":
        try:
            ch = int(channel)
            if not (1 <= ch <= 165):
                errors.append(f"WIFI_CHANNEL вне диапазона: {ch}")
        except ValueError:
            errors.append(f"WIFI_CHANNEL должен быть auto или числом: {channel!r}")

    if mode == "wired" and not cfg.get("ETH_WAN"):
        errors.append("Режим wired требует ETH_WAN (второй Ethernet-порт под кабель к главному роутеру)")
    if cfg.get("ETH_WAN") and cfg.get("ETH_WAN") == cfg.get("ETH_LAN"):
        errors.append("ETH_LAN и ETH_WAN совпадают — укажите разные порты")

    for radio_key in ("WIFI_RADIO_FOR_AP", "WIFI_RADIO_FOR_STA"):
        if not re.fullmatch(r"radio\d+", str(cfg.get(radio_key, ""))):
            errors.append(f"{radio_key} должен быть вида radio0/radio1, получено {cfg.get(radio_key)!r}")

    up_channel = str(cfg.get("UPLINK_CHANNEL", "auto")).strip().lower()
    if up_channel != "auto" and up_channel != "":
        try:
            uch = int(up_channel)
            if not (1 <= uch <= 165):
                errors.append(f"UPLINK_CHANNEL вне диапазона: {uch}")
        except ValueError:
            errors.append(f"UPLINK_CHANNEL должен быть auto или числом: {up_channel!r}")
    up_band = str(cfg.get("UPLINK_BAND", "auto")).strip().lower()
    if up_band not in ("5", "2.4", "2g", "5g", "auto"):
        errors.append(f"UPLINK_BAND должен быть 5, 2.4 или auto, получено {up_band!r}")
    if cfg.get("LAN_GATEWAY"):
        try:
            ipaddress.ip_address(cfg["LAN_GATEWAY"])
        except ValueError:
            errors.append(f"LAN_GATEWAY должен быть IPv4-адресом: {cfg['LAN_GATEWAY']!r}")
    # Bridged со статическим шлюзом осмыслен, только если LAN_IP и LAN_GATEWAY —
    # адреса одной (главной) подсети: иначе шлюз недостижим и сеть не поднимется.
    if mode == "bridged" and cfg.get("LAN_GATEWAY") and net is not None:
        try:
            gw = ipaddress.ip_address(cfg["LAN_GATEWAY"])
            if gw not in net:
                errors.append(
                    f"Режим bridged: LAN_GATEWAY {gw} не входит в подсеть LAN_IP/LAN_NETMASK ({net}). "
                    f"Для главного роутера 192.168.0.1 укажите LAN_IP свободным адресом той же подсети, "
                    f"например 192.168.0.2 при LAN_NETMASK 255.255.255.0 (или очистите LAN_GATEWAY для alias-варианта)."
                )
            if str(gw) == str(cfg["LAN_IP"]):
                errors.append("LAN_IP совпадает с LAN_GATEWAY — укажите другой свободный адрес для PC-router")
        except ValueError:
            pass  # некорректный IP уже reported выше
    if cfg.get("UPLINK_SUBNET"):
        try:
            up_net = ipaddress.ip_network(cfg["UPLINK_SUBNET"], strict=False)
            if mode != "bridged" and net is not None and up_net.overlaps(net):
                errors.append(f"LAN ({net}) пересекается с подсетью главного роутера UPLINK_SUBNET={up_net} — в routed-режиме выберите другую LAN_IP; в bridged это допустимо только если LAN полностью внутри подсети главного роутера")
        except ValueError as e:
            errors.append(f"UPLINK_SUBNET некорректна: {e}")

    upd_repo = str(cfg.get("UPDATE_GITHUB_REPO", "")).strip()
    if upd_repo and not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", upd_repo):
        errors.append(f"UPDATE_GITHUB_REPO должен быть вида owner/repo, получено {upd_repo!r}")
    mount = cfg.get("STORAGE_MOUNT", "/mnt/storage")
    if not str(mount).startswith("/mnt/"):
        errors.append(f"STORAGE_MOUNT должен быть под /mnt/, получено {mount!r}")

    # WireGuard VPN
    vpn_net = None
    if truthy(cfg.get("ENABLE_VPN", "0")):
        try:
            port = int(str(cfg.get("VPN_PORT", "51820")).strip())
            if not (1 <= port <= 65535):
                raise ValueError
        except (TypeError, ValueError):
            errors.append(f"VPN_PORT должен быть числом 1..65535, получено {cfg.get('VPN_PORT')!r}")
        try:
            vpn_net = ipaddress.ip_network(str(cfg.get("VPN_SUBNET", "")).strip(), strict=False)
            if vpn_net.version != 4 or vpn_net.prefixlen > 30:
                errors.append(f"VPN_SUBNET должна быть IPv4-подсетью не уже /30, получено {cfg.get('VPN_SUBNET')!r}")
            elif net is not None and vpn_net.overlaps(net):
                errors.append(f"VPN_SUBNET ({vpn_net}) пересекается с LAN ({net}) — туннельные адреса должны быть отдельной подсетью")
        except ValueError as e:
            errors.append(f"VPN_SUBNET некорректна: {e}")
    # DDNS
    if truthy(cfg.get("ENABLE_DDNS", "0")):
        provider = str(cfg.get("DDNS_PROVIDER", "duckdns")).strip().lower()
        domain = str(cfg.get("DDNS_DOMAIN", "")).strip()
        if provider not in ("duckdns", "custom"):
            errors.append(f"DDNS_PROVIDER должен быть duckdns или custom, получено {provider!r}")
        if provider == "duckdns":
            if not re.fullmatch(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?", domain):
                errors.append("DDNS_DOMAIN для DuckDNS: только поддомен (буквы/цифры/дефис, без .duckdns.org)")
            if not cfg.get("DDNS_TOKEN"):
                errors.append("DDNS_TOKEN пуст: токен DuckDNS нужен в config.secrets.env (см. docs/REMOTE_ACCESS.md)")
        elif provider == "custom":
            url = str(cfg.get("DDNS_UPDATE_URL", "")).strip()
            if not domain:
                errors.append("DDNS_DOMAIN пуст для провайдера custom")
            if not url or "[DOMAIN]" not in url:
                errors.append("DDNS_UPDATE_URL (custom) должен содержать плейсхолдер [DOMAIN] (поддерживаются также [IP]/[PASSWORD]/[USERNAME])")
    # Гостевая WiFi
    if truthy(cfg.get("ENABLE_GUEST_WIFI", "0")):
        if mode == "bridged":
            errors.append("ENABLE_GUEST_WIFI в режиме bridged не поддерживается: гостевая сеть не изолируется от LAN. Выберите режим routed или wired")
        gpw = cfg.get("GUEST_PASSWORD", "") or ""
        if gpw and not (8 <= len(gpw) <= 63):
            errors.append(f"GUEST_PASSWORD должен быть 8..63 символов (WPA2) или пустым (открытая гостевая сеть), сейчас {len(gpw)}")
        try:
            gnet = ipaddress.ip_network(f"{cfg['GUEST_IP']}/{cfg['GUEST_NETMASK']}", strict=False)
            gip = ipaddress.ip_address(str(cfg["GUEST_IP"]).strip())
            if gip == gnet.network_address or gip == gnet.broadcast_address:
                errors.append("GUEST_IP совпадает с адресом сети или broadcast гостевой подсети")
            if net is not None and gnet.overlaps(net):
                errors.append(f"Гостевая подсеть ({gnet}) пересекается с LAN ({net}) — выберите другой GUEST_IP")
            if vpn_net is not None and gnet.overlaps(vpn_net):
                errors.append(f"Гостевая подсеть ({gnet}) пересекается с VPN_SUBNET ({vpn_net})")
        except (ValueError, KeyError) as e:
            errors.append(f"Некорректные GUEST_IP/GUEST_NETMASK: {e}")

    # Релей frp (KeenDNS-аналог на своём VPS)
    if truthy(cfg.get("ENABLE_RELAY", "0")):
        addr = str(cfg.get("FRP_SERVER_ADDR", "")).strip()
        if not re.fullmatch(r"[A-Za-z0-9._-]+", addr or ""):
            errors.append(f"FRP_SERVER_ADDR должен быть hostname или IP вашего VPS, получено {addr!r}")
        if not cfg.get("FRP_TOKEN"):
            errors.append("FRP_TOKEN пуст: задайте секретный токен frp в config.secrets.env (он же — на сервере frps)")
        relay_ports = {}
        for pk in ("FRP_SERVER_PORT", "FRP_REMOTE_HA_PORT", "FRP_REMOTE_PANEL_PORT"):
            try:
                pv = int(str(cfg.get(pk, "")).strip())
                if not (1 <= pv <= 65535):
                    raise ValueError
                relay_ports[pk] = pv
            except (TypeError, ValueError):
                errors.append(f"{pk} должен быть числом 1..65535, получено {cfg.get(pk)!r}")
        if relay_ports.get("FRP_REMOTE_HA_PORT") == relay_ports.get("FRP_REMOTE_PANEL_PORT") and "FRP_REMOTE_HA_PORT" in relay_ports:
            errors.append("FRP_REMOTE_HA_PORT и FRP_REMOTE_PANEL_PORT должны различаться")

    # Cloudflare Tunnel (KeenDNS-аналог без VPS): remote (токен Zero Trust)
    # или local (credentials JSON, без Zero Trust и без карты)
    if truthy(cfg.get("ENABLE_CLOUDFLARE", "0")):
        _tok = str(cfg.get("CLOUDFLARE_TUNNEL_TOKEN", "")).strip()
        _cred_raw = str(cfg.get("CLOUDFLARE_CREDENTIALS_JSON", "")).strip()
        if _tok and _cred_raw:
            errors.append("Задан и CLOUDFLARE_TUNNEL_TOKEN, и CLOUDFLARE_CREDENTIALS_JSON: укажите только один режим туннеля (remote по токену ИЛИ local по credentials JSON)")
        elif _cred_raw:
            _cred, _cerr = parse_cloudflare_credentials(_cred_raw)
            if _cerr:
                errors.append(_cerr)
            for _dk in ("CLOUDFLARE_HOME_DOMAIN", "CLOUDFLARE_PANEL_DOMAIN"):
                _dv = str(cfg.get(_dk, "")).strip()
                if not re.fullmatch(r"[A-Za-z0-9.-]+\.[A-Za-z]{2,}", _dv or ""):
                    errors.append(f"{_dk} должен быть публичным доменом вида home.example.com (локальный режим туннеля), получено {_dv!r}")
        elif len(_tok) < 20:
            errors.append("CLOUDFLARE_TUNNEL_TOKEN пуст или слишком короткий и нет CLOUDFLARE_CREDENTIALS_JSON: либо вставьте токен туннеля из Cloudflare Zero Trust (Networks -> Tunnels -> Install connector), либо credentials JSON локального туннеля (cloudflared tunnel create на вашем ПК, без Zero Trust) в config.secrets.env")

    # Tailscale (бесплатный Personal-план; authkey необязателен — есть интерактивный вход по URL из лога)
    if truthy(cfg.get("ENABLE_TAILSCALE", "1")):
        _hn = str(cfg.get("TAILSCALE_HOSTNAME", "")).strip()
        if not re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?", _hn or ""):
            errors.append(f"TAILSCALE_HOSTNAME должен быть DNS-меткой (буквы/цифры/дефис), получено {_hn!r}")
        _ak = str(cfg.get("TAILSCALE_AUTHKEY", "")).strip()
        if _ak and not _ak.startswith("tskey-auth-"):
            errors.append("TAILSCALE_AUTHKEY не похож на auth-key Tailscale (ожидается префикс tskey-auth-): админка -> Settings -> Keys -> Generate auth key")
        _ar = str(cfg.get("TAILSCALE_ADVERTISE_ROUTES", "")).strip()
        if _ar and _ar != "none":
            for _one in _ar.split(","):
                _one = _one.strip()
                if not re.fullmatch(r"(\d{1,3}\.){3}\d{1,3}/\d{1,2}", _one or ""):
                    errors.append(f"TAILSCALE_ADVERTISE_ROUTES: неверный CIDR {_one!r} (пример: 192.168.5.0/24, или none)")

    if cfg.get("ENABLE_ZIGBEE2MQTT") == "1" and not truthy(cfg.get("ENABLE_HOMEASSISTANT", "0")):
        errors.append("ENABLE_ZIGBEE2MQTT=1 требует ENABLE_HOMEASSISTANT=1")
    return errors


# ─────────────────────────主义генераторы секций UCI ─────────────────────────

def wifi_band_htmode(cfg: dict):
    """(band, htmode, default_channel) по WIFI_BAND/WIFI_HTMODE/WIFI_CHANNEL."""
    band_raw = str(cfg.get("WIFI_BAND", "5")).strip().lower()
    ht = str(cfg.get("WIFI_HTMODE", "auto")).strip()
    channel = str(cfg.get("WIFI_CHANNEL", "auto")).strip().lower()
    if band_raw in ("2.4", "2g"):
        band, auto_ht, default_ch = "2g", "HT40", "6"
    elif band_raw in ("5", "5g", "auto"):
        band, auto_ht, default_ch = "5g", "VHT80", "36"
    else:
        band, auto_ht, default_ch = "5g", "VHT80", "36"
    if ht.lower() == "auto" or not ht:
        ht = auto_ht
    if channel == "auto":
        # Одна радиоточка AP+STA обязана работать на канале аплинка: если владелец
        # указал канал главного роутера — это приоритетнее нашей "36 по умолчанию".
        up_ch = str(cfg.get("UPLINK_CHANNEL", "auto")).strip().lower()
        same_radio = cfg.get("WIFI_RADIO_FOR_AP") == cfg.get("WIFI_RADIO_FOR_STA")
        if same_radio and up_ch.isdigit():
            channel = up_ch
        else:
            channel = default_ch
    return band, ht, channel




def uplink_band_htmode_channel(cfg: dict):
    """(band, htmode, channel) для СТАНЦИИ аплинка отдельной второй радиокарты.

    При одной радиоточке станция делит band/channel с AP (см. wifi_band_htmode),
    эта функция используется только когда STA на radio1: тогда аплинк можно
    держать на своём канале/диапазоне (ключ к скорости репитера).
    """
    band_raw = str(cfg.get("UPLINK_BAND", "auto")).strip().lower()
    if band_raw in ("2.4", "2g"):
        band, ht, default_ch = "2g", "HT20", "6"
    elif band_raw in ("5", "5g"):
        band, ht, default_ch = "5g", "VHT80", "149"
    else:  # auto — тот же диапазон, что и у AP
        return wifi_band_htmode(cfg)
    up_ch = str(cfg.get("UPLINK_CHANNEL", "auto")).strip().lower()
    channel = up_ch if up_ch.isdigit() else default_ch
    return band, ht, channel

def wifi_encryption_lines(password: str) -> str:
    """Строки encryption/key для wifi-iface. Пустой пароль = открытая сеть (none)."""
    if password:
        return f"\toption encryption 'psk2'\n\toption key {uci_quote(password)}\n"
    return "\toption encryption 'none'\n"

def gen_wireless(cfg: dict) -> str:
    mode = cfg["PC_ROUTER_MODE"]
    band, htmode, channel = wifi_band_htmode(cfg)
    ap_radio = cfg["WIFI_RADIO_FOR_AP"]
    sta_radio = cfg["WIFI_RADIO_FOR_STA"]
    sta_network = "lan" if mode == "bridged" else "wwan"
    wds_ap = "\toption wds '1'\n" if mode == "bridged" else ""
    wds_sta = "\toption wds '1'\n" if mode == "bridged" else ""
    country = cfg.get("WIFI_COUNTRY") or "NL"

    up_band, up_htmode, up_channel = uplink_band_htmode_channel(cfg)
    same_radio = ap_radio == sta_radio

    def device_section(radio, b, h, c):
        return (
            f"config wifi-device '{radio}'\n"
            f"\toption type 'mac80211'\n"
            f"\toption channel '{c}'\n"
            f"\toption band '{b}'\n"
            f"\toption htmode '{h}'\n"
            f"\toption country '{country}'\n"
            f"\toption disabled '0'\n"
        )

    parts = []
    # Одна радиоточка: параметры только AP (STA делит канал/диапазон с AP физически).
    # Две радио: STA-радио получает СВОИ band/htmode/channel аплинка — это даёт
    # почти полную скорость репитера при непересекающихся каналах (напр. AP 36, STA 149).
    parts.append(device_section(ap_radio, band, htmode, channel))
    if not same_radio:
        parts.append(device_section(sta_radio, up_band, up_htmode, up_channel))
    parts.append(
        "config wifi-iface 'ap'\n"
        f"\toption device '{ap_radio}'\n"
        "\toption mode 'ap'\n"
        "\toption network 'lan'\n"
        f"\toption ssid {uci_quote(cfg.get('AP_SSID',''))}\n"
        + wifi_encryption_lines(cfg.get('AP_PASSWORD',''))
        + "\toption isolate '0'\n"
        + "\toption wmm '1'\n"
        + wds_ap
    )
    if mode != "wired" or cfg.get("UPLINK_SSID"):
        parts.append(
            "config wifi-iface 'sta'\n"
            f"\toption device '{sta_radio}'\n"
            "\toption mode 'sta'\n"
            f"\toption network '{sta_network}'\n"
            f"\toption ssid {uci_quote(cfg.get('UPLINK_SSID',''))}\n"
            + wifi_encryption_lines(cfg.get('UPLINK_PASSWORD',''))
            + wds_sta
            + "\toption wmm '1'\n"
            + "\toption disabled '0'\n"
        )
    if truthy(cfg.get("ENABLE_GUEST_WIFI", "0")):
        # Гостевая точка на той же радиоточке AP, но в отдельной сети 'guest'
        # с изоляцией клиентов (isolate) и без доступа к LAN (firewall gen_firewall).
        parts.append(
            "config wifi-iface 'guest'\n"
            f"\toption device '{ap_radio}'\n"
            "\toption mode 'ap'\n"
            "\toption network 'guest'\n"
            f"\toption ssid {uci_quote(cfg.get('GUEST_SSID', 'PC-Router-Guest'))}\n"
            + wifi_encryption_lines(cfg.get('GUEST_PASSWORD', ''))
            + "\toption isolate '1'\n"
            + "\toption wmm '1'\n"
        )
    # если AP и STA на разных радио — второму радио тоже нужен разумный band/channel (уже есть)
    return "\n".join(p.rstrip("\n") for p in parts) + "\n"


def gen_network(cfg: dict) -> str:
    mode = cfg["PC_ROUTER_MODE"]
    eth_lan = cfg.get("ETH_LAN") or "eth0"
    eth_wan = cfg.get("ETH_WAN") or ""
    ihes = []
    ihes.append(
        "config interface 'loopback'\n"
        "\toption device 'lo'\n"
        "\toption proto 'static'\n"
        "\toption ipaddr '127.0.0.1'\n"
        "\toption netmask '255.0.0.0'\n"
    )
    if mode == "bridged":
        if cfg.get("LAN_GATEWAY"):
            # Предпочтительный вариант: статический управляющий IP в подсети главного
            # роутера + шлюз/DNS главным роутером (классический dumb AP).
            ihes.append(
                "config interface 'lan'\n"
                "\toption device 'br-lan'\n"
                "\toption proto 'static'\n"
                f"\toption ipaddr '{cfg['LAN_IP']}'\n"
                f"\toption netmask '{cfg['LAN_NETMASK']}'\n"
                f"\toption gateway '{cfg['LAN_GATEWAY']}'\n"
                f"\tlist dns '{cfg['LAN_GATEWAY']}'\n"
                "\n"
                "config device\n"
                "\toption name 'br-lan'\n"
                "\toption type 'bridge'\n"
                f"\tlist ports '{eth_lan}'\n"
            )
        else:
            ihes.append(
                "config interface 'lan'\n"
                "\toption device 'br-lan'\n"
                "\toption proto 'dhcp'\n"
                "\n"
                "config device\n"
                "\toption name 'br-lan'\n"
                "\toption type 'bridge'\n"
                f"\tlist ports '{eth_lan}'\n"
                "\n"
                "# Постоянный управляющий IP (независимо от DHCP главного роутера)\n"
                "config interface 'lan_alias'\n"
                "\toption device 'br-lan'\n"
                "\toption proto 'static'\n"
                f"\toption ipaddr '{cfg['LAN_IP']}'\n"
                f"\toption netmask '{cfg['LAN_NETMASK']}'\n"
            )
    else:
        ihes.append(
            "config interface 'lan'\n"
            "\toption device 'br-lan'\n"
            "\toption proto 'static'\n"
            f"\toption ipaddr '{cfg['LAN_IP']}'\n"
            f"\toption netmask '{cfg['LAN_NETMASK']}'\n"
            "\n"
            "config device\n"
            "\toption name 'br-lan'\n"
            "\toption type 'bridge'\n"
            f"\tlist ports '{eth_lan}'\n"
        )
    if mode == "wired":
        ihes.append(
            "config interface 'wan'\n"
            f"\toption device '{eth_wan}'\n"
            "\toption proto 'dhcp'\n"
            "\toption metric '10'\n"
        )
        if cfg.get("UPLINK_SSID"):
            ihes.append(
                "config interface 'wwan'\n"
                "\toption proto 'dhcp'\n"
                "\toption metric '100'\n"
            )
    elif mode == "routed":
        ihes.append(
            "config interface 'wwan'\n"
            "\toption proto 'dhcp'\n"
            "\toption metric '100'\n"
        )
    if truthy(cfg.get("ENABLE_VPN", "0")):
        # WireGuard: приватный ключ НЕ вшивается в образ — его создаёт
        # pc-router-vpn init при первом запуске на устройстве (и снимает disabled).
        vpn_prefix = ipaddress.ip_network(str(cfg.get("VPN_SUBNET", "10.66.0.0/24")).strip(), strict=False).prefixlen
        ihes.append(
            "config interface 'wg0'\n"
            "\toption proto 'wireguard'\n"
            "\toption disabled '1'\n"
            f"\toption listen_port '{cfg.get('VPN_PORT', '51820')}'\n"
            f"\tlist addresses '{vpn_server_ip(cfg)}/{vpn_prefix}'\n"
        )
    if truthy(cfg.get("ENABLE_GUEST_WIFI", "0")):
        ihes.append(
            "config interface 'guest'\n"
            "\toption proto 'static'\n"
            f"\toption ipaddr '{cfg.get('GUEST_IP', '192.168.6.1')}'\n"
            f"\toption netmask '{cfg.get('GUEST_NETMASK', '255.255.255.0')}'\n"
        )
    if truthy(cfg.get("ENABLE_TAILSCALE", "1")):
        # Tailscale: tailscaled сам управляет адресами tailscale0; UCI-секция нужна
        # только для привязки к firewall-зоне 'tailscale' (см. gen_firewall).
        ihes.append(
            "config interface 'tailscale'\n"
            "\toption proto 'none'\n"
            "\toption device 'tailscale0'\n"
        )
    # IPv6 на WAN включаем только в wired-режиме; в остальных — интерфейс отключён,
    # чтобы dhcpv6 случайно не перехватил wwan/lan.
    if mode == "wired":
        ihes.append(
            "config interface 'wan6'\n"
            "\toption device '@wan'\n"
            "\toption proto 'dhcpv6'\n"
        )
    else:
        ihes.append(
            "config interface 'wan6'\n"
            "\toption device '@wan'\n"
            "\toption proto 'dhcpv6'\n"
            "\toption disabled '1'\n"
        )
    return "\n".join(p.rstrip("\n") for p in ihes) + "\n"


def gen_dhcp(cfg: dict) -> str:
    mode = cfg["PC_ROUTER_MODE"]
    ignore = "1" if mode == "bridged" else "0"
    out = (
        "config dnsmasq\n"
        "\toption domainneeded '1'\n"
        "\toption boguspriv '1'\n"
        "\toption filterwinmac '0'\n"
        "\toption localise_queries '1'\n"
        "\toption rebind_protection '1'\n"
        "\toption rebind_localhost '1'\n"
        "\toption local '/lan/'\n"
        "\toption domain 'lan'\n"
        "\toption expandhosts '1'\n"
        "\toption cachesize '1000'\n"
        "\toption nonegcache '0'\n"
        "\toption authoritative '1'\n"
        "\toption readethers '1'\n"
        "\toption leasefile '/tmp/dhcp.leases'\n"
        "\toption resolvfile '/tmp/resolv.conf.d/resolv.conf.auto'\n"
        "\t#list server '8.8.8.8'\n"
        "\n"
        "config dhcp 'lan'\n"
        "\toption interface 'lan'\n"
        f"\toption ignore '{ignore}'\n"
        f"\toption start '{cfg['LAN_DHCP_START']}'\n"
        f"\toption limit '{cfg['LAN_DHCP_LIMIT']}'\n"
        "\toption leasetime '12h'\n"
        "\toption dhcpv4 'server'\n"
        "\n"
        "config dhcp 'wan'\n"
        "\toption interface 'wan'\n"
        "\toption ignore '1'\n"
    )
    if truthy(cfg.get("ENABLE_GUEST_WIFI", "0")):
        out += (
            "\n"
            "config dhcp 'guest'\n"
            "\toption interface 'guest'\n"
            "\toption ignore '0'\n"
            "\toption start '100'\n"
            "\toption limit '150'\n"
            "\toption leasetime '12h'\n"
            "\toption dhcpv4 'server'\n"
        )
    return out



def gen_firewall(cfg: dict) -> str:
    mode = cfg["PC_ROUTER_MODE"]
    flow_lines = ""
    if truthy(cfg.get("ENABLE_FLOW_OFFLOADING", "1")):
        # Fast-path через flowtable: NAT для установленных соединений идёт мимо
        # полного netfilter-обхода — на слабом CPU это главный прирост скорости.
        flow_lines = "\toption flow_offloading '1'\n\toption flow_offloading_hw '1'\n"
    parts = [
        "config defaults\n"
        "\toption syn_flood '1'\n"
        "\toption input 'REJECT'\n"
        "\toption output 'ACCEPT'\n"
        "\toption forward 'REJECT'\n"
        + flow_lines
        + "\toption fullcone '0'\n",
        "config zone\n"
        "\toption name 'lan'\n"
        "\tlist network 'lan'\n"
        + ("\tlist network 'lan_alias'\n" if mode == "bridged" and not cfg.get("LAN_GATEWAY") else "")
        + ("\tlist network 'wg0'\n" if truthy(cfg.get("ENABLE_VPN", "0")) else "")
        + "\toption input 'ACCEPT'\n"
        "\toption output 'ACCEPT'\n"
        "\toption forward 'ACCEPT'\n",
    ]
    if truthy(cfg.get("ENABLE_TAILSCALE", "1")):
        # Зона tailscale: сервисы роутера и маршруты в LAN с tailnet. Без неё пакеты
        # с tailscale0 резались политикой REJECT, хотя tailscaled был жив и "подключён".
        parts.append(
            "config zone\n"
            "\toption name 'tailscale'\n"
            "\tlist network 'tailscale'\n"
            "\toption input 'ACCEPT'\n"
            "\toption output 'ACCEPT'\n"
            "\toption forward 'ACCEPT'\n"
        )
        parts.append("config forwarding\n\toption src 'tailscale'\n\toption dest 'lan'\n")
        parts.append("config forwarding\n\toption src 'lan'\n\toption dest 'tailscale'\n")
    if mode != "bridged":
        nets = []
        if mode == "wired":
            nets.append("wan")
        if cfg.get("UPLINK_SSID") or mode in ("routed", "wired"):
            nets.append("wwan")
        parts.append(
            "config zone\n"
            "\toption name 'wan'\n"
            f"\tlist network {uci_quote(' '.join(nets))}\n"
            "\toption input 'REJECT'\n"
            "\toption output 'ACCEPT'\n"
            "\toption forward 'REJECT'\n"
            "\toption masq '1'\n"
            "\toption mtu_fix '1'\n"
        )
        parts.append("config forwarding\n\toption src 'lan'\n\toption dest 'wan'\n")
        # Сервисы самого роутера (LuCI/HA/FileBrowser/Samba/SSH) доступны и из
        # главной сети — иначе из сети главного роутера к HA не достучаться.
        # В routed-режиме это осознанное правило домашней сети; порты указаны явно.
        # NB: без option dest — это INPUT-правило для сервисов самого роутера.
        # С dest lan это был бы FORWARD, и пакеты к локально опубликованным
        # LuCI/HA/FileBrowser из главной сети резались бы политикой wan INPUT.
        parts.append(
            "config rule\n"
            "\toption name 'PC-router services from uplink'\n"
            "\toption src 'wan'\n"
            "\toption proto 'tcp'\n"
            "\toption dest_port '22 80 443 445 8123 8082 8080'\n"
            "\toption target 'ACCEPT'\n"
        )
        parts.append(
            "config rule\n"
            "\toption name 'Allow-DHCP-Renew'\n"
            "\toption src 'wan'\n"
            "\toption proto 'udp'\n"
            "\toption dest_port '68'\n"
            "\toption target 'ACCEPT'\n"
        )
    else:
        # bridged: отдельной wan-зоны нет (STA/WDS в мосте lan). Правила ниже
        # относятся к поведения по умолчанию и не критичны, но держим wan-зону
        # пустой только если сеть wan появится у пользователя вручную.
        parts.append(
            "config zone\n"
            "\toption name 'wan'\n"
            "\tlist network 'wan'\n"
            "\toption input 'REJECT'\n"
            "\toption output 'ACCEPT'\n"
            "\toption forward 'REJECT'\n"
            "\toption masq '1'\n"
            "\toption mtu_fix '1'\n"
        )
    parts.append(
        "config rule\n"
        "\toption name 'Allow-Ping'\n"
        "\toption src 'wan'\n"
        "\toption proto 'icmp'\n"
        "\toption icmp_type 'echo-request'\n"
        "\toption target 'ACCEPT'\n"
    )
    if truthy(cfg.get("ENABLE_GUEST_WIFI", "0")):
        # Гостевая зона: только интернет (forward в wan), к LAN и сервисам роутера
        # доступа нет (input REJECT, кроме DHCP/DNS ниже); клиенты изолированы (isolate).
        parts.append(
            "config zone\n"
            "\toption name 'guest'\n"
            "\tlist network 'guest'\n"
            "\toption input 'REJECT'\n"
            "\toption output 'ACCEPT'\n"
            "\toption forward 'REJECT'\n"
            + ("\toption masq '1'\n" if mode == "bridged" else "")
        )
        parts.append(
            "config rule\n"
            "\toption name 'Guest-DHCP'\n"
            "\toption src 'guest'\n"
            "\toption proto 'udp'\n"
            "\toption dest_port '67'\n"
            "\toption target 'ACCEPT'\n"
        )
        parts.append(
            "config rule\n"
            "\toption name 'Guest-DNS'\n"
            "\toption src 'guest'\n"
            "\toption proto 'tcpudp'\n"
            "\toption dest_port '53'\n"
            "\toption target 'ACCEPT'\n"
        )
        if mode != "bridged":
            parts.append(
                "config forwarding\n"
                "\toption src 'guest'\n"
                "\toption dest 'wan'\n"
            )
    parts.append(
        "config include 'pc-router-extra'\n"
        "\toption type 'script'\n"
        "\toption path '/etc/firewall.pc-router'\n"
        "\toption reload '1'\n"
    )
    return "\n".join(p.rstrip("\n") for p in parts) + "\n"


def _cidr_of(ip: str, netmask: str) -> str:
    """'192.168.5.1' + '255.255.255.0' -> '192.168.5.0/24'."""
    net = ipaddress.ip_network(f"{ip}/{netmask}", strict=False)
    return f"{net.network_address}/{net.prefixlen}"


def vpn_server_ip(cfg: dict) -> str:
    """Первый адрес VPN-подсети — адрес сервера (клиентам .2, .3, ...)."""
    net = ipaddress.ip_network(str(cfg.get("VPN_SUBNET", "10.66.0.0/24")).strip(), strict=False)
    return str(net.network_address + 1)


def gen_samba(cfg: dict) -> str:
    user = cfg.get("SAMBA_USER") or "storage"
    guest = "yes" if not cfg.get("SAMBA_PASSWORD") else "no"
    valid = "" if guest == "yes" else f"\toption valid_users '{user}'\n"
    return (
        "config samba4 'global'\n"
        "\toption workgroup 'WORKGROUP'\n"
        "\toption charset 'UTF-8'\n"
        "\toption manglednames '0'\n"
        "\toption netbiosname 'PC-ROUTER'\n"
        "\n"
        "config sambashare 'storage'\n"
        "\toption name 'storage'\n"
        f"\toption path '{cfg.get('STORAGE_MOUNT','/mnt/storage')}'\n"
        "\toption read_only 'no'\n"
        f"\toption guest_ok '{guest}'\n"
        + valid
        + "\toption create_mask '0660'\n"
        "\toption directory_mask '0770'\n"
        "\toption force_user 'storage'\n"
        "\toption force_group 'storage'\n"
    )


def gen_nfs_exports(cfg: dict) -> str:
    try:
        net = ipaddress.ip_network(f"{cfg['LAN_IP']}/{cfg['LAN_NETMASK']}", strict=False)
        subnet = str(net.network_address) + "/" + str(net.prefixlen)
    except Exception:
        subnet = "192.168.5.0/24"
    return f"{cfg.get('STORAGE_MOUNT','/mnt/storage')} {subnet}(rw,sync,no_subtree_wrapping,root_squash)\n"



def gen_minidlna(cfg: dict) -> str:
    mount = cfg.get("STORAGE_MOUNT", "/mnt/storage")
    return (
        "config minidlna 'global'\n"
        "\toption enabled '1'\n"
        f"\tlist mediadir '{mount}/shared'\n"
        f"\tlist mediadir '{mount}'\n"
        f"\toption db_dir '{mount}/.minidlna'\n"
        "\toption root_container 'B'\n"
        "\toption inotify '1'\n"
        "\toption notify_interval '900'\n"
        "\toption friendly_name 'PC-router DLNA'\n"
        "\toption album_art_names 'Cover.jpg/cover.jpg/AlbumArtSmall.jpg/AlbumArt.jpg'\n"
    )

def gen_frp_toml(cfg: dict) -> str:
    """Конфиг frpc (KeenDNS-аналог): исходящий туннель к релею frps на вашем VPS.
    Проксируются только Home Assistant и панель (LuCI наружу не выставляется)."""
    def q(v):
        return json.dumps(str(v))
    return (
        "# Сгенерировано tools/generate_config.py — frpc к собственному релею (VPS).\n"
        f"serverAddr = {q(cfg.get('FRP_SERVER_ADDR', ''))}\n"
        f"serverPort = {int(str(cfg.get('FRP_SERVER_PORT', '7000')).strip() or 7000)}\n"
        'auth.method = "token"\n'
        f"auth.token = {q(cfg.get('FRP_TOKEN', ''))}\n"
        "\n"
        "[[proxies]]\n"
        'name = "pcrouter-ha"\n'
        'type = "tcp"\n'
        'localIP = "127.0.0.1"\n'
        "localPort = 8123\n"
        f"remotePort = {int(str(cfg.get('FRP_REMOTE_HA_PORT', '18123')).strip() or 18123)}\n"
        "\n"
        "[[proxies]]\n"
        'name = "pcrouter-panel"\n'
        'type = "tcp"\n'
        'localIP = "127.0.0.1"\n'
        "localPort = 80\n"
        f"remotePort = {int(str(cfg.get('FRP_REMOTE_PANEL_PORT', '18080')).strip() or 18080)}\n"
    )


def tailscale_routes(cfg: dict) -> str:
    """Подсети для --advertise-routes: явное значение, 'none' или авто-LAN (routed)."""
    raw = str(cfg.get("TAILSCALE_ADVERTISE_ROUTES", "")).strip()
    if raw:
        return "" if raw == "none" else raw
    if cfg.get("PC_ROUTER_MODE", "routed") == "routed":
        try:
            return _cidr_of(str(cfg.get("LAN_IP", "")).strip(), str(cfg.get("LAN_NETMASK", "")).strip())
        except Exception:
            return ""
    return ""


def parse_cloudflare_credentials(raw: str):
    """Разобрать credentials JSON локального туннеля. Возвращает (dict|None, ошибка|None)."""
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None, "CLOUDFLARE_CREDENTIALS_JSON не является валидным JSON: вставьте содержимое файла <TunnelID>.json одной строкой в config.secrets.env"
    if not isinstance(data, dict):
        return None, "CLOUDFLARE_CREDENTIALS_JSON: ожидается JSON-объект с TunnelID/TunnelSecret/AccountTag"
    tid = str(data.get("TunnelID", ""))
    if not re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", tid):
        return None, f"CLOUDFLARE_CREDENTIALS_JSON: TunnelID не похож на UUID: {tid!r}"
    if len(str(data.get("TunnelSecret", ""))) < 20 or not str(data.get("AccountTag", "")):
        return None, "CLOUDFLARE_CREDENTIALS_JSON: не хватает TunnelSecret/AccountTag — это точно файл credentials от `cloudflared tunnel create`?"
    return data, None


def cloudflare_mode(cfg: dict):
    """'local' | 'remote' | None по заданным секретам."""
    if str(cfg.get("CLOUDFLARE_CREDENTIALS_JSON", "")).strip():
        return "local"
    if truthy(cfg.get("ENABLE_CLOUDFLARE", "0")):
        return "remote"
    return None


def gen_cloudflared_config(cfg: dict) -> str:
    """config.yml локального туннеля: маршруты хранятся на самом роутере."""
    cred, _ = parse_cloudflare_credentials(str(cfg.get("CLOUDFLARE_CREDENTIALS_JSON", "")).strip())
    tid = str(cred["TunnelID"]) if cred else ""
    return (
        "# Сгенерировано tools/generate_config.py — локальный Cloudflare Tunnel (config.yml).\n"
        f"tunnel: {tid}\n"
        f"credentials-file: /etc/cloudflared/{tid}.json\n"
        "no-autoupdate: true\n"
        "ingress:\n"
        f"  - hostname: {cfg.get('CLOUDFLARE_HOME_DOMAIN', '')}\n"
        "    service: http://localhost:8123\n"
        f"  - hostname: {cfg.get('CLOUDFLARE_PANEL_DOMAIN', '')}\n"
        "    service: http://localhost:80\n"
        "  - service: http_status:404\n"
    )


def gen_ddns(cfg: dict) -> str:
    """UCI ddns-scripts: один сервис. DuckDNS — пресет update_url; custom — свой URL.
    [IP]/[DOMAIN]/[PASSWORD] подставляет сам ddns-scripts при обновлении."""
    mode = cfg.get("PC_ROUTER_MODE", "routed")
    iface = {"routed": "wwan", "wired": "wan", "bridged": "lan"}.get(mode, "wwan")
    provider = str(cfg.get("DDNS_PROVIDER", "duckdns")).strip().lower()
    domain = str(cfg.get("DDNS_DOMAIN", "")).strip()
    if provider == "duckdns":
        update_url = "https://www.duckdns.org/update?domains=[DOMAIN]&token=[PASSWORD]&ip=[IP]"
    else:
        update_url = str(cfg.get("DDNS_UPDATE_URL", "")).strip()
    return (
        "config service 'pcrouter'\n"
        "\toption enabled '1'\n"
        f"\toption interface '{iface}'\n"
        "\toption service_name 'custom'\n"
        f"\toption domain {uci_quote(domain)}\n"
        f"\toption password {uci_quote(cfg.get('DDNS_TOKEN', ''))}\n"
        "\toption use_ipv6 '0'\n"
        "\toption check_interval '10'\n"
        "\toption check_unit 'minutes'\n"
        f"\toption update_url {uci_quote(update_url)}\n"
    )


def gen_transmission(cfg: dict) -> str:
    """UCI transmission-daemon: качает в <storage>/torrents, веб-интерфейс на 9091
    (доступен только из LAN/VPN: WAN-зона firewall его не открывает)."""
    mount = cfg.get("STORAGE_MOUNT", "/mnt/storage")
    return (
        "config transmission-daemon 'main'\n"
        "\toption enabled '1'\n"
        f"\toption config_dir '{mount}/.transmission'\n"
        f"\toption download_dir '{mount}/torrents'\n"
        "\toption incomplete_dir_enabled '1'\n"
        f"\toption incomplete_dir '{mount}/torrents/.incomplete'\n"
        "\toption watch_dir_enabled '0'\n"
        "\toption peer_port '51413'\n"
        "\toption rpc_enabled '1'\n"
        "\toption rpc_port '9091'\n"
        "\toption rpc_bind_address '0.0.0.0'\n"
        "\toption rpc_authentication_required '0'\n"
        "\toption rpc_whitelist_enabled '0'\n"
        "\toption umask '2'\n"
        "\toption ratio_limit_enabled '0'\n"
    )


def gen_upnp(cfg: dict) -> str:
    """UCI miniupnpd: UPnP на LAN; внешний интерфейс — по режиму (wwan/wan)."""
    mode = cfg.get("PC_ROUTER_MODE", "routed")
    ext = {"routed": "wwan", "wired": "wan", "bridged": "lan"}.get(mode, "wwan")
    parts = [
        "config upnpd 'main'\n"
        "\toption enabled '1'\n"
        "\toption internal_iface 'lan'\n"
        f"\tlist external_iface '{ext}'\n"
        "\toption port '5000'\n"
        "\toption upnp_lease_file '/tmp/upnp.leases'\n"
        "\toption igd_v2 '1'\n"
        "\toption debug '0'\n"
        "\toption log_output '0'\n"
        "\toption secure_mode '1'\n"
    ]
    return "".join(parts)


def gen_pc_router_env(cfg: dict) -> str:
    """Shell-env без секретов — читается скриптами на самом роутере."""
    keys = [k for k in DEFAULTS if k not in SECRET_KEYS]
    lines = ["# Сгенерировано tools/generate_config.py — не редактировать вручную; правьте config.env"]
    for k in keys:
        lines.append(f"{k}={shell_quote(cfg.get(k, DEFAULTS.get(k,'')))}")
    return "\n".join(lines) + "\n"


def gen_secrets_env(cfg: dict) -> str:
    lines = ["# СЕКРЕТЫ PC-router. Режим файла должен быть 0600. Не коммитить!"]
    for k in SECRET_KEYS:
        lines.append(f"{k}={shell_quote(cfg.get(k,''))}")
    return "\n".join(lines) + "\n"


def summary_dict(cfg: dict) -> dict:
    lan_ip = cfg.get("LAN_IP", "")
    return {
        "mode": cfg.get("PC_ROUTER_MODE"),
        "lan_ip": lan_ip,
        "management_urls": {
            "luci": f"http://{lan_ip}/",
            "dashboard": f"http://{lan_ip}/pc-router.html",
            "home_assistant": f"http://{lan_ip}:8123",
            "filebrowser": f"http://{lan_ip}:8082",
            "samba": f"\\\\{lan_ip}\\storage",
        },
        "wifi": {
            "ap_ssid": cfg.get("AP_SSID"),
            "uplink_ssid": cfg.get("UPLINK_SSID"),
            "ap_radio": cfg.get("WIFI_RADIO_FOR_AP"),
            "sta_radio": cfg.get("WIFI_RADIO_FOR_STA"),
            "same_radio_ap_sta": cfg.get("WIFI_RADIO_FOR_AP") == cfg.get("WIFI_RADIO_FOR_STA"),
            "band_htmode_channel": "/".join(wifi_band_htmode(cfg)),
        },
        "ethernet": {"lan": cfg.get("ETH_LAN"), "wan": cfg.get("ETH_WAN") or None},
        "uplink_radio_params": "/".join(uplink_band_htmode_channel(cfg)) if cfg.get("WIFI_RADIO_FOR_AP") != cfg.get("WIFI_RADIO_FOR_STA") else "same radio as AP",
        "performance": {
            "flow_offloading": truthy(cfg.get("ENABLE_FLOW_OFFLOADING", "1")),
            "cpu_governor": cfg.get("CPU_GOVERNOR"),
            "wifi_powersave_disabled": truthy(cfg.get("DISABLE_WIFI_POWERSAVE", "1")),
            "ha_cpu_limit": cfg.get("HA_CPU_LIMIT") or None,
            "update_github_repo": cfg.get("UPDATE_GITHUB_REPO"),
            "main_router": {"gateway": cfg.get("LAN_GATEWAY"), "subnet": cfg.get("UPLINK_SUBNET")},
        },
        "storage_mount": cfg.get("STORAGE_MOUNT"),
        "storage_device": cfg.get("STORAGE_DEVICE"),
        "services": {
            "samba": truthy(cfg.get("ENABLE_SAMBA", "0")),
            "nfs": truthy(cfg.get("ENABLE_NFS", "0")),
            "dlna": truthy(cfg.get("ENABLE_DLNA", "0")),
            "filebrowser": truthy(cfg.get("ENABLE_FILEBROWSER", "0")),
            "home_assistant": truthy(cfg.get("ENABLE_HOMEASSISTANT", "0")),
            "zigbee2mqtt": truthy(cfg.get("ENABLE_ZIGBEE2MQTT", "0")),
            "vpn_wireguard": truthy(cfg.get("ENABLE_VPN", "0")),
            "ddns": truthy(cfg.get("ENABLE_DDNS", "0")),
            "guest_wifi": truthy(cfg.get("ENABLE_GUEST_WIFI", "0")),
            "torrent": truthy(cfg.get("ENABLE_TORRENT", "0")),
            "traffic_stats": truthy(cfg.get("ENABLE_TRAFFIC_STATS", "0")),
            "upnp": truthy(cfg.get("ENABLE_UPNP", "0")),
            "relay_frp": truthy(cfg.get("ENABLE_RELAY", "0")),
            "cloudflare_tunnel": truthy(cfg.get("ENABLE_CLOUDFLARE", "0")),
            "tailscale": truthy(cfg.get("ENABLE_TAILSCALE", "1")),
        },
        "remote_access": {
            "vpn": {
                "enabled": truthy(cfg.get("ENABLE_VPN", "0")),
                "port": cfg.get("VPN_PORT"),
                "server_ip": vpn_server_ip(cfg) if truthy(cfg.get("ENABLE_VPN", "0")) else None,
                "subnet": cfg.get("VPN_SUBNET"),
            },
            "ddns": {
                "enabled": truthy(cfg.get("ENABLE_DDNS", "0")),
                "provider": cfg.get("DDNS_PROVIDER"),
                "domain": cfg.get("DDNS_DOMAIN") or None,
            },
            "guest_wifi": {
                "enabled": truthy(cfg.get("ENABLE_GUEST_WIFI", "0")),
                "ssid": cfg.get("GUEST_SSID") if truthy(cfg.get("ENABLE_GUEST_WIFI", "0")) else None,
                "ip": cfg.get("GUEST_IP") if truthy(cfg.get("ENABLE_GUEST_WIFI", "0")) else None,
            },
            "relay": {
                "enabled": truthy(cfg.get("ENABLE_RELAY", "0")),
                "server": cfg.get("FRP_SERVER_ADDR") or None,
                "server_port": cfg.get("FRP_SERVER_PORT"),
                "ha_remote_port": cfg.get("FRP_REMOTE_HA_PORT"),
                "panel_remote_port": cfg.get("FRP_REMOTE_PANEL_PORT"),
            },
            "cloudflare_tunnel": {
                "enabled": truthy(cfg.get("ENABLE_CLOUDFLARE", "0")),
                "mode": cloudflare_mode(cfg) if truthy(cfg.get("ENABLE_CLOUDFLARE", "0")) else None,
                "home_domain": cfg.get("CLOUDFLARE_HOME_DOMAIN") or None,
                "panel_domain": cfg.get("CLOUDFLARE_PANEL_DOMAIN") or None,
            },
            "tailscale": {
                "enabled": truthy(cfg.get("ENABLE_TAILSCALE", "1")),
                "hostname": cfg.get("TAILSCALE_HOSTNAME"),
                "advertise_routes": tailscale_routes(cfg) or None,
            },
        },
        "warnings": build_warnings(cfg),
    }


def build_warnings(cfg: dict) -> list:
    w = []
    if cfg.get("WIFI_RADIO_FOR_AP") == cfg.get("WIFI_RADIO_FOR_STA"):
        w.append(
            "AP и STA на одной радиокарте: нужен драйвер с поддержкой одновременных "
            "AP+STA (Atheros/Mediatek — обычно да; Intel — часто нет). Если WiFi не "
            "поднимется, поставьте второй USB/PCIe WiFi-адаптер и укажите "
            "WIFI_RADIO_FOR_STA=radio1 (см. docs/TROUBLESHOOTING.md)."
        )
    if cfg.get("WIFI_RADIO_FOR_AP") == cfg.get("WIFI_RADIO_FOR_STA") and cfg.get("PC_ROUTER_MODE") != "wired":
        up_ch = str(cfg.get("UPLINK_CHANNEL", "auto")).strip().lower()
        ap_ch = str(cfg.get("WIFI_CHANNEL", "auto")).strip().lower()
        if up_ch.isdigit() and ap_ch.isdigit() and up_ch != ap_ch:
            w.append(
                f"AP и STA на одной карте, но каналы разные: AP-канал {ap_ch}, канал главного роутера {up_ch}. "
                "Многие драйверы требуют ОДИН канал для AP+STA — укажите WIFI_CHANNEL равным каналу главного роутера."
            )
        elif not up_ch.isdigit() and ap_ch == "auto":
            w.append(
                "AP и STA на одной радиокарте работают на ОДНОМ канале. Канал главного роутера не указан "
                "(UPLINK_CHANNEL=auto) — AP встанет на канал по умолчанию (36/6). Если главный роутер на другом канале, "
                "укажите UPLINK_CHANNEL=<его канал> в config.env (смотреть в его веб-интерфейсе в настройках WiFi)."
            )
    if cfg.get("PC_ROUTER_MODE") == "bridged":
        w.append(
            "Режим bridged требует включённого WDS (4addr) на главном роутере, "
            "иначе аплинк не заработает. Управляющий адрес LAN_IP должен быть "
            "свободен в сети главного роутера. Рекомендуется указать LAN_GATEWAY (IP главного роутера) — тогда управляющий IP будет статическим в его подсети."
        )
    if cfg.get("PC_ROUTER_MODE") == "routed":
        w.append(
            "Режим routed = NAT: устройства за этим роутером в отдельной подсети. "
            "mDNS от главной сети пробрасывается рефлектором Avahi."
        )
    if not cfg.get("AP_PASSWORD"):
        w.append("AP_PASSWORD пуст: точка доступа будет с пустым ключом — небезопасно, задайте пароль.")
    if not cfg.get("ROOT_PASSWORD"):
        w.append("ROOT_PASSWORD пуст: при сборке будет сгенерирован/оставлен пустым — обязательно задайте пароль root.")
    if truthy(cfg.get("ENABLE_VPN", "0")) and not truthy(cfg.get("ENABLE_DDNS", "0")):
        w.append(
            "WireGuard VPN включён, но DDNS выключен: для подключения извне нужен стабильный "
            "адрес — DDNS-домен (DuckDNS) или публичный IP провайдера — и проброс UDP-порта "
            "VPN_PORT на главном роутере к этому PC-router (см. docs/REMOTE_ACCESS.md)."
        )
    if truthy(cfg.get("ENABLE_GUEST_WIFI", "0")) and not cfg.get("GUEST_PASSWORD"):
        w.append("ENABLE_GUEST_WIFI включён с пустым GUEST_PASSWORD: гостевая сеть открыта (без пароля) — удобно для гостей, но любой nearby сможет пользоваться интернетом.")
    if truthy(cfg.get("ENABLE_TORRENT", "0")):
        w.append(
            "Transmission (веб на :9091) доступен только из LAN/VPN: WAN-зона firewall его не открывает. "
            "Не пробрасывайте 9091 на главном роутере в интернет."
        )
    if truthy(cfg.get("ENABLE_RELAY", "0")):
        w.append(
            "Релей frp включён: наружу через VPS торчат только Home Assistant и панель (LuCI не проксируется). "
            "На VPS закройте файрволом всё, кроме портов frps и проброшенных; для публичного доступа к HA "
            "перед frp поставьте HTTPS-прокси с авторизацией (пример — docs/frp/Caddyfile.example)."
        )
    if truthy(cfg.get("ENABLE_CLOUDFLARE", "0")):
        w.append(
            "Cloudflare Tunnel включён: наружу по вашим доменам торчат только сервисы, "
            "прописанные в Zero Trust (рекомендуем только HA и панель). Перед публикацией HA "
            "включите Access-политику (только ваш email) — иначе HA будет доступен любому, "
            "кто знает домен (см. docs/REMOTE_ACCESS.md)."
        )
    if truthy(cfg.get("ENABLE_TAILSCALE", "1")) and not str(cfg.get("TAILSCALE_AUTHKEY", "")).strip():
        w.append(
            "Tailscale включён без authkey: при первом запуске `tailscale up` напечатает URL входа "
            "в лог (logread | grep tailscale) — откройте его с телефона/ПК и подтвердите устройство. "
            "Для полностью автоматического входа задайте TAILSCALE_AUTHKEY в config.secrets.env "
            "(админка Tailscale -> Settings -> Keys -> Generate auth key)."
        )
    if not cfg.get("SAMBA_PASSWORD") and truthy(cfg.get("ENABLE_SAMBA", "0")):
        w.append("SAMBA_PASSWORD пуст: шаринг Samba работает гостевым на запись в домашней LAN. Задайте пароль для ограничения доступа.")
    return w


def write_outputs(cfg: dict, out_dir: Path) -> dict:
    """Записывает дерево файлов OpenWrt в out_dir (структура как в rootfs)."""
    def w(rel: str, content: str, mode_bits=None):
        p = out_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        if mode_bits is not None:
            os.chmod(p, mode_bits)
        return str(p)

    files = {}
    files["wireless"] = w("etc/config/wireless", gen_wireless(cfg))
    files["network"] = w("etc/config/network", gen_network(cfg))
    files["dhcp"] = w("etc/config/dhcp", gen_dhcp(cfg))
    files["firewall"] = w("etc/config/firewall", gen_firewall(cfg))
    if truthy(cfg.get("ENABLE_SAMBA", "0")):
        files["samba4"] = w("etc/config/samba4", gen_samba(cfg))
    if truthy(cfg.get("ENABLE_NFS", "0")):
        files["nfs_exports"] = w("etc/exports.d/pc-router.exports", gen_nfs_exports(cfg))
    if truthy(cfg.get("ENABLE_DLNA", "0")):
        files["minidlna"] = w("etc/config/minidlna", gen_minidlna(cfg))
    if truthy(cfg.get("ENABLE_DDNS", "0")):
        files["ddns"] = w("etc/config/ddns", gen_ddns(cfg))
    if truthy(cfg.get("ENABLE_TORRENT", "0")):
        files["transmission"] = w("etc/config/transmission", gen_transmission(cfg))
    if truthy(cfg.get("ENABLE_UPNP", "0")):
        files["upnpd"] = w("etc/config/upnpd", gen_upnp(cfg))
    if truthy(cfg.get("ENABLE_RELAY", "0")):
        # Токен внутри — файл 0600 (секрет только на этом устройстве/в образе вашей сборки)
        files["frpc_toml"] = w("etc/frp/frpc.toml", gen_frp_toml(cfg), 0o600)
    if truthy(cfg.get("ENABLE_CLOUDFLARE", "0")):
        if str(cfg.get("CLOUDFLARE_CREDENTIALS_JSON", "")).strip():
            # Локальный туннель: config.yml + credentials JSON (0600), маршруты на роутере
            _cred, _ = parse_cloudflare_credentials(str(cfg.get("CLOUDFLARE_CREDENTIALS_JSON", "")).strip())
            if _cred:
                files["cloudflare_config"] = w("etc/cloudflared/config.yml", gen_cloudflared_config(cfg))
                files["cloudflare_credentials"] = w(
                    f"etc/cloudflared/{_cred['TunnelID']}.json",
                    json.dumps(_cred) + "\n", 0o600)
        else:
            # Токен туннеля — файл 0600; маршруты туннеля управляются из Zero Trust dashboard
            files["cloudflare_token"] = w("etc/cloudflared/token", str(cfg.get("CLOUDFLARE_TUNNEL_TOKEN", "")).strip() + "\n", 0o600)
    if truthy(cfg.get("ENABLE_TAILSCALE", "1")):
        _ak = str(cfg.get("TAILSCALE_AUTHKEY", "")).strip()
        if _ak:
            files["tailscale_authkey"] = w("etc/tailscale/authkey", _ak + "\n", 0o600)
        _routes = tailscale_routes(cfg)
        if _routes:
            files["tailscale_routes"] = w("etc/tailscale/advertise-routes", _routes + "\n")
    if truthy(cfg.get("ENABLE_HOMEASSISTANT", "0")):
        files["avahi_daemon"] = w(
            "etc/avahi/avahi-daemon.conf",
            "[server]\nuse-ipv4=yes\nuse-ipv6=no\n\n[reflector]\nenable-reflector=yes\nreflect-ipv=yes\n\n"
            "[publishing]\npublish-workstation=yes\npublish-hinfo=no\npublish-addresses=yes\n",
        )
    files["pc_router_env"] = w("etc/pc-router/pc-router.env", gen_pc_router_env(cfg))
    files["secrets_env"] = w("etc/pc-router/secrets.env", gen_secrets_env(cfg), 0o600)
    summary = summary_dict(cfg)
    files["summary_json"] = w("etc/pc-router/summary.json", json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    # Человекочитаемая сводка — БЕЗ паролей.
    txt = []
    txt.append("PC-router — сводка конфигурации (паролей здесь нет)")
    txt.append("=" * 60)
    txt.append(f"Режим:            {summary['mode']}")
    txt.append(f"LAN IP роутера:    {summary['lan_ip']}")
    txt.append(f"WiFi точка (AP):   {summary['wifi']['ap_ssid']}  ({summary['wifi']['band_htmode_channel']})")
    txt.append(f"WiFi аплинк (STA): {summary['wifi']['uplink_ssid'] or '(кабель)'}")
    txt.append(f"Ethernet LAN:      {summary['ethernet']['lan']}" + (f", WAN: {summary['ethernet']['wan']}" if summary['ethernet']['wan'] else ""))
    txt.append(f"Хранилище:         {summary['storage_device']} -> {summary['storage_mount']}")
    txt.append("")
    txt.append("Сервисы:")
    for name, on in summary["services"].items():
        txt.append(f"  {'ВКЛ ' if on else 'выкл'} {name}")
    txt.append("")
    ra = summary["remote_access"]
    txt.append("Удалённый доступ (см. docs/REMOTE_ACCESS.md):")
    txt.append(f"  WireGuard VPN:    {'ВКЛ' if ra['vpn']['enabled'] else 'выкл'}"
               + (f" порт {ra['vpn']['port']} UDP, сервер {ra['vpn']['server_ip']} (клиенты: pc-router-vpn add-client)" if ra['vpn']['enabled'] else ""))
    txt.append(f"  DDNS:             {'ВКЛ ' + str(ra['ddns']['domain']) if ra['ddns']['enabled'] else 'выкл'}")
    txt.append(f"  Гостевая WiFi:    {'ВКЛ ' + str(ra['guest_wifi']['ssid']) if ra['guest_wifi']['enabled'] else 'выкл'}")
    txt.append(f"  Релей frp:        {'ВКЛ ' + str(ra['relay']['server']) + ':' + str(ra['relay']['ha_remote_port']) + ' (HA), :' + str(ra['relay']['panel_remote_port']) + ' (панель)' if ra['relay']['enabled'] else 'выкл'}")
    txt.append(f"  Cloudflare Tunnel: {'ВКЛ (маршруты — в Zero Trust dashboard)' if ra['cloudflare_tunnel']['enabled'] else 'выкл'}")
    txt.append(f"  Tailscale:        {'ВКЛ (' + str(ra['tailscale']['hostname']) + '.<tailnet>.ts.net' + (', маршруты: ' + str(ra['tailscale']['advertise_routes']) if ra['tailscale']['advertise_routes'] else '') + ')' if ra['tailscale']['enabled'] else 'выкл'}")
    txt.append("")
    txt.append("Адреса управления:")
    for name, url in summary["management_urls"].items():
        txt.append(f"  {name:20s} {url}")
    if summary["warnings"]:
        txt.append("")
        txt.append("Предупреждения:")
        for warn in summary["warnings"]:
            txt.append(f"  ! {warn}")
    files["summary_txt"] = w("etc/pc-router/summary.txt", "\n".join(txt) + "\n")
    return files


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="PC-router: генератор конфигураций OpenWrt")
    ap.add_argument("--config", default="config.env", help="основной config.env")
    ap.add_argument("--secrets", default=None, help="config.secrets.env (по умолчанию <config>.secrets.env рядом)")
    ap.add_argument("--out", default="out/openwrt-rootfs", help="куда писать rootfs-дерево")
    ap.add_argument("--mode", choices=VALID_MODES, default=None, help="переопределить PC_ROUTER_MODE")
    ap.add_argument("--check", action="store_true", help="только проверить конфигурацию, файлы не писать")
    args = ap.parse_args(argv)

    main_path = Path(args.config) if args.config else None
    secrets_path = Path(args.secrets) if args.secrets else None
    if secrets_path is None and main_path is not None:
        # ищем config.secrets.env рядом с config.env и в корне проекта
        for cand in (main_path.with_name("config.secrets.env"), Path("config.secrets.env")):
            if cand.exists():
                secrets_path = cand
                break

    cfg = load_config(main_path, secrets_path)
    if args.mode:
        cfg["PC_ROUTER_MODE"] = args.mode

    errors = validate(cfg)
    for warn in build_warnings(cfg):
        print(f"[предупреждение] {warn}", file=sys.stderr)
    if errors:
        for e in errors:
            print(f"[ошибка] {e}", file=sys.stderr)
        return 2
    if args.check:
        print("Конфигурация корректна.")
        return 0

    out_dir = Path(args.out)
    files = write_outputs(cfg, out_dir)
    print(f"Сгенерировано файлов: {len(files)} -> {out_dir}")
    for k, v in files.items():
        print(f"  {k}: {v}")
    print("\nИтог:")
    print(Path(files["summary_txt"]).read_text(encoding="utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
