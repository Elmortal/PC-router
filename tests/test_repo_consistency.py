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
        scripts = ([ROOT / "install.sh"] + sorted((ROOT / "scripts").glob("*.sh"))
                   + sorted((ROOT / "scripts" / "debian-desktop").glob("*.sh"))
                   + sorted((ROOT / "windows").glob("*.sh")))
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
                    "scripts/debian-desktop/install-router-desktop.sh", "scripts/install-debian-services.sh",
                    "tools/generate_config.py",
                    "openwrt/files/etc/init.d/homeassistant",
                    "openwrt/files/etc/init.d/pc-router-storage",
                    "openwrt/files/usr/sbin/pc-router-status",
                    "openwrt/files/usr/sbin/pc-router-speed",
                    "openwrt/files/etc/init.d/pc-router-tune",
                    "openwrt/files/etc/init.d/pc-router-wireless-fix",
                    "windows/build-in-wsl.sh",
                    "openwrt/files/usr/sbin/pc-router-erase-os",
                    "openwrt/files/usr/sbin/pc-router-update"]:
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


class TestDockerConsistency(unittest.TestCase):
    IMAGES = [
        "ghcr.io/home-assistant/home-assistant:stable",
        "filebrowser/filebrowser:latest",
        "eclipse-mosquitto:2",
        "koenkk/zigbee2mqtt:latest",
    ]

    def test_images_in_compose_and_services(self):
        compose = read("docker-compose.yml")
        services = read("openwrt/files/usr/libexec/pc-router/services.sh") + read("openwrt/files/usr/libexec/pc-router/common.sh")
        for img in self.IMAGES:
            self.assertIn(img, compose, f"{img} нет в docker-compose.yml")
            self.assertIn(img, services, f"{img} нет в OpenWrt services")

    def test_filebrowser_db_outside_storage_everywhere(self):
        services = read("openwrt/files/usr/libexec/pc-router/services.sh")
        self.assertIn("FB_DATABASE=/database/filebrowser.db", services)
        self.assertIn("--user 0:0", services)
        self.assertIn("filebrowser-data", services)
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
                       "REMOTE_ACCESS.md", "WireGuard"]:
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

    def test_status_json_simulation(self):
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            sim_root, sbin = self._prepare_sim(td)
            etc = sim_root / "etc/pc-router"
            env_file = etc / "pc-router.env"
            env_file.write_text(env_file.read_text(encoding="utf-8") + (
                "ENABLE_DDNS='1'\nDDNS_PROVIDER='duckdns'\nDDNS_DOMAIN='mynetwork'\n"
                "LAN_NETMASK='255.255.255.0'\nUPLINK_SUBNET='192.168.0.0/24'\n"
                "AP_SSID='PC-Router'\nUPLINK_SSID='MainRouter'\nENABLE_TORRENT='1'\nENABLE_TRAFFIC_STATS='1'\n"
            ), encoding="utf-8")
            (etc / "build-info.env").write_text(
                "BUILD_OPENWRT_VERSION=24.10.6\nBUILD_GIT_COMMIT=abc1234\nBUILD_DATE=2026-12-24T10:00:00Z\nBUILD_TAG=v1.0.0-2026.12.24\n",
                encoding="utf-8")
            stub_bin = td / "bin"; stub_bin.mkdir()
            (stub_bin / "uci").write_text("""#!/bin/sh
[ "$1" = "-q" ] && shift
case "$1" in
  get) echo "" ;;
  show) : ;;
  *) : ;;
esac
exit 0
""", encoding="utf-8")
            for f in stub_bin.iterdir():
                f.chmod(0o755)
            env = {"PATH": f"{stub_bin}:/usr/bin:/bin"}
            # JSON-статус для графической панели
            r2 = run(["sh", str(sbin / "pc-router-status"), "--json"], env=env, timeout=90)
            self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
            data = json.loads(r2.stdout)
            self.assertNotIn("vpn", data["services"])   # WireGuard-сервер удалён, остался vpn-клиент
            self.assertTrue(data["services"]["torrent"])
            self.assertEqual(data["build"]["tag"], "v1.0.0-2026.12.24")
            self.assertIn("clients", data)
            self.assertIn("wan", data)
            self.assertIsInstance(data["wifi"]["ap_up"], bool)
            self.assertIn("ap_iface", data["wifi"])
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

    def test_docs_section(self):
        text = (ROOT / "docs/REMOTE_ACCESS.md").read_text()
        self.assertIn("Cloudflare Tunnel: KeenDNS-аналог вообще без VPS", text)
        self.assertIn("ENABLE_CLOUDFLARE", text)



class TestCloudflareLocalModeConsistency(unittest.TestCase):
    def test_init_supports_local_config(self):
        text = (ROOT / "openwrt/files/etc/init.d/pc-router-cloudflared").read_text()
        self.assertIn("/etc/cloudflared/config.yml", text)
        self.assertIn("tunnel --config", text)

    def test_templates_local(self):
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

    def test_docs(self):
        doc = (ROOT / "docs/REMOTE_ACCESS.md").read_text()
        self.assertIn("Tailscale: полностью бесплатно, без карты и без VPS", doc)
        self.assertIn("ENABLE_TAILSCALE=1", doc)



class TestDashboardHtml(unittest.TestCase):
    """Дашборд pc-router.html (OpenWrt): секции, id, кнопки API."""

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

    def test_readme_screenshots_present(self):
        readme = (ROOT / "README.md").read_text()
        for img in ("docs/images/panel-overview.png", "docs/images/panel-network.png",
                    "docs/images/panel-settings.png", "docs/images/panel-advanced.png",
                    "docs/images/panel-config.png", "docs/images/panel-system.png"):
            self.assertIn("(%s)" % img, readme, img)
            self.assertTrue((ROOT / img).is_file(), img)
        self.assertIn("Как выглядит веб-панель", readme)
        self.assertIn("Zapret", readme)
        self.assertIn("pc-router-update --system", readme)

    def test_dashboard_ids_preserved_and_sections(self):
        html = (ROOT / "openwrt/files/www/pc-router.html").read_text()
        for i in ("btn-refresh","chip-host","chip-uptime","chip-version","clients-body",
                  "clients-empty","ddns-block","dot-inet","err-box","footer-luci",
                  "link-files","link-ha","link-torrent","smb-path","spark","st-clients",
                  "st-clients-hint","st-down","st-guest","st-inet","st-ssid","st-storage",
                  "st-up","st-uplink","st-wanip","storage-bar-fill","storage-text",
                  "svc-list","sys-info","sys-update-note","tile-torrent",
                  "tile-traffic-quick","tile-wifi-settings","ts-block",
                  "st-ap-status","storage-entries","side-version",
                  "sec-overview","sec-internet","sec-wifi","sec-devices",
                  "sec-services","sec-storage","sec-access","sec-system",
                  "mode-badge","last-updated"):
            self.assertIn(f'id="{i}"', html, i)



class TestOpenWrtPanelApiAndTheme(unittest.TestCase):
    """OpenWrt-профиль: тема Proton2025 в overlay + Lua API панели.

    Lua-код гоняется через lupa (если есть) с фейковым luci.uci поверх
    настоящих сгенерированных конфигов — проверяем тот же контракт,
    контракт панели: settings, config-files, network actions.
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
        # Универсальные драйверы: современные порты/радио сверх базового набора
        for pkg in ("kmod-igc", "kmod-e1000", "kmod-ath11k-pci",
                    "ath11k-firmware-qca6390", "kmod-mt7925e",
                    "brcmfmac-firmware-43602a1-pcie", "kmod-rtw88-8822bu"):
            self.assertIn(pkg, build, pkg)
        first = (ROOT / "openwrt/files/etc/uci-defaults/99-pc-router").read_text()
        self.assertIn("api.token", first)
        self.assertIn("luci-static/proton2025", first)
        # Фирменная панель в обоих образах (OpenWrt+Debian) — тёмная палитра Proton
        panel = (ROOT / "openwrt/files/www/pc-router.html").read_text()
        for needle in ("color-scheme:dark", "--bg:#0f1419", "--card:#161c26",
                       "--accent:#5e9eff", "--txt:#f5f7fa"):
            self.assertIn(needle, panel, needle)
        self.assertNotIn("--card:#ffffff", panel)
        self.assertNotIn("background:#f6faff", panel)
        # Регрессия: luci-base кладёт mediaurlbase=bootstrap, и проверка
        # «только если пусто» никогда не ставила Proton по умолчанию.
        self.assertIn("'/luci-static/bootstrap'", first)
        self.assertIn("pcr_theme_missing", first)
        self.assertIn("uhttpd-mod-ubus", build)
        self.assertIn("ubus_prefix", first)
        self.assertIn("ubus_socket", first)
        self.assertIn('name=\\"pcr-admin\\"', first)
        status = (ROOT / "openwrt/files/usr/sbin/pc-router-status").read_text()
        self.assertIn("panel_api:true", status)
        self.assertTrue((ROOT / "openwrt/files/usr/lib/cgi-bin/pc-router-api.cgi").is_file())
        self.assertTrue((ROOT / "openwrt/files/usr/libexec/pc-router/pc-router-api.lua").is_file())

    def test_updates_preserve_settings_and_first_boot_guard(self):
        """Настройки и включённые службы переживают sysupgrade и отключение питания:
        keep-списки полные, uci-defaults не переприменяет значения сборки при
        повторном запуске, pc-router-update не использует sysupgrade -n."""
        keep_required = {
            "/etc/pc-router/", "/etc/config/", "/etc/zapret/", "/etc/tailscale/",
            "/etc/cloudflared/", "/etc/frp/", "/etc/samba/", "/etc/rc.d/",
            "/etc/crontabs/", "/etc/dropbear/", "/etc/passwd", "/etc/shadow",
            "/etc/docker/", "/etc/sysctl.d/", "/etc/hotplug.d/", "/root/.ssh/",
        }
        conf = (ROOT / "openwrt/files/etc/sysupgrade.conf").read_text()
        conf_paths = {ln.strip() for ln in conf.splitlines()
                      if ln.strip() and not ln.strip().startswith("#")}
        self.assertTrue(keep_required <= conf_paths,
                        f"sysupgrade.conf не хватает: {keep_required - conf_paths}")
        keepd = ROOT / "openwrt/files/lib/upgrade/keep.d/pc-router"
        self.assertTrue(keepd.is_file(), "нет keep.d/pc-router")
        keepd_paths = {ln.strip() for ln in keepd.read_text().splitlines()
                       if ln.strip() and not ln.strip().startswith("#")}
        self.assertEqual(conf_paths, keepd_paths)
        first = (ROOT / "openwrt/files/etc/uci-defaults/99-pc-router").read_text()
        self.assertIn(".first-boot-done", first)
        self.assertIn("PCR_FIRST_BOOT", first)
        self.assertIn("touch /etc/pc-router/.first-boot-done", first)
        # пароль root и перестройка fstab — только на первом запуске
        self.assertIn('if [ "$PCR_FIRST_BOOT" = "1" ]', first)
        upd = (ROOT / "openwrt/files/usr/sbin/pc-router-update").read_text()
        self.assertNotIn("sysupgrade -n", upd)
        self.assertIn('sysupgrade "$file"', upd)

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
            # --- Tailscale: тоггл пишется в pc-router.env (переживает обновление) ---
            code, j = api("POST", "/api/settings", {"settings": {"tailscale_enabled": False}})
            self.assertEqual(code, 200, j)
            self.assertIn("ENABLE_TAILSCALE='0'", env_file.read_text())
            code, j = api("GET", "/api/settings")
            self.assertFalse(j["settings"]["tailscale_enabled"])
            code, j = api("POST", "/api/settings", {"settings": {"tailscale_enabled": True}})
            self.assertEqual(code, 200, j)
            self.assertIn("ENABLE_TAILSCALE='1'", env_file.read_text())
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
        self.assertNotIn("(по SSH)", lua)

    def test_wireless_path_fix_service(self):
        # Сгенерированный конфиг не содержит path у wifi-device (сборка не знает
        # железо): привязку к phy при загрузке чинит pc-router-wireless-fix.
        rel = "etc/init.d/pc-router-wireless-fix"
        p = ROOT / "openwrt/files" / rel
        self.assertTrue(p.is_file(), rel)
        text = p.read_text()
        self.assertIn("uci set wireless.${radio}.path=", text)
        self.assertIn("wifi up", text)
        self.assertIn("START=95", text)
        defaults = (ROOT / "openwrt/files/etc/uci-defaults/99-pc-router").read_text()
        self.assertIn("pc-router-wireless-fix", defaults)


class TestDebianDesktopProfile(unittest.TestCase):
    """Debian/KDE-профиль (scripts/debian-desktop/) — общий вход и отсутствие
    WireGuard-сервера wg0 (доступ извне только Tailscale)."""

    def test_install_sh_wires_desktop(self):
        s = read("install.sh")
        self.assertIn("desktop)", s)
        self.assertIn("debian-services)", s)
        self.assertIn("scripts/debian-desktop/install-router-desktop.sh", s)

    def test_files_exist_executable(self):
        for rel in ("scripts/debian-desktop/install-router-desktop.sh",
                    "scripts/debian-desktop/pc-router-panel.py",
                    "scripts/install-debian-services.sh",
                    "docs/DESKTOP.md", "docs/TRY_UBUNTU.md"):
            self.assertTrue((ROOT / rel).is_file(), rel)
        for rel in ("scripts/debian-desktop/install-router-desktop.sh",
                    "scripts/install-debian-services.sh"):
            mode = os.stat(ROOT / rel).st_mode
            self.assertTrue(mode & stat.S_IXUSR, f"{rel} не исполняемый")

    def test_no_wireguard_server_anywhere(self):
        #был удалён решением «доступ извне только Tailscale» (как в OpenWrt)
        texts = {
            "desktop": read("scripts/debian-desktop/install-router-desktop.sh"),
            "panel": read("scripts/debian-desktop/pc-router-panel.py"),
            "services": read("scripts/install-debian-services.sh"),
            "DESKTOP.md": read("docs/DESKTOP.md"),
            "TRY_UBUNTU.md": read("docs/TRY_UBUNTU.md"),
        }
        forbidden = ["wg0", "add-client", "wg-quick@wg0"]
        for rel, text in texts.items():
            for needle in forbidden:
                self.assertNotIn(needle, text, f"{rel}: найден запрещённый {needle!r}")
        # VPN-клиент для всей сети (pcrvpn) при этом сохранён
        self.assertIn("pcrvpn", texts["desktop"])
        self.assertIn("pcrvpn", texts["panel"])
        self.assertIn("tailscale", texts["desktop"].lower())

    def test_panel_selftest_json_shape(self):
        r = run(["python3", "scripts/debian-desktop/pc-router-panel.py", "--selftest"],
                timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        j = json.loads(r.stdout)
        for key in ("wifi", "services", "lan_ip"):
            self.assertIn(key, j)
        self.assertIn("vpn_client", j["services"])
        self.assertTrue(j["services"]["vpn"]["enabled"] is False)

    def test_desktop_and_services_dry_run(self):
        for cmd in (["bash", "scripts/debian-desktop/install-router-desktop.sh", "--dry-run"],
                    ["bash", "scripts/install-debian-services.sh", "--dry-run"]):
            r = run(cmd, timeout=120)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertNotIn("wg0", r.stdout)

    def test_readme_documents_desktop_profile(self):
        readme = read("README.md")
        self.assertIn("docs/DESKTOP.md", readme)
        self.assertIn("./install.sh desktop", readme)


class TestAx211Firmware(unittest.TestCase):
    """AX211: пакетного firmware-пакета в фиде 24.10 нет — сборка обязана
    положить so-a0-gf-a0-89.ucode + pnvm в overlay и подключить AX-пакеты."""

    def test_ax211_firmware_packaged(self):
        build = read("scripts/build-openwrt-image.sh")
        self.assertIn("iwlwifi-so-a0-gf-a0-89.ucode", build)
        self.assertIn("iwlwifi-so-a0-gf-a0.pnvm", build)
        self.assertIn("git.kernel.org", build)
        self.assertIn("deb.debian.org", build)          # fallback: Debian pool
        self.assertIn("firmware-iwlwifi", build)        # .deb, откуда берём файлы
        self.assertIn("Packages.gz", build)             # путь к .deb — из индекса, не из листинга
        self.assertIn("non-free-firmware", build)       # компонент trixie с прошивками
        self.assertIn("iwlwifi-so-a0-gf-a0-*", build)   # поиск по дереву пакета (lib/ vs usr/lib)
        self.assertIn("AX211_FIRMWARE_REQUIRED", build)
        for pkg in ("iwlwifi-firmware-ax101", "iwlwifi-firmware-ax200",
                    "iwlwifi-firmware-ax201", "iwlwifi-firmware-ax210",
                    "iwlwifi-firmware-ax411", "iwlwifi-firmware-be200"):
            self.assertIn(pkg, build)

    def test_ax211_specific_detection_key(self):
        build = read("scripts/build-openwrt-image.sh")
        self.assertIn("ax211)", build)  # отдельная ветка wifi_packages_for

    def test_release_workflow_requires_ax211(self):
        # Релиз не должен уходить без AX211-прошивки: workflow ставит
        # AX211_FIRMWARE_REQUIRED=1, скрипт пишет аннотацию со статусом.
        wf = read(".github/workflows/build-release.yml")
        self.assertIn('AX211_FIRMWARE_REQUIRED: "1"', wf)
        build = read("scripts/build-openwrt-image.sh")
        self.assertIn("::notice title=AX211::", build)
        self.assertIn("::error title=AX211::", build)


class TestDebianImage(unittest.TestCase):
    """Готовый загрузочный Debian-образ: сборка, firstboot, workflow."""

    def test_files_exist_executable(self):
        for rel in ("scripts/build-debian-image.sh",
                    "scripts/debian-desktop/pc-router-firstboot.sh",
                    "scripts/debian-desktop/pc-router-firstboot.service",
                    ".github/workflows/build-debian-image.yml"):
            self.assertTrue((ROOT / rel).is_file(), rel)
        for rel in ("scripts/build-debian-image.sh",
                    "scripts/debian-desktop/pc-router-firstboot.sh"):
            mode = os.stat(ROOT / rel).st_mode
            self.assertTrue(mode & stat.S_IXUSR, f"{rel} не исполняемый")

    def test_build_script_markers(self):
        build = read("scripts/build-debian-image.sh")
        for needle in ("::notice title=DEBIANIMG::", "debootstrap", "firmware-iwlwifi",
                       "grub-mkimage", "pc-router-firstboot", "non-free-firmware"):
            self.assertIn(needle, build)
        self.assertIn("sgdisk", build)  # разбивка GPT (sfdisk-скрипт падал на CI)
        self.assertNotIn("--to-bytes", build)  # такой опции у numfmt нет (падало на CI)
        self.assertIn('numfmt --from=iec "$DISK_SIZE"', build)
        # 12G по умолчанию: образ обязан влезать в обычную флешку «16 ГБ»
        # (16G-образ не влезал: 16 ГиБ > ~14,9 ГиБ фактической ёмкости).
        self.assertIn('DISK_SIZE="${DISK_SIZE:-12G}"', build)
        # Универсальность: все популярные прошивки, микрокоды, Tailscale в образе
        for fw in ("firmware-realtek", "firmware-atheros", "firmware-mediatek",
                   "firmware-brcm80211", "firmware-linux-nonfree",
                   "firmware-intel-graphics", "intel-microcode", "amd64-microcode"):
            self.assertIn(fw, build, fw)
        # intel-microcode требует preseed лицензии, иначе postinst падает в chroot
        self.assertIn("intel-microcode/license select true", build)
        self.assertIn("firmware+microcode OK", build)
        # Загрузка BIOS + UEFI/Secure Boot
        for needle in ("EF02", "i386-pc", "bios_grub", "BIOS_BOOT",
                       "shimx64.efi.signed", "grubx64.efi.signed", "shim-signed"):
            self.assertIn(needle, build, needle)
        self.assertIn("(hd0,gpt3)/boot/grub", build)  # корень теперь GPT3
        # Полная копия репозитория в образ + вычистка кредов раннера из .git/config
        self.assertIn("tar --exclude='./build'", build)
        self.assertIn("extraheader", build)
        self.assertIn("https://github.com/Elmortal/PC-router.git", build)
        wf = read(".github/workflows/build-debian-image.yml")
        for needle in ("shim-signed", "grub-efi-amd64-signed", "grub-pc-bin"):
            self.assertIn(needle, wf, needle)

    def test_firstboot_nonblocking_and_kiosk(self):
        unit = read("scripts/debian-desktop/pc-router-firstboot.service")
        self.assertNotIn("\nBefore=", unit)  # экран не должен ждать provisioner
        self.assertIn("systemd-udev-settle", unit)
        kiosk = ROOT / "scripts/debian-desktop/pc-router-kiosk.sh"
        self.assertTrue(kiosk.is_file())
        self.assertTrue(os.stat(kiosk).st_mode & stat.S_IXUSR)
        ktext = kiosk.read_text()
        self.assertIn("127.0.0.1/pc-router.html", ktext)  # ждёт панель
        self.assertIn("LAN_IP", ktext)  # адрес из живого env, не прошитый при установке
        inst = read("scripts/debian-desktop/install-router-desktop.sh")
        self.assertIn("pc-router-kiosk.sh", inst)
        self.assertIn("command -v tailscale", inst)  # в образе предустановлен — не ждём сеть

    def test_skip_apt_guards(self):
        self.assertIn("SKIP_APT", read("scripts/debian-desktop/install-router-desktop.sh"))
        self.assertIn("SKIP_APT", read("scripts/install-debian-services.sh"))
        fb = read("scripts/debian-desktop/pc-router-firstboot.sh")
        self.assertIn("SKIP_APT=1", fb)
        self.assertIn(".provisioned", fb)

    def test_workflow_dispatches_build(self):
        wf = read(".github/workflows/build-debian-image.yml")
        self.assertIn("scripts/build-debian-image.sh", wf)
        self.assertIn("pc-router-debian-", wf)

    def test_build_dry_run(self):
        r = run(["bash", "scripts/build-debian-image.sh", "--dry-run"], timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("debootstrap", r.stdout)


if __name__ == "__main__":
    unittest.main()
