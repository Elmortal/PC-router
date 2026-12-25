#!/bin/sh
# PC-router (OpenWrt): CGI-обёртка API панели. Реальная логика — Lua-скрипт
# /usr/libexec/pc-router/pc-router-api.lua (контракт маршрутов — как ожидает
# панели). Вызов: /cgi-bin/pc-router-api.cgi?r=/api/settings (метод и тело —
# как обычно у CGI). Авторизация — заголовок X-PCR-Admin (токен из
# /etc/pc-router/api.token, впрыскивается в страницу при первом запуске).
exec /usr/bin/lua /usr/libexec/pc-router/pc-router-api.lua
