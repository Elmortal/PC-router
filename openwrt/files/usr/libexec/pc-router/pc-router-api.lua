#!/usr/bin/env lua
-- PC-router (OpenWrt): API веб-панели.
-- Тот же контракт, что у Debian-панели (/api/settings, /api/config-files,
-- /api/network), чтобы одна страница pc-router.html работала на обоих
-- профилях. Вызывается CGI-обёрткой /cgi-bin/pc-router-api.cgi (.cgi=/bin/sh),
-- маршрут передаётся параметром ?r=/api/... Авторизация — токен из
-- /etc/pc-router/api.token (заголовок X-PCR-Admin), он же впрыскивается
-- uci-defaults в страницу панели.
local json = require "luci.jsonc"
local uci = require "luci.model.uci".cursor()

local TOKEN_FILE = os.getenv("PCR_API_TOKEN_FILE") or "/etc/pc-router/api.token"
local ENV_FILE = os.getenv("PCR_ENV_FILE") or "/etc/pc-router/pc-router.env"
local CFG_DIR = os.getenv("PCR_CFG_DIR") or "/etc/config"
local BUILD_INFO = os.getenv("PCR_BUILD_INFO_FILE") or "/etc/pc-router/build-info.env"
local CFG_MASK = "••••••••"
local CFG_MAX = 256 * 1024
local CONTAINERS = { homeassistant = true, ["home-assistant"] = true, filebrowser = true,
                     mosquitto = true, zigbee2mqtt = true, transmission = true }

-- ── базовые помощники ───────────────────────────────────────────────────────
local function trim(s)
  return (tostring(s or ""):gsub("^%s+", ""):gsub("%s+$", ""))
end

local function read_file(path)
  local f = io.open(path, "r")
  if not f then return nil end
  local data = f:read("*a")
  f:close()
  return data
end

local function sq(s)  -- shell-одинарная кавычка
  return "'" .. tostring(s):gsub("'", "'\\''") .. "'"
end

local function run(cmd)
  local f = io.popen(cmd .. " 2>&1", "r")
  if not f then return false, "" end
  local out = f:read("*a") or ""
  local ok = f:close()
  -- Lua 5.1: close() возвращает wait-статус (0 = успех); 5.2+: true/nil
  return (ok == true or ok == 0), out
end

local function tail(s, n)
  s = tostring(s or "")
  if #s > n then return string.sub(s, -n) end
  return s
end

local function ipv4_parts(s)
  if type(s) ~= "string" then return nil end
  local a, b, c, d = string.match(s, "^(%d+)%.(%d+)%.(%d+)%.(%d+)$")
  if not a then return nil end
  local p = { tonumber(a), tonumber(b), tonumber(c), tonumber(d) }
  for i = 1, 4 do if p[i] > 255 then return nil end end
  return p
end

local function is_ipv4(s) return ipv4_parts(s) ~= nil end

local function is_mac(s)
  return type(s) == "string" and string.match(s, "^%x%x:%x%x:%x%x:%x%x:%x%x:%x%x$") ~= nil
end

local function subnet24(ip)
  local p = ipv4_parts(ip)
  if not p then return nil end
  return p[1] .. "." .. p[2] .. "." .. p[3]
end

local function in_same24(ip, other)
  local a, b = subnet24(ip), subnet24(other)
  return a ~= nil and a == b
end

local function as_int(v)
  if type(v) == "number" then
    if math.floor(v) == v then return math.floor(v) end
    return nil
  end
  if type(v) == "string" and string.match(v, "^-?%d+$") then return tonumber(v) end
  return nil
end

local function as_list(v)
  if v == nil then return {} end
  if type(v) == "table" then return v end
  return { v }
end

local function uget(cfg, sec, opt) return uci:get(cfg, sec, opt) end

local function lan_ip_now()
  return uget("network", "lan", "ipaddr") or uget("network", "lan_alias", "ipaddr") or ""
end

local function lan_section()
  if uget("network", "lan", "ipaddr") then return "lan" end
  return "lan_alias"
end

local function prefix_to_mask(p)
  if p <= 0 then return "0.0.0.0" end
  if p >= 32 then return "255.255.255.255" end
  local m = 4294967295 - (2 ^ (32 - p) - 1)
  local parts = {}
  for i = 1, 4 do
    parts[i] = tostring(math.floor(m / (2 ^ ((4 - i) * 8))) % 256)
  end
  return table.concat(parts, ".")
end

local function mask_to_prefix(mask)
  local n = 0
  for part in string.gmatch(tostring(mask or ""), "%d+") do
    local v = tonumber(part)
    for i = 7, 0, -1 do
      if math.floor(v / (2 ^ i)) % 2 == 1 then n = n + 1 end
    end
  end
  return n
end

local function collect_named(cfg, typ, pred)
  local ids = {}
  uci:foreach(cfg, typ, function(s)
    if pred(s) then table.insert(ids, s[".name"]) end
  end)
  return ids
end

-- ── эффективные настройки (GET /api/settings) ───────────────────────────────
local function eff_settings()
  local st = {}
  local ap_radio = uget("wireless", "ap", "device") or "radio0"
  local band = uget("wireless", ap_radio, "band") or ""
  st.lan_ip = lan_ip_now()
  st.hostname = uget("system", "@system[0]", "hostname") or ""
  st.timezone = uget("system", "@system[0]", "zonename") or ""
  st.ap_ssid = uget("wireless", "ap", "ssid") or ""
  st.ap_password_set = (uget("wireless", "ap", "key") or "") ~= ""
  st.ap_channel = tonumber(uget("wireless", ap_radio, "channel")) or ""
  st.ap_country = uget("wireless", ap_radio, "country") or ""
  st.ap_hw_mode = (band == "5g") and "a" or "g"
  st.ap_hidden = uget("wireless", "ap", "hidden") == "1"
  st.ap_wmm = uget("wireless", "ap", "wmm") ~= "0"
  st.ap_max_sta = tonumber(uget("wireless", "ap", "maxassoc")) or ""
  st.uplink_ssid = uget("wireless", "sta", "ssid") or ""
  st.uplink_password_set = (uget("wireless", "sta", "key") or "") ~= ""
  -- DHCP-пул: start/limit — оффсеты от базы сети /24
  local p4 = ipv4_parts(st.lan_ip)
  local base = p4 and (p4[1] .. "." .. p4[2] .. "." .. p4[3]) or "192.168.5"
  local start_off = tonumber(uget("dhcp", "lan", "start")) or 100
  local limit = tonumber(uget("dhcp", "lan", "limit")) or 150
  st.dhcp_range = {
    start = base .. "." .. tostring(start_off),
    ["end"] = base .. "." .. tostring(start_off + limit - 1),
    lease = uget("dhcp", "lan", "leasetime") or "12h",
  }
  -- DNS-серверы клиентам (только чистые IP, как отдаёт форма)
  local servers = {}
  for _, v in ipairs(as_list(uget("dhcp", "@dnsmasq[0]", "server"))) do
    if is_ipv4(v) then table.insert(servers, v) end
  end
  st.dns_servers = servers
  st.upstream_dns = servers[1] or ""
  -- Статические аренды
  local hosts = {}
  uci:foreach("dhcp", "host", function(s)
    if s.mac and s.ip then
      table.insert(hosts, { mac = s.mac, ip = s.ip, name = s.name or "" })
    end
  end)
  st.dhcp_hosts = hosts
  -- Статические маршруты
  local routes = {}
  uci:foreach("network", "route", function(s)
    if s.target then
      table.insert(routes, {
        network = s.target,
        prefix = mask_to_prefix(s.netmask or "255.255.255.255"),
        gateway = s.gateway or "",
        device = s.interface or "",
      })
    end
  end)
  st.static_routes = routes
  -- Пробросы портов (только управляемые панелью, имя pcrfwd*)
  local fwds = {}
  uci:foreach("firewall", "redirect", function(s)
    if type(s.name) == "string" and string.sub(s.name, 1, 6) == "pcrfwd"
       and s.src_dport and s.dest_ip and s.dest_port then
      local proto = s.proto or "tcp"
      if proto == "tcpudp" then proto = "both" end
      table.insert(fwds, { proto = proto, wan_port = tonumber(s.src_dport),
                           lan_ip = s.dest_ip, lan_port = tonumber(s.dest_port) })
    end
  end)
  st.port_forwards = fwds
  -- Заблокированные MAC (правила pcrblock*)
  local blocked = {}
  uci:foreach("firewall", "rule", function(s)
    if type(s.name) == "string" and string.sub(s.name, 1, 8) == "pcrblock" and s.src_mac then
      table.insert(blocked, string.lower(s.src_mac))
    end
  end)
  st.blocked_macs = blocked
  -- Чего на OpenWrt нет — как у Debian-панели, только нули/пусто
  st.zapret_installed = false
  st.zapret_args = ""
  st.zapret_queue = false
  st.vpn_client = { enabled = false }
  st.vpn_killswitch = false
  local ts = false
  local env = read_file(ENV_FILE) or ""
  if string.match(env, "ENABLE_TAILSCALE='?1'?") then ts = true end
  st.tailscale_enabled = ts
  st.storage_mount = ""
  return st
end

-- ── валидация настроек (POST /api/settings) ─────────────────────────────────
local function validate_settings(st)
  local errs = {}
  local lan = st.lan_ip or lan_ip_now()
  local function bad(key, msg) errs[key] = msg end
  if st.ap_ssid ~= nil then
    if type(st.ap_ssid) ~= "string" or #st.ap_ssid < 1 or #st.ap_ssid > 32 then
      bad("ap_ssid", "SSID точки доступа: 1–32 символа")
    end
  end
  if st.ap_password ~= nil then
    if type(st.ap_password) ~= "string" or #st.ap_password < 8 or #st.ap_password > 63 then
      bad("ap_password", "пароль Wi-Fi: 8–63 символа (или пустая сеть)")
    end
  end
  if st.ap_channel ~= nil then
    local n = as_int(st.ap_channel)
    if not n or n < 1 or n > 177 then bad("ap_channel", "канал: целое число") end
  end
  if st.ap_country ~= nil and st.ap_country ~= "" then
    if not string.match(tostring(st.ap_country), "^%u%u$") then
      bad("ap_country", "код страны из двух букв")
    end
  end
  if st.ap_max_sta ~= nil then
    local n = as_int(st.ap_max_sta)
    if not n or n < 0 or n > 2007 then bad("ap_max_sta", "макс. клиентов: 0–2007") end
  end
  if st.lan_ip ~= nil and not is_ipv4(st.lan_ip) then
    bad("lan_ip", "некорректный IP роутера")
  end
  if st.pool_start ~= nil and not is_ipv4(st.pool_start) then
    bad("pool_start", "начало пула DHCP — корректный IP")
  elseif st.pool_start ~= nil and not in_same24(st.pool_start, lan) then
    bad("pool_start", "начало пула вне подсети LAN")
  end
  if st.pool_end ~= nil and not is_ipv4(st.pool_end) then
    bad("pool_end", "конец пула DHCP — корректный IP")
  elseif st.pool_end ~= nil and not in_same24(st.pool_end, lan) then
    bad("pool_end", "конец пула вне подсети LAN")
  end
  if st.pool_start ~= nil and st.pool_end ~= nil and is_ipv4(st.pool_start)
     and is_ipv4(st.pool_end) then
    local a, b = ipv4_parts(st.pool_start), ipv4_parts(st.pool_end)
    if b[4] < a[4] then bad("pool_end", "конец пула раньше начала") end
  end
  if st.lease ~= nil and st.lease ~= "" then
    if not string.match(tostring(st.lease), "^%d+[smhd]?$") then
      bad("lease", "время аренды вида 12h (число и единица s/m/h/d)")
    end
  end
  if st.dns_servers ~= nil then
    if type(st.dns_servers) ~= "table" or #st.dns_servers > 8 then
      bad("dns_servers", "не более 8 DNS-серверов")
    else
      for _, v in ipairs(st.dns_servers) do
        if not is_ipv4(v) then bad("dns_servers", "некорректный DNS-сервер: " .. tostring(v)) end
      end
    end
  end
  if st.dhcp_hosts ~= nil then
    if type(st.dhcp_hosts) ~= "table" or #st.dhcp_hosts > 128 then
      bad("dhcp_hosts", "не более 128 статических аренд")
    else
      local macs, ips = {}, {}
      for _, h in ipairs(st.dhcp_hosts) do
        local mac = type(h.mac) == "string" and string.lower(h.mac) or ""
        local ip = h.ip or ""
        if not is_mac(mac) then bad("dhcp_hosts", "некорректный MAC: " .. tostring(h.mac)) end
        if not is_ipv4(ip) then bad("dhcp_hosts", "некорректный IP аренды: " .. tostring(ip)) end
        if is_ipv4(ip) and not in_same24(ip, lan) then
          bad("dhcp_hosts", "IP аренды вне подсети LAN: " .. tostring(ip))
        end
        local nm = h.name or ""
        if type(nm) ~= "string" or #nm > 63 or string.find(nm, "[^%w%-_%.]") then
          bad("dhcp_hosts", "некорректное имя аренды")
        end
        if macs[mac] then bad("dhcp_hosts", "дубль MAC аренды: " .. mac) end
        if ips[ip] then bad("dhcp_hosts", "дубль IP аренды: " .. tostring(ip)) end
        macs[mac] = true; ips[ip] = true
      end
    end
  end
  if st.static_routes ~= nil then
    if type(st.static_routes) ~= "table" or #st.static_routes > 64 then
      bad("static_routes", "не более 64 маршрутов")
    else
      local seen = {}
      for _, r in ipairs(st.static_routes) do
        local pref = as_int(r.prefix)
        if not is_ipv4(r.network) then bad("static_routes", "некорректная сеть: " .. tostring(r.network)) end
        if not pref or pref < 0 or pref > 32 then bad("static_routes", "префикс должен быть 0–32") end
        if not is_ipv4(r.gateway) then bad("static_routes", "некорректный шлюз: " .. tostring(r.gateway)) end
        local dev = r.device or ""
        if type(dev) ~= "string" or string.find(dev, "[^%w%-_%.]") then
          bad("static_routes", "некорректное имя интерфейса")
        end
        local k = tostring(r.network) .. "/" .. tostring(pref)
        if seen[k] then bad("static_routes", "дубль маршрута: " .. k) end
        seen[k] = true
      end
    end
  end
  if st.port_forwards ~= nil then
    if type(st.port_forwards) ~= "table" or #st.port_forwards > 64 then
      bad("port_forwards", "не более 64 пробросов")
    else
      local seen = {}
      for _, f in ipairs(st.port_forwards) do
        local proto = f.proto or "tcp"
        local wan, lp = as_int(f.wan_port), as_int(f.lan_port)
        if proto ~= "tcp" and proto ~= "udp" and proto ~= "both" then
          bad("port_forwards", "протокол: tcp, udp или both")
        end
        if not wan or wan < 1 or wan > 65535 then bad("port_forwards", "порт снаружи вне диапазона") end
        if not lp or lp < 1 or lp > 65535 then bad("port_forwards", "порт устройства вне диапазона") end
        if not is_ipv4(f.lan_ip) then bad("port_forwards", "некорректный LAN IP: " .. tostring(f.lan_ip)) end
        if is_ipv4(f.lan_ip) and not in_same24(f.lan_ip, lan) then
          bad("port_forwards", "адрес устройства вне подсети LAN: " .. tostring(f.lan_ip))
        end
        local k = proto .. ":" .. tostring(wan)
        if seen[k] then bad("port_forwards", "дубль проброса: " .. k) end
        seen[k] = true
      end
    end
  end
  if st.blocked_macs ~= nil then
    if type(st.blocked_macs) ~= "table" or #st.blocked_macs > 256 then
      bad("blocked_macs", "не более 256 блокировок")
    else
      for _, m in ipairs(st.blocked_macs) do
        if not is_mac(m) then bad("blocked_macs", "некорректный MAC: " .. tostring(m)) end
      end
    end
  end
  if st.uplink_ssid ~= nil then
    if type(st.uplink_ssid) ~= "string" or #st.uplink_ssid > 32 then
      bad("uplink_ssid", "SSID вышестоящей сети: до 32 символов")
    end
  end
  if st.uplink_password ~= nil then
    if type(st.uplink_password) ~= "string" or #st.uplink_password < 8 or #st.uplink_password > 63 then
      bad("uplink_password", "пароль вышестоящего Wi-Fi: 8–63 символа")
    end
  end
  if st.timezone ~= nil and st.timezone ~= "" then
    if not string.match(tostring(st.timezone), "^[%w%+/%-]+$") or #tostring(st.timezone) > 64 then
      bad("timezone", "некорректный часовой пояс (формат Area/City)")
    end
  end
  if st.hostname ~= nil and st.hostname ~= "" then
    if not string.match(tostring(st.hostname), "^[%w][%w%-_%.]*$") or #tostring(st.hostname) > 63 then
      bad("hostname", "некорректное имя хоста")
    end
  end
  return errs
end

local function wan_zone()
  local found = nil
  uci:foreach("firewall", "zone", function(s)
    local nets = as_list(s.network)
    for _, n in ipairs(nets) do
      if n == "wwan" then found = s.name end
    end
  end)
  return found or "wan"
end

local function apply_settings(st)
  local applied = {}
  local ap_radio = uget("wireless", "ap", "device") or "radio0"
  -- Wi-Fi AP + STA
  local wifi_touched = st.ap_ssid ~= nil or st.ap_password ~= nil or st.ap_open ~= nil
    or st.ap_channel ~= nil or st.ap_country ~= nil or st.ap_hw_mode ~= nil
    or st.ap_hidden ~= nil or st.ap_wmm ~= nil or st.ap_max_sta ~= nil
    or st.uplink_ssid ~= nil or st.uplink_password ~= nil
  if wifi_touched then
    if st.ap_ssid ~= nil and st.ap_ssid ~= "" then uci:set("wireless", "ap", "ssid", st.ap_ssid) end
    if st.ap_open then
      uci:set("wireless", "ap", "encryption", "none")
      uci:delete("wireless", "ap", "key")
    elseif st.ap_password ~= nil and st.ap_password ~= "" then
      uci:set("wireless", "ap", "encryption", "psk2")
      uci:set("wireless", "ap", "key", st.ap_password)
    end
    if st.ap_hidden ~= nil then uci:set("wireless", "ap", "hidden", st.ap_hidden and "1" or "0") end
    if st.ap_wmm ~= nil then uci:set("wireless", "ap", "wmm", st.ap_wmm and "1" or "0") end
    if st.ap_max_sta ~= nil then
      local n = as_int(st.ap_max_sta)
      if n and n > 0 then uci:set("wireless", "ap", "maxassoc", tostring(n))
      else uci:delete("wireless", "ap", "maxassoc") end
    end
    if st.ap_country ~= nil and st.ap_country ~= "" then
      uci:set("wireless", ap_radio, "country", st.ap_country)
    end
    if st.ap_hw_mode ~= nil and st.ap_hw_mode ~= "" then
      local want = (st.ap_hw_mode == "a") and "5g" or "2g"
      if (uget("wireless", ap_radio, "band") or "") ~= want then
        uci:set("wireless", ap_radio, "band", want)
        local ch = tonumber(uget("wireless", ap_radio, "channel")) or 0
        local okch = (want == "2g" and ch >= 1 and ch <= 13) or (want == "5g" and ch >= 32)
        if not okch then uci:set("wireless", ap_radio, "channel", "auto") end
      end
    end
    if st.ap_channel ~= nil then uci:set("wireless", ap_radio, "channel", tostring(as_int(st.ap_channel))) end
    if st.uplink_ssid ~= nil and st.uplink_ssid ~= "" and uget("wireless", "sta", "ssid") ~= nil then
      uci:set("wireless", "sta", "ssid", st.uplink_ssid)
    end
    if st.uplink_password ~= nil and st.uplink_password ~= "" and uget("wireless", "sta", "ssid") ~= nil then
      uci:set("wireless", "sta", "encryption", "psk2")
      uci:set("wireless", "sta", "key", st.uplink_password)
    end
    uci:commit("wireless")
    local ok, out = run("wifi reload 2>/dev/null || /etc/init.d/network reload")
    applied.wifi = { ok = ok, output = tail(out, 400) }
  end
  -- LAN IP
  local lan_changed = false
  if st.lan_ip ~= nil and st.lan_ip ~= "" and st.lan_ip ~= lan_ip_now() then
    uci:set("network", lan_section(), "ipaddr", st.lan_ip)
    uci:commit("network")
    lan_changed = true
  end
  -- DHCP: серверы DNS, пул, статические аренды
  if st.dns_servers ~= nil or st.dhcp_hosts ~= nil or st.pool_start ~= nil
     or st.pool_end ~= nil or st.lease ~= nil then
    if st.dns_servers ~= nil then
      uci:delete("dhcp", "@dnsmasq[0]", "server")
      for _, v in ipairs(st.dns_servers) do uci:add_list("dhcp", "@dnsmasq[0]", "server", v) end
    end
    if st.pool_start ~= nil or st.pool_end ~= nil then
      local cur = eff_settings().dhcp_range
      local s_ip = (st.pool_start ~= nil and st.pool_start ~= "") and st.pool_start or cur.start
      local e_ip = (st.pool_end ~= nil and st.pool_end ~= "") and st.pool_end or cur["end"]
      local sp, ep = ipv4_parts(s_ip), ipv4_parts(e_ip)
      if sp and ep then
        uci:set("dhcp", "lan", "start", tostring(sp[4]))
        uci:set("dhcp", "lan", "limit", tostring(ep[4] - sp[4] + 1))
      end
    end
    if st.lease ~= nil and st.lease ~= "" then uci:set("dhcp", "lan", "leasetime", st.lease) end
    if st.dhcp_hosts ~= nil then
      for _, sid in ipairs(collect_named("dhcp", "host", function() return true end)) do
        uci:delete("dhcp", sid)
      end
      for _, h in ipairs(st.dhcp_hosts) do
        local nm = uci:add("dhcp", "host")
        uci:set("dhcp", nm, "mac", string.lower(h.mac))
        uci:set("dhcp", nm, "ip", h.ip)
        if h.name ~= nil and h.name ~= "" then uci:set("dhcp", nm, "name", h.name) end
      end
    end
    uci:commit("dhcp")
    local ok, out = run("/etc/init.d/dnsmasq restart")
    applied.dhcp = { ok = ok, output = tail(out, 400) }
  end
  -- Статические маршруты (все секции route — форма панель является источником правды)
  if st.static_routes ~= nil then
    for _, sid in ipairs(collect_named("network", "route", function() return true end)) do
      uci:delete("network", sid)
    end
    for _, r in ipairs(st.static_routes) do
      local nm = uci:add("network", "route")
      uci:set("network", nm, "target", r.network)
      uci:set("network", nm, "netmask", prefix_to_mask(as_int(r.prefix) or 32))
      if r.gateway ~= nil and r.gateway ~= "" then uci:set("network", nm, "gateway", r.gateway) end
      if r.device ~= nil and r.device ~= "" then uci:set("network", nm, "interface", r.device) end
    end
    uci:commit("network")
    lan_changed = true
  end
  if lan_changed then
    local ok, out = run("/etc/init.d/network reload")
    applied.network = { ok = ok, output = tail(out, 400) }
  end
  -- Пробросы + блокировки (управляемые секции файрвола)
  if st.port_forwards ~= nil or st.blocked_macs ~= nil then
    if st.port_forwards ~= nil then
      for _, sid in ipairs(collect_named("firewall", "redirect", function(s)
        return type(s.name) == "string" and string.sub(s.name, 1, 6) == "pcrfwd"
      end)) do uci:delete("firewall", sid) end
      local zone = wan_zone()
      for i, f in ipairs(st.port_forwards) do
        local nm = uci:add("firewall", "redirect")
        uci:set("firewall", nm, "name", "pcrfwd" .. i)
        local proto = f.proto or "tcp"
        if proto == "both" then proto = "tcpudp" end
        uci:set("firewall", nm, "src", zone)
        uci:set("firewall", nm, "proto", proto)
        uci:set("firewall", nm, "src_dport", tostring(as_int(f.wan_port)))
        uci:set("firewall", nm, "dest", "lan")
        uci:set("firewall", nm, "dest_ip", f.lan_ip)
        uci:set("firewall", nm, "dest_port", tostring(as_int(f.lan_port)))
        uci:set("firewall", nm, "target", "DNAT")
        uci:set("firewall", nm, "family", "ipv4")
      end
    end
    if st.blocked_macs ~= nil then
      for _, sid in ipairs(collect_named("firewall", "rule", function(s)
        return type(s.name) == "string" and string.sub(s.name, 1, 8) == "pcrblock"
      end)) do uci:delete("firewall", sid) end
      for i, m in ipairs(st.blocked_macs) do
        local nm = uci:add("firewall", "rule")
        uci:set("firewall", nm, "name", "pcrblock" .. i)
        uci:set("firewall", nm, "src", "lan")
        uci:set("firewall", nm, "src_mac", string.lower(m))
        uci:set("firewall", nm, "target", "DROP")
        uci:set("firewall", nm, "family", "ipv4")
      end
    end
    uci:commit("firewall")
    local ok, out = run("/etc/init.d/firewall restart")
    applied.firewall = { ok = ok, output = tail(out, 400) }
  end
  -- Система: имя хоста, часовой пояс
  if st.hostname ~= nil and st.hostname ~= "" or st.timezone ~= nil and st.timezone ~= "" then
    if st.hostname ~= nil and st.hostname ~= "" then
      uci:set("system", "@system[0]", "hostname", st.hostname)
    end
    if st.timezone ~= nil and st.timezone ~= "" then
      uci:set("system", "@system[0]", "zonename", st.timezone)
    end
    uci:commit("system")
    applied.system = { ok = true, output = "имя хоста/часовой пояс применятся после перезагрузки или reload" }
  end
  -- Tailscale (вкл/выкл) — best effort через init-скрипт профиля
  if st.tailscale_enabled ~= nil then
    local cur = eff_settings().tailscale_enabled
    if (st.tailscale_enabled and not cur) or (not st.tailscale_enabled and cur) then
      local cmd = st.tailscale_enabled
        and "/etc/init.d/pc-router-tailscale enable 2>/dev/null; /etc/init.d/pc-router-tailscale start"
        or "/etc/init.d/pc-router-tailscale stop 2>/dev/null; /etc/init.d/pc-router-tailscale disable"
      local ok, out = run(cmd)
      applied.tailscale = { ok = ok, output = tail(out, 400) }
    end
  end
  return applied
end

-- ── файлы конфигурации (UCI) ────────────────────────────────────────────────
local CFG_FILES = {
  { id = "network", label = "Сеть и интерфейсы", kind = "network",
    hint = "Интерфейсы LAN/WAN, маршруты, WireGuard. Перезагрузка сети может временно оборвать связь с панелью.",
    apply_cmd = "/etc/init.d/network reload", secret_opts = { private_key = true, password = true } },
  { id = "wireless", label = "Wi-Fi (радио и сети)", kind = "wireless",
    hint = "Точки доступа и аплинк. Пароли Wi-Fi показаны маской.",
    apply_cmd = "wifi reload 2>/dev/null || /etc/init.d/network reload", secret_opts = { key = true } },
  { id = "dhcp", label = "DHCP и DNS (dnsmasq)", kind = "dhcp",
    hint = "Пулы адресов, статические аренды, DNS-серверы клиентам.",
    apply_cmd = "/etc/init.d/dnsmasq restart", secret_opts = {} },
  { id = "firewall", label = "Файрвол", kind = "firewall",
    hint = "Зоны, правила и пробросы. Пробросы и блокировки панель ведёт секциями pcrfwd*/pcrblock*.",
    apply_cmd = "/etc/init.d/firewall restart", secret_opts = {} },
  { id = "system", label = "Система (хост, время)", kind = "system",
    hint = "Имя хоста и часовой пояс применяются после перезагрузки.",
    apply_cmd = nil, secret_opts = {} },
  { id = "uhttpd", label = "Веб-сервер (uhttpd)", kind = "uhttpd",
    hint = "Настройки веб-сервера LuCI и CGI панели.",
    apply_cmd = "/etc/init.d/uhttpd reload", secret_opts = {} },
}

local function cfg_def(fid)
  for _, d in ipairs(CFG_FILES) do if d.id == fid then return d end end
  return nil
end

local function cfg_path(d) return CFG_DIR .. "/" .. d.kind end

local function line_secret(d, line)
  local key, vstart = string.match(line, "^%s*option%s+(%S+)%s+()")
  if not key or not d.secret_opts[key] then return nil end
  return key, vstart, string.sub(line, vstart)
end

-- построчно применить fn к тексту, сохранив переводы строк как в оригинале
local function map_lines(content, fn)
  local out = {}
  local rest = content
  while true do
    local nl = string.find(rest, "\n", 1, true)
    if not nl then break end
    table.insert(out, fn(string.sub(rest, 1, nl - 1)))
    rest = string.sub(rest, nl + 1)
  end
  local result = table.concat(out, "\n")
  if #rest > 0 then
    result = result .. (#out > 0 and "\n" or "") .. fn(rest)
  elseif #out > 0 then
    result = result .. "\n"
  end
  return result
end

local function cfg_mask(d, content)
  if not content then return "" end
  return map_lines(content, function(line)
    local _, vs = line_secret(d, line)
    if vs then return string.sub(line, 1, vs - 1) .. CFG_MASK end
    return line
  end)
end

local function cfg_unmask(d, content, original)
  local notes = {}
  if not original then return content, notes end
  local pool = {}
  map_lines(original, function(line)
    local key, _, val = line_secret(d, line)
    if key and val ~= CFG_MASK then
      pool[key] = pool[key] or {}
      table.insert(pool[key], val)
    end
    return line
  end)
  local restored = map_lines(content, function(line)
    local key, vs, val = line_secret(d, line)
    if key and val == CFG_MASK then
      local vals = pool[key]
      if vals and #vals > 0 then
        return string.sub(line, 1, vs - 1) .. table.remove(vals, 1)
      end
      table.insert(notes, "значение " .. key .. " восстановить не удалось — очищено")
      return string.sub(line, 1, vs - 1)
    end
    return line
  end)
  return restored, notes
end

local function cfg_validate(d, content)
  if #content > CFG_MAX then return "файл слишком большой (лимит 256 КБ)" end
  if not string.find(content, "%S") then return "пустой файл сохранять нельзя" end
  -- Синтаксис UCI: временный каталог с файлом и `uci -c <dir> show <kind>`
  local dir = "/tmp/pcr-cfgcheck"
  run("mkdir -p " .. sq(dir))
  local f = io.open(dir .. "/" .. d.kind, "w")
  if not f then return "не удалось записать временный файл проверки" end
  f:write(content); f:close()
  local ok, out = run("uci -c " .. sq(dir) .. " show " .. d.kind)
  run("rm -rf " .. sq(dir))
  if not ok then return "синтаксис UCI не проходит проверку: " .. tail(trim(out), 300) end
  return nil
end

local function cfg_payload_list()
  local files = {}
  for _, d in ipairs(CFG_FILES) do
    local path = cfg_path(d)
    local content = read_file(path)
    local info = { id = d.id, label = d.label, path = path, kind = d.kind, hint = d.hint,
                   apply = d.apply_cmd ~= nil, exists = content ~= nil,
                   size = content and #content or 0, content = "" }
    if content then
      info.content = cfg_mask(d, content)
      local ok, out = run("stat -c %Y -- " .. sq(path) .. " 2>/dev/null")
      if not ok then ok, out = run("date -r " .. sq(path) .. " +%s 2>/dev/null") end
      info.mtime = ok and tonumber(trim(out)) or nil
    end
    table.insert(files, info)
  end
  return files
end

local function cfg_save(fid, content, apply_flag)
  local d = cfg_def(fid)
  if not d then return 404, { ok = false, error = "неизвестный файл конфигурации" } end
  local path = cfg_path(d)
  local original = read_file(path)
  content, notes = cfg_unmask(d, content, original)
  local err = cfg_validate(d, content)
  if err then return 400, { ok = false, error = err } end
  local backup = nil
  if original ~= nil then
    backup = path .. ".bak-panel"
    local ok = run("cp -- " .. sq(path) .. " " .. sq(backup))
    if not ok then backup = nil; table.insert(notes, "бэкап предыдущей версии создать не удалось") end
  end
  local tmp = path .. ".tmp-pcr"
  local f = io.open(tmp, "w")
  if not f then return 400, { ok = false, error = "не удалось записать временный файл" } end
  f:write(content); f:close()
  os.rename(tmp, path)
  if original == nil and (d.kind == "network" or d.kind == "wireless") then
    run("chmod 600 -- " .. sq(path))
  end
  local result = { ok = true, id = fid, path = path, backup = backup }
  if #notes > 0 then result.notes = notes end
  if apply_flag then
    if d.apply_cmd then
      local ok, out = run(d.apply_cmd)
      result.applied = { ok = ok, output = tail(out, 400) }
    else
      result.applied = { ok = true, output = "применится позже (см. подсказку этого файла)" }
    end
  end
  return 200, result
end

-- ── быстрые действия (/api/network) ─────────────────────────────────────────
local function do_wol(mac)
  if not is_mac(mac) then return 400, { ok = false, error = "некорректный MAC" } end
  mac = string.lower(mac)
  local iface = ""
  local f = io.open("/sys/class/net/br-lan", "r")
  if f then f:close(); iface = " -i br-lan" end
  local ok, out = run("etherwake" .. iface .. " " .. sq(mac))
  if not ok and string.find(out, "not found") then
    return 500, { ok = false, error = "etherwake не установлен (пакет etherwake в образе)" }
  end
  return 200, { ok = ok, action = "wol",
                output = ok and ("Wake-on-LAN пакет отправлен на " .. mac) or tail(out, 300) }
end

local function do_container_restart(name)
  if type(name) ~= "string" or not string.match(name, "^[%w][%w%-_%.]*$") then
    return 400, { ok = false, error = "некорректное имя контейнера" }
  end
  local live = {}
  local ok, out = run("docker ps --format '{{.Names}}' 2>/dev/null")
  if ok then
    for line in string.gmatch(out, "[^\n]+") do live[trim(line)] = true end
  end
  if not live[name] and not CONTAINERS[name] then
    return 400, { ok = false, error = "контейнер не разрешён: " .. name }
  end
  local ok2, out2 = run("docker restart " .. sq(name))
  return ok2 and 200 or 500,
         { ok = ok2, action = "container_restart", output = tail(out2, 400) }
end

local function handle_action(body)
  local action = body and body.action or nil
  if action == "wol" then return do_wol(body.mac) end
  if action == "container_restart" then return do_container_restart(body.container) end
  if action == "reboot" or action == "poweroff" then
    os.execute("(sleep 1; " .. action .. " >/dev/null 2>&1 </dev/null &)")
    return 200, { ok = true, action = action, output = action .. " запланирован" }
  end
  local cmds = {
    wifi_apply = "wifi reload 2>/dev/null || /etc/init.d/network reload",
    wifi_restart = "wifi reload 2>/dev/null || /etc/init.d/network reload",
    dhcp_rescan = "/etc/init.d/dnsmasq restart",
    lan_rescan = "/etc/init.d/network reload",
    vpn_restart = "command -v wg-quick >/dev/null && (wg-quick down wg0 2>/dev/null; wg-quick up wg0) || /etc/init.d/network reload",
  }
  local cmd = cmds[action]
  if not cmd then return 400, { ok = false, error = "неизвестное действие: " .. tostring(action) } end
  local ok, out = run(cmd)
  return ok and 200 or 500, { ok = ok, action = action, output = tail(out, 400) }
end

-- ── HTTP-вход ───────────────────────────────────────────────────────────────
local REASONS = { [200] = "OK", [400] = "Bad Request", [401] = "Unauthorized",
                  [404] = "Not Found", [500] = "Internal Server Error" }

local function respond(code, obj)
  io.stdout:write("Status: " .. code .. " " .. (REASONS[code] or "") .. "\r\n")
  io.stdout:write("Content-Type: application/json; charset=utf-8\r\n")
  io.stdout:write("Cache-Control: no-store\r\n\r\n")
  io.stdout:write(json.stringify(obj) .. "\n")
end

local function qparam(qs, key)
  for part in string.gmatch(qs or "", "[^&]+") do
    local k, v = string.match(part, "^([^=]+)=(.*)$")
    if k == key and v then
      return (v:gsub("%%(%x%x)", function(h) return string.char(tonumber(h, 16)) end):gsub("%+", " "))
    end
  end
  return nil
end

local function read_token()
  local raw = read_file(TOKEN_FILE)
  if not raw then return "" end
  return trim(string.match(raw, "^%s*(.-)%s*$") or "")
end

local method = os.getenv("REQUEST_METHOD") or "GET"
local route = qparam(os.getenv("QUERY_STRING") or "", "r") or ""
local body = nil
if method == "POST" then
  local len = tonumber(os.getenv("CONTENT_LENGTH")) or 0
  if len > 0 then
    local raw = io.stdin:read(len)
    if raw and raw ~= "" then
      local ok, parsed = pcall(json.parse, raw)
      if ok then body = parsed end
    end
  end
end

local provided = os.getenv("HTTP_X_PCR_ADMIN") or ""
if provided == "" or provided ~= read_token() or read_token() == "" then
  respond(401, { ok = false, error = "нужен ключ администратора панели" })
  return
end

if route == "/api/settings" and method == "GET" then
  respond(200, { ok = true, settings = eff_settings() })
elseif route == "/api/settings" and method == "POST" then
  if type(body) ~= "table" or type(body.settings) ~= "table" then
    respond(400, { ok = false, error = "ожидался объект settings" })
  else
    local errs = validate_settings(body.settings)
    local has_errs = false
    for _ in pairs(errs) do has_errs = true break end
    if has_errs then
      respond(400, { ok = false, errors = errs })
    else
      respond(200, { ok = true, applied = apply_settings(body.settings) })
    end
  end
elseif route == "/api/config-files" and method == "GET" then
  respond(200, { ok = true, files = cfg_payload_list() })
elseif string.sub(route, 1, 18) == "/api/config-files/" and method == "POST" then
  local fid = string.sub(route, 19)
  if type(body) ~= "table" or type(body.content) ~= "string" then
    respond(400, { ok = false, error = "ожидался текст content" })
  else
    local code, payload = cfg_save(fid, body.content, body.apply and true or false)
    respond(code, payload)
  end
elseif route == "/api/network" and method == "POST" then
  local code, payload = handle_action(body or {})
  respond(code, payload)
elseif route == "/api/update-check" and method == "GET" then
  local tag = ""
  local bi = read_file(BUILD_INFO) or ""
  tag = string.match(bi, "BUILD_TAG=([^\n]*)") or ""
  respond(200, { ok = true, update_available = false, current = tag, latest = tag,
                 note = "На OpenWrt обновление: pc-router-update --system" })
elseif route == "/api/update" and method == "POST" then
  respond(400, { ok = false, error = "На OpenWrt обновление выполняется командой pc-router-update --system (по SSH)" })
elseif route == "/api/system-command" and method == "GET" then
  respond(200, { ok = true, command = "",
                 notes = "На OpenWrt обновление системы: pc-router-update --system" })
elseif route == "/api/vpn-archive" and method == "POST" then
  respond(400, { ok = false,
                 error = "Загрузка VPN-архива доступна в Debian-профиле; здесь настройте WireGuard в LuCI или файлом pcrvpn в карточках конфигов" })
else
  respond(404, { ok = false, error = "неизвестный маршрут: " .. route })
end
