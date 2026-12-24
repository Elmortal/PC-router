#!/usr/bin/env python3
"""Тесты генератора OpenWrt-конфигов. Запуск: python3 -m unittest discover -s tests -v"""
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("generate_config", ROOT / "tools" / "generate_config.py")
gen = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gen)


def base_cfg(**over):
    cfg = dict(gen.DEFAULTS)
    cfg.update({
        "PC_ROUTER_MODE": "routed",
        "UPLINK_SSID": "MainRouter",
        "UPLINK_PASSWORD": "mainpassword123",
        "AP_SSID": "PC-Router-Home",
        "AP_PASSWORD": "pcrouterpass123",
        "ROOT_PASSWORD": "rootpassword123",
        "ENABLE_SAMBA": "1",
        "ENABLE_HOMEASSISTANT": "1",
        "ENABLE_FILEBROWSER": "1",
    })
    cfg.update(over)
    return cfg


class TestValidate(unittest.TestCase):
    def test_valid_routed_passes(self):
        self.assertEqual(gen.validate(base_cfg()), [])

    def test_short_ap_password_rejected(self):
        errs = gen.validate(base_cfg(AP_PASSWORD="short"))
        self.assertTrue(any("AP_PASSWORD" in e for e in errs), errs)

    def test_missing_uplink_in_routed_rejected(self):
        errs = gen.validate(base_cfg(UPLINK_SSID=""))
        self.assertTrue(any("UPLINK_SSID" in e for e in errs), errs)

    def test_wired_requires_eth_wan(self):
        errs = gen.validate(base_cfg(PC_ROUTER_MODE="wired", ETH_WAN=""))
        self.assertTrue(any("ETH_WAN" in e for e in errs), errs)

    def test_same_eth_lan_wan_rejected(self):
        errs = gen.validate(base_cfg(PC_ROUTER_MODE="wired", ETH_WAN="eth0"))
        self.assertTrue(errs)

    def test_bad_lan_ip_rejected(self):
        errs = gen.validate(base_cfg(LAN_IP="192.168.5.0"))
        self.assertTrue(errs)

    def test_bad_channel_rejected(self):
        errs = gen.validate(base_cfg(WIFI_CHANNEL="999"))
        self.assertTrue(any("WIFI_CHANNEL" in e for e in errs), errs)

    def test_empty_ap_password_rejected(self):
        errs = gen.validate(base_cfg(AP_PASSWORD=""))
        self.assertTrue(any("AP_PASSWORD" in e for e in errs), errs)

    def test_overlapping_uplink_subnet_rejected(self):
        errs = gen.validate(base_cfg(UPLINK_SUBNET="192.168.5.0/24"))
        self.assertTrue(any("пересекается" in e for e in errs), errs)
        self.assertEqual(gen.validate(base_cfg(UPLINK_SUBNET="192.168.1.0/24")), [])

    def test_bridged_default_gateway_must_match_lan_subnet(self):
        # Дефолт: LAN 192.168.5.1 + шлюз 192.168.0.1 — для bridged некогерентно и должно ругаться
        errs = gen.validate(base_cfg(PC_ROUTER_MODE="bridged"))
        self.assertTrue(any("LAN_GATEWAY" in e for e in errs), errs)
        # А в routed тот же дефолт валиден (шлюз там не используется для LAN)
        self.assertEqual(gen.validate(base_cfg()), [])
        # Корректный bridged под главный роутер 192.168.0.1:
        ok = base_cfg(PC_ROUTER_MODE="bridged", LAN_IP="192.168.0.2", LAN_GATEWAY="192.168.0.1")
        self.assertEqual(gen.validate(ok), [])

    def test_bad_uplink_channel_rejected(self):
        errs = gen.validate(base_cfg(UPLINK_CHANNEL="abc"))
        self.assertTrue(any("UPLINK_CHANNEL" in e for e in errs), errs)


class TestWireless(unittest.TestCase):
    def test_routed_ap_and_sta_same_radio(self):
        w = gen.gen_wireless(base_cfg())
        self.assertIn("config wifi-iface 'ap'", w)
        self.assertIn("config wifi-iface 'sta'", w)
        self.assertIn("option network 'wwan'", w)
        self.assertIn("option ssid 'MainRouter'", w)
        self.assertNotIn("option wds", w)

    def test_bridged_uses_wds_and_lan_network(self):
        w = gen.gen_wireless(base_cfg(PC_ROUTER_MODE="bridged"))
        self.assertEqual(w.count("option wds '1'"), 2, w)
        self.assertIn("option mode 'sta'\n\toption network 'lan'", w)

    def test_two_radios(self):
        w = gen.gen_wireless(base_cfg(WIFI_RADIO_FOR_STA="radio1"))
        self.assertIn("config wifi-device 'radio1'", w)
        self.assertIn("option device 'radio1'", w)

    def test_24ghz_defaults(self):
        band, ht, ch = gen.wifi_band_htmode(base_cfg(WIFI_BAND="2.4"))
        self.assertEqual((band, ht, ch), ("2g", "HT40", "6"))

    def test_same_radio_uses_uplink_channel(self):
        w = gen.gen_wireless(base_cfg(UPLINK_CHANNEL="44"))
        self.assertIn("option channel '44'", w)
        band, ht, ch = gen.wifi_band_htmode(base_cfg(UPLINK_CHANNEL="44", WIFI_RADIO_FOR_STA="radio1"))
        self.assertEqual(ch, "36")  # две радио — канал AP независим

    def test_open_uplink_when_no_password(self):
        w = gen.gen_wireless(base_cfg(UPLINK_PASSWORD=""))
        self.assertIn("option encryption 'none'", w)

    def test_channel_mismatch_warning(self):
        warns = gen.build_warnings(base_cfg(UPLINK_CHANNEL="44", WIFI_CHANNEL="36"))
        self.assertTrue(any("каналы разные" in x for x in warns), warns)

    def test_apostrophe_in_ssid_escaped(self):
        w = gen.gen_wireless(base_cfg(AP_SSID="Bob's WiFi"))
        self.assertIn("Bob\\'s WiFi", w)


class TestNetworkFirewall(unittest.TestCase):
    def test_routed_network(self):
        n = gen.gen_network(base_cfg())
        self.assertIn("config interface 'lan'", n)
        self.assertIn("option ipaddr '192.168.5.1'", n)
        self.assertIn("list ports 'eth0'", n)
        self.assertIn("config interface 'wwan'", n)
        # wan6 не должен перехватывать wwan своей proto-строкой
        wwan_section = n.split("config interface 'wwan'")[1].split("config interface")[0]
        self.assertIn("option proto 'dhcp'", wwan_section)
        self.assertNotIn("dhcpv6", wwan_section)

    def test_bridged_network_dhcp_and_alias(self):
        # alias-вариант — только при пустом LAN_GATEWAY; с дефолтным 192.168.0.1 bridged статичен
        n = gen.gen_network(base_cfg(PC_ROUTER_MODE="bridged", LAN_GATEWAY=""))
        self.assertIn("option proto 'dhcp'", n)
        self.assertIn("config interface 'lan_alias'", n)
        d = gen.gen_dhcp(base_cfg(PC_ROUTER_MODE="bridged", LAN_GATEWAY=""))
        self.assertIn("option ignore '1'", d)

    def test_wired_network_has_wan_metric_priority(self):
        n = gen.gen_network(base_cfg(PC_ROUTER_MODE="wired", ETH_WAN="eth1"))
        self.assertIn("option device 'eth1'", n)
        self.assertIn("option metric '10'", n)
        self.assertIn("option metric '100'", n)  # wwan — резерв

    def test_routed_firewall_nat_and_services_rule(self):
        f = gen.gen_firewall(base_cfg())
        self.assertIn("option masq '1'", f)
        self.assertIn("option src 'lan'", f)
        self.assertIn("8123", f)  # HA доступен из главной сети
        self.assertIn("option input 'REJECT'", f)  # defaults

    def test_bridged_static_with_gateway(self):
        cfg = base_cfg(PC_ROUTER_MODE="bridged", LAN_GATEWAY="192.168.1.1", LAN_IP="192.168.1.2")
        n = gen.gen_network(cfg)
        self.assertIn("option proto 'static'", n)
        self.assertIn("option gateway '192.168.1.1'", n)
        self.assertNotIn("lan_alias", n)
        f = gen.gen_firewall(cfg)
        self.assertNotIn("lan_alias", f)

    def test_services_rule_is_input_not_forwarding(self):
        f = gen.gen_firewall(base_cfg())
        seg = f.split("PC-router services from uplink")[1].split("config rule")[0]
        self.assertIn("option src 'wan'", seg)
        self.assertNotIn("option dest 'lan'", seg)  # INPUT-правило для локальных сервисов
        self.assertIn("8123", seg)

    def test_flow_offloading_toggle(self):
        self.assertIn("option flow_offloading '1'", gen.gen_firewall(base_cfg()))
        off = gen.gen_firewall(base_cfg(ENABLE_FLOW_OFFLOADING="0"))
        self.assertNotIn("flow_offloading '1'", off)

    def test_uplink_band_separate_radio(self):
        # Вторая карта: аплинк 5 ГГц на канале 149, AP на 36 — радиосекции разные
        w = gen.gen_wireless(base_cfg(WIFI_RADIO_FOR_STA="radio1", UPLINK_BAND="5", UPLINK_CHANNEL="149"))
        self.assertEqual(w.count("config wifi-device"), 2)
        self.assertIn("option channel '149'", w)
        self.assertIn("option channel '36'", w)
        # Одна карта: секция одна, UPLINK_BAND игнорируется (канал общий с AP)
        w1 = gen.gen_wireless(base_cfg(UPLINK_BAND="2.4", UPLINK_CHANNEL="6"))
        self.assertEqual(w1.count("config wifi-device"), 1)

    def test_summary_has_main_router_and_performance(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            gen.write_outputs(base_cfg(), out)
            sj = json.loads((out / "etc/pc-router/summary.json").read_text())
            self.assertEqual(sj["performance"]["main_router"]["gateway"], "192.168.0.1")
            self.assertEqual(sj["performance"]["main_router"]["subnet"], "192.168.0.0/24")
            self.assertTrue(sj["performance"]["flow_offloading"])
            self.assertEqual(sj["performance"]["cpu_governor"], "performance")
            env = (out / "etc/pc-router/pc-router.env").read_text()
            self.assertIn("ENABLE_FLOW_OFFLOADING='1'", env)
            self.assertIn("CPU_GOVERNOR='performance'", env)
            self.assertIn("UPDATE_GITHUB_REPO='Elmortal/PC-router'", env)

    def test_minidlna_config(self):
        cfg = base_cfg(ENABLE_DLNA="1")
        text = gen.gen_minidlna(cfg)
        self.assertIn("/mnt/storage", text)
        self.assertIn("enabled '1'", text)

    def test_bridged_firewall_no_nat(self):
        f = gen.gen_firewall(base_cfg(PC_ROUTER_MODE="bridged"))
        self.assertNotIn("option src 'lan'\n\toption dest 'wan'\nconfig rule\n\toption name 'PC-router services", f)


class TestOutputs(unittest.TestCase):
    def test_secrets_not_in_summary(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            gen.write_outputs(base_cfg(), out)
            summary = (out / "etc/pc-router/summary.txt").read_text()
            self.assertNotIn("pcrouterpass123", summary)
            self.assertNotIn("mainpassword123", summary)
            self.assertNotIn("rootpassword123", summary)
            sj = json.loads((out / "etc/pc-router/summary.json").read_text())
            self.assertNotIn("pcrouterpass123", json.dumps(sj))
            # а в secrets.env пароли есть, и права 0600
            secrets = (out / "etc/pc-router/secrets.env").read_text()
            self.assertIn("mainpassword123", secrets)
            mode = oct(os.stat(out / "etc/pc-router/secrets.env").st_mode)[-3:]
            self.assertEqual(mode, "600")
            # wifi-ключи — в wireless (как штатно в OpenWrt/LuCI)
            self.assertIn("mainpassword123", (out / "etc/config/wireless").read_text())

    def test_env_roundtrip_parse(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.env"
            p.write_text("AP_SSID='Quoted SSID'\n# comment\nEMPTY=\n\nUPLINK_SSID = Main\n")
            parsed = gen.parse_env_file(p)
            self.assertEqual(parsed["AP_SSID"], "Quoted SSID")
            self.assertEqual(parsed["EMPTY"], "")
            self.assertEqual(parsed["UPLINK_SSID"], "Main")

    def test_pc_router_env_has_no_secrets(self):
        env = gen.gen_pc_router_env(base_cfg())
        self.assertNotIn("mainpassword123", env)
        self.assertNotIn("UPLINK_PASSWORD=", env)
        self.assertIn("PC_ROUTER_MODE='routed'", env)

    def test_samba_guest_vs_auth(self):
        guest = gen.gen_samba(base_cfg(SAMBA_PASSWORD=""))
        self.assertIn("option guest_ok 'yes'", guest)
        authed = gen.gen_samba(base_cfg(SAMBA_PASSWORD="somepass123"))
        self.assertIn("option guest_ok 'no'", authed)
        self.assertIn("valid_users", authed)

    def test_nfs_exports_subnet(self):
        exp = gen.gen_nfs_exports(base_cfg())
        self.assertIn("192.168.5.0/24", exp)
        self.assertIn("/mnt/storage", exp)

    def test_cli_check_and_generate(self):
        with tempfile.TemporaryDirectory() as td:
            cfgp = Path(td) / "config.env"
            secp = Path(td) / "config.secrets.env"
            cfgp.write_text("PC_ROUTER_MODE=routed\nUPLINK_SSID=MainRouter\nAP_SSID=PC\nENABLE_HOMEASSISTANT=1\n")
            secp.write_text("UPLINK_PASSWORD=mainpassword123\nAP_PASSWORD=pcrouterpass123\n")
            self.assertEqual(gen.main(["--config", str(cfgp), "--secrets", str(secp), "--check"]), 0)
            out = Path(td) / "out"
            self.assertEqual(gen.main(["--config", str(cfgp), "--secrets", str(secp), "--out", str(out)]), 0)
            self.assertTrue((out / "etc/config/wireless").exists())
            # битый конфиг -> код 2
            cfgp.write_text("PC_ROUTER_MODE=routed\nUPLINK_SSID=\nAP_SSID=PC\n")
            self.assertEqual(gen.main(["--config", str(cfgp), "--secrets", str(secp), "--check"]), 2)



class TestKeeneticFeatures(unittest.TestCase):
    """WireGuard VPN, DDNS, гостевая WiFi, Transmission, UPnP (docs/REMOTE_ACCESS.md)."""

    def test_vpn_default_on_generates_wg0_without_key(self):
        cfg = base_cfg()
        self.assertEqual(gen.validate(cfg), [])
        net = gen.gen_network(cfg)
        self.assertIn("config interface 'wg0'", net)
        self.assertIn("option proto 'wireguard'", net)
        self.assertIn("option listen_port '51820'", net)
        self.assertIn("10.66.0.1/24", net)
        # Приватный ключ в образ НЕ вшивается — его создаёт устройство при первом запуске
        self.assertNotIn("private_key", net)
        self.assertIn("list network 'wg0'", gen.gen_firewall(cfg))

    def test_vpn_off_no_wg0(self):
        cfg = base_cfg(ENABLE_VPN="0")
        self.assertNotIn("wg0", gen.gen_network(cfg))
        self.assertNotIn("wg0", gen.gen_firewall(cfg))

    def test_vpn_bad_port_and_overlapping_subnet_rejected(self):
        self.assertTrue(any("VPN_PORT" in e for e in gen.validate(base_cfg(VPN_PORT="99999"))))
        self.assertTrue(any("VPN_SUBNET" in e for e in gen.validate(base_cfg(VPN_SUBNET="192.168.5.0/24"))))

    def test_guest_wifi_full_stack_routed(self):
        cfg = base_cfg(ENABLE_GUEST_WIFI="1", GUEST_PASSWORD="guestpass123")
        self.assertEqual(gen.validate(cfg), [])
        wl = gen.gen_wireless(cfg)
        self.assertIn("config wifi-iface 'guest'", wl)
        self.assertIn("option isolate '1'", wl)
        self.assertIn("PC-Router-Guest", wl)
        self.assertIn("config interface 'guest'", gen.gen_network(cfg))
        self.assertIn("config dhcp 'guest'", gen.gen_dhcp(cfg))
        fw = gen.gen_firewall(cfg)
        self.assertIn("option name 'guest'", fw)
        self.assertIn("option src 'guest'", fw)
        self.assertIn("option dest 'wan'", fw)

    def test_guest_wifi_bridged_rejected(self):
        cfg = base_cfg(PC_ROUTER_MODE="bridged", LAN_IP="192.168.0.2",
                       LAN_GATEWAY="192.168.0.1", ENABLE_GUEST_WIFI="1")
        errs = gen.validate(cfg)
        self.assertTrue(any("ENABLE_GUEST_WIFI" in e for e in errs), errs)

    def test_guest_short_password_rejected(self):
        errs = gen.validate(base_cfg(ENABLE_GUEST_WIFI="1", GUEST_PASSWORD="short"))
        self.assertTrue(any("GUEST_PASSWORD" in e for e in errs), errs)

    def test_ddns_duckdns_config_and_secret_placement(self):
        cfg = base_cfg(ENABLE_DDNS="1", DDNS_DOMAIN="mynetwork", DDNS_TOKEN="duck-token-123")
        self.assertEqual(gen.validate(cfg), [])
        d = gen.gen_ddns(cfg)
        self.assertIn("duckdns.org/update", d)
        self.assertIn("mynetwork", d)
        self.assertIn("option interface 'wwan'", d)
        self.assertIn("DDNS_TOKEN='duck-token-123'", gen.gen_secrets_env(cfg))
        self.assertNotIn("duck-token-123", gen.gen_pc_router_env(cfg))
        summary = json.dumps(gen.summary_dict(cfg), ensure_ascii=False)
        self.assertNotIn("duck-token-123", summary)
        ra = gen.summary_dict(cfg)["remote_access"]
        self.assertEqual(ra["ddns"]["domain"], "mynetwork")
        self.assertTrue(ra["vpn"]["enabled"])  # VPN по умолчанию включён

    def test_ddns_custom_requires_url(self):
        errs = gen.validate(base_cfg(ENABLE_DDNS="1", DDNS_PROVIDER="custom", DDNS_DOMAIN="example.com"))
        self.assertTrue(any("DDNS_UPDATE_URL" in e for e in errs), errs)
        ok = gen.validate(base_cfg(ENABLE_DDNS="1", DDNS_PROVIDER="custom", DDNS_DOMAIN="example.com",
                                   DDNS_UPDATE_URL="https://x/?d=[DOMAIN]&ip=[IP]"))
        self.assertEqual(ok, [])

    def test_transmission_and_upnp_outputs(self):
        cfg = base_cfg(ENABLE_TORRENT="1", ENABLE_UPNP="1")
        with tempfile.TemporaryDirectory() as td:
            files = gen.write_outputs(cfg, Path(td))
            self.assertIn("transmission", files)
            self.assertIn("upnpd", files)
            tr = Path(files["transmission"]).read_text(encoding="utf-8")
            self.assertIn("download_dir '/mnt/storage/torrents'", tr)
            self.assertIn("rpc_port '9091'", tr)
            up = Path(files["upnpd"]).read_text(encoding="utf-8")
            self.assertIn("internal_iface 'lan'", up)

    def test_summary_services_include_keenetic_set(self):
        svc = gen.summary_dict(base_cfg())["services"]
        for k in ("vpn_wireguard", "ddns", "guest_wifi", "torrent", "traffic_stats", "upnp"):
            self.assertIn(k, svc)
        self.assertTrue(svc["vpn_wireguard"])   # по умолчанию вкл
        self.assertTrue(svc["traffic_stats"])   # по умолчанию вкл
        self.assertFalse(svc["ddns"])
        self.assertFalse(svc["guest_wifi"])

if __name__ == "__main__":
    unittest.main()


class TestFrpRelay(unittest.TestCase):
    def test_relay_default_off(self):
        cfg = base_cfg()
        self.assertEqual(gen.validate(cfg), [])
        s = gen.summary_dict(cfg)
        self.assertFalse(s["remote_access"]["relay"]["enabled"])
        self.assertFalse(s["services"]["relay_frp"])

    def test_relay_toml_and_summary(self):
        cfg = base_cfg(ENABLE_RELAY="1", FRP_SERVER_ADDR="vps.example.com",
                       FRP_TOKEN="topsecret42", FRP_REMOTE_HA_PORT="18123",
                       FRP_REMOTE_PANEL_PORT="18080")
        self.assertEqual(gen.validate(cfg), [])
        toml = gen.gen_frp_toml(cfg)
        self.assertIn('serverAddr = "vps.example.com"', toml)
        self.assertIn("auth.token", toml)
        self.assertIn('name = "pcrouter-ha"', toml)
        self.assertIn("remotePort = 18123", toml)
        self.assertIn("localPort = 8123", toml)
        s = gen.summary_dict(cfg)
        self.assertTrue(s["remote_access"]["relay"]["enabled"])
        self.assertEqual(s["remote_access"]["relay"]["server"], "vps.example.com")
        self.assertEqual(s["remote_access"]["relay"]["ha_remote_port"], "18123")
        self.assertNotIn("topsecret42", str(s))
        self.assertTrue(s["services"]["relay_frp"])

    def test_relay_validation(self):
        cfg = base_cfg(ENABLE_RELAY="1", FRP_SERVER_ADDR="", FRP_TOKEN="")
        errs = [e for e in gen.validate(cfg) if "FRP" in e]
        self.assertTrue(any("FRP_SERVER_ADDR" in e for e in errs), errs)
        self.assertTrue(any("FRP_TOKEN" in e for e in errs), errs)
        cfg2 = base_cfg(ENABLE_RELAY="1", FRP_SERVER_ADDR="vps.example.com",
                        FRP_TOKEN="t", FRP_REMOTE_HA_PORT="18080", FRP_REMOTE_PANEL_PORT="18080")
        errs2 = [e for e in gen.validate(cfg2) if "FRP" in e]
        self.assertTrue(any("различаться" in e for e in errs2), errs2)

    def test_relay_outputs_secret_file(self):
        cfg = base_cfg(ENABLE_RELAY="1", FRP_SERVER_ADDR="vps.example.com", FRP_TOKEN="tok")
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            files = gen.write_outputs(cfg, out)
            frp = out / "etc/frp/frpc.toml"
            self.assertIn("frpc_toml", files)
            self.assertTrue(frp.is_file())
            self.assertEqual(oct(frp.stat().st_mode & 0o777), "0o600")
            self.assertIn("tok", frp.read_text())


class TestCloudflareTunnel(unittest.TestCase):
    def test_cloudflare_default_off(self):
        cfg = base_cfg()
        self.assertEqual(gen.validate(cfg), [])
        s = gen.summary_dict(cfg)
        self.assertFalse(s["remote_access"]["cloudflare_tunnel"]["enabled"])
        self.assertFalse(s["services"]["cloudflare_tunnel"])

    def test_cloudflare_enabled_outputs_token_file(self):
        cfg = base_cfg(ENABLE_CLOUDFLARE="1",
                       CLOUDFLARE_TUNNEL_TOKEN="eyJhbGciOiJIUzI1NiJ9.long.token.value.here")
        self.assertEqual(gen.validate(cfg), [])
        s = gen.summary_dict(cfg)
        self.assertTrue(s["remote_access"]["cloudflare_tunnel"]["enabled"])
        self.assertNotIn("eyJhbGci", str(s))
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            files = gen.write_outputs(cfg, out)
            tok = out / "etc/cloudflared/token"
            self.assertIn("cloudflare_token", files)
            self.assertTrue(tok.is_file())
            self.assertEqual(oct(tok.stat().st_mode & 0o777), "0o600")
            self.assertTrue(tok.read_text().startswith("eyJhbGci"))
        # токен не должен попадать в публичный env (только в secrets.env)
        self.assertNotIn("CLOUDFLARE_TUNNEL_TOKEN", gen.gen_pc_router_env(cfg))

    def test_cloudflare_short_token_rejected(self):
        cfg = base_cfg(ENABLE_CLOUDFLARE="1", CLOUDFLARE_TUNNEL_TOKEN="short")
        errs = [e for e in gen.validate(cfg) if "CLOUDFLARE" in e]
        self.assertTrue(errs, "короткий токен должен отклоняться")


class TestCloudflareLocalTunnel(unittest.TestCase):
    CRED = ('{"AccountTag":"abc123accounttag",'
            '"TunnelSecret":"s3cr3tTunnelSecretValue123456",'
            '"TunnelID":"123e4567-e89b-12d3-a456-426614174000"}')

    def local_cfg(self, **kw):
        cfg = base_cfg(ENABLE_CLOUDFLARE="1",
                       CLOUDFLARE_CREDENTIALS_JSON=self.CRED,
                       CLOUDFLARE_HOME_DOMAIN="home.example.com",
                       CLOUDFLARE_PANEL_DOMAIN="panel.example.com")
        cfg.update(kw)
        return cfg

    def test_local_mode_outputs(self):
        cfg = self.local_cfg()
        self.assertEqual(gen.validate(cfg), [])
        self.assertEqual(gen.cloudflare_mode(cfg), "local")
        s = gen.summary_dict(cfg)
        self.assertEqual(s["remote_access"]["cloudflare_tunnel"]["mode"], "local")
        self.assertEqual(s["remote_access"]["cloudflare_tunnel"]["home_domain"], "home.example.com")
        self.assertNotIn("s3cr3tTunnelSecret", str(s))
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            files = gen.write_outputs(cfg, out)
            self.assertIn("cloudflare_config", files)
            self.assertIn("cloudflare_credentials", files)
            cj = out / "etc/cloudflared/123e4567-e89b-12d3-a456-426614174000.json"
            self.assertTrue(cj.is_file())
            self.assertEqual(oct(cj.stat().st_mode & 0o777), "0o600")
            yml = (out / "etc/cloudflared/config.yml").read_text()
            self.assertIn("tunnel: 123e4567-e89b-12d3-a456-426614174000", yml)
            self.assertIn("hostname: home.example.com", yml)
            self.assertIn("service: http://localhost:8123", yml)
            self.assertIn("service: http_status:404", yml)

    def test_both_modes_rejected(self):
        cfg = self.local_cfg(CLOUDFLARE_TUNNEL_TOKEN="eyJhbGciOiJIUzI1NiJ9.long.token.value.here")
        errs = [e for e in gen.validate(cfg) if "только один" in e]
        self.assertTrue(errs)

    def test_bad_credentials_rejected(self):
        for bad in ("{not json", '{"TunnelID":"nope"}', '[]'):
            cfg = self.local_cfg(CLOUDFLARE_CREDENTIALS_JSON=bad)
            errs = [e for e in gen.validate(cfg) if "CLOUDFLARE" in e]
            self.assertTrue(errs, bad)

    def test_local_requires_domains(self):
        cfg = self.local_cfg(CLOUDFLARE_HOME_DOMAIN="not a domain")
        errs = [e for e in gen.validate(cfg) if "CLOUDFLARE_HOME_DOMAIN" in e]
        self.assertTrue(errs)


class TestTailscale(unittest.TestCase):
    def test_tailscale_default_on_and_opt_out(self):
        # Tailscale включён по умолчанию (бесплатно, без карты): без явного
        # ENABLE_TAILSCALE готовый конфиг уже содержит tailscale-сервисы.
        cfg = base_cfg()
        self.assertEqual(gen.validate(cfg), [])
        s = gen.summary_dict(cfg)
        self.assertTrue(s["remote_access"]["tailscale"]["enabled"])
        self.assertTrue(s["services"]["tailscale"])
        # Явное выключение возвращает старое поведение.
        cfg_off = base_cfg(ENABLE_TAILSCALE="0")
        self.assertEqual(gen.validate(cfg_off), [])
        s_off = gen.summary_dict(cfg_off)
        self.assertFalse(s_off["remote_access"]["tailscale"]["enabled"])
        self.assertFalse(s_off["services"]["tailscale"])

    def test_tailscale_routed_outputs(self):
        cfg = base_cfg(ENABLE_TAILSCALE="1",
                       TAILSCALE_AUTHKEY="tskey-auth-k1234567890abcdef")
        self.assertEqual(gen.validate(cfg), [])
        s = gen.summary_dict(cfg)
        ts = s["remote_access"]["tailscale"]
        self.assertTrue(ts["enabled"])
        self.assertEqual(ts["hostname"], "pc-router")
        self.assertEqual(ts["advertise_routes"], "192.168.5.0/24")
        self.assertNotIn("tskey-auth", str(s))
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            files = gen.write_outputs(cfg, out)
            ak = out / "etc/tailscale/authkey"
            self.assertIn("tailscale_authkey", files)
            self.assertTrue(ak.is_file())
            self.assertEqual(oct(ak.stat().st_mode & 0o777), "0o600")
            self.assertIn("tailscale_routes", files)
            self.assertEqual((out / "etc/tailscale/advertise-routes").read_text().strip(),
                             "192.168.5.0/24")
        self.assertNotIn("TAILSCALE_AUTHKEY", gen.gen_pc_router_env(cfg))

    def test_tailscale_bridged_no_routes(self):
        cfg = base_cfg(PC_ROUTER_MODE="bridged", LAN_IP="192.168.0.2",
                       LAN_GATEWAY="192.168.0.1",
                       ENABLE_TAILSCALE="1")
        self.assertEqual(gen.validate(cfg), [])
        self.assertEqual(gen.tailscale_routes(cfg), "")

    def test_tailscale_bad_authkey_and_routes(self):
        cfg = base_cfg(ENABLE_TAILSCALE="1", TAILSCALE_AUTHKEY="not-a-key")
        self.assertTrue(any("TAILSCALE_AUTHKEY" in e for e in gen.validate(cfg)))
        cfg2 = base_cfg(ENABLE_TAILSCALE="1", TAILSCALE_ADVERTISE_ROUTES="banana")
        self.assertTrue(any("ADVERTISE_ROUTES" in e for e in gen.validate(cfg2)))
        cfg3 = base_cfg(ENABLE_TAILSCALE="1", TAILSCALE_ADVERTISE_ROUTES="none")
        self.assertEqual(gen.validate(cfg3), [])
        self.assertEqual(gen.tailscale_routes(cfg3), "")

    def test_tailscale_firewall_zone_and_network(self):
        cfg = base_cfg(ENABLE_TAILSCALE="1",
                       TAILSCALE_AUTHKEY="tskey-auth-k1234567890abcdef")
        fw = gen.gen_firewall(cfg)
        self.assertIn("option name 'tailscale'", fw)
        self.assertIn("list network 'tailscale'", fw)
        self.assertIn("option src 'tailscale'", fw)
        net = gen.gen_network(cfg)
        self.assertIn("config interface 'tailscale'", net)
        self.assertIn("option device 'tailscale0'", net)
        cfg_off = base_cfg(ENABLE_TAILSCALE="0")
        self.assertNotIn("option name 'tailscale'", gen.gen_firewall(cfg_off))
        self.assertNotIn("tailscale0", gen.gen_network(cfg_off))

    def test_tailscale_no_authkey_warns(self):
        cfg = base_cfg(ENABLE_TAILSCALE="1")
        self.assertEqual(gen.validate(cfg), [])
        self.assertTrue(any("authkey" in w for w in gen.build_warnings(cfg)))
