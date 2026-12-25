# Тема LuCI Proton2025 (вендор в overlay)

LuCI в OpenWrt-образе оформлена темой
**[luci-theme-proton2025](https://github.com/ChesterGoodiny/luci-theme-proton2025)**
(Apache-2.0 / MIT — см. `files/usr/share/licenses/luci-theme-proton2025/`).

## Почему файлами, а не пакетом

Образ собирается через OpenWrt Image Builder: свои пакеты он не компилирует,
а кладёт в образ готовый overlay. Поэтому тема vendored файлами в том же
виде, в каком её ставит upstream-пакет (см. Makefile темы):

| Источник в репозитории темы | Куда ложится в образе |
|---|---|
| `htdocs/luci-static/proton2025/` | `/www/luci-static/proton2025/` |
| `htdocs/luci-static/resources/view/status/proton-temperature.js` | `/www/luci-static/resources/view/status/` |
| `ucode/template/themes/proton2025/` | `/usr/share/ucode/luci/template/themes/proton2025/` и `/usr/lib/ucode/luci/template/themes/proton2025/` |
| `root/etc/config/proton2025` | `/etc/config/proton2025` |
| `root/etc/uci-defaults/30_luci-theme-proton2025` | `/etc/uci-defaults/` |
| `root/usr/share/luci/menu.d/…`, `root/usr/share/rpcd/…`, `root/usr/libexec/proton2025-locale` | соответствующие пути |

Выбор темы по умолчанию (`luci.main.mediaurlbase=/luci-static/proton2025`)
делает наш `/etc/uci-defaults/99-pc-router`; регистрацию темы в списке тем и
её дефолтные настройки — upstream-скрипт `30_luci-theme-proton2025`.

## Версия и обновление

Зафиксировано по коммиту `4850c15d43db17fd8485c455f85cb9869707880a`
(файл `i18n/theme.version` содержит `1.5.0.1-r1` — дефолт Makefile темы).
Обновление: клонировать тему свежим коммитом и перезалить перечисленные
выше каталоги тем же способом; `theme.version` выставить в
`<PROTON_VERSION>-r<PROTON_RELEASE>` из её Makefile.
