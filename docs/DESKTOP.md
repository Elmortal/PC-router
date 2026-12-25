# Два профиля системы: OpenWrt (роутер) и Debian + KDE (рабочий стол)

У PC-router два профиля под разные сценарии. Оба дают роутер + хранилище +
Home Assistant, но «оболочка» принципиально разная.

## Почему KDE нельзя поставить на OpenWrt-профиль

OpenWrt — не дистрибутив общего назначения, а роутерная прошивка: в её
официальных пакетах **нет** KDE Plasma, KWin и прочего десктопного стека
(проверить легко: `kwin`/`plasma-desktop` отсутствуют в фидах OpenWrt).
Собрать KDE в ImageBuilder не из чего. Костыльные пути (Entware поверх
OpenWrt, самодельная сборка Plasma) хрупки и не поддерживаются — честно не
рекомендуем. Для рабочего стола на железе сделан отдельный Debian-профиль,
где KDE ставится штатным `apt`.

## Профиль 1 — OpenWrt (по умолчанию, рекомендуется)

Голый роутер без рабочего стола: прошивка на внутреннем диске, управление —
веб-панели (наша в стиле Keenetic + LuCI) и SSH. Монитор не нужен.
Это основной, самый отлаженный путь: образ с GitHub, `sysupgrade`-обновления,
полная замена Windows одной командой (см. README, разделы про установку).

Полная инструкция «с нуля» (Ubuntu в VirtualBox или на реальный ПК → профиль → проверка): [TRY_UBUNTU.md](TRY_UBUNTU.md).

## Профиль 2 — Debian + KDE (рабочий стол на мониторе)

Полноценный ПК с KDE Plasma: включаете компьютер — перед вами обычный
рабочий стол Linux, а роутером он работает сам в фоне. Сценарий «хочу видеть
оболочку на железе, мышью и окнами».

### Установка

На чистом Debian 12 (или Ubuntu 24.04) с доступом в интернет и правами root,
в корне репозитория:

```bash
sudo AP_SSID=PC-Router AP_PASSWORD='ваш-пароль-wifi' \
     UPLINK_SSID=MainRouter UPLINK_PASSWORD='пароль-главного-wifi' \
     ./scripts/debian-desktop/install-router-desktop.sh
# только посмотреть план, ничего не ставить:
./scripts/debian-desktop/install-router-desktop.sh --dry-run
```

После перезагрузки: SDDM сам логинит пользователя `router`, KDE открывается
сразу, а панель роутера запускается на весь экран (киоск Chromium).
Закрыть киоск можно обычным способом KDE (Alt+F4 / выход из браузера) —
рабочий стол полноценный, все программы KDE на месте.

### Как устроен Debian-профиль

| Функция | Реализация |
|---|---|
| Рабочий стол | KDE Plasma + SDDM (автологин `router`), киоск панели в Chromium |
| Интернет-аплинк | NetworkManager (только WiFi-STA, если задан `UPLINK_SSID`) или кабель по умолчанию; NAT — nftables |
| Своя WiFi-точка | hostapd на виртуальном интерфейсе `wlanap0` (`iw … type __ap`) |
| LAN по кабелю | Статика `192.168.5.1/24` на Ethernet-порту (если их два — второй; скрипт `pc-router-lan-up`) |
| DHCP/DNS клиентам | dnsmasq (пул `.100–.249`, DNS провайдера/главного роутера) |
| Файрвол | nftables: LAN/AP/VPN → интернет разрешён, сервисы роутера — только из LAN/AP/VPN |
| Home Assistant, File Browser, Samba, Zigbee | Существующий `scripts/install-debian-services.sh` (docker-юниты) |

Переменные окружения для File Browser (необязательные):

- `FILEBROWSER_ADMIN_USER` / `FILEBROWSER_ADMIN_PASSWORD` — при установке создадут
  администратора File Browser; без них первый вход — `admin` / `admin` (смените пароль!).
- `FB_DB_HOST` — каталог базы File Browser на хосте (по умолчанию
  `/var/lib/pc-router/filebrowser`): база НЕ лежит на внешнем диске (на exFAT/NTFS
  sqlite не работает), при обновлении старая БД из хранилища мигрирует автоматически.
  Этот каталог и нужно включать в бэкап системы рядом с конфигом HA.
| Панель управления | `scripts/debian-desktop/pc-router-panel.py` на порту 80 — та же страница и JSON, что в OpenWrt-профиле |
| VPN | WireGuard тем же `pc-router-vpn` (файловый бэкенд: `/etc/wireguard/wg0.conf`, `wg-quick@wg0`) |
| Zapret (DPI-desync) | Опция установщика `ENABLE_ZAPRET=1`: nfqws + очередь в nftables для трафика клиентов (см. ниже) |
| Удалённый доступ без публичного IP | **Tailscale включён по умолчанию** (бесплатно, без карты; вход по ссылке из вывода установщика или автоматически при `TAILSCALE_AUTHKEY=...`; выключение — `ENABLE_TAILSCALE=0`), плюс frp на своём VPS (`FRP_SERVER_ADDR=...`) и Cloudflare Tunnel (токен или локальный) — см. REMOTE_ACCESS.md |
| Обновления | `apt update && apt upgrade`; HA — `docker pull` + перезапуск юнитов; панель — `git pull` и `systemctl restart pc-router-panel` |

### VPN и Zapret на этом профиле

- **VPN-сервер уже встроен**: WireGuard (`sudo /usr/local/sbin/pc-router-vpn add-client phone`
  печатает конфиг для телефона), плюс Tailscale по умолчанию — доступ к HA/панели/LAN
  извне без белого IP. Сторонние VPN-клиенты (wireguard/openvpn и т.п.) ставятся обычным
  `apt` — это обычный Debian, ограничений нет.
- **VPN-клиент для всей сети** («VPN раздаётся всем»): при установке укажите
  `VPN_CLIENT_CONF_FILE=/path/to/provider.conf` — WireGuard-конфиг вашего VPN-провайдера
  из его кабинета (нужен full-tunnel: `AllowedIPs = 0.0.0.0/0`). Установщик положит его в
  `/etc/wireguard/pcrvpn.conf` (без PostUp/PostDown/Table — чужие скрипты от root не
  выполняем), поднимет туннель `pcrvpn` сервисом `pc-router-vpnclient`, добавит NAT в
  туннель и **kill-switch по умолчанию** (`VPN_CLIENT_KILLSWITCH=0` — разрешить прямой
  выход, если туннель упал): весь трафик LAN/WiFi/WireGuard-клиентов пойдёт через VPN,
  их DNS — из конфига туннеля. На самих устройствах ничего настраивать не надо.
  Проверка: `wg show pcrvpn`, плитка «VPN для всей сети» на панели,
  `systemctl status pc-router-vpnclient`. Сменить провайдера/ключ — заменить файл и
  пере-запустить установщик (или `sudo systemctl restart pc-router-vpnclient`).
- **Zapret (nfqws)**: при установке с `ENABLE_ZAPRET=1` установщик скачает бинарник с GitHub
  (bol-van/zapret, реф. `ZAPRET_VERSION=master`), положит его в `/opt/zapret/nfqws`, добавит
  в nftables очередь 200 **только для форвард-трафика клиентов** (LAN/AP/WireGuard →
  интернет; собственный трафик роутера, включая tailscaled, zapret не трогает) и поднимет
  сервис `pc-router-zapret`. Стратегия по умолчанию — базовая (fake + split/multisplit);
  своя задаётся `ZAPRET_ARGS='...'` при установке или правкой `/etc/zapret/nfqws.args` с
  последующим `systemctl restart pc-router-zapret` (повторный запуск установщика ручную
  стратегию не затирает). Проверка: `systemctl status pc-router-zapret`,
  `nft list table ip pcrouter`, клиенты на своих устройствах видят эффект без настроек.
  Если бинарник не скачался — queue-правил не будет и интернет клиентов не пострадает.
- В OpenWrt-профиле Zapret **не встроен** (нужны nfqws и nfqueue в ядре образа) —
  для Zapret используйте этот Debian-профиль.

### Ограничения (честно)

- **AP+STA на одной WiFi-карте** работает не у всех адаптеров/дрейверов
  (как и в OpenWrt): если виртуальный AP не поднялся — нужна вторая
  WiFi-карта (USB) или кабельный аплинк.
- Настроек уровня LuCI нет: сеть правится фалами в `/etc` (KDE NetworkManager
  прикрыт конфигом и управляет только STA-интерфейсом).
- Пользователь `router` имеет `sudo` без пароля (файл
  `/etc/sudoers.d/pc-router`) — удобно для киоска; если не нужен, удалите файл.
- Профиль новее OpenWrt-образа и менее отлажен: OpenWrt при конфликте
  «надёжность роутера vs красивый рабочий стол» остаётся рекомендуемым.

### Какой профиль выбрать

- Нужен просто роутер «поставил и забыл» → **OpenWrt** (профиль 1).
- Нужен рабочий стол на мониторе этого же ПК + роутер → **Debian + KDE** (профиль 2).
- Оба умеют: панель в стиле Keenetic, WireGuard, DDNS/релей frp, гостевую
  WiFi (только OpenWrt), торренты (только OpenWrt), HA, хранилище, Samba.
