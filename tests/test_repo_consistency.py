#!/usr/bin/env python3
"""Сквозные тесты репозитория: синтаксис скриптов, dry-run установщиков,
консистентность docker-образов между compose и OpenWrt-сервисами, YAML.

Запуск: python3 -m unittest discover -s tests -v
(PyYAML необязателен: YAML-тесты пропускаются без него; в CI он ставится.)
"""
import gzip
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUN_TIMEOUT = 120


def run(cmd, cwd=ROOT, env=None, timeout=RUN_TIMEOUT):
    e = dict(os.environ)
    if env:
        e.update(env)
    return subprocess.run(cmd, cwd=str(cwd), env=e, capture_output=True, text=True, timeout=timeout)


def read(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


class TestShellSyntax(unittest.TestCase):
    def test_all_host_scripts_bash_n(self):
        scripts = [ROOT / "install.sh"] + sorted((ROOT / "scripts").glob("*.sh")) + sorted((ROOT / "windows").glob("*.sh"))
        self.assertTrue(scripts)
        for s in scripts:
            r = run(["bash", "-n", str(s)])
            self.assertEqual(r.returncode, 0, f"bash -n {s.name}: {r.stderr}")

    def test_openwrt_scripts_sh_n(self):
        candidates = (
            list((ROOT / "openwrt/files/usr/libexec/pc-router").glob("*.sh"))
            + list((ROOT / "openwrt/files/usr/sbin").glob("*"))
            + list((ROOT / "openwrt/files/etc/init.d").glob("*"))
            + [ROOT / "openwrt/files/etc/uci-defaults/99-pc-router",
               ROOT / "openwrt/files/etc/hotplug.d/block/99-pc-router-storage",
               ROOT / "openwrt/files/etc/firewall.pc-router",
               ROOT / "openwrt/files/usr/lib/cgi-bin/pc-router-status.cgi"]
        )
        for s in candidates:
            if s.is_dir():
                continue
            r = run(["sh", "-n", str(s)])
            self.assertEqual(r.returncode, 0, f"sh -n {s}: {r.stderr}")

    def test_scripts_executable(self):
        for rel in ["install.sh", "scripts/build-openwrt-image.sh", "scripts/write-image.sh",
                    "scripts/qemu-test.sh", "scripts/detect-hardware.sh", "scripts/setup-wizard.sh",
                    "tools/generate_config.py",
                    "openwrt/files/etc/init.d/homeassistant",
                    "openwrt/files/etc/init.d/pc-router-storage",
                    "openwrt/files/usr/sbin/pc-router-status",
                    "openwrt/files/usr/sbin/pc-router-speed",
                    "openwrt/files/etc/init.d/pc-router-tune",
                    "windows/build-in-wsl.sh",
                    "openwrt/files/usr/sbin/pc-router-erase-os",
                    "openwrt/files/usr/sbin/pc-router-update",
                    "openwrt/files/usr/sbin/pc-router-vpn"]:
            mode = os.stat(ROOT / rel).st_mode
            self.assertTrue(mode & stat.S_IXUSR, f"{rel} не исполняемый")


class TestDetectHardware(unittest.TestCase):
    def test_json_output_valid(self):
        r = run(["bash", "scripts/detect-hardware.sh", "--json"])
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        for key in ("interfaces", "ethernet", "radios", "disks", "suggested_config"):
            self.assertIn(key, data)
        self.assertIn("ETH_LAN", data["suggested_config"])


class TestWizardAndBuildDryRun(unittest.TestCase):
    def test_wizard_noninteractive_and_generator(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.env"
            sec = Path(td) / "config.secrets.env"
            env = {
                "UPLINK_SSID": "MainRouter", "UPLINK_PASSWORD": "mainpassword123",
                "AP_PASSWORD": "pcrouterpass123", "ROOT_PASSWORD": "rootpassword123",
                "SAMBA_PASSWORD": "sambapass123", "FILEBROWSER_ADMIN_PASSWORD": "fbpassword123",
                "HA_CPU_LIMIT": "1.5",
            }
            r = run(["bash", "scripts/setup-wizard.sh", "--yes", "--config", str(cfg), "--secrets", str(sec)], env=env)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertTrue(cfg.exists())
            self.assertEqual(oct(os.stat(sec).st_mode)[-3:], "600")
            self.assertNotIn("mainpassword123", cfg.read_text())
            cfg_text = cfg.read_text()
            self.assertIn("LAN_GATEWAY=192.168.0.1", cfg_text)   # под главный роутер владельца
            self.assertIn("UPLINK_SUBNET=192.168.0.0/24", cfg_text)
            self.assertIn("HA_CPU_LIMIT=1.5", cfg_text)
            self.assertIn("mainpassword123", sec.read_text())
            # build dry-run по этому конфигу собирает overlay
            out = Path(td) / "out"
            work = Path(td) / "work"
            r2 = run(["bash", "scripts/build-openwrt-image.sh", "--dry-run",
                      "--config", str(cfg), "--secrets", str(sec),
                      "--out", str(out), "--workdir", str(work)])
            self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
            overlay = work / "rootfs-overlay"
            self.assertTrue((overlay / "etc/config/wireless").exists())
            self.assertTrue((overlay / "etc/config/network").exists())
            self.assertTrue((overlay / "usr/sbin/pc-router-status").exists())
            ha = (overlay / "etc/pc-router/homeassistant-configuration.yaml").read_text()
            self.assertIn("Europe/Amsterdam", ha)
            self.assertNotIn("__TIME_ZONE__", ha)
            build_info = (overlay / "etc/pc-router/build-info.env").read_text()
            self.assertIn("BUILD_OPENWRT_VERSION=", build_info)
            self.assertIn("BUILD_GIT_COMMIT=", build_info)
            secrets_mode = oct(os.stat(overlay / "etc/pc-router/secrets.env").st_mode)[-3:]
            self.assertEqual(secrets_mode, "600")


class TestWriteImageDryRun(unittest.TestCase):
    def test_dry_run_prints_dd_and_refuses_missing_image(self):
        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "x.img.gz"
            with gzip.open(img, "wb") as f:
                f.write(b"fake-image")
            r = run(["bash", "scripts/write-image.sh", "--image", str(img), "--device", "/dev/null", "--dry-run"])
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("dd of=/dev/null", r.stdout)
            r2 = run(["bash", "scripts/write-image.sh", "--image", str(Path(td) / "nope.img.gz"),
                      "--device", "/dev/null", "--dry-run"])
            self.assertNotEqual(r2.returncode, 0)


class TestQemuPreflight(unittest.TestCase):
    def test_preflight_reports_qemu_presence(self):
        r = run(["bash", "scripts/qemu-test.sh", "--preflight"])
        out = r.stdout + r.stderr
        self.assertIn("qemu", out.lower())
        import shutil
        if shutil.which("qemu-system-x86_64"):
            self.assertEqual(r.returncode, 0, out)
        else:
            self.assertEqual(r.returncode, 3, out)


class TestDebianDryRun(unittest.TestCase):
    def test_generates_units_with_images(self):
        with tempfile.TemporaryDirectory():
            # OUT_DIR скрипта фиксирован (build/debian-services в репо) — проверяем там,
            # но запускаем с подставным storage path.
            r = run(["bash", "scripts/install-debian-services.sh", "--dry-run",
                     "--storage", "/data/pc-router", "--enable-zigbee"], env={"HA_CPU_LIMIT": "1.5"})
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            units = ROOT / "build/debian-services"
            ha = (units / "pc-router-homeassistant.service").read_text()
            self.assertIn("ghcr.io/home-assistant/home-assistant:stable", ha)
            self.assertIn("/data/pc-router/homeassistant/config:/config", ha)
            self.assertIn("--cpus=1.5", ha)
            fb = (units / "pc-router-filebrowser.service").read_text()
            self.assertIn("8082:80", fb)
            self.assertIn("filebrowser/filebrowser:latest", fb)
            # БД — в локальном каталоге хоста (/database), НЕ внутри хранилища:
            # образ работает uid1000, а на exFAT/NTFS sqlite не работает.
            self.assertIn("FB_DATABASE=/database/filebrowser.db", fb)
            self.assertIn("/var/lib/pc-router/filebrowser:/database", fb)
            self.assertIn("--user 0:0", fb)
            self.assertNotIn("/srv/filebrowser/data", fb)
            self.assertTrue((units / "pc-router-zigbee2mqtt.service").exists())


class TestDockerConsistency(unittest.TestCase):
    IMAGES = [
        "ghcr.io/home-assistant/home-assistant:stable",
        "filebrowser/filebrowser:latest",
        "eclipse-mosquitto:2",
        "koenkk/zigbee2mqtt:latest",
    ]

    def test_images_in_compose_services_and_debian(self):
        compose = read("docker-compose.yml")
        services = read("openwrt/files/usr/libexec/pc-router/services.sh") + read("openwrt/files/usr/libexec/pc-router/common.sh")
        debian = read("scripts/install-debian-services.sh")
        for img in self.IMAGES:
            self.assertIn(img, compose, f"{img} нет в docker-compose.yml")
            self.assertIn(img, services, f"{img} нет в OpenWrt services")
            self.assertIn(img, debian, f"{img} нет в debian installer")

    def test_filebrowser_db_outside_storage_everywhere(self):
        services = read("openwrt/files/usr/libexec/pc-router/services.sh")
        self.assertIn("FB_DATABASE=/database/filebrowser.db", services)
        self.assertIn("--user 0:0", services)
        self.assertIn("filebrowser-data", services)
        debian = read("scripts/install-debian-services.sh")
        self.assertIn("FB_DB_HOST", debian)
        self.assertIn("FB_DATABASE=/database/filebrowser.db", debian)
        ha = read("openwrt/files/usr/sbin/pc-router-ha")
        self.assertIn("filebrowser-data/filebrowser.db", ha)
        status = read("openwrt/files/usr/sbin/pc-router-status")
        for needle in ("storage_entries", "ap_up", "traffic_totals", "pcr_storage_base"):
            self.assertIn(needle, status)

    def test_ports_consistent(self):
        compose = read("docker-compose.yml")
        services = read("openwrt/files/usr/libexec/pc-router/services.sh")
        self.assertIn("8082:80", compose)
        self.assertIn("8082:80", services)
        self.assertIn("--network host", services)  # HA на 8123 хоста определён этим

    def test_yaml_files_parse(self):
        try:
            import yaml  # noqa
        except ImportError:
            self.skipTest("PyYAML не установлен (в CI ставится)")
        for rel in ["docker-compose.yml", "homeassistant/configuration.yaml"]:
            data = yaml.safe_load((ROOT / rel).read_text(encoding="utf-8"))
            self.assertIsInstance(data, dict, rel)
        ha = yaml.safe_load((ROOT / "homeassistant/configuration.yaml").read_text(encoding="utf-8"))
        self.assertIn("homeassistant", ha)
        self.assertIn("recorder", ha)
        compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
        self.assertIn("homeassistant", compose["services"])
        self.assertIn("filebrowser", compose["services"])
        fb = compose["services"]["filebrowser"]
        self.assertEqual(str(fb["user"]), "0:0")
        self.assertTrue(any("FB_DATABASE=/database/filebrowser.db" in e for e in fb["environment"]))
        self.assertTrue(any(v.startswith("fb-data:") for v in fb["volumes"]))
        self.assertIn("fb-data", compose["volumes"])


class TestOverlayAndDocs(unittest.TestCase):
    def test_procd_services(self):
        ha_init = read("openwrt/files/etc/init.d/homeassistant")
        self.assertIn("START=99", ha_init)
        self.assertIn("USE_PROCD=1", ha_init)
        self.assertIn("services.sh apply", ha_init)
        st_init = read("openwrt/files/etc/init.d/pc-router-storage")
        self.assertIn("START=40", st_init)

    def test_performance_tuning_present(self):
        tune = read("openwrt/files/etc/init.d/pc-router-tune")
        self.assertIn("START=70", tune)
        self.assertIn("pcr_apply_performance_tuning", tune)
        common = read("openwrt/files/usr/libexec/pc-router/common.sh")
        self.assertIn("set power_save off", common)
        self.assertIn("scaling_governor", common)
        self.assertIn("nf_conntrack_max", common)
        speed = read("openwrt/files/usr/sbin/pc-router-speed")
        self.assertIn("--iperf", speed)
        self.assertIn("iwinfo", speed)

    def test_dashboard_links(self):
        html = read("openwrt/files/www/pc-router.html")
        self.assertIn("8123", html)
        self.assertIn("8082", html)
        self.assertIn("pc-router-status.cgi", html)
        # Панель в стиле Keenetic: живой график скорости + JSON-опрос + VPN-блок
        self.assertIn('id="spark"', html)
        self.assertIn("pc-router-status.cgi?--json", html)
        self.assertIn("WireGuard", html)
        cgi = read("openwrt/files/usr/lib/cgi-bin/pc-router-status.cgi")
        self.assertIn("QUERY_STRING", cgi)
        self.assertIn("--json", cgi)

    def test_gitignore_protects_secrets(self):
        gi = read(".gitignore")
        self.assertIn("config.secrets.env", gi)
        self.assertIn("config.env", gi)
        self.assertFalse((ROOT / "config.secrets.env").exists(),
                         "config.secrets.env не должен лежать в репозитории")

    def test_readme_key_sections(self):
        readme = read("README.md")
        for needle in ["OpenWrt", "Home Assistant", "setup-wizard", "build-openwrt-image",
                       "write-image", "192.168.5.1", "qemu-test", "WINDOWS.md", "build-image.ps1", "write-to-computer.ps1", "install-replace-main-os.ps1", "pc-router-erase-os", "pc-router-update --system",
                       "REMOTE_ACCESS.md", "pc-router-vpn", "WireGuard"]:
            self.assertIn(needle, readme, f"В README нет раздела/упоминания: {needle}")


class TestOnDeviceServicesSimulation(unittest.TestCase):
    """Симуляция on-device services.sh: docker/uci/id подменены стабами,
    скрипт должен создать контейнеры HA+FileBrowser и засеять конфигурацию."""

    def test_services_apply_with_stub_docker(self):
        import shutil
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            sim_root = td / "root"
            lib = sim_root / "usr/libexec/pc-router"
            shutil.copytree(ROOT / "openwrt/files/usr/libexec/pc-router", lib)
            etc_pcr = sim_root / "etc/pc-router"
            etc_pcr.mkdir(parents=True)
            # Перенаправить абсолютные пути копии на временный корень симуляции
            for f in lib.glob("*.sh"):
                txt = f.read_text(encoding="utf-8")
                txt = txt.replace("/usr/libexec/pc-router", str(lib))
                txt = txt.replace("/etc/pc-router", str(etc_pcr))
                txt = txt.replace("/opt/pc-router", str(sim_root / "opt/pc-router"))
                f.write_text(txt, encoding="utf-8")
            # pc-router.env / secrets.env как после генератора OpenWrt
            (etc_pcr / "pc-router.env").write_text(
                f"TIME_ZONE='Europe/Amsterdam'\nLAN_IP='192.168.5.1'\n"
                f"STORAGE_MOUNT='{td}/mnt/storage'\n"
                "ENABLE_HOMEASSISTANT='1'\nENABLE_FILEBROWSER='1'\nENABLE_ZIGBEE2MQTT='0'\n"
                "HA_CPU_LIMIT='1.5'\nPC_ROUTER_MODE='routed'\n", encoding="utf-8")
            (etc_pcr / "secrets.env").write_text(
                "FILEBROWSER_ADMIN_USER='admin'\nFILEBROWSER_ADMIN_PASSWORD='fbpassword123'\n",
                encoding="utf-8")
            (etc_pcr / "homeassistant-configuration.yaml").write_text(
                read("homeassistant/configuration.yaml"), encoding="utf-8")

            stub_bin = td / "bin"; stub_bin.mkdir()
            state = td / "state"; state.mkdir()
            stubs = {
                "docker": """#!/bin/sh
mkdir -p "$SIM_STATE/containers"
case "$1" in
  info) exit 0 ;;
  image) exit 0 ;;
  inspect)
    for last; do :; done
    if [ -f "$SIM_STATE/containers/$last" ]; then cat "$SIM_STATE/containers/$last"; exit 0; fi
    echo "Error: No such object: $last" >&2; exit 1 ;;
  run)
    echo "run $*" >> "$SIM_STATE/docker.log"
    prev=""; name=""
    for a in "$@"; do [ "$prev" = "--name" ] && name="$a"; prev="$a"; done
    [ -n "$name" ] && echo running > "$SIM_STATE/containers/$name"
    exit 0 ;;
  start) for last; do :; done; echo running > "$SIM_STATE/containers/$last"; exit 0 ;;
  exec) echo "exec $*" >> "$SIM_STATE/docker.log"; exit 0 ;;
  pull) echo "pull $*" >> "$SIM_STATE/docker.log"; exit 0 ;;
  *) exit 0 ;;
esac
""",
                "uci": """#!/bin/sh
case "$*" in *network.lan.ipaddr*) echo 192.168.5.1 ;; esac
exit 0
""",
                "logger": "#!/bin/sh\nexit 0\n",
                "adduser": '#!/bin/sh\ntouch "$SIM_STATE/user_storage"\nexit 0\n',
                "id": """#!/bin/sh
if [ "${1:-}" = "storage" ] && [ -f "$SIM_STATE/user_storage" ]; then echo "uid=1000(storage) gid=1000(storage)"; exit 0; fi
exit 1
""",
            }
            for name, content in stubs.items():
                fp = stub_bin / name
                fp.write_text(content.replace("\n", "\n") if name == "logger" else content, encoding="utf-8")
                fp.chmod(0o755)

            env = {"PATH": f"{stub_bin}:/usr/bin:/bin", "SIM_STATE": str(state)}
            r = run(["sh", str(lib / "services.sh"), "apply"], env=env, timeout=90)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            log = (state / "docker.log").read_text(encoding="utf-8")
            self.assertIn("--name homeassistant", log)
            self.assertIn("ghcr.io/home-assistant/home-assistant:stable", log)
            self.assertIn("--name filebrowser", log)
            self.assertIn("8082:80", log)
            self.assertIn("users add admin", log)
            self.assertIn("--cpus=1.5", log)
            # HA-конфиг засеян во fallback (диск не смонтирован) с заменённым TZ
            seeded = sim_root / "opt/pc-router/storage/homeassistant/config/configuration.yaml"
            self.assertTrue(seeded.exists(), f"нет seeded конфига: {seeded}")
            content = seeded.read_text(encoding="utf-8")
            self.assertIn("Europe/Amsterdam", content)
            self.assertNotIn("__TIME_ZONE__", content)
            # volume контейнера HA указывает именно в эту папку
            self.assertIn(f"{seeded.parent}:/config", log)



class TestWindowsSupport(unittest.TestCase):
    def test_on_device_installer_dry_run(self):
        # Установщик теперь подключает общую common.sh (загрузка с GitHub) —
        # запускаем копию с переписанными абсолютными путями, как в симуляции обновления.
        import gzip as _gz
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            sim_root = td / "rootfs"
            sbin = sim_root / "usr/sbin"
            lib = sim_root / "usr/libexec/pc-router"
            sbin.mkdir(parents=True)
            lib.mkdir(parents=True)
            etc_pc = sim_root / "etc/pc-router"
            etc_pc.mkdir(parents=True)
            common_src = (ROOT / "openwrt/files/usr/libexec/pc-router/common.sh").read_text(encoding="utf-8")
            (lib / "common.sh").write_text(
                common_src.replace("/etc/pc-router", str(etc_pc)), encoding="utf-8")
            (etc_pc / "config.env").write_text("# пустой конфиг для dry-run\n", encoding="utf-8")
            inst_src = (ROOT / "openwrt/files/usr/sbin/pc-router-install-to-disk").read_text(encoding="utf-8")
            inst = sbin / "pc-router-install-to-disk"
            inst.write_text(inst_src.replace("/usr/libexec/pc-router/common.sh", str(lib / "common.sh")),
                            encoding="utf-8")
            inst.chmod(0o755)
            img = td / "x.img.gz"
            with _gz.open(img, "wb") as f:
                f.write(b"fake")
            r = run(["sh", str(inst), "--image", str(img), "--device", "/dev/sdb", "--dry-run"])
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("dd of=/dev/sdb", r.stdout)

    def test_windows_scripts_and_docs(self):
        for rel in ["windows/build-image.ps1", "windows/qemu-test.ps1", "windows/build-in-wsl.sh", "windows/write-to-computer.ps1", "windows/install-replace-main-os.ps1", "docs/WINDOWS.md"]:
            self.assertTrue((ROOT / rel).exists(), f"нет {rel}")
        build_ps1 = read("windows/build-image.ps1")
        self.assertIn("wsl.exe", build_ps1)
        self.assertIn("build-in-wsl.sh", build_ps1)
        self.assertIn("wslpath", build_ps1)
        qemu_ps1 = read("windows/qemu-test.ps1")
        self.assertIn("qemu-system-x86_64.exe", qemu_ps1)
        self.assertIn("snapshot=on", qemu_ps1)
        self.assertIn("hostfwd", qemu_ps1)
        self.assertIn("Expand-GzipFile", qemu_ps1)
        wsl_sh = read("windows/build-in-wsl.sh")
        self.assertIn("rsync", wsl_sh)
        self.assertIn("setup-wizard.sh", wsl_sh)
        self.assertIn("build-openwrt-image.sh", wsl_sh)
        write_ps1 = read("windows/write-to-computer.ps1")
        self.assertIn("PhysicalDrive", write_ps1)
        self.assertIn("AllowSystemDisk", write_ps1)
        self.assertIn("Get-Disk", write_ps1)
        self.assertIn("DryRun", write_ps1)
        replace_ps1 = read("windows/install-replace-main-os.ps1")
        self.assertIn("write-to-computer.ps1", replace_ps1)
        self.assertIn("pc-router-install-to-disk --from-github", replace_ps1)
        self.assertIn("BusType", replace_ps1)
        installer = read("openwrt/files/usr/sbin/pc-router-install-to-disk")
        self.assertIn("ОТКАЗ", installer)
        self.assertIn("dd of=", installer)
        doc = read("docs/WINDOWS.md")
        for needle in ["WSL", "Rufus", "DD", "192.168.0.1", "build-image.ps1", "qemu-test.ps1", "write-to-computer.ps1", "pc-router-install-to-disk"]:
            self.assertIn(needle, doc, needle)


class TestUpdateAndEraseSimulation(unittest.TestCase):
    """Симуляция on-device pc-router-update/erase-os с подменой curl/sysupgrade."""

    def _prepare_sim(self, td):
        import shutil
        sim_root = td / "root"
        lib = sim_root / "usr/libexec/pc-router"
        sbin = sim_root / "usr/sbin"
        lib.mkdir(parents=True); sbin.mkdir(parents=True)
        etc = sim_root / "etc/pc-router"; etc.mkdir(parents=True)
        for src, dst_dir in [(ROOT / "openwrt/files/usr/libexec/pc-router/common.sh", lib),
                             (ROOT / "openwrt/files/usr/sbin/pc-router-update", sbin),
                             (ROOT / "openwrt/files/usr/sbin/pc-router-erase-os", sbin),
                             (ROOT / "openwrt/files/usr/sbin/pc-router-install-to-disk", sbin),
                             (ROOT / "openwrt/files/usr/sbin/pc-router-vpn", sbin),
                             (ROOT / "openwrt/files/usr/sbin/pc-router-status", sbin)]:
            shutil.copy(src, dst_dir / src.name)
        for f in list(lib.glob("*.sh")) + list(sbin.iterdir()):
            txt = f.read_text(encoding="utf-8")
            txt = txt.replace("/usr/libexec/pc-router", str(lib))
            txt = txt.replace("/usr/sbin", str(sbin))
            txt = txt.replace("/etc/pc-router", str(etc))
            txt = txt.replace("/opt/pc-router", str(sim_root / "opt/pc-router"))
            f.write_text(txt, encoding="utf-8")
        (etc / "pc-router.env").write_text(
            f"STORAGE_MOUNT='{td}/mnt/storage'\nUPDATE_GITHUB_REPO='Elmortal/PC-router'\nLAN_IP='192.168.5.1'\n",
            encoding="utf-8")
        return sim_root, sbin

    def test_system_update_dry_run_with_stub_curl(self):
        import hashlib
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            sim_root, sbin = self._prepare_sim(td)
            fixtures = td / "fixtures"; fixtures.mkdir()
            state = td / "state"; state.mkdir()
            fake = b"PC-ROUTER-FAKE-IMAGE-COMBINED"
            fake_efi = b"PC-ROUTER-FAKE-IMAGE-EFI"
            (fixtures / "combined.img.gz").write_bytes(fake)
            (fixtures / "combined-efi.img.gz").write_bytes(fake_efi)
            def sha(b): return hashlib.sha256(b).hexdigest()
            sums = (f"{sha(fake)}  pc-router-openwrt-24.10.6-x86-64-generic-combined.img.gz\n"
                    f"{sha(fake_efi)}  pc-router-openwrt-24.10.6-x86-64-generic-combined-efi.img.gz\n")
            (fixtures / "sha256sums.txt").write_text(sums, encoding="utf-8")
            release = {"tag_name": "v2026.12.24", "assets": [
                {"name": "pc-router-openwrt-24.10.6-x86-64-generic-combined.img.gz",
                 "browser_download_url": "https://example.invalid/combined.img.gz", "size": len(fake)},
                {"name": "pc-router-openwrt-24.10.6-x86-64-generic-combined-efi.img.gz",
                 "browser_download_url": "https://example.invalid/combined-efi.img.gz", "size": len(fake_efi)},
                {"name": "sha256sums.txt",
                 "browser_download_url": "https://example.invalid/sha256sums.txt", "size": len(sums)},
            ]}
            (fixtures / "release.json").write_text(json.dumps(release), encoding="utf-8")
            stub_bin = td / "bin"; stub_bin.mkdir()
            (stub_bin / "curl").write_text("""#!/bin/sh
out=""; url=""; prev=""
for a in "$@"; do [ "$prev" = "-o" ] && out="$a"; case "$a" in http*) url="$a";; esac; prev="$a"; done
case "$url" in
  *api.github.com*) cat "$SIM_FIXTURES/release.json" ;;
  *sha256sums.txt*) cp "$SIM_FIXTURES/sha256sums.txt" "$out" ;;
  *combined-efi*) cp "$SIM_FIXTURES/combined-efi.img.gz" "$out" ;;
  *combined*) cp "$SIM_FIXTURES/combined.img.gz" "$out" ;;
  *) echo "unexpected url: $url" >&2; exit 1 ;;
esac
""", encoding="utf-8")
            (stub_bin / "sysupgrade").write_text('#!/bin/sh\necho "sysupgrade $*" >> "$SIM_STATE/sysupgrade.log"\n', encoding="utf-8")
            (stub_bin / "logger").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            for f in stub_bin.iterdir():
                f.chmod(0o755)
            env = {"PATH": f"{stub_bin}:/usr/bin:/bin", "SIM_STATE": str(state), "SIM_FIXTURES": str(fixtures)}
            r = run(["sh", str(sbin / "pc-router-update"), "--system", "--dry-run"], env=env, timeout=90)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("Последний релиз: v2026.12.24", r.stdout)
            self.assertIn("sha256 совпадает", r.stdout)
            self.assertIn("[dry-run] sysupgrade НЕ выполняется", r.stdout)
            self.assertFalse((state / "sysupgrade.log").exists(), "в dry-run sysupgrade вызываться не должен")

    def test_install_to_disk_from_github_dry_run(self):
        # Тот же curl-стаб/фикстуры, что и у обновления: образ с GitHub качается и
        # проверяется, в dry-run запись на /dev/sdz не выполняется (только план dd).
        import hashlib
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            sim_root, sbin = self._prepare_sim(td)
            fixtures = td / "fixtures"; fixtures.mkdir()
            fake = b"PC-ROUTER-FAKE-IMAGE-COMBINED"
            fake_efi = b"PC-ROUTER-FAKE-IMAGE-EFI"
            (fixtures / "combined.img.gz").write_bytes(fake)
            (fixtures / "combined-efi.img.gz").write_bytes(fake_efi)
            def sha(b): return hashlib.sha256(b).hexdigest()
            sums = (f"{sha(fake)}  pc-router-openwrt-24.10.6-x86-64-generic-combined.img.gz\n"
                    f"{sha(fake_efi)}  pc-router-openwrt-24.10.6-x86-64-generic-combined-efi.img.gz\n")
            (fixtures / "sha256sums.txt").write_text(sums, encoding="utf-8")
            release = {"tag_name": "v2026.12.24", "assets": [
                {"name": "pc-router-openwrt-24.10.6-x86-64-generic-combined.img.gz",
                 "browser_download_url": "https://example.invalid/combined.img.gz", "size": len(fake)},
                {"name": "pc-router-openwrt-24.10.6-x86-64-generic-combined-efi.img.gz",
                 "browser_download_url": "https://example.invalid/combined-efi.img.gz", "size": len(fake_efi)},
                {"name": "sha256sums.txt",
                 "browser_download_url": "https://example.invalid/sha256sums.txt", "size": len(sums)},
            ]}
            (fixtures / "release.json").write_text(json.dumps(release), encoding="utf-8")
            stub_bin = td / "bin"; stub_bin.mkdir()
            (stub_bin / "curl").write_text("""#!/bin/sh
out=""; url=""; prev=""
for a in "$@"; do [ "$prev" = "-o" ] && out="$a"; case "$a" in http*) url="$a";; esac; prev="$a"; done
case "$url" in
  *api.github.com*) cat "$SIM_FIXTURES/release.json" ;;
  *sha256sums.txt*) cp "$SIM_FIXTURES/sha256sums.txt" "$out" ;;
  *combined-efi*) cp "$SIM_FIXTURES/combined-efi.img.gz" "$out" ;;
  *combined*) cp "$SIM_FIXTURES/combined.img.gz" "$out" ;;
  *) echo "unexpected url: $url" >&2; exit 1 ;;
esac
""", encoding="utf-8")
            (stub_bin / "logger").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            for f in stub_bin.iterdir():
                f.chmod(0o755)
            env = {"PATH": f"{stub_bin}:/usr/bin:/bin", "SIM_FIXTURES": str(fixtures)}
            r = run(["sh", str(sbin / "pc-router-install-to-disk"),
                     "--from-github", "--device", "/dev/sdz", "--dry-run"], env=env, timeout=90)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("Релиз: v2026.12.24", r.stdout)
            self.assertIn("sha256 совпадает", r.stdout)
            self.assertIn("dd of=/dev/sdz", r.stdout)

    def test_vpn_tool_and_status_json_simulation(self):
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            sim_root, sbin = self._prepare_sim(td)
            etc = sim_root / "etc/pc-router"
            env_file = etc / "pc-router.env"
            env_file.write_text(env_file.read_text(encoding="utf-8") + (
                "ENABLE_VPN='1'\nVPN_PORT='51820'\nVPN_SUBNET='10.66.0.0/24'\n"
                "ENABLE_DDNS='1'\nDDNS_PROVIDER='duckdns'\nDDNS_DOMAIN='mynetwork'\n"
                "LAN_NETMASK='255.255.255.0'\nUPLINK_SUBNET='192.168.0.0/24'\n"
                "AP_SSID='PC-Router'\nUPLINK_SSID='MainRouter'\nENABLE_TORRENT='1'\nENABLE_TRAFFIC_STATS='1'\n"
            ), encoding="utf-8")
            (etc / "build-info.env").write_text(
                "BUILD_OPENWRT_VERSION=24.10.6\nBUILD_GIT_COMMIT=abc1234\nBUILD_DATE=2026-12-24T10:00:00Z\nBUILD_TAG=v1.0.0-2026.12.24\n",
                encoding="utf-8")
            stub_bin = td / "bin"; stub_bin.mkdir()
            uci_show = td / "uci-show.txt"
            uci_show.write_text(
                "network.wg0=interface\nnetwork.wg0.proto='wireguard'\n"
                "network.cfgLX999=wireguard_wg0\nnetwork.cfgLX999.description='oldphone'\n"
                "network.cfgLX999.public_key='OLDPUBKEY='\nnetwork.cfgLX999.allowed_ips='10.66.0.2/32'\n",
                encoding="utf-8")
            (stub_bin / "uci").write_text("""#!/bin/sh
[ "$1" = "-q" ] && shift
case "$1" in
  get) case "$2" in network.wg0.addresses) echo "10.66.0.1/24" ;; *) echo "" ;; esac ;;
  show) cat "$SIM_UCI_SHOW" ;;
  add) echo "cfgLX123" ;;
  *) : ;;
esac
exit 0
""", encoding="utf-8")
            (stub_bin / "wg").write_text("""#!/bin/sh
case "$1" in
  genkey) n=$(cat "$SIM_WG_N" 2>/dev/null || echo 0); n=$((n+1)); echo "$n" > "$SIM_WG_N"; echo "FAKEPRIVKEY$n=AAAAAAAA" ;;
  pubkey) read -r _k; echo "FAKEPUBKEY=" ;;
  *) : ;;
esac
exit 0
""", encoding="utf-8")
            for f in stub_bin.iterdir():
                f.chmod(0o755)
            env = {"PATH": f"{stub_bin}:/usr/bin:/bin",
                   "SIM_UCI_SHOW": str(uci_show), "SIM_WG_N": str(td / "wg-n"),
                   "PCR_WG_CLIENTS_DIR": str(td / "clients"),
                   "PCR_WG_SERVER_PUB_FILE": str(td / "wg-server.pub"),
                   "PCR_WG_NO_IP_LOOKUP": "1"}
            r = run(["sh", str(sbin / "pc-router-vpn"), "add-client", "phone", "--dry-run"], env=env, timeout=90)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            conf = td / "clients/phone.conf"
            self.assertTrue(conf.exists(), r.stdout)
            ctext = conf.read_text(encoding="utf-8")
            self.assertIn("Endpoint = mynetwork.duckdns.org:51820", ctext)
            self.assertIn("Address = 10.66.0.3/32", ctext)  # .2 уже занят фикстурой
            self.assertIn("192.168.5.0/24", ctext)          # LAN в split AllowedIPs
            self.assertIn("10.66.0.0/24", ctext)
            self.assertIn("[dry-run]", r.stdout)
            # JSON-статус для графической панели
            r2 = run(["sh", str(sbin / "pc-router-status"), "--json"], env=env, timeout=90)
            self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
            data = json.loads(r2.stdout)
            self.assertEqual(data["services"]["vpn"]["peers"], 1)
            self.assertTrue(data["services"]["vpn"]["enabled"])
            self.assertTrue(data["services"]["torrent"])
            self.assertEqual(data["build"]["tag"], "v1.0.0-2026.12.24")
            self.assertIn("clients", data)
            self.assertIn("wan", data)
            self.assertIsInstance(data["wifi"]["ap_up"], bool)
            self.assertIn("ap_iface", data["wifi"])
            self.assertIn("sta_iface", data["wifi"])
            self.assertIsInstance(data.get("storage_entries"), list)
            self.assertIn("traffic_totals", data["services"])
        # Условные пакеты новых сервисов — в сборке образа
        build_sh = read("scripts/build-openwrt-image.sh")
        for needle in ("wireguard-tools", "ddns-scripts", "transmission-daemon", "nlbwmon", "BUILD_TAG"):
            self.assertIn(needle, build_sh)

    def test_erase_os_dry_run(self):
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            sim_root, sbin = self._prepare_sim(td)
            r = run(["sh", str(sbin / "pc-router-erase-os"), "--device", "/dev/sdz", "--dry-run"])
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("[dry-run] План", r.stdout)
            self.assertIn("ERASE-sdz", r.stdout)

    def test_release_workflow(self):
        wf = read(".github/workflows/build-release.yml")
        for needle in ["build-openwrt-image.sh", "action-gh-release", "sha256sums", "workflow_dispatch"]:
            self.assertIn(needle, wf, needle)
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML не установлен")
        for rel in [".github/workflows/build-release.yml", ".github/workflows/ci.yml"]:
            data = yaml.safe_load(read(rel))
            self.assertIn("jobs", data, rel)
        upd = read("openwrt/files/usr/sbin/pc-router-update")
        for needle in ["api.github.com", "sysupgrade", "verify_sha256", "--file"]:
            self.assertIn(needle, upd, needle)
        erase = read("openwrt/files/usr/sbin/pc-router-erase-os")
        for needle in ["ERASE-", "root_disk_name", "STORAGE_MOUNT", "--windows"]:
            self.assertIn(needle, erase, needle)




class TestFrpRelayConsistency(unittest.TestCase):
    def test_frpc_service_and_build_package(self):
        init = ROOT / "openwrt/files/etc/init.d/pc-router-frpc"
        self.assertTrue(init.is_file(), "нет init.d/pc-router-frpc")
        self.assertIn("frpc.toml", init.read_text())
        build = (ROOT / "scripts/build-openwrt-image.sh").read_text()
        self.assertIn('ENABLE_RELAY', build)
        self.assertIn("frpc", build)

    def test_vps_examples_and_docs(self):
        self.assertTrue((ROOT / "docs/frp/frps.toml.example").is_file())
        self.assertTrue((ROOT / "docs/frp/Caddyfile.example").is_file())
        remote = (ROOT / "docs/REMOTE_ACCESS.md").read_text()
        self.assertIn("KeenDNS-аналог", remote)

class TestDebianDesktopProfile(unittest.TestCase):
    def test_installer_exists_with_kde_and_dry_run(self):
        inst = ROOT / "scripts/debian-desktop/install-router-desktop.sh"
        self.assertTrue(inst.is_file())
        self.assertTrue(os.access(inst, os.X_OK), "install-router-desktop.sh не исполняемый")
        text = inst.read_text()
        for needle in ("kde-plasma-desktop", "sddm", "chromium", "--kiosk",
                       "hostapd", "dnsmasq", "nftables", "pc-router-vpn init",
                       "install-debian-services.sh", "--dry-run",
                       "unmask hostapd", "DESKTOP_PASSWORD", "chpasswd",
                       "/sys/class/net/enp", "'wlo*'",
                       "nmcli connection delete pc-router-uplink || true",
                       "WIFI_COUNTRY", "phy80211", '"tailscale0"', "sta_ch",
                       "UNMANAGED_LIST", "redact_secrets", "AP_PASSWORD длиной",
                       'ENABLE_TAILSCALE="${ENABLE_TAILSCALE:-1}"', "по умолчанию включён",
                       "ENABLE_ZAPRET", "queue to 200", "pc-router-zapret.service",
                       "VPN_CLIENT_CONF_FILE", "pc-router-vpnclient.service",
                       "wg-quick up pcrvpn", "VPN_CLIENT_KILLSWITCH",
                       "/opt/zapret/nfqws", "ZAPRET_ARGS", "--dpi-desync",
                       "systemd_escape", "cf_arch", "restart pc-router-panel.service",
                       "passwd -S"):
            self.assertIn(needle, text)
        self.assertIn("DESKTOP.md", (ROOT / "README.md").read_text())

    def test_desktop_doc(self):
        doc = ROOT / "docs/DESKTOP.md"
        self.assertTrue(doc.is_file())
        text = doc.read_text()
        self.assertIn("OpenWrt", text)
        self.assertIn("KDE", text)
        self.assertIn("Zapret", text)
        self.assertIn("ENABLE_ZAPRET=1", text)

    def test_panel_build_status_shape(self):
        import importlib.util as _iu
        panel = ROOT / "scripts/debian-desktop/pc-router-panel.py"
        self.assertTrue(panel.is_file())
        spec = _iu.spec_from_file_location("pc_panel", panel)
        mod = _iu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        s = mod.build_status()
        for k in ("mode", "lan_ip", "wan", "wifi", "clients", "services", "build"):
            self.assertIn(k, s)
        self.assertEqual(s["mode"], "debian")
        for k in ("vpn", "relay"):
            self.assertIn(k, s["services"])
        txt = mod.status_text(s)
        self.assertIn("PC-router", txt)



class TestCloudflareTunnelConsistency(unittest.TestCase):
    def test_init_script_downloads_binary(self):
        init = ROOT / "openwrt/files/etc/init.d/pc-router-cloudflared"
        self.assertTrue(init.is_file(), "нет init.d/pc-router-cloudflared")
        self.assertTrue(os.access(init, os.X_OK), "pc-router-cloudflared не исполняемый")
        text = init.read_text()
        for needle in ("cloudflared-linux-amd64", "/etc/cloudflared/token",
                       "tunnel --no-autoupdate run --token", "ensure_bin"):
            self.assertIn(needle, text)

    def test_templates_have_keys(self):
        cfg = (ROOT / "config.example.env").read_text()
        sec = (ROOT / "config.secrets.example.env").read_text()
        self.assertIn("ENABLE_CLOUDFLARE=0", cfg)
        self.assertIn("ENABLE_RELAY=0", cfg)
        self.assertIn("CLOUDFLARE_TUNNEL_TOKEN=", sec)
        self.assertIn("FRP_TOKEN=", sec)

    def test_debian_installer_cloudflare_branch(self):
        text = (ROOT / "scripts/debian-desktop/install-router-desktop.sh").read_text()
        for needle in ("CLOUDFLARE_TUNNEL_TOKEN", "cloudflared-linux-$cf_arch",
                       "pc-router-cloudflared.service", "/etc/cloudflared/token",
                       "run $CF_TID"):
            self.assertIn(needle, text)

    def test_docs_section(self):
        text = (ROOT / "docs/REMOTE_ACCESS.md").read_text()
        self.assertIn("Cloudflare Tunnel: KeenDNS-аналог вообще без VPS", text)
        self.assertIn("ENABLE_CLOUDFLARE", text)



class TestCloudflareLocalModeConsistency(unittest.TestCase):
    def test_init_supports_local_config(self):
        text = (ROOT / "openwrt/files/etc/init.d/pc-router-cloudflared").read_text()
        self.assertIn("/etc/cloudflared/config.yml", text)
        self.assertIn("tunnel --config", text)

    def test_installer_and_templates_local(self):
        inst = (ROOT / "scripts/debian-desktop/install-router-desktop.sh").read_text()
        for needle in ("CLOUDFLARE_CREDENTIALS_JSON", "CLOUDFLARE_HOME_DOMAIN", "config.yml"):
            self.assertIn(needle, inst)
        sec = (ROOT / "config.secrets.example.env").read_text()
        self.assertIn("CLOUDFLARE_CREDENTIALS_JSON=", sec)
        cfg = (ROOT / "config.example.env").read_text()
        self.assertIn("CLOUDFLARE_HOME_DOMAIN=", cfg)

    def test_docs_local_section(self):
        text = (ROOT / "docs/REMOTE_ACCESS.md").read_text()
        self.assertIn("локально управляемый туннель", text)
        self.assertIn("Без Zero Trust и без карты", text)
        self.assertIn("cloudflared tunnel create", text)



class TestTailscaleConsistency(unittest.TestCase):
    def test_init_and_helper_exist(self):
        init = ROOT / "openwrt/files/etc/init.d/pc-router-tailscale"
        self.assertTrue(init.is_file(), "нет init.d/pc-router-tailscale")
        self.assertTrue(os.access(init, os.X_OK), "pc-router-tailscale не исполняемый")
        text = init.read_text()
        for needle in ("tailscaled", "pkgs.tailscale.com", "/dev/net/tun",
                       "userspace-networking", "tailscale-up.sh"):
            self.assertIn(needle, text)
        helper = ROOT / "openwrt/files/usr/libexec/pc-router/tailscale-up.sh"
        self.assertTrue(helper.is_file())
        htext = helper.read_text()
        for needle in ("--accept-dns=false", "--authkey", "/etc/tailscale/authkey",
                       "/etc/tailscale/advertise-routes"):
            self.assertIn(needle, htext)

    def test_build_and_templates(self):
        build = (ROOT / "scripts/build-openwrt-image.sh").read_text()
        self.assertIn("ENABLE_TAILSCALE", build)
        self.assertIn("tailscale", build)
        self.assertIn("ENABLE_TAILSCALE=1", (ROOT / "config.example.env").read_text())
        self.assertIn("TAILSCALE_AUTHKEY=", (ROOT / "config.secrets.example.env").read_text())

    def test_installer_branch_and_docs(self):
        inst = (ROOT / "scripts/debian-desktop/install-router-desktop.sh").read_text()
        for needle in ("TAILSCALE_AUTHKEY", "tailscale.com/install.sh", "--advertise-routes"):
            self.assertIn(needle, inst)
        doc = (ROOT / "docs/REMOTE_ACCESS.md").read_text()
        self.assertIn("Tailscale: полностью бесплатно, без карты и без VPS", doc)
        self.assertIn("ENABLE_TAILSCALE=1", doc)



class TestTryUbuntuGuide(unittest.TestCase):
    def test_guide_exists_and_linked(self):
        guide = ROOT / "docs/TRY_UBUNTU.md"
        self.assertTrue(guide.is_file(), "нет docs/TRY_UBUNTU.md")
        text = guide.read_text()
        for needle in ("install-router-desktop.sh", "--dry-run", "VirtualBox",
                       "192.168.5.1", "Alt+F4", "tailscale up",
                       "Edit route approval"):
            self.assertIn(needle, text)
        self.assertIn("TRY_UBUNTU.md", (ROOT / "README.md").read_text())
        self.assertIn("TRY_UBUNTU.md", (ROOT / "docs/DESKTOP.md").read_text())



class TestDebianPanelTrafficAndTiles(unittest.TestCase):
    def _load_panel(self):
        import importlib.util as _iu
        panel = ROOT / "scripts/debian-desktop/pc-router-panel.py"
        spec = _iu.spec_from_file_location("pc_panel2", panel)
        mod = _iu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_traffic_fields_present(self):
        mod = self._load_panel()
        s = mod.build_status()
        svc = s["services"]
        self.assertIn("traffic_stats", svc)
        self.assertIn("traffic_totals", svc)
        tt = svc["traffic_totals"]
        if s["wan"].get("device"):
            self.assertIsInstance(tt["rx_bytes"], int)
            self.assertIsInstance(tt["tx_bytes"], int)
            self.assertTrue(svc["traffic_stats"] or tt["rx_bytes"] == 0)
        self.assertIn("Трафик с загрузки", mod.status_text(s))

    def test_port_open_helper(self):
        import socket as _s
        mod = self._load_panel()
        srv = _s.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        try:
            self.assertTrue(mod.port_open(port, timeout=1))
        finally:
            srv.close()
        self.assertFalse(mod.port_open(port, timeout=0.3))

    def test_dashboard_hides_luci_tiles_on_debian(self):
        html = (ROOT / "openwrt/files/www/pc-router.html").read_text()
        self.assertIn('id="tile-wifi-settings"', html)
        self.assertIn('id="tile-traffic-quick"', html)
        self.assertIn("s.mode === 'debian'", html)
        self.assertIn("function fmtBytes", html)
        self.assertIn("traffic_totals", html)
    def test_relay_info_from_frp_config(self):
        import tempfile as _tf
        mod = self._load_panel()
        with _tf.NamedTemporaryFile("w", suffix=".toml", delete=False) as f:
            f.write('serverAddr = "vps.example.com"\nserverPort = 7000\n'
                    '[[proxies]]\nremotePort = 18123\n[[proxies]]\nremotePort = 18080\n')
            path = f.name
        old = mod.FRP_CONF
        mod.FRP_CONF = path
        try:
            info = mod.relay_info()
        finally:
            mod.FRP_CONF = old
        self.assertTrue(info["enabled"])
        self.assertEqual(info["server"], "vps.example.com")
        self.assertEqual(info["ha_remote_port"], "18123")
        self.assertEqual(info["panel_remote_port"], "18080")

    def test_wifi_info_has_uplink_ssid(self):
        mod = self._load_panel()
        w = mod.wifi_info()
        self.assertIn("uplink_ssid", w)
        self.assertIsInstance(w["uplink_ssid"], str)

    def test_dashboard_hides_luci_system_links_on_debian(self):
        html = (ROOT / "openwrt/files/www/pc-router.html").read_text()
        self.assertIn('class="luci-link"', html)
        self.assertIn('id="sys-update-note"', html)
        self.assertIn('id="footer-luci"', html)
    def test_wifi_ap_status_fields(self):
        mod = self._load_panel()
        w = mod.wifi_info()
        self.assertIn("ap_iface", w)
        self.assertIn("ap_up", w)
        self.assertIsInstance(w["ap_up"], bool)
        self.assertIn("sta_iface", w)

    def test_storage_entries_shape(self):
        import tempfile as _tf
        mod = self._load_panel()
        with _tf.TemporaryDirectory() as td:
            Path(td, "afile.txt").write_text("hello")
            Path(td, "zdir").mkdir()
            Path(td, ".hidden").write_text("x")
            old = mod.STORAGE
            mod.STORAGE = td
            try:
                entries = mod.storage_entries()
            finally:
                mod.STORAGE = old
        names = [e["name"] for e in entries]
        self.assertEqual(names, ["zdir", "afile.txt"])  # папки первыми, скрытые пропущены
        self.assertTrue(entries[0]["dir"])
        self.assertEqual(entries[1]["size_bytes"], 5)

    def test_panel_tailscale_running_state(self):
        mod = self._load_panel()
        orig = mod.run_cmd
        try:
            mod.run_cmd = lambda args, timeout=5: '{"BackendState":"Running"}' if args and args[0] == "tailscale" else ""
            self.assertTrue(mod.tailscale_running())
            mod.run_cmd = lambda args, timeout=5: '{"BackendState":"NeedsLogin"}' if args and args[0] == "tailscale" else ""
            self.assertFalse(mod.tailscale_running())
            mod.run_cmd = lambda args, timeout=5: ""
            self.assertFalse(mod.tailscale_running())
        finally:
            mod.run_cmd = orig

    def test_desktop_tailscale_default_on_and_opt_out(self):
        r = run(["bash", "scripts/debian-desktop/install-router-desktop.sh", "--dry-run"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("tailscale up", r.stdout)
        self.assertIn("tailscaled", r.stdout)
        r0 = run(["bash", "scripts/debian-desktop/install-router-desktop.sh", "--dry-run"],
                 env={"ENABLE_TAILSCALE": "0"})
        self.assertEqual(r0.returncode, 0, r0.stdout + r0.stderr)
        self.assertNotIn("tailscale up", r0.stdout)
        self.assertIn("выключен (ENABLE_TAILSCALE=0)", r0.stdout)

    def test_desktop_zapret_opt_in_queue_rules(self):
        r = run(["bash", "scripts/debian-desktop/install-router-desktop.sh", "--dry-run"],
                env={"ENABLE_ZAPRET": "1"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("queue to 200", r.stdout)
        self.assertIn("pc-router-zapret.service", r.stdout)
        self.assertIn("/opt/zapret/nfqws", r.stdout)
        r0 = run(["bash", "scripts/debian-desktop/install-router-desktop.sh", "--dry-run"])
        self.assertEqual(r0.returncode, 0, r0.stdout + r0.stderr)
        self.assertNotIn("queue to 200", r0.stdout)
        self.assertNotIn("pc-router-zapret.service", r0.stdout)

    def test_desktop_vpn_client_gateway_dry_run(self):
        import tempfile as _tf
        self.assertIn("VPN для всей сети", (ROOT / "openwrt/files/www/pc-router.html").read_text())
        conf = (
            "[Interface]\n"
            "PrivateKey = FAKEPRIVATEKEYAAAAAAAAAAAAAAAAAAAAAAAAAAA=\n"
            "Address = 10.8.0.2/32\n"
            "DNS = 1.1.1.1\n"
            "PostUp = echo stripped\n\n"
            "[Peer]\n"
            "PublicKey = FAKEPUBLICKEYBBBBBBBBBBBBBBBBBBBBBBBBBBB=\n"
            "Endpoint = vpn.provider.example:51820\n"
            "AllowedIPs = 0.0.0.0/0, ::/0\n"
        )
        with _tf.TemporaryDirectory() as td:
            cfg_path = Path(td) / "provider.conf"
            cfg_path.write_text(conf)
            r = run(["bash", "scripts/debian-desktop/install-router-desktop.sh", "--dry-run"],
                    env={"VPN_CLIENT_CONF_FILE": str(cfg_path)})
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("pc-router-vpnclient.service", r.stdout)
            self.assertIn("wg-quick up pcrvpn", r.stdout)
            self.assertIn('oifname "pcrvpn" masquerade', r.stdout)
            self.assertIn('oifname "pcrvpn" accept', r.stdout)
            self.assertIn("server=1.1.1.1", r.stdout)  # DNS клиентов — из конфига туннеля
            r_bad = run(["bash", "scripts/debian-desktop/install-router-desktop.sh", "--dry-run"],
                        env={"VPN_CLIENT_CONF_FILE": str(Path(td) / "missing.conf")})
            self.assertNotEqual(r_bad.returncode, 0)
            self.assertIn("VPN_CLIENT_CONF_FILE", r_bad.stdout + r_bad.stderr)

    def test_panel_vpn_client_info(self):
        mod = self._load_panel()
        info = mod.vpn_client_info()
        self.assertEqual(info["iface"], "pcrvpn")
        self.assertIsInstance(info["enabled"], bool)
        self.assertIsInstance(info["up"], bool)
        s = mod.build_status()
        self.assertIn("vpn_client", s["services"])

    def test_panel_network_info_and_no_secret_leak(self):
        import tempfile as _tf
        mod = self._load_panel()
        with _tf.TemporaryDirectory() as td:
            td = Path(td)
            (td / "hostapd.conf").write_text(
                "ssid=MEGAVOLT1\nchannel=44\nhw_mode=a\ncountry_code=RU\nwpa_passphrase=SUPERSECRET123\n")
            (td / "dnsmasq.conf").write_text(
                "dhcp-range=192.168.5.100,192.168.5.200,255.255.255.0,24h\nserver=1.1.1.1\n")
            old_h, old_d = mod.HOSTAPD_CONF, mod.DNSMASQ_CONF
            mod.HOSTAPD_CONF, mod.DNSMASQ_CONF = str(td / "hostapd.conf"), str(td / "dnsmasq.conf")
            try:
                ws = mod.wifi_settings()
                self.assertEqual(ws["ap_ssid"], "MEGAVOLT1")
                self.assertEqual(ws["ap_channel"], "44")
                self.assertEqual(ws["ap_country"], "RU")
                self.assertTrue(ws["ap_password_set"])
                self.assertNotIn("SUPERSECRET123", repr(ws))
                ds = mod.dhcp_settings()
                self.assertEqual(ds["range"]["start"], "192.168.5.100")
                self.assertEqual(ds["range"]["lease"], "24h")
                self.assertEqual(ds["upstream_dns"], "1.1.1.1")
                ni = mod.network_info()
                self.assertIn("lan_ip", ni)
                s = mod.build_status()
                for k in ("network", "wifi_settings", "dhcp_settings"):
                    self.assertIn(k, s)
                self.assertNotIn("SUPERSECRET123", mod.status_text(s))
            finally:
                mod.HOSTAPD_CONF, mod.DNSMASQ_CONF = old_h, old_d

    def test_panel_api_admin_key_gating(self):
        import http.client, http.server, json as _json, subprocess as _sp, threading as _th
        mod = self._load_panel()
        calls = []
        class _R:
            returncode = 0; stdout = ""; stderr = ""
        orig_run, orig_key = _sp.run, mod.PCR_ADMIN_KEY
        _sp.run = lambda cmd, **kw: (calls.append(list(cmd)), _R())[1]
        mod.PCR_ADMIN_KEY = "testkey123"
        srv = http.server.HTTPServer(("127.0.0.1", 0), mod.Handler)
        port = srv.server_address[1]
        th = _th.Thread(target=srv.serve_forever, daemon=True); th.start()
        def post(body, key=None):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            headers = {"Content-Type": "application/json"}
            if key: headers["X-PCR-Admin"] = key
            conn.request("POST", "/api/network", body=_json.dumps(body), headers=headers)
            r = conn.getresponse(); data = r.read().decode(); conn.close()
            return r.status, data
        try:
            self.assertEqual(post({"action": "wifi_apply"})[0], 401)
            self.assertEqual(post({"action": "wifi_apply"}, key="wrong")[0], 401)
            self.assertEqual(post({"action": "rm_rf"}, key="testkey123")[0], 400)
            code, out = post({"action": "wifi_apply"}, key="testkey123")
            self.assertEqual(code, 200)
            self.assertTrue(_json.loads(out)["ok"])
            self.assertIn(["systemctl", "restart", "hostapd.service"], calls)
        finally:
            srv.shutdown(); srv.server_close()
            _sp.run, mod.PCR_ADMIN_KEY = orig_run, orig_key

    def test_dashboard_network_section_and_buttons(self):
        html = (ROOT / "openwrt/files/www/pc-router.html").read_text()
        for needle in ('id="sec-network"', 'id="nav-network"', "apiAction('wifi_apply')",
                       "apiAction('dhcp_rescan')", "apiAction('lan_rescan')",
                       "apiAction('vpn_restart')", "fillNetwork", 'meta[name="pcr-admin"]',
                       'id="net-lan-ip"', 'id="ws-ap-ssid"', 'id="ds-range"',
                       'id="in-ap-ssid"', 'id="in-ap-password"', 'id="in-ap-channel"',
                       'id="in-pool-start"', 'id="in-lan-ip"', 'id="in-uplink-ssid"',
                       'id="in-zapret-args"', 'id="in-vpn-conf"', 'id="btn-save-settings"',
                       'saveSettings', 'loadSettings', '/api/settings',
                       'id="sys-version"', 'id="btn-check-update"', 'id="btn-do-update"',
                       'id="in-vpn-archive"', 'uploadVpnArchive', 'checkUpdate', 'doUpdate',
                       '/api/vpn-archive', '/api/update-check', '/api/update',
                       'id="sys-cmd"', 'id="sys-cmd-block"', 'copySysCmd', 'loadSysCmd',
                       '/api/system-command',
                       'id="lst-dhcp-hosts"', 'id="lst-routes"', 'id="lst-portfwds"',
                       'id="lst-blocked"', 'id="in-pf-proto"', 'id="in-dhcp-mac"',
                       'advAddDhcpHost', 'advAddPortfwd', 'advAddRoute', 'advAddBlocked',
                       'wolClient', 'containerRestart', 'systemPower', 'id="sys-power-row"',
                       '/api/config-files', 'loadConfigFiles', 'cfgSave',
                       'id="cfg-files"', 'data-cfg-id', 'cfg-item',
                       'apiUrl(', 'panel_api', 'pc-router-api.cgi'):
            self.assertIn(needle, html, needle)

    def test_desktop_installer_panel_admin_key(self):
        r = run(["bash", "scripts/debian-desktop/install-router-desktop.sh", "--dry-run"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("PCR_ADMIN_KEY", r.stdout)
        # Слепок полного конфига для панели: все функции из env — в env-файле.
        for needle in ("AP_SSID='", "UPLINK_SSID='", "WIFI_COUNTRY='", "TIME_ZONE='",
                       "ENABLE_TAILSCALE='", "ENABLE_ZAPRET='",
                       "VPN_CLIENT_ENABLED='", "VPN_CLIENT_KILLSWITCH='",
                       "PCR_ENV_FILE=/etc/pc-router/pc-router.env",
                       "PCR_REPO_DIR=", "PCR_VERSION_FILE=",
                       "write /opt/pc-router/VERSION"):
            self.assertIn(needle, r.stdout, needle)

    def test_settings_validation_matrix(self):
        mod = self._load_panel()
        err = mod.validate_settings
        self.assertEqual(err({"ap_ssid": "Home", "ap_password": "secret123", "ap_channel": 6,
                              "ap_hw_mode": "g", "ap_country": "NL", "lease": "12h",
                              "upstream_dns": "1.1.1.1", "ap_max_sta": 100}), {})
        self.assertIn("ap_ssid", err({"ap_ssid": "x" * 33}))
        self.assertIn("ap_ssid", err({"ap_ssid": "bad\nname"}))
        self.assertIn("ap_password", err({"ap_password": "short"}))
        self.assertIn("ap_channel", err({"ap_channel": 999, "ap_hw_mode": "a"}))
        self.assertIn("ap_channel", err({"ap_channel": 36, "ap_hw_mode": "g"}))
        self.assertIn("ap_channel", err({"ap_channel": 6, "ap_hw_mode": "a"}))
        self.assertIn("ap_country", err({"ap_country": "rus"}))
        self.assertIn("ap_country", err({"ap_country": "R1"}))
        self.assertIn("ap_max_sta", err({"ap_max_sta": 99999}))
        self.assertIn("lease", err({"lease": "soon"}))
        self.assertIn("upstream_dns", err({"upstream_dns": "999.0.0.1"}))
        self.assertIn("lan_ip", err({"lan_ip": "192.168.1"}))
        self.assertIn("timezone", err({"timezone": "../etc"}))
        self.assertIn("hostname", err({"hostname": "bad name!"}))
        self.assertIn("pool_end", err({"pool_start": "192.168.5.200", "pool_end": "192.168.5.100"}))
        self.assertIn("vpn_conf", err({"vpn_conf": "[Interface]\nPrivateKey=x\n"}))
        self.assertIn("ap_hidden", err({"ap_hidden": "yes"}))

    def test_settings_apply_to_configs(self):
        import os as _os, stat as _stat, subprocess as _sp, tempfile as _tf
        mod = self._load_panel()
        calls = []
        class _R:
            returncode = 0; stdout = ""; stderr = ""
        orig_run = _sp.run
        _sp.run = lambda cmd, **kw: (calls.append(list(cmd)), _R())[1]
        saved = {k: getattr(mod, k) for k in ("HOSTAPD_CONF", "DNSMASQ_CONF", "PCR_ENV_FILE",
                                              "NFT_FILE", "LAN_UP_SCRIPT", "ZAPRET_ARGS_FILE",
                                              "ZAPRET_BIN", "VPN_CLIENT_CONF")}
        try:
            with _tf.TemporaryDirectory() as td_s:
                td = Path(td_s)
                (td / "hostapd.conf").write_text(
                    "interface=wlanap0\ndriver=nl80211\nssid=OldNet\ncountry_code=NL\n"
                    "hw_mode=g\nchannel=6\nieee80211n=1\nwmm_enabled=1\n"
                    "wpa=2\nwpa_passphrase=oldsecret1\nwpa_key_mgmt=WPA-PSK\n")
                (td / "dnsmasq.conf").write_text(
                    "interface=enp4s0\ninterface=wlanap0\nbind-interfaces\n"
                    "dhcp-range=192.168.5.100,192.168.5.200,255.255.255.0,12h\nserver=192.168.0.1\n")
                (td / "lan-up.sh").write_text(
                    "#!/bin/sh\nip addr add 192.168.5.1/24 dev enp4s0\nip addr add 192.168.5.1/24 dev wlanap0\n")
                (td / "pc-router.env").write_text(
                    "LAN_IP='192.168.5.1'\nAP_SSID='OldNet'\nWIFI_COUNTRY='NL'\n"
                    "TIME_ZONE='Europe/Amsterdam'\nENABLE_TAILSCALE='1'\nENABLE_ZAPRET='0'\n")
                (td / "pc-router.nft").write_text(
                    'table ip pcrouter {\n chain postrouting { oifname "enx1" masquerade }\n'
                    ' chain forward {\n  ct state established,related accept\n'
                    '  iifname { "enp4s0", "wlanap0", "wg0", "tailscale0" } accept\n }\n}\n')
                (td / "nfqws.args").write_text("--filter-tcp=80 --dpi-desync=fake\n")
                (td / "nfqws").write_text("bin")
                mod.HOSTAPD_CONF = str(td / "hostapd.conf")
                mod.DNSMASQ_CONF = str(td / "dnsmasq.conf")
                mod.PCR_ENV_FILE = str(td / "pc-router.env")
                mod.NFT_FILE = str(td / "pc-router.nft")
                mod.LAN_UP_SCRIPT = str(td / "lan-up.sh")
                mod.ZAPRET_ARGS_FILE = str(td / "nfqws.args")
                mod.ZAPRET_BIN = str(td / "nfqws")
                mod.VPN_CLIENT_CONF = str(td / "pcrvpn.conf")
                vpn_conf = ("[Interface]\nPrivateKey = K\nAddress = 10.8.0.2/32\nDNS = 1.1.1.1\n"
                            "PostUp = echo SHOULD_NOT_SURVIVE\n\n[Peer]\nPublicKey = P\n"
                            "Endpoint = vpn.example:51820\nAllowedIPs = 0.0.0.0/0\nTable = off\n")
                st = {"ap_ssid": "NewNet", "ap_password": "newsecret9", "ap_channel": 36,
                      "ap_hw_mode": "a", "ap_country": "RU", "ap_hidden": True, "ap_max_sta": 50,
                      "pool_start": "192.168.5.110", "pool_end": "192.168.5.190", "lease": "7d",
                      "upstream_dns": "8.8.8.8", "zapret_args": "--filter-tcp=443 --dpi-desync=fake",
                      "zapret_queue": True, "vpn_conf": vpn_conf, "tailscale_enabled": False,
                      "timezone": "Europe/Moscow", "hostname": "pc-router-2"}
                res = mod.apply_settings(st)
                for g in ("wifi", "dhcp", "zapret", "vpn", "tailscale", "system"):
                    self.assertTrue(res[g]["ok"], (g, res[g]))
                h = (td / "hostapd.conf").read_text()
                self.assertIn("ssid=NewNet", h)
                self.assertIn("wpa_passphrase=newsecret9", h)
                self.assertIn("channel=36", h)
                self.assertIn("hw_mode=a", h)
                self.assertIn("country_code=RU", h)
                self.assertIn("ignore_broadcast_ssid=1", h)
                self.assertIn("max_num_sta=50", h)
                self.assertIn("driver=nl80211", h)  # чужие строки сохранены
                self.assertIn("ieee80211n=1", h)
                d = (td / "dnsmasq.conf").read_text()
                self.assertIn("dhcp-range=192.168.5.110,192.168.5.190,255.255.255.0,7d", d)
                self.assertIn("server=8.8.8.8", d)
                self.assertIn("interface=enp4s0", d)
                nft = (td / "pc-router.nft").read_text()
                self.assertEqual(nft.count("queue to 200"), 2)
                self.assertIn("--dpi-desync=fake", (td / "nfqws.args").read_text())
                vc = (td / "pcrvpn.conf").read_text()
                self.assertNotIn("SHOULD_NOT_SURVIVE", vc)
                self.assertNotIn("Table = off", vc)
                self.assertEqual(_stat.S_IMODE(_os.stat(td / "pcrvpn.conf").st_mode) & 0o077, 0)
                env = mod.read_env_file()
                self.assertEqual(env["AP_SSID"], "NewNet")
                self.assertEqual(env["ENABLE_TAILSCALE"], "0")
                self.assertEqual(env["ENABLE_ZAPRET"], "1")
                es = mod.effective_settings()
                self.assertEqual(es["ap_ssid"], "NewNet")
                self.assertTrue(es["ap_password_set"])
                self.assertNotIn("newsecret9", repr(es))  # пароль наружу не течёт
                self.assertNotIn("PrivateKey", repr(es["vpn_client"]))
                self.assertIn(["systemctl", "restart", "hostapd.service"], calls)
                # Смена LAN IP: lan-up, env и пул пересчитываются
                res2 = mod.apply_settings({"lan_ip": "192.168.9.1"})
                self.assertTrue(res2["lan"]["ok"], res2)
                lu = (td / "lan-up.sh").read_text()
                self.assertEqual(lu.count("ip addr add 192.168.9.1/24"), 2)
                self.assertEqual(mod.read_env_file()["LAN_IP"], "192.168.9.1")
                d2 = (td / "dnsmasq.conf").read_text()
                self.assertIn("dhcp-range=192.168.9.100,192.168.9.249", d2)
                # Открытая сеть: wpa_passphrase убирается
                res3 = mod.apply_settings({"ap_open": True})
                self.assertTrue(res3["wifi"]["ok"], res3)
                h3 = (td / "hostapd.conf").read_text()
                self.assertIn("wpa=0", h3)
                self.assertNotIn("wpa_passphrase", h3)
        finally:
            _sp.run = orig_run
            for k, v in saved.items():
                setattr(mod, k, v)

    def test_settings_api_http(self):
        import http.client, http.server, json as _json, subprocess as _sp, tempfile as _tf, threading as _th
        mod = self._load_panel()
        class _R:
            returncode = 0; stdout = ""; stderr = ""
        orig_run, orig_key = _sp.run, mod.PCR_ADMIN_KEY
        _sp.run = lambda cmd, **kw: _R()
        saved = {k: getattr(mod, k) for k in ("HOSTAPD_CONF", "PCR_ENV_FILE")}
        with _tf.TemporaryDirectory() as td_s:
            td = Path(td_s)
            (td / "hostapd.conf").write_text("ssid=OldNet\nchannel=6\nhw_mode=g\nwpa_passphrase=topsecret1\n")
            (td / "pc-router.env").write_text("LAN_IP='192.168.5.1'\n")
            mod.HOSTAPD_CONF = str(td / "hostapd.conf")
            mod.PCR_ENV_FILE = str(td / "pc-router.env")
            mod.PCR_ADMIN_KEY = "apikey123"
            srv = http.server.HTTPServer(("127.0.0.1", 0), mod.Handler)
            port = srv.server_address[1]
            _th.Thread(target=srv.serve_forever, daemon=True).start()
            def call(method, path, body=None, key=None):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                headers = {"Content-Type": "application/json"}
                if key: headers["X-PCR-Admin"] = key
                conn.request(method, path, body=_json.dumps(body) if body is not None else None, headers=headers)
                r = conn.getresponse(); data = r.read().decode(); conn.close()
                return r.status, data
            try:
                self.assertEqual(call("GET", "/api/settings")[0], 401)
                code, out = call("GET", "/api/settings", key="apikey123")
                self.assertEqual(code, 200)
                self.assertIn("OldNet", out)
                self.assertNotIn("topsecret1", out)
                self.assertEqual(call("POST", "/api/settings", {"settings": {"ap_ssid": "X"}}, key=None)[0], 401)
                code, out = call("POST", "/api/settings", {"settings": {"ap_channel": 999}}, key="apikey123")
                self.assertEqual(code, 400)
                self.assertIn("OldNet", (td / "hostapd.conf").read_text())  # битый запрос ничего не меняет
                code, out = call("POST", "/api/settings", {"settings": {"ap_ssid": "ViaApi"}}, key="apikey123")
                self.assertEqual(code, 200)
                self.assertTrue(_json.loads(out)["applied"]["wifi"]["ok"])
                self.assertIn("ssid=ViaApi", (td / "hostapd.conf").read_text())
            finally:
                srv.shutdown(); srv.server_close()
                _sp.run, mod.PCR_ADMIN_KEY = orig_run, orig_key
                for k, v in saved.items():
                    setattr(mod, k, v)

    def test_env_value_quote_roundtrip(self):
        import tempfile as _tf
        mod = self._load_panel()
        orig = mod.PCR_ENV_FILE
        try:
            with _tf.TemporaryDirectory() as td_s:
                mod.PCR_ENV_FILE = str(Path(td_s) / "pc-router.env")
                mod.set_env_value("AP_SSID", "O'Brien Net")
                self.assertEqual(mod.read_env_file()["AP_SSID"], "O'Brien Net")
                mod.set_env_value("AP_SSID", "Plain")
                self.assertEqual(mod.read_env_file()["AP_SSID"], "Plain")
        finally:
            mod.PCR_ENV_FILE = orig

    def test_vpn_archive_install_and_attacks(self):
        import io as _io, os as _os, stat as _stat, subprocess as _sp, tarfile as _tf, tempfile as _tf2
        mod = self._load_panel()
        def make_tar(members):
            buf = _io.BytesIO()
            with _tf.open(fileobj=buf, mode="w:gz") as tf:
                for name, data, mode, typ in members:
                    ti = _tf.TarInfo(name); ti.size = len(data); ti.mode = mode
                    if typ == "symlink":
                        ti.type = _tf.SYMTYPE; ti.linkname = "/etc/passwd"; ti.size = 0
                        tf.addfile(ti)
                    else:
                        tf.addfile(ti, _io.BytesIO(data))
            return buf.getvalue()
        wg = (b"[Interface]\nPrivateKey = K\nAddress = 10.8.0.2/32\nPostUp = echo BAD\n"
              b"[Peer]\nPublicKey = P\nEndpoint = v.example:51820\nAllowedIPs = 0.0.0.0/0\n")
        fakeelf = b"\x7fELF" + bytes(range(256)) * 4
        # Атаки: traversal, абсолютный путь, симлинк, пустой архив
        for members in ([("../evil.conf", wg, 0o644, "")], [("/abs/wg.conf", wg, 0o644, "")],
                        [("link", b"", 0o777, "symlink")]):
            with self.assertRaises(ValueError):
                mod.inspect_vpn_archive(make_tar(members))
        # Архив без полезного содержимого: inspect пуст, install отклоняет
        with self.assertRaises(ValueError):
            mod.install_vpn_archive(make_tar([("README.txt", b"hello", 0o644, "")]))
        orig_run = _sp.run
        class _R:
            returncode = 0; stdout = ""; stderr = ""
        calls = []
        _sp.run = lambda cmd, **kw: (calls.append(list(cmd)), _R())[1]
        saved = {k: getattr(mod, k) for k in ("VPN_CLIENT_CONF", "VPN_APP_DIR", "VPNAPP_UNIT", "PCR_ENV_FILE")}
        try:
            with _tf2.TemporaryDirectory() as td_s:
                td = Path(td_s)
                mod.VPN_CLIENT_CONF = str(td / "pcrvpn.conf")
                mod.VPN_APP_DIR = str(td / "app")
                mod.VPNAPP_UNIT = str(td / "vpnapp.service")
                mod.PCR_ENV_FILE = str(td / "pc-router.env")
                data = make_tar([("provider/wg.conf", wg, 0o644, ""),
                                 ("provider/myvpn-cl", fakeelf, 0o755, ""),
                                 ("provider/myvpn-cl.args", b"--token abc %s", 0o644, "")])
                rep = mod.install_vpn_archive(data)
                types = {x["type"] for x in rep["installed"]}
                self.assertEqual(types, {"wireguard", "binary"})
                conf = (td / "pcrvpn.conf").read_text()
                self.assertNotIn("echo BAD", conf)
                self.assertEqual(_stat.S_IMODE(_os.stat(td / "pcrvpn.conf").st_mode) & 0o077, 0)
                self.assertEqual((td / "app" / "myvpn-cl").read_bytes(), fakeelf)  # байты не испорчены
                unit = (td / "vpnapp.service").read_text()
                self.assertIn("--token", unit)
                self.assertIn("%%s", unit)  # % экранирован для systemd
                self.assertIn(["systemctl", "restart", "pc-router-vpnapp.service"], calls)
                # Только OpenVPN-конфиг с сертификатом
                ovpn = b"client\ndev tun\nremote vpn.example 1194\n"
                data2 = make_tar([("client.ovpn", ovpn, 0o644, ""), ("ca.crt", b"CERTDATA", 0o644, "")])
                rep2 = mod.install_vpn_archive(data2)
                self.assertEqual(rep2["installed"][0]["type"], "openvpn")
                self.assertIn("client\ndev tun", (td / "app" / "client.ovpn").read_text())
                self.assertEqual((td / "app" / "ca.crt").read_text(), "CERTDATA")
                self.assertIn("--config", (td / "vpnapp.service").read_text())
        finally:
            _sp.run = orig_run
            for k, v in saved.items():
                setattr(mod, k, v)

    def test_panel_update_check_http(self):
        import http.client, http.server, json as _json, os as _os, threading as _th
        mod = self._load_panel()
        orig_key, orig_latest = mod.PCR_ADMIN_KEY, mod._latest_release_tag
        had_ver = "PCR_VERSION" in _os.environ
        old_ver = _os.environ.get("PCR_VERSION")
        _os.environ["PCR_VERSION"] = "1.0.0"
        mod._VERSION_CACHE[0] = None
        mod._latest_release_tag = lambda: "v9.9.9-2026.01.01"
        mod.PCR_ADMIN_KEY = "updkey123"
        srv = http.server.HTTPServer(("127.0.0.1", 0), mod.Handler)
        port = srv.server_address[1]
        _th.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("GET", "/api/update-check")
            self.assertEqual(conn.getresponse().status, 401)
            conn.close()
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("GET", "/api/update-check", headers={"X-PCR-Admin": "updkey123"})
            r = conn.getresponse(); body = _json.loads(r.read().decode()); conn.close()
            self.assertEqual(r.status, 200)
            self.assertEqual(body["current"], "1.0.0")
            self.assertTrue(body["update_available"])
        finally:
            srv.shutdown(); srv.server_close()
            mod.PCR_ADMIN_KEY, mod._latest_release_tag = orig_key, orig_latest
            mod._VERSION_CACHE[0] = None
            if had_ver: _os.environ["PCR_VERSION"] = old_ver
            else: _os.environ.pop("PCR_VERSION", None)

    def test_panel_self_update_integration(self):
        import http.client, http.server, json as _json, os as _os, subprocess as _sp, tempfile as _tf2, threading as _th, time as _time
        mod = self._load_panel()
        env = dict(_os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
        def git(cwd, *args):
            _sp.run(["git", "-C", str(cwd)] + list(args), check=True, capture_output=True, text=True, env=env)
        saved = {k: getattr(mod, k) for k in ("PANEL_DEST_DIR", "VPN_BIN_DEST", "COMMON_DEST", "PCR_ADMIN_KEY")}
        had_repo = "PCR_REPO_DIR" in _os.environ
        old_repo = _os.environ.get("PCR_REPO_DIR")
        orig_delay = mod.UPDATE_RESTART_DELAY
        mod._VERSION_CACHE[0] = None
        try:
            with _tf2.TemporaryDirectory() as td_s:
                td = Path(td_s)
                bare, work, repo = td / "origin.git", td / "work", td / "repo"
                _sp.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True, env=env)
                work.mkdir()
                _sp.run(["git", "init", "-b", "main", str(work)], check=True, capture_output=True, env=env)
                def put(rel, content):
                    f = work / rel; f.parent.mkdir(parents=True, exist_ok=True); f.write_text(content)
                put("scripts/debian-desktop/pc-router-panel.py", "# VERSION_ONE\n")
                put("openwrt/files/www/pc-router.html", "HTML_ONE\n")
                put("openwrt/files/usr/sbin/pc-router-vpn", "VPN_ONE\n")
                put("openwrt/files/usr/libexec/pc-router/common.sh", "COMMON_ONE\n")
                git(work, "add", "-A"); git(work, "commit", "-m", "one"); git(work, "tag", "v1.0.0")
                git(work, "remote", "add", "origin", str(bare))
                git(work, "push", "origin", "main"); git(work, "push", "origin", "v1.0.0")
                _sp.run(["git", "clone", str(bare), str(repo)], check=True, capture_output=True, env=env)
                put("scripts/debian-desktop/pc-router-panel.py", "# VERSION_TWO\n")
                put("openwrt/files/www/pc-router.html", "HTML_TWO\n")
                git(work, "add", "-A"); git(work, "commit", "-m", "two"); git(work, "push", "origin", "main")
                dest = td / "dest"; dest.mkdir()
                (dest / "pc-router-panel.py").write_text("# VERSION_ONE\n")
                _os.environ["PCR_REPO_DIR"] = str(repo)
                mod.PANEL_DEST_DIR = str(dest)
                mod.VPN_BIN_DEST = str(td / "vpn-bin"); mod.COMMON_DEST = str(td / "common-dest")
                mod.PCR_ADMIN_KEY = "updkey123"; mod.UPDATE_RESTART_DELAY = 0.05
                mod._VERSION_CACHE[0] = None
                srv = http.server.HTTPServer(("127.0.0.1", 0), mod.Handler)
                port = srv.server_address[1]
                _th.Thread(target=srv.serve_forever, daemon=True).start()
                try:
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
                    conn.request("POST", "/api/update", body="{}")
                    self.assertEqual(conn.getresponse().status, 401); conn.close()
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=120)
                    conn.request("POST", "/api/update", body="{}", headers={"X-PCR-Admin": "updkey123", "Content-Type": "application/json"})
                    r = conn.getresponse(); body = _json.loads(r.read().decode()); conn.close()
                    self.assertEqual(r.status, 200, body)
                    self.assertTrue(body["ok"], body)
                    self.assertIn("VERSION_TWO", (dest / "pc-router-panel.py").read_text())
                    self.assertIn("HTML_TWO", (dest / "pc-router.html").read_text())
                    self.assertTrue((td / "vpn-bin").is_file())
                    self.assertTrue((dest / "VERSION").is_file())
                    _time.sleep(0.5)  # отложенный рестарт панели (systemctl в песочнице тихо падает)
                finally:
                    srv.shutdown(); srv.server_close()
        finally:
            for k, v in saved.items():
                setattr(mod, k, v)
            mod.UPDATE_RESTART_DELAY = orig_delay
            mod._VERSION_CACHE[0] = None
            if had_repo: _os.environ["PCR_REPO_DIR"] = old_repo
            else: _os.environ.pop("PCR_REPO_DIR", None)

    def test_system_update_command_generation(self):
        import http.client, http.server, json as _json, os as _os, tempfile as _tf, threading as _th
        mod = self._load_panel()
        self.assertEqual(mod._shq("O'Brien $HOME"), "'O'\\''Brien $HOME'")
        saved = {k: getattr(mod, k) for k in ("PCR_ENV_FILE", "HOSTAPD_CONF", "UPLINK_NM_FILE",
                                              "ZAPRET_BIN", "VPN_CLIENT_CONF", "PCR_ADMIN_KEY")}
        had_repo = "PCR_REPO_DIR" in _os.environ
        old_repo = _os.environ.get("PCR_REPO_DIR")
        try:
            with _tf.TemporaryDirectory() as td_s:
                td = Path(td_s)
                (td / "pc-router.env").write_text(
                    "LAN_IP='192.168.5.1'\nAP_SSID='MEGAVOLT1'\nUPLINK_SSID='MainNet'\n"
                    "TIME_ZONE='Europe/Moscow'\nWIFI_COUNTRY='RU'\nENABLE_TAILSCALE='1'\n")
                (td / "hostapd.conf").write_text("ssid=MEGAVOLT1\nwpa_passphrase=topsecret1\n")
                (td / "nm.keyfile").write_text("[wifi-security]\npsk=mainpw12345\n")
                (td / "nfqws").write_text("bin")
                (td / "pcrvpn.conf").write_text("[Interface]\n")
                mod.PCR_ENV_FILE = str(td / "pc-router.env")
                mod.HOSTAPD_CONF = str(td / "hostapd.conf")
                mod.UPLINK_NM_FILE = str(td / "nm.keyfile")
                mod.ZAPRET_BIN = str(td / "nfqws")
                mod.VPN_CLIENT_CONF = str(td / "pcrvpn.conf")
                _os.environ["PCR_REPO_DIR"] = str(td / "repo")
                r = mod.system_update_command()
                cmd = r["command"]
                self.assertIn("git pull --ff-only", cmd)
                self.assertIn("AP_PASSWORD='topsecret1'", cmd)
                self.assertIn("UPLINK_SSID='MainNet'", cmd)
                self.assertIn("UPLINK_PASSWORD='mainpw12345'", cmd)
                self.assertIn("TIME_ZONE='Europe/Moscow'", cmd)
                self.assertIn("ENABLE_ZAPRET=1", cmd)
                self.assertIn("VPN_CLIENT_CONF_FILE=", cmd)
                self.assertTrue(cmd.endswith("./scripts/debian-desktop/install-router-desktop.sh"))
                self.assertTrue(any("Пароли подставлены" in n for n in r["notes"]))
                # Нет keyfile аплинка → честный плейсхолдер, а не тихая поломка
                mod.UPLINK_NM_FILE = str(td / "missing.keyfile")
                r2 = mod.system_update_command()
                self.assertIn("UPLINK_PASSWORD='ваш-пароль'", r2["command"])
                self.assertTrue(any("Замените" in n for n in r2["notes"]))
                # HTTP-гейтинг
                mod.PCR_ADMIN_KEY = "cmdkey123"
                srv = http.server.HTTPServer(("127.0.0.1", 0), mod.Handler)
                port = srv.server_address[1]
                _th.Thread(target=srv.serve_forever, daemon=True).start()
                try:
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                    conn.request("GET", "/api/system-command")
                    self.assertEqual(conn.getresponse().status, 401); conn.close()
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                    conn.request("GET", "/api/system-command", headers={"X-PCR-Admin": "cmdkey123"})
                    resp = conn.getresponse(); body = _json.loads(resp.read().decode()); conn.close()
                    self.assertEqual(resp.status, 200)
                    self.assertIn("install-router-desktop.sh", body["command"])
                finally:
                    srv.shutdown(); srv.server_close()
        finally:
            for k, v in saved.items():
                setattr(mod, k, v)
            if had_repo: _os.environ["PCR_REPO_DIR"] = old_repo
            else: _os.environ.pop("PCR_REPO_DIR", None)

    def test_readme_screenshots_and_zapret_guide(self):
        readme = (ROOT / "README.md").read_text()
        for img in ("docs/images/panel-overview.png", "docs/images/panel-network.png",
                    "docs/images/panel-settings.png", "docs/images/panel-advanced.png",
                    "docs/images/panel-config.png", "docs/images/panel-system.png"):
            self.assertIn("(%s)" % img, readme, img)
            self.assertTrue((ROOT / img).is_file(), img)
        self.assertIn("Как выглядит веб-панель", readme)
        desktop = (ROOT / "docs/DESKTOP.md").read_text()
        self.assertIn("Zapret: установка пошагово", desktop)
        self.assertIn("systemctl status pc-router-zapret", desktop)
        self.assertIn("ENABLE_ZAPRET=1", desktop)

    def test_advanced_settings_apply(self):
        import subprocess as _sp, tempfile as _tf
        mod = self._load_panel()
        err = mod.validate_settings
        self.assertIn("dhcp_hosts", err({"dhcp_hosts": [
            {"mac": "aa:bb:cc:dd:ee:ff", "ip": "192.168.5.50", "name": ""},
            {"mac": "aa:bb:cc:dd:ee:ff", "ip": "192.168.5.51", "name": ""}]}))
        self.assertIn("static_routes", err({"static_routes": [
            {"network": "10.0.0.0", "prefix": 33, "gateway": "192.168.0.1", "device": ""}]}))
        self.assertIn("port_forwards", err({"port_forwards": [
            {"proto": "tcp", "wan_port": 0, "lan_ip": "192.168.5.10", "lan_port": 80}]}))
        self.assertIn("blocked_macs", err({"blocked_macs": ["not-a-mac"]}))
        self.assertIn("dns_servers", err({"dns_servers": ["1.1.1.1", "999.0.0.1"]}))
        class _R:
            returncode = 0; stdout = ""; stderr = ""
        orig_run = _sp.run
        calls = []
        _sp.run = lambda cmd, **kw: (calls.append(list(cmd)), _R())[1]
        saved = {k: getattr(mod, k) for k in ("DNSMASQ_CONF", "NFT_FILE", "PCR_ENV_FILE",
                                              "ROUTES_FILE", "ROUTES_SCRIPT", "ROUTES_UNIT")}
        try:
            with _tf.TemporaryDirectory() as td_s:
                td = Path(td_s)
                (td / "dnsmasq.conf").write_text(
                    "interface=wlanap0\ndhcp-range=192.168.5.100,192.168.5.200,255.255.255.0,24h\nserver=192.168.0.1\n")
                (td / "pc-router.nft").write_text(
                    'table ip pcrouter {\n chain postrouting { oifname "enx1" masquerade }\n'
                    ' chain forward {\n  ct state established,related accept\n'
                    '  iifname { "enp4s0", "wlanap0" } accept\n }\n}\n')
                (td / "pc-router.env").write_text("LAN_IP='192.168.5.1'\n")
                mod.DNSMASQ_CONF = str(td / "dnsmasq.conf")
                mod.NFT_FILE = str(td / "pc-router.nft")
                mod.PCR_ENV_FILE = str(td / "pc-router.env")
                mod.ROUTES_FILE = str(td / "static-routes.txt")
                mod.ROUTES_SCRIPT = str(td / "pc-router-routes.sh")
                mod.ROUTES_UNIT = str(td / "pc-router-routes.service")
                st = {"dns_servers": ["1.1.1.1", "9.9.9.9"],
                      "dhcp_hosts": [{"mac": "aa:bb:cc:dd:ee:ff", "ip": "192.168.5.50", "name": "tv"}],
                      "static_routes": [{"network": "192.168.7.0", "prefix": 24, "gateway": "192.168.0.1", "device": ""}],
                      "port_forwards": [{"proto": "tcp", "wan_port": 8080, "lan_ip": "192.168.5.10", "lan_port": 80}],
                      "blocked_macs": ["11:22:33:44:55:66"]}
                self.assertEqual(mod.validate_settings(st), {})
                res = mod.apply_settings(st)
                for g in ("dhcp", "routes", "portfwd", "blocked"):
                    self.assertTrue(res[g]["ok"], (g, res[g]))
                d = (td / "dnsmasq.conf").read_text()
                self.assertEqual(d.count("server="), 2)
                self.assertIn("server=9.9.9.9", d)
                self.assertIn("dhcp-host=aa:bb:cc:dd:ee:ff,192.168.5.50,tv", d)
                self.assertIn("192.168.7.0/24 via 192.168.0.1", (td / "static-routes.txt").read_text())
                self.assertTrue(Path(mod.ROUTES_UNIT).is_file())
                self.assertIn("'#'*", Path(mod.ROUTES_SCRIPT).read_text())  # shell-фикс для #
                nft = (td / "pc-router.nft").read_text()
                self.assertIn("dnat to 192.168.5.10:80", nft)
                self.assertIn("ether saddr 11:22:33:44:55:66 drop", nft)
                es = mod.effective_settings()
                self.assertEqual(es["dns_servers"], ["1.1.1.1", "9.9.9.9"])
                self.assertEqual(es["dhcp_hosts"][0]["name"], "tv")
                self.assertEqual(es["port_forwards"][0]["wan_port"], 8080)
                self.assertEqual(es["blocked_macs"], ["11:22:33:44:55:66"])
                self.assertEqual(es["static_routes"][0]["prefix"], 24)
                # Повторное применение тех же списков — идемпотентно по файрволу
                mod.apply_settings({"port_forwards": st["port_forwards"], "blocked_macs": st["blocked_macs"]})
                nft2 = (td / "pc-router.nft").read_text()
                self.assertEqual(nft2.count("dnat to"), 1)
                self.assertEqual(nft2.count("ether saddr"), 1)
        finally:
            _sp.run = orig_run
            for k, v in saved.items():
                setattr(mod, k, v)

    def test_wol_and_container_actions_http(self):
        import http.client, http.server, json as _json, socket as _sock, subprocess as _sp, threading as _th
        mod = self._load_panel()
        sent = []
        class FakeSock:
            def setsockopt(self, *a): pass
            def bind(self, addr): pass
            def sendto(self, data, addr): sent.append((data, addr))
            def close(self): pass
        orig_key = mod.PCR_ADMIN_KEY
        class _R:
            returncode = 0; stdout = ""; stderr = ""
        orig_run = _sp.run
        calls = []
        _sp.run = lambda cmd, **kw: (calls.append(list(cmd)), _R())[1]
        orig_dc = mod.docker_containers
        mod.docker_containers = lambda: ["homeassistant", "filebrowser"]
        mod.PCR_ADMIN_KEY = "actkey123"
        srv = http.server.HTTPServer(("127.0.0.1", 0), mod.Handler)
        port = srv.server_address[1]
        _th.Thread(target=srv.serve_forever, daemon=True).start()
        import types as _types
        _shim = _types.SimpleNamespace(
            socket=lambda *a, **kw: FakeSock(), AF_INET=_sock.AF_INET,
            SOCK_DGRAM=_sock.SOCK_DGRAM, SOL_SOCKET=_sock.SOL_SOCKET,
            SO_BROADCAST=_sock.SO_BROADCAST)
        orig_mod_sock = mod.socket
        mod.socket = _shim  # только панельный модуль, клиент ходит по-настоящему
        def post(body, key=None):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            headers = {"Content-Type": "application/json"}
            if key: headers["X-PCR-Admin"] = key
            conn.request("POST", "/api/network", body=_json.dumps(body), headers=headers)
            r = conn.getresponse(); data = r.read().decode(); conn.close()
            return r.status, data
        try:
            self.assertEqual(post({"action": "wol", "mac": "aa:bb:cc:dd:ee:ff"})[0], 401)
            self.assertEqual(post({"action": "wol", "mac": "junk"}, key="actkey123")[0], 400)
            code, out = post({"action": "wol", "mac": "aa:bb:cc:dd:ee:ff"}, key="actkey123")
            self.assertEqual(code, 200)
            self.assertTrue(_json.loads(out)["ok"])
            self.assertEqual(len(sent), 1)
            pkt = sent[0][0]
            self.assertEqual(pkt[:6], b"\xff" * 6)
            self.assertEqual(len(pkt), 102)
            self.assertEqual(pkt[6:12], bytes.fromhex("aabbccddeeff"))
            self.assertEqual(post({"action": "container_restart", "container": "rm_rf"}, key="actkey123")[0], 400)
            code, out = post({"action": "container_restart", "container": "homeassistant"}, key="actkey123")
            self.assertEqual(code, 200)
            self.assertIn(["docker", "restart", "homeassistant"], calls)
        finally:
            try:
                srv.shutdown(); srv.server_close()
            finally:
                _sp.run = orig_run
                mod.socket = orig_mod_sock
                mod.PCR_ADMIN_KEY, mod.docker_containers = orig_key, orig_dc

    def test_config_files_http(self):
        import http.client, http.server, json as _json, subprocess as _sp, tempfile as _tf, threading as _th
        from types import SimpleNamespace as _NS
        mod = self._load_panel()
        keys = ("HOSTAPD_CONF", "DNSMASQ_CONF", "NFT_FILE", "ZAPRET_ARGS_FILE",
                "ROUTES_FILE", "WG_CONF", "VPN_CLIENT_CONF", "PCR_ENV_FILE", "UPLINK_NM_FILE")
        saved = {k: getattr(mod, k) for k in keys}
        orig_key = mod.PCR_ADMIN_KEY
        orig_run = _sp.run
        srv = None
        try:
            with _tf.TemporaryDirectory() as td_s:
                td = Path(td_s)
                def w(name, text):
                    f = td / name
                    f.write_text(text)
                    return str(f)
                mod.HOSTAPD_CONF = w("hostapd.conf",
                                     "interface=wlanap0\nssid=MEGAVOLT1\nwpa_passphrase=topsecret42\n")
                mod.DNSMASQ_CONF = w("dnsmasq.conf", "interface=wlanap0\ndhcp-range=192.168.5.100,192.168.5.200\n")
                mod.NFT_FILE = w("pc-router.nft", "table ip pcrouter {}\n")
                mod.ZAPRET_ARGS_FILE = w("nfqws.args", "--dpi-desync=none\n")
                mod.ROUTES_FILE = w("static-routes.txt", "")
                mod.WG_CONF = w("wg0.conf", "[Interface]\nPrivateKey = SERVERKEYSECRET\nListenPort = 51820\n")
                mod.VPN_CLIENT_CONF = w("pcrvpn.conf", "[Interface]\nPrivateKey = CLIENTKEYSECRET\n")
                mod.PCR_ENV_FILE = w("pc-router.env",
                                     "AP_SSID='MEGAVOLT1'\nAP_PASSWORD='topsecret42'\n"
                                     "PCR_ADMIN_KEY='actkey123'\nLAN_IP='192.168.5.1'\n")
                mod.UPLINK_NM_FILE = w("nm.keyfile", "[wifi]\npsk=topsecret42\n")
                mod.PCR_ADMIN_KEY = "actkey123"
                srv = http.server.HTTPServer(("127.0.0.1", 0), mod.Handler)
                port = srv.server_address[1]
                _th.Thread(target=srv.serve_forever, daemon=True).start()
                def get(path, key=None):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                    headers = {}
                    if key: headers["X-PCR-Admin"] = key
                    conn.request("GET", path, headers=headers)
                    r = conn.getresponse(); data = r.read().decode(); conn.close()
                    return r.status, data
                def post(fid, body, key=None):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                    headers = {"Content-Type": "application/json"}
                    if key: headers["X-PCR-Admin"] = key
                    conn.request("POST", "/api/config-files/" + fid,
                                 body=_json.dumps(body), headers=headers)
                    r = conn.getresponse(); data = r.read().decode(); conn.close()
                    return r.status, data
                self.assertEqual(get("/api/config-files")[0], 401)
                code, out = get("/api/config-files", key="actkey123")
                self.assertEqual(code, 200)
                files = _json.loads(out)["files"]
                by_id = {f["id"]: f for f in files}
                self.assertEqual(set(by_id), {"hostapd", "dnsmasq", "nft", "zapret", "routes",
                                              "wg0", "pcrvpn", "env", "nm-uplink"})
                joined = "\n".join(f["content"] for f in files)
                for secret in ("topsecret42", "SERVERKEYSECRET", "CLIENTKEYSECRET", "actkey123"):
                    self.assertNotIn(secret, joined)
                self.assertIn(mod.CFG_MASK, by_id["env"]["content"])
                # Сохранение маскированного env как есть — секреты на месте + бэкап
                code, out = post("env", {"content": by_id["env"]["content"]}, key="actkey123")
                self.assertEqual(code, 200, out)
                env_now = Path(mod.PCR_ENV_FILE).read_text()
                self.assertIn("topsecret42", env_now)
                self.assertIn("actkey123", env_now)
                self.assertTrue(Path(mod.PCR_ENV_FILE + ".bak-panel").is_file())
                # Явная замена маски — новый пароль записывается
                new_env = by_id["env"]["content"].replace(mod.CFG_MASK, "'newpass99'", 1)
                code, out = post("env", {"content": new_env}, key="actkey123")
                self.assertEqual(code, 200, out)
                self.assertIn("newpass99", Path(mod.PCR_ENV_FILE).read_text())
                # Битая строка env — 400, файл не тронут
                before = Path(mod.PCR_ENV_FILE).read_text()
                code, out = post("env", {"content": "ЭТО НЕ КОНФИГ\n"}, key="actkey123")
                self.assertEqual(code, 400)
                self.assertEqual(Path(mod.PCR_ENV_FILE).read_text(), before)
                # nft с проваленной проверкой синтаксиса — 400 без записи
                _sp.run = lambda cmd, **kw: _NS(returncode=1, stdout="", stderr="syntax error")
                try:
                    code, out = post("nft", {"content": "table ip pcrouter { broken\n"}, key="actkey123")
                finally:
                    _sp.run = orig_run
                self.assertEqual(code, 400)
                self.assertEqual(Path(mod.NFT_FILE).read_text(), "table ip pcrouter {}\n")
                # Синтаксические проверки бинарей подменяем успешными
                _sp.run = lambda cmd, **kw: _NS(returncode=0, stdout="", stderr="")
                try:
                    code, out = post("dnsmasq", {"content": "dhcp-range=192.168.5.110,192.168.5.190\n"},
                                     key="actkey123")
                    self.assertEqual(code, 200, out)
                    self.assertIn("192.168.5.110", Path(mod.DNSMASQ_CONF).read_text())
                    code, out = post("wg0", {"content": "[Interface]\nListenPort = 51821\n"},
                                     key="actkey123")
                    self.assertEqual(code, 200, out)
                    code, out = post("wg0", {"content": "без интерфейса\n"}, key="actkey123")
                    self.assertEqual(code, 400)
                finally:
                    _sp.run = orig_run
                # Битый маршрут — 400; неизвестный id — 404; без ключа — 401
                code, out = post("routes", {"content": "просто текст\n"}, key="actkey123")
                self.assertEqual(code, 400)
                code, out = post("etc-passwd", {"content": "x\n"}, key="actkey123")
                self.assertEqual(code, 404)
                self.assertEqual(post("dnsmasq", {"content": "x\n"})[0], 401)
        finally:
            _sp.run = orig_run
            if srv is not None:
                srv.shutdown(); srv.server_close()
            for k, v in saved.items():
                setattr(mod, k, v)
            mod.PCR_ADMIN_KEY = orig_key

    def test_panel_lan_ip_env_preferred(self):
        mod = self._load_panel()
        old = os.environ.get("LAN_IP")
        os.environ["LAN_IP"] = "192.168.5.99"
        try:
            self.assertEqual(mod.build_status()["lan_ip"], "192.168.5.99")
        finally:
            if old is None:
                os.environ.pop("LAN_IP", None)
            else:
                os.environ["LAN_IP"] = old

    def test_panel_mount_unescape_and_storage_normalize(self):
        mod = self._load_panel()
        self.assertEqual(mod._unescape_mount("/mnt/my\\040storage"), "/mnt/my storage")
        self.assertFalse(mod.STORAGE.endswith("/"))
        self.assertTrue(mod.STORAGE.startswith("/"))

    def test_desktop_dry_run_redacts_secrets(self):
        r = run(["bash", "scripts/debian-desktop/install-router-desktop.sh", "--dry-run"],
                env={"AP_PASSWORD": "ap-secret-42", "UPLINK_SSID": "Main",
                     "UPLINK_PASSWORD": "uplink-secret-42",
                     "TAILSCALE_AUTHKEY": "tskey-secret-42",
                     "FRP_SERVER_ADDR": "vps.example.com", "FRP_TOKEN": "frp-secret-42"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = r.stdout + r.stderr
        for secret in ("ap-secret-42", "uplink-secret-42", "tskey-secret-42", "frp-secret-42"):
            self.assertNotIn(secret, out)

    def test_desktop_validation_rejects_short_ap_password(self):
        r = run(["bash", "scripts/debian-desktop/install-router-desktop.sh", "--dry-run"],
                env={"AP_PASSWORD": "short"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("8–63", r.stdout + r.stderr)

    def test_desktop_cloudflare_local_unit_has_tunnel_id(self):
        r = run(["bash", "scripts/debian-desktop/install-router-desktop.sh", "--dry-run"],
                env={"CLOUDFLARE_CREDENTIALS_JSON": '{"TunnelID":"tid-123","AccountTag":"a","TunnelSecret":"s"}',
                     "CLOUDFLARE_HOME_DOMAIN": "home.example.com",
                     "CLOUDFLARE_PANEL_DOMAIN": "panel.example.com"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("cloudflared tunnel --config /etc/cloudflared/config.yml run tid-123", r.stdout)
        self.assertNotIn('run "$(awk', r.stdout)

    def test_dashboard_ids_preserved_and_sections(self):
        html = (ROOT / "openwrt/files/www/pc-router.html").read_text()
        for i in ("btn-refresh","chip-host","chip-uptime","chip-version","clients-body",
                  "clients-empty","ddns-block","dot-inet","err-box","footer-luci",
                  "link-files","link-ha","link-torrent","smb-path","spark","st-clients",
                  "st-clients-hint","st-down","st-guest","st-inet","st-ssid","st-storage",
                  "st-up","st-uplink","st-wanip","storage-bar-fill","storage-text",
                  "svc-list","sys-info","sys-update-note","tile-torrent",
                  "tile-traffic-quick","tile-wifi-settings","vpn-block",
                  "st-ap-status","storage-entries","side-version",
                  "sec-overview","sec-internet","sec-wifi","sec-devices",
                  "sec-services","sec-storage","sec-access","sec-system",
                  "mode-badge","last-updated"):
            self.assertIn(f'id="{i}"', html, i)




class TestOpenWrtPanelApiAndTheme(unittest.TestCase):
    """OpenWrt-профиль: тема Proton2025 в overlay + Lua API панели.

    Lua-код гоняется через lupa (если есть) с фейковым luci.uci поверх
    настоящих сгенерированных конфигов — проверяем тот же контракт,
    что у Debian-панели: settings, config-files, network actions.
    """

    def test_proton2025_theme_vendored(self):
        must = [
            "openwrt/files/www/luci-static/proton2025/css/cascade.css",
            "openwrt/files/www/luci-static/proton2025/i18n/theme.version",
            "openwrt/files/usr/share/ucode/luci/template/themes/proton2025/header.ut",
            "openwrt/files/usr/share/ucode/luci/template/themes/proton2025/footer.ut",
            "openwrt/files/usr/lib/ucode/luci/template/themes/proton2025/header.ut",
            "openwrt/files/etc/uci-defaults/30_luci-theme-proton2025",
            "openwrt/files/usr/share/luci/menu.d/luci-theme-proton2025.json",
            "openwrt/files/usr/share/rpcd/acl.d/luci-theme-proton2025.json",
            "openwrt/files/usr/share/licenses/luci-theme-proton2025/LICENSE",
        ]
        for rel in must:
            self.assertTrue((ROOT / rel).is_file(), rel)
        build = (ROOT / "scripts/build-openwrt-image.sh").read_text()
        self.assertIn("etherwake", build)
        self.assertIn("luci-app-wol", build)
        first = (ROOT / "openwrt/files/etc/uci-defaults/99-pc-router").read_text()
        self.assertIn("api.token", first)
        self.assertIn("luci-static/proton2025", first)
        self.assertIn("uhttpd-mod-ubus", build)
        self.assertIn("ubus_prefix", first)
        self.assertIn("ubus_socket", first)
        self.assertIn('name=\\"pcr-admin\\"', first)
        status = (ROOT / "openwrt/files/usr/sbin/pc-router-status").read_text()
        self.assertIn("panel_api:true", status)
        panel = (ROOT / "scripts/debian-desktop/pc-router-panel.py").read_text()
        self.assertIn('"panel_api": True', panel)
        self.assertTrue((ROOT / "openwrt/files/usr/lib/cgi-bin/pc-router-api.cgi").is_file())
        self.assertTrue((ROOT / "openwrt/files/usr/libexec/pc-router/pc-router-api.lua").is_file())

    def test_openwrt_lua_api(self):
        try:
            import lupa
        except Exception:
            self.skipTest("нет lupa — Lua API проверяем только статически")
        import importlib.util as _ilu, json as _json, os as _os, re as _re, subprocess as _sp, tempfile as _tf
        spec = _ilu.spec_from_file_location("generate_config", ROOT / "tools" / "generate_config.py")
        gen = _ilu.module_from_spec(spec); spec.loader.exec_module(gen)
        cfg = dict(gen.DEFAULTS)
        cfg.update({
            "PC_ROUTER_MODE": "routed", "UPLINK_SSID": "MainRouter",
            "UPLINK_PASSWORD": "mainpassword123", "AP_SSID": "PC-Router-Home",
            "AP_PASSWORD": "pcrouterpass123", "ROOT_PASSWORD": "rootpassword123",
            "ENABLE_SAMBA": "1", "ENABLE_HOMEASSISTANT": "1", "ENABLE_FILEBROWSER": "1",
        })

        def _tok(line):
            toks, i, n = [], 0, len(line)
            while i < n:
                while i < n and line[i] in " \t": i += 1
                if i >= n or line[i] == "#": break
                if line[i] == "'":
                    i += 1; buf = []
                    while i < n:
                        c = line[i]
                        if c == "\\" and i + 1 < n and line[i+1] in "\\'":
                            buf.append(line[i+1]); i += 2; continue
                        if c == "'": i += 1; break
                        buf.append(c); i += 1
                    toks.append("".join(buf))
                else:
                    j = i
                    while j < n and line[j] not in " \t": j += 1
                    toks.append(line[i:j]); i = j
            return toks

        def _parse_uci(text):
            sections, cur = [], None
            for raw in text.splitlines():
                toks = _tok(raw)
                if not toks: continue
                if toks[0] == "config" and len(toks) >= 2:
                    cur = {"type": toks[1], "name": toks[2] if len(toks) > 2 else None, "opts": {}}
                    sections.append(cur)
                elif toks[0] in ("option", "list") and len(toks) >= 3 and cur is not None:
                    k, v = toks[1], toks[2]
                    if toks[0] == "option": cur["opts"][k] = v
                    else:
                        c3 = cur["opts"].get(k)
                        if c3 is None: cur["opts"][k] = [v]
                        elif isinstance(c3, list): c3.append(v)
                        else: cur["opts"][k] = [c3, v]
            return sections

        def _q(v):
            return "'" + str(v).replace("\\", "\\\\").replace("'", "\\'") + "'"

        def _write_uci(path, sections):
            lines = []
            for s in sections:
                head = f"config {s['type']}"
                if s.get("name") and not _re.match(r"^cfg\d+$", s["name"]):
                    head += f" {_q(s['name'])}"
                lines.append(head)
                for k, v in s["opts"].items():
                    if isinstance(v, list):
                        for item in v: lines.append(f"\tlist {k} {_q(item)}")
                    else:
                        lines.append(f"\toption {k} {_q(v)}")
                lines.append("")
            path.write_text("\n".join(lines))

        def _make_to_lua(rt):
            def to_lua(v):
                if isinstance(v, dict):
                    tb = rt.table()
                    for k, val in v.items(): tb[str(k)] = to_lua(val)
                    return tb
                if isinstance(v, (list, tuple)):
                    tb = rt.table()
                    for i, val in enumerate(v, 1): tb[i] = to_lua(val)
                    return tb
                return v
            return to_lua

        class _FakeUci:
            def __init__(self, confdir, to_lua):
                self.dir = Path(confdir); self.cache = {}; self.to_lua = to_lua
            def _load(self, cfg):
                if cfg not in self.cache:
                    pp = self.dir / cfg
                    self.cache[cfg] = _parse_uci(pp.read_text()) if pp.exists() else []
                return self.cache[cfg]
            def _sec_id(self, sections, s):
                if s.get("name") and not _re.match(r"^cfg\d+$", s["name"]):
                    return s["name"]
                idx = [x for x in sections if x["type"] == s["type"]].index(s)
                return f"@{s['type']}[{idx}]"
            def _find(self, sections, sec):
                if sec.startswith("@"):
                    m = _re.match(r"@(\w+)\[(-?\d+)\]", sec)
                    if not m: return None
                    cands = [s for s in sections if s["type"] == m.group(1)]
                    i = int(m.group(2))
                    if i < 0: i = len(cands) + i
                    return cands[i] if 0 <= i < len(cands) else None
                for s in sections:
                    if s.get("name") == sec: return s
                return None
            def get(self, cfg, sec, opt=None):
                s = self._find(self._load(cfg), sec)
                if s is None: return None
                if opt is None:
                    return self.to_lua({k: (list(v) if isinstance(v, list) else v)
                                        for k, v in s["opts"].items()})
                v = s["opts"].get(opt)
                return self.to_lua(list(v) if isinstance(v, list) else v)
            def set(self, cfg, sec, opt, val):
                s = self._find(self._load(cfg), sec)
                if s is None: return False
                s["opts"][opt] = str(val); return True
            def delete(self, cfg, sec, opt=None):
                secs = self._load(cfg)
                if opt is not None:
                    s = self._find(secs, sec)
                    if s and opt in s["opts"]:
                        del s["opts"][opt]; return True
                    return False
                s = self._find(secs, sec)
                if s: secs.remove(s); return True
                return False
            def add(self, cfg, typ):
                secs = self._load(cfg)
                names = {s.get("name") for s in secs}
                i = 1
                while f"cfg{i:02d}" in names: i += 1
                name = f"cfg{i:02d}"
                secs.append({"type": typ, "name": name, "opts": {}})
                return name
            def section(self, cfg, name, typ, values):
                secs = self._load(cfg)
                s = self._find(secs, name)
                if s is not None:
                    secs.remove(s)
                opts = {}
                if values is not None:
                    opts = _json.loads(rt.globals()["__py_enc"](values))
                secs.append({"type": typ, "name": name,
                             "opts": {k: (list(v) if isinstance(v, list) else str(v))
                                      for k, v in opts.items()}})
                return name
            def add_list(self, cfg, sec, opt, val):
                s = self._find(self._load(cfg), sec)
                if s is None: return False
                cur = s["opts"].get(opt)
                if cur is None: s["opts"][opt] = [str(val)]
                elif isinstance(cur, list): cur.append(str(val))
                else: s["opts"][opt] = [str(cur), str(val)]
                return True
            def foreach(self, cfg, typ, fn):
                secs = self._load(cfg)
                for s in list(secs):
                    if s["type"] != typ: continue
                    tbl = {".name": self._sec_id(secs, s), ".type": typ}
                    for k, v in s["opts"].items():
                        tbl[k] = list(v) if isinstance(v, list) else v
                    fn(self.to_lua(tbl))
                return True
            def commit(self, cfg):
                _write_uci(self.dir / cfg, self._load(cfg)); return True

        with _tf.TemporaryDirectory() as td_s:
            td = Path(td_s)
            out = td / "gen"
            gen.write_outputs(cfg, out)
            confdir = td / "etc" / "config"
            confdir.mkdir(parents=True)
            for name in ("wireless", "network", "dhcp", "firewall"):
                (confdir / name).write_text((out / "etc" / "config" / name).read_text())
            (confdir / "system").write_text(
                "config system\n\toption hostname 'OpenWrt'\n\toption zonename 'Europe/Moscow'\n")
            (confdir / "uhttpd").write_text("config uhttpd 'main'\n\toption listen_http '0.0.0.0:80'\n")
            token_file = td / "api.token"; token_file.write_text("testtoken123\n")
            env_file = out / "etc" / "pc-router" / "pc-router.env"
            build_info = td / "build-info.env"; build_info.write_text("BUILD_TAG=v1.8.1-test\n")
            stubbin = td / "bin"; stubbin.mkdir()
            calls = td / "calls.log"; calls.write_text("")
            def _stub(name, body):
                f = stubbin / name
                f.write_text("#!/bin/sh\necho \"" + name + " $@\" >> " + str(calls) + "\n" + body)
                f.chmod(0o755)
            _stub("etherwake", "exit 0\n")
            _stub("docker", "case \"$1\" in\n ps) echo homeassistant;;\n restart) echo restarted;;\nesac\nexit 0\n")
            _stub("wifi", "exit 0\n")
            _stub("reboot", "exit 0\n")
            _stub("poweroff", "exit 0\n")
            _stub("uci", "if grep -q BROKEN \"$2/$4\" 2>/dev/null; then echo 'uci: Parse error' >&2; exit 1; fi\nexit 0\n")
            _stub("ifup", "exit 0\n")
            _stub("ifdown", "exit 0\n")
            _stub("nft", "exit 0\n")
            _stub("pidof", "exit 1\n")
            _stub("pc-router-update", "case \"$1\" in\n --check) echo 'Последний релиз: v9.9.9-test';;\n --system) echo sysupgrade-done;;\nesac\n")
            (td / "nfqws").write_text("fake nfqws\n"); (td / "nfqws").chmod(0o755)
            _os.environ["PATH"] = str(stubbin) + ":" + _os.environ.get("PATH", "")

            rt = lupa.LuaRuntime()
            captured = []
            holder = {"data": "", "pos": 0}
            def _py_read(n):
                d = holder["data"]; pp = holder["pos"]
                chunk = d[pp:pp + int(n)] if n else d[pp:]
                holder["pos"] = pp + len(chunk)
                return chunk if chunk else None
            def _py_run(cmd):
                r = _sp.run(cmd, shell=True, capture_output=True, text=True)
                return (r.stdout + r.stderr) + ("\x01OK" if r.returncode == 0 else "\x01ER")
            to_lua = _make_to_lua(rt)
            rt.globals()["__py_capture"] = captured.append
            rt.globals()["__py_read"] = _py_read
            rt.globals()["__py_parse"] = lambda s: to_lua(_json.loads(s)) if s else None
            rt.globals()["__py_run"] = _py_run
            rt.globals()["__fake_cursor"] = _FakeUci(str(confdir), to_lua)
            rt.execute("""
io.stdout = {write=function(self, txt) __py_capture(tostring(txt)) end}
io.stdin = {read=function(self, n) return __py_read(n) end}
io.popen = function(cmd, mode)
  local res = __py_run(cmd)
  local ok = string.sub(res, -2) == "OK"
  local out = string.sub(res, 1, -4)
  local done = false
  return { read = function(self, fmt) if done then return nil end done = true return out end,
           close = function(self) return ok end }
end
os.execute = function(cmd) local res = __py_run(cmd or "") return string.sub(res, -2) == "OK" end
local function esc(s)
  return '"' .. tostring(s):gsub('[%z\\1-\\31\\\\"]', function(c)
    if c == '"' then return '\\\\"' elseif c == '\\\\' then return '\\\\\\\\'
    elseif c == '\\n' then return '\\\\n' elseif c == '\\r' then return '\\\\r'
    elseif c == '\\t' then return '\\\\t'
    else return string.format('\\\\u%04x', c:byte()) end end) .. '"'
end
local function enc(v)
  local tv = type(v)
  if tv == "nil" then return "null"
  elseif tv == "boolean" or tv == "number" then return tostring(v)
  elseif tv == "string" then return esc(v)
  elseif tv == "table" then
    if #v > 0 then
      local parts = {}
      for i = 1, #v do parts[#parts+1] = enc(v[i]) end
      return "[" .. table.concat(parts, ",") .. "]"
    end
    local parts = {}
    for k, val in pairs(v) do parts[#parts+1] = esc(k) .. ":" .. enc(val) end
    return "{" .. table.concat(parts, ",") .. "}"
  end
  return "null"
end
package.loaded["luci.jsonc"] = {
  parse = function(s) return __py_parse(s) end,
  stringify = function(t) return enc(t) end,
}
__py_enc = enc
package.loaded["luci.model.uci"] = { cursor = function() return __fake_cursor end }
""")
            src = (ROOT / "openwrt/files/usr/libexec/pc-router/pc-router-api.lua").read_text()
            if src.startswith("#!"):
                src = src.split("\n", 1)[1]

            def api(method, route, body=None, key="testtoken123"):
                captured.clear()
                holder["data"] = _json.dumps(body) if body is not None else ""
                holder["pos"] = 0
                _os.environ["REQUEST_METHOD"] = method
                _os.environ["QUERY_STRING"] = "r=" + route
                _os.environ["CONTENT_LENGTH"] = str(len(holder["data"]))
                _os.environ["HTTP_X_PCR_ADMIN"] = key
                _os.environ["PCR_API_TOKEN_FILE"] = str(token_file)
                _os.environ["PCR_CFG_DIR"] = str(confdir)
                _os.environ["PCR_ENV_FILE"] = str(env_file)
                _os.environ["PCR_BUILD_INFO_FILE"] = str(build_info)
                _os.environ["PCR_ZAPRET_BIN"] = str(td / "nfqws")
                _os.environ["PCR_ZAPRET_ARGS_FILE"] = str(td / "nfqws.args")
                _os.environ["PCR_ZAPRET_NFT"] = str(td / "pc-router-queue.nft")
                _os.environ["PCR_WG_CLIENT_CONF"] = str(td / "wg-client.conf")
                _os.environ["PCR_VPN_DIR"] = str(td / "vpn")
                _os.environ["PCR_KILLSWITCH_NFT"] = str(td / "pcrvpn-killswitch.nft")
                _os.environ["PCR_UPDATE_BIN"] = str(stubbin / "pc-router-update")
                rt.execute(src)
                out_text = "".join(captured)
                head, _, payload = out_text.partition("\r\n\r\n")
                code = int(head.split()[1])
                return code, (_json.loads(payload) if payload.strip() else {})

            code, j = api("GET", "/api/settings", key="wrong")
            self.assertEqual(code, 401)
            code, j = api("GET", "/api/settings")
            self.assertEqual(code, 200, j)
            s = j["settings"]
            self.assertEqual(s["ap_ssid"], "PC-Router-Home")
            self.assertEqual(s["lan_ip"], "192.168.5.1")
            self.assertEqual(s["dhcp_range"]["start"], "192.168.5.100")
            self.assertTrue(s["ap_password_set"])
            self.assertNotIn("pcrouterpass123", _json.dumps(j))
            code, j = api("POST", "/api/settings", {"settings": {"dhcp_hosts": [
                {"mac": "aa:bb:cc:dd:ee:ff", "ip": "192.168.5.50", "name": ""},
                {"mac": "aa:bb:cc:dd:ee:ff", "ip": "192.168.5.51", "name": ""}]}})
            self.assertEqual(code, 400)
            self.assertIn("dhcp_hosts", j["errors"])
            code, j = api("POST", "/api/settings", {"settings": {
                "ap_ssid": "NewAP", "dns_servers": ["1.1.1.1", "9.9.9.9"],
                "dhcp_hosts": [{"mac": "AA:BB:CC:DD:EE:FF", "ip": "192.168.5.50", "name": "tv"}],
                "static_routes": [{"network": "192.168.7.0", "prefix": 24,
                                   "gateway": "192.168.0.1", "device": ""}],
                "port_forwards": [{"proto": "both", "wan_port": 51820,
                                   "lan_ip": "192.168.5.1", "lan_port": 51820}],
                "blocked_macs": ["11:22:33:44:55:66"],
            }})
            self.assertEqual(code, 200, j)
            code, j = api("GET", "/api/settings")
            s = j["settings"]
            self.assertEqual(s["ap_ssid"], "NewAP")
            self.assertEqual(s["dns_servers"], ["1.1.1.1", "9.9.9.9"])
            self.assertEqual(s["dhcp_hosts"][0]["name"], "tv")
            self.assertEqual(s["static_routes"][0]["prefix"], 24)
            self.assertEqual(s["port_forwards"][0]["wan_port"], 51820)
            self.assertEqual(s["blocked_macs"], ["11:22:33:44:55:66"])
            code, j = api("GET", "/api/config-files")
            self.assertEqual(code, 200, j)
            files = {f["id"]: f for f in j["files"]}
            self.assertEqual(set(files), {"network", "wireless", "dhcp", "firewall", "system", "uhttpd"})
            self.assertNotIn("pcrouterpass123", files["wireless"]["content"])
            self.assertIn("••••", files["wireless"]["content"])
            code, j = api("POST", "/api/config-files/wireless",
                          {"content": files["wireless"]["content"]})
            self.assertEqual(code, 200, j)
            self.assertIn("pcrouterpass123", (confdir / "wireless").read_text())
            self.assertTrue((confdir / "wireless.bak-panel").is_file())
            code, j = api("POST", "/api/config-files/dhcp", {"content": "config BROKEN\n"})
            self.assertEqual(code, 400)
            code, j = api("POST", "/api/network", {"action": "wol", "mac": "aa:bb:cc:dd:ee:ff"})
            self.assertEqual(code, 200, j)
            self.assertIn("etherwake", calls.read_text())
            code, j = api("POST", "/api/network",
                          {"action": "container_restart", "container": "homeassistant"})
            self.assertEqual(code, 200, j)
            code, j = api("POST", "/api/network",
                          {"action": "container_restart", "container": "evil"})
            self.assertEqual(code, 400)
            # --- Zapret: аргументы + очередь (nfqws в образе есть) ---
            code, j = api("POST", "/api/settings", {"settings": {
                "zapret_args": "--dpi-desync=fake --filter-tcp=443",
                "zapret_queue": True}})
            self.assertEqual(code, 200, j)
            self.assertTrue((td / "nfqws.args").read_text().startswith("--dpi-desync=fake"))
            self.assertIn("queue to 200", (td / "pc-router-queue.nft").read_text())
            code, j = api("GET", "/api/settings")
            s = j["settings"]
            self.assertTrue(s["zapret_installed"])
            self.assertIn("--dpi-desync=fake", s["zapret_args"])
            self.assertTrue(s["zapret_queue"])
            code, j = api("POST", "/api/settings", {"settings": {"zapret_args": "x" * 9000}})
            self.assertEqual(code, 400)
            self.assertIn("zapret_args", j["errors"])
            # --- Killswitch без VPN-клиента -> 400 ---
            code, j = api("POST", "/api/settings", {"settings": {"killswitch": True}})
            self.assertEqual(code, 400)
            self.assertIn("killswitch", j["errors"])
            # --- VPN: битый WG-конфиг -> 400 ---
            code, j = api("POST", "/api/settings", {"settings": {"vpn_conf": "[Interface]\nPrivateKey = x\n"}})
            self.assertEqual(code, 400)
            self.assertIn("vpn_conf", j["errors"])
            # --- VPN: валидный WG-конфиг -> UCI pcrvpn, PostUp вырезан, killswitch ---
            wg = ("[Interface]\nPrivateKey = abcdefghij0123456789ABCDEFGHIJ0123456789abc=\n"
                  "Address = 10.8.0.2/32\nDNS = 1.1.1.1\nPostUp = evil.sh\n\n"
                  "[Peer]\nPublicKey = ZHk5v2K4xYz/abcDEF0123456789abcdefghijklmno=\n"
                  "Endpoint = vpn.provider.example:51820\nAllowedIPs = 0.0.0.0/0\nPersistentKeepalive = 25\n")
            code, j = api("POST", "/api/settings", {"settings": {
                "vpn_conf": wg, "vpn_enabled": True, "killswitch": True}})
            self.assertEqual(code, 200, j)
            conf = (td / "wg-client.conf").read_text()
            self.assertIn("PrivateKey", conf)
            self.assertNotIn("PostUp", conf)
            self.assertEqual(oct((td / "wg-client.conf").stat().st_mode)[-3:], "600")
            net = (confdir / "network").read_text()
            self.assertIn("pcrvpn", net)
            self.assertIn("vpn.provider.example", net)
            self.assertIn("wireguard_pcrvpn", net)
            self.assertTrue((td / "pcrvpn-killswitch.nft").is_file())
            self.assertIn("ifup pcrvpn", calls.read_text())
            code, j = api("GET", "/api/settings")
            self.assertTrue(j["settings"]["vpn_client"]["enabled"])
            self.assertTrue(j["settings"]["vpn_killswitch"])
            # --- VPN-архив провайдера: WG-конфиг + скрипт (не запускается) ---
            import base64 as _b64, io as _io, tarfile as _tar
            def _archive(files):
                buf = _io.BytesIO()
                with _tar.open(fileobj=buf, mode="w:gz", format=_tar.USTAR_FORMAT) as tf:
                    for name, data, mode in files:
                        info = _tar.TarInfo(name)
                        info.size = len(data); info.mode = mode
                        tf.addfile(info, _io.BytesIO(data))
                return _b64.b64encode(buf.getvalue()).decode()
            wg2 = wg.replace("vpn.provider.example", "archive.provider.example")
            code, j = api("POST", "/api/vpn-archive", {"archive_b64": _archive([
                ("provider/wg.conf", wg2.encode(), 0o644),
                ("provider/install.sh", b"#!/bin/sh\necho hi\n", 0o755),
                ("provider/README.txt", b"read me\n", 0o644),
            ]), "archive_name": "provider.tar.gz"})
            self.assertEqual(code, 200, j)
            inst = j["report"]["installed"]
            self.assertEqual(inst[0]["type"], "wireguard")
            self.assertIn("install.sh", j["report"]["note_scripts"])
            self.assertIn("archive.provider.example", (confdir / "network").read_text())
            self.assertTrue((td / "vpn" / "current").read_text().startswith("wireguard"))
            # --- VPN-архив: бинарник провайдера + args ---
            code, j = api("POST", "/api/vpn-archive", {"archive_b64": _archive([
                ("vpn-client", b"fake-binary-content", 0o755),
                ("vpn-client.args", b"--token abc\n", 0o644),
            ]), "archive_name": "client.tar.gz"})
            self.assertEqual(code, 200, j)
            self.assertEqual(j["report"]["installed"][0]["type"], "binary")
            self.assertTrue((td / "vpn" / "current").read_text().startswith("binary"))
            self.assertEqual((td / "vpn" / "vpn-client.args").read_text(), "--token abc\n")
            # --- Архив без VPN-содержимого и битый base64 -> 400 ---
            code, j = api("POST", "/api/vpn-archive", {"archive_b64": _archive([
                ("README.txt", b"nothing here\n", 0o644)])})
            self.assertEqual(code, 400)
            self.assertIn("нет ни WireGuard", j["error"])
            code, j = api("POST", "/api/vpn-archive", {"archive_b64": "!!!not-base64!!!"})
            self.assertEqual(code, 400)
            # --- Веб-обновление ---
            code, j = api("GET", "/api/update-check")
            self.assertEqual(code, 200, j)
            self.assertEqual(j["current"], "v1.8.1-test")
            self.assertEqual(j["latest"], "v9.9.9-test")
            self.assertTrue(j["update_available"])
            code, j = api("POST", "/api/update", {})
            self.assertEqual(code, 200, j)
            self.assertTrue(j["ok"], j)
            self.assertEqual(j["from"], "v1.8.1-test")
            self.assertEqual(j["to"], "v9.9.9-test")
            code, j = api("GET", "/api/system-command")
            self.assertEqual(code, 200, j)
            self.assertEqual(j["command"], "pc-router-update --system")
            self.assertIsInstance(j["notes"], list)

    def test_openwrt_zapret_vpn_update_static(self):
        build = (ROOT / "scripts/build-openwrt-image.sh").read_text()
        self.assertIn("kmod-nfnetlink-queue", build)
        self.assertIn("openvpn-openssl", build)
        self.assertIn("nfqws", build)
        self.assertIn("ZAPRET_VERSION", build)
        wf = (ROOT / ".github/workflows/build-release.yml").read_text()
        self.assertIn("libnetfilter-queue-dev", wf)
        self.assertIn("ZAPRET_REQUIRED", wf)
        for rel in ("etc/init.d/pc-router-zapret", "etc/init.d/pc-router-vpn",
                    "etc/zapret/nfqws.args", "etc/zapret/pc-router-queue.nft"):
            self.assertTrue((ROOT / "openwrt/files" / rel).is_file(), rel)
        lua = (ROOT / "openwrt/files/usr/libexec/pc-router/pc-router-api.lua").read_text()
        for needle in ("/api/vpn-archive", "/api/update-check", "pc-router-update",
                       "queue to 200", "install_vpn_archive", "apply_wg_client"):
            self.assertIn(needle, lua)
        self.assertNotIn("Загрузка VPN-архива доступна в Debian-профиле", lua)
        self.assertNotIn("(по SSH)", lua)


if __name__ == "__main__":
    unittest.main()
