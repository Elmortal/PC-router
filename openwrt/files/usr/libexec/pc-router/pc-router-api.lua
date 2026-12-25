#!/usr/bin/env lua
-- PC-router (OpenWrt): API веб-панели.
-- Контракт, который ожидает страница панели pc-router.html (/api/settings, /api/config-files,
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

-- Zapret (nfqws), VPN-клиент провайдера, веб-обновление: те же пути, что в
-- (аргументы/бинарник zapret, конфиг WireGuard-клиента).
local ZAPRET_BIN = os.getenv("PCR_ZAPRET_BIN") or "/opt/zapret/nfqws"
local ZAPRET_ARGS_FILE = os.getenv("PCR_ZAPRET_ARGS_FILE") or "/etc/zapret/nfqws.args"
local ZAPRET_NFT = os.getenv("PCR_ZAPRET_NFT") or "/etc/zapret/pc-router-queue.nft"
local WG_CLIENT_CONF = os.getenv("PCR_WG_CLIENT_CONF") or "/etc/pc-router/wg-client.conf"
local VPN_DIR = os.getenv("PCR_VPN_DIR") or "/etc/pc-router/vpn"
local VPN_POINTER = VPN_DIR .. "/current"
local KILLSWITCH_NFT = os.getenv("PCR_KILLSWITCH_NFT") or "/etc/pc-router/pcrvpn-killswitch.nft"
local UPDATE_BIN = os.getenv("PCR_UPDATE_BIN") or "/usr/sbin/pc-router-update"
-- Очередь zapret: отдельная таблица inet (tcp 80/443/8080/8443,
-- udp 443/50000/50001 с клиентских интерфейсов в очередь 200).
local ZAPRET_QUEUE_NFT = [[
table inet pcrzapret {
    chain forward {
        type filter hook forward priority -200; policy accept;
        iifname { "br-lan", "tailscale0" } tcp dport { 80, 443, 8080, 8443 } queue to 200
        iifname { "br-lan", "tailscale0" } udp dport { 443, 50000, 50001 } queue to 200
    }
}
]]
-- Killswitch: клиентский трафик — только в туннель pcrvpn (или в свою LAN).
local KILLSWITCH_NFT_TEXT = [[
table inet pcrvpn {
    chain forward {
        type filter hook forward priority -100; policy drop;
        iifname { "br-lan", "tailscale0" } oifname "pcrvpn" accept
        iifname { "br-lan", "tailscale0" } oifname "br-lan" accept
        iifname { "br-lan", "tailscale0" } ct state established,related accept
    }
}
]]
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

local function write_text(path, content)
  local f = io.open(path, "w")
  if not f then return false end
  f:write(content)
  f:close()
  return true
end

local function file_exists(path)
  local f = io.open(path, "r")
  if f then f:close() return true end
  return false
end

local function chmod600(path) run("chmod 600 " .. sq(path)) end

local function b64_decode(s)
  if type(s) ~= "string" then return nil end
  local function val(c)
    local b = string.byte(c)
    if b >= 65 and b <= 90 then return b - 65 end
    if b >= 97 and b <= 122 then return b - 71 end
    if b >= 48 and b <= 57 then return b + 4 end
    if c == "+" then return 62 end
    if c == "/" then return 63 end
    return nil
  end
  local out, acc, nbits = {}, 0, 0
  for i = 1, #s do
    local c = string.sub(s, i, i)
    local v = val(c)
    if v ~= nil then
      acc = acc * 64 + v
      nbits = nbits + 6
      if nbits >= 8 then
        nbits = nbits - 8
        out[#out + 1] = string.char(math.floor(acc / (2 ^ nbits)) % 256)
        if nbits > 0 then acc = acc % (2 ^ nbits) else acc = 0 end
      end
    elseif c == "=" or string.match(c, "%s") then
      -- завершающий '=' и пробелы игнорируем
    else
      return nil
    end
  end
  return table.concat(out)
end

local function octal_num(s)
  s = (s or ""):gsub("%z.*$", ""):gsub("^%s+", ""):gsub("%s+$", "")
  if s == "" then return 0 end
  return tonumber(s, 8) or 0
end

local function tar_parse(data)
  local entries = {}
  local pos = 1
  while pos + 511 <= #data do
    local hdr = string.sub(data, pos, pos + 511)
    if string.match(hdr, "^%z+$") then break end
    local name = trim(string.gsub(string.sub(hdr, 1, 100), "%z.*$", ""))
    local prefix = trim(string.gsub(string.sub(hdr, 346, 500), "%z.*$", ""))
    if prefix ~= "" then name = prefix .. "/" .. name end
    if name == "" then break end
    local size = octal_num(string.sub(hdr, 125, 136))
    local mode = octal_num(string.sub(hdr, 101, 108))
    local tf = string.sub(hdr, 157, 157)
    local body = ""
    if size > 0 then body = string.sub(data, pos + 512, pos + 511 + size) end
    entries[#entries + 1] = { name = name, size = size, mode = mode, typeflag = tf, data = body }
    pos = pos + 512 + math.ceil(size / 512) * 512
  end
  return entries
end

local function gunzip_data(data)
  local tmp = "/tmp/pcr-vpn-archive.gz"
  local f = io.open(tmp, "wb")
  if not f then return nil end
  f:write(data)
  f:close()
  local ok, out = run("gzip -dc " .. sq(tmp))
  run("rm -f " .. sq(tmp))
  if not ok and (out == nil or out == "") then return nil end
  return out
end

local function basename_of(p)
  local b = string.match(tostring(p or ""):gsub("\\", "/"), "([^/]+)$")
  return b or ""
end

local function ext_of(n)
  return string.match(string.lower(n or ""), "%.([%w]+)$") or ""
end

local function sanitize_vpn_conf(text)
  -- Убрать Pre/PostUp/PostDown/Table из WireGuard-конфига (выполняемые строки запрещены)
  local drop = { preup = true, postup = true, predown = true, postdown = true, table = true }
  local kept = {}
  for line in string.gmatch(tostring(text or ""), "[^\n]*") do
    local key = string.match(line, "^%s*([%w]+)%s*=")
    if not (key and drop[string.lower(key)]) then
      kept[#kept + 1] = (line:gsub("%s+$", ""))
    end
  end
  local body = trim(table.concat(kept, "\n"))
  if body ~= "" then body = body .. "\n" end
  return body
end

local function wg_conf_complete(body)
  local need = { interface = false, peer = false, privatekey = false, publickey = false,
                 endpoint = false, allowedips = false, address = false }
  for line in string.gmatch(tostring(body or ""), "[^\n]*") do
    local s = trim(line)
    if s == "[Interface]" then need.interface = true
    elseif s == "[Peer]" then need.peer = true
    else
      local k = string.match(s, "^([%w]+)%s*=")
      if k and need[string.lower(k)] ~= nil then need[string.lower(k)] = true end
    end
  end
  local missing = {}
  for k, v in pairs(need) do if not v then missing[#missing + 1] = k end end
  table.sort(missing)
  return #missing == 0, missing
end

local function wg_parse(text)
  local iface, peer, cur = {}, nil, nil
  for line in string.gmatch(tostring(text or ""), "[^\n]*") do
    local s = trim(line)
    if s == "[Interface]" then cur = iface
    elseif s == "[Peer]" then
      if peer == nil then peer = {} end
      cur = peer
    else
      local k, v = string.match(s, "^([%w]+)%s*=%s*(.+)$")
      if k and cur then cur[string.lower(k)] = trim(v) end
    end
  end
  return iface, peer or {}
end

local function split_csv(s)
  local out = {}
  for part in string.gmatch(tostring(s or ""), "([^,]+)") do
    local v = trim(part)
    if v ~= "" then out[#out + 1] = v end
  end
  return out
end

local function apply_wg_client(clean)
  -- WireGuard-конфиг -> UCI-интерфейс pcrvpn + пир (как wg-клиент в LuCI)
  local I, P = wg_parse(clean)
  if not I.privatekey or not P.publickey then
    return { ok = false, output = "в конфиге нет PrivateKey/PublicKey" }
  end
  uci:delete("network", "pcrvpn")
  uci:delete("network", "wg_pcrvpn")
  local iface_opts = { proto = "wireguard", private_key = I.privatekey }
  local addrs = split_csv(I.address)
  if #addrs > 0 then iface_opts.addresses = addrs end
  if I.mtu and I.mtu ~= "" then iface_opts.mtu = I.mtu end
  if I.dns and I.dns ~= "" then iface_opts.dns = split_csv(I.dns) end
  uci:section("network", "pcrvpn", "interface", iface_opts)
  local peer_opts = { interface = "pcrvpn", public_key = P.publickey,
                      persistent_keepalive = P.persistentkeepalive or "25" }
  if peer_opts.persistent_keepalive == "" then peer_opts.persistent_keepalive = "25" end
  if P.endpoint and P.endpoint ~= "" then
    local host, port = string.match(P.endpoint, "^%[(.+)%]:(%d+)$")
    if not host then host, port = string.match(P.endpoint, "^(.+):(%d+)$") end
    if host then
      peer_opts.endpoint_host = host
      peer_opts.endpoint_port = port
    else
      peer_opts.endpoint_host = P.endpoint
    end
  end
  local allowed = split_csv(P.allowedips)
  if #allowed > 0 then peer_opts.allowed_ips = allowed end
  if P.presharedkey and P.presharedkey ~= "" then peer_opts.preshared_key = P.presharedkey end
  uci:section("network", "wg_pcrvpn", "wireguard_pcrvpn", peer_opts)
  uci:commit("network")
  return { ok = true, output = "WireGuard-клиент pcrvpn настроен (UCI network.pcrvpn)" }
end

local function vpn_pointer_write(kind, path, args)
  run("mkdir -p " .. sq(VPN_DIR))
  return write_text(VPN_POINTER, kind .. "\n" .. (path or "") .. "\n" .. (args or "") .. "\n")
end

local function vpn_pointer_read()
  local c = read_file(VPN_POINTER)
  if not c then return nil end
  local lines = {}
  for l in string.gmatch(c, "[^\n]*") do lines[#lines + 1] = trim(l) end
  if lines[1] and lines[1] ~= "" then
    return { kind = lines[1], path = lines[2] or "", args = lines[3] or "" }
  end
  return nil
end

local ARCHIVE_MAX = 32 * 1024 * 1024
local ARCHIVE_MAX_MEMBER = 64 * 1024 * 1024
local ARCHIVE_MAX_MEMBERS = 200

local function entry_names(list)
  local out = {}
  for _, e in ipairs(list) do out[#out + 1] = e.name end
  return out
end

local function install_vpn_archive(data)
  -- Установка VPN из .tar.gz провайдера:
  -- WG-конфиг -> туннель pcrvpn; OVPN -> сервис openvpn; иначе лучший бинарник.
  if #data > ARCHIVE_MAX then return false, { error = "архив больше 32 МБ" } end
  local tar = data
  if string.byte(data, 1) == 31 and string.byte(data, 2) == 139 then
    tar = gunzip_data(data)
    if not tar then return false, { error = "не удалось распаковать gzip" } end
  end
  local entries = tar_parse(tar)
  if #entries == 0 then return false, { error = "не tar-архив (.tar.gz) или архив пуст" } end
  if #entries > ARCHIVE_MAX_MEMBERS then return false, { error = "в архиве больше 200 файлов" } end
  local wg, ovpn, bins, scripts, units = {}, {}, {}, {}, {}
  local certs, texts = {}, {}
  local function is_exec(mode)
    return (mode % 2 == 1) or (math.floor(mode / 8) % 2 == 1) or (math.floor(mode / 64) % 2 == 1)
  end
  for _, e in ipairs(entries) do
    local n = e.name
    if string.sub(n, 1, 1) == "/" or string.find(n, "..", 1, true) then
      return false, { error = "небезопасный путь в архиве: " .. n }
    end
    if e.typeflag == "1" or e.typeflag == "2" then
      return false, { error = "ссылки в архиве запрещены: " .. n }
    end
    if e.typeflag == "0" or e.typeflag == "" or e.typeflag == "\0" then
      if e.size > ARCHIVE_MAX_MEMBER then
        return false, { error = "файл в архиве больше 64 МБ: " .. n }
      end
      local ext = ext_of(n)
      local base = basename_of(n)
      if ext == "conf" and e.size <= 256 * 1024 and (wg_conf_complete(e.data)) then
        wg[#wg + 1] = e
      elseif ext == "ovpn" and e.size <= 1024 * 1024 then
        ovpn[#ovpn + 1] = e
      elseif ext == "crt" or ext == "key" or ext == "pem" or ext == "ca"
          or ext == "cert" or ext == "p12" then
        if e.size <= 256 * 1024 then certs[base] = e end
      elseif ext == "sh" then
        scripts[#scripts + 1] = n
      elseif ext == "service" then
        units[#units + 1] = n
      elseif ext == "args" or ext == "txt" then
        if e.size <= 64 * 1024 then texts[base] = e.data end
      elseif is_exec(e.mode) then
        bins[#bins + 1] = e
      end
    end
  end
  if #wg == 0 and #ovpn == 0 and #bins == 0 then
    local seen = {}
    if #wg > 0 then seen[#seen + 1] = "WG: " .. table.concat(entry_names(wg), ",") end
    if #ovpn > 0 then seen[#seen + 1] = "OVPN: " .. table.concat(entry_names(ovpn), ",") end
    if #bins > 0 then seen[#seen + 1] = "бинарники: " .. table.concat(entry_names(bins), ",") end
    if #scripts > 0 then seen[#seen + 1] = "скрипты: " .. table.concat(scripts, ",") end
    if #units > 0 then seen[#seen + 1] = "юниты: " .. table.concat(units, ",") end
    local suffix = #seen > 0 and (" Найдено: " .. table.concat(seen, "; ")) or " (пусто)"
    return false, { error = "в архиве нет ни WireGuard-конфига, ни OpenVPN-конфига, ни исполняемого бинарника." .. suffix }
  end
  local report = { found = { wireguard = entry_names(wg), openvpn = entry_names(ovpn),
                             binaries = entry_names(bins), scripts = scripts, units = units },
                   installed = {} }
  if #wg > 0 then
    table.sort(wg, function(a, b) return a.name < b.name end)
    local e = wg[1]
    run("mkdir -p /etc/pc-router")
    local clean = sanitize_vpn_conf(e.data)
    write_text(WG_CLIENT_CONF, clean)
    chmod600(WG_CLIENT_CONF)
    local res = apply_wg_client(clean)
    vpn_pointer_write("wireguard", WG_CLIENT_CONF, "")
    local ok, out = run("/etc/init.d/pc-router-vpn enable; /etc/init.d/pc-router-vpn restart; ifup pcrvpn")
    report.installed[#report.installed + 1] = {
      type = "wireguard", file = e.name, ok = (res.ok and ok) or false,
      output = tail((res.output or "") .. " " .. (out or ""), 300) }
  end
  if #ovpn > 0 then
    table.sort(ovpn, function(a, b) return a.name < b.name end)
    local e = ovpn[1]
    run("mkdir -p " .. sq(VPN_DIR))
    local path = VPN_DIR .. "/" .. basename_of(e.name)
    write_text(path, e.data)
    for cname, ce in pairs(certs) do write_text(VPN_DIR .. "/" .. cname, ce.data) end
    vpn_pointer_write("openvpn", path, "")
    local ok, out = run("/etc/init.d/pc-router-vpn enable; /etc/init.d/pc-router-vpn restart")
    report.installed[#report.installed + 1] = {
      type = "openvpn", file = e.name, ok = ok, output = tail(out, 400) }
  elseif #bins > 0 then
    local function score(n)
      n = string.lower(n)
      if string.find(n, "client") then return 0 end
      if string.find(n, "vpn") then return 1 end
      return 2
    end
    table.sort(bins, function(a, b)
      local sa, sb = score(a.name), score(b.name)
      if sa ~= sb then return sa < sb end
      return a.size > b.size
    end)
    local e = bins[1]
    run("mkdir -p " .. sq(VPN_DIR))
    local base = basename_of(e.name)
    local path = VPN_DIR .. "/" .. base
    write_text(path, e.data)
    run("chmod 755 " .. sq(path))
    local args_text = texts[base .. ".args"] or texts["args.txt"]
    if not args_text then
      for k in pairs(texts) do
        if ext_of(k) == "args" then args_text = texts[k] break end
      end
    end
    local argspath = ""
    if args_text and trim(args_text) ~= "" then
      argspath = VPN_DIR .. "/" .. base .. ".args"
      write_text(argspath, args_text)
    end
    vpn_pointer_write("binary", path, argspath)
    local ok, out = run("/etc/init.d/pc-router-vpn enable; /etc/init.d/pc-router-vpn restart")
    report.installed[#report.installed + 1] = {
      type = "binary", file = e.name, ok = ok, output = tail(out, 300) }
  end
  if #scripts > 0 then
    report.note_scripts = "В архиве есть скрипты (" .. table.concat(scripts, ",")
      .. ") — автоматически они НЕ запускаются (безопасность). Если провайдер требует именно их, выполните установку вручную по SSH."
  end
  if #units > 0 then
    report.note_units = "В архиве есть systemd-юниты (" .. table.concat(units, ",")
      .. ") — автоматически не ставятся; панель сгенерировала свой сервис под фактический бинарник/конфиг."
  end
  return true, { report = report }
end

local function build_tag()
  local bi = read_file(BUILD_INFO) or ""
  return trim(string.match(bi, "BUILD_TAG=([^\n]*)") or "")
end

local function update_check_data()
  local cur = build_tag()
  local _, out = run(UPDATE_BIN .. " --check")
  local latest = string.match(out or "", "Последний релиз:%s*(%S+)") or ""
  local avail = latest ~= "" and cur ~= "" and latest ~= cur
  return cur, latest, avail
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
  -- Zapret и VPN-клиент (init-скрипты + UCI pcrvpn)
  st.zapret_installed = file_exists(ZAPRET_BIN)
  st.zapret_args = read_file(ZAPRET_ARGS_FILE) or ""
  st.zapret_queue = file_exists(ZAPRET_NFT)
  local ptr = vpn_pointer_read()
  local vpn_up = trim(read_file("/sys/class/net/pcrvpn/operstate") or "") == "up"
  if not vpn_up and ptr and ptr.kind == "openvpn" then
    vpn_up = run("pidof openvpn >/dev/null 2>&1")
  elseif not vpn_up and ptr and ptr.kind == "binary" and ptr.path ~= "" then
    vpn_up = run("pidof " .. sq(basename_of(ptr.path)) .. " >/dev/null 2>&1")
  end
  st.vpn_client = { enabled = file_exists(WG_CLIENT_CONF) or ptr ~= nil
                      or uget("network", "pcrvpn", "proto") ~= nil,
                    up = vpn_up, iface = "pcrvpn" }
  st.vpn_killswitch = file_exists(KILLSWITCH_NFT)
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
  if st.zapret_args ~= nil and st.zapret_args ~= "" then
    if type(st.zapret_args) ~= "string" or string.find(st.zapret_args, "\0", 1, true)
       or #st.zapret_args > 8192 then
      bad("zapret_args", "стратегия: текст до 8192 символов без NUL")
    end
  end
  if st.zapret_queue == true and not file_exists(ZAPRET_BIN) then
    bad("zapret_queue", "zapret не собран в образе (nfqws отсутствует)")
  end
  if st.vpn_conf ~= nil and trim(tostring(st.vpn_conf)) ~= "" then
    local complete, missing = wg_conf_complete(tostring(st.vpn_conf))
    if not complete then
      bad("vpn_conf", "не WireGuard-конфиг: не хватает строк " .. table.concat(missing, ", "))
    end
  end
  if st.killswitch == true then
    local installed = file_exists(WG_CLIENT_CONF) or vpn_pointer_read() ~= nil
      or uget("network", "pcrvpn", "proto") ~= nil
      or (st.vpn_conf ~= nil and trim(tostring(st.vpn_conf)) ~= "")
    if not installed then
      bad("killswitch", "VPN-клиент не установлен (нет конфига pcrvpn)")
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
  -- Zapret: аргументы nfqws + очередь 200 (таблица pcrzapret, init pc-router-zapret)
  local zapret_args_changed = false
  if st.zapret_args ~= nil and st.zapret_args ~= "" then
    run("mkdir -p /etc/zapret")
    write_text(ZAPRET_ARGS_FILE, trim(st.zapret_args) .. "\n")
    zapret_args_changed = true
  end
  if st.zapret_queue ~= nil then
    if st.zapret_queue then
      run("mkdir -p /etc/zapret")
      write_text(ZAPRET_NFT, ZAPRET_QUEUE_NFT)
      local ok, out = run("/etc/init.d/pc-router-zapret enable; /etc/init.d/pc-router-zapret restart")
      applied.zapret = { ok = ok, output = tail(out, 400) }
    else
      run("/etc/init.d/pc-router-zapret stop 2>/dev/null; /etc/init.d/pc-router-zapret disable 2>/dev/null; rm -f "
          .. sq(ZAPRET_NFT) .. "; nft delete table inet pcrzapret 2>/dev/null")
      applied.zapret = { ok = true, output = "очередь zapret выключена" }
    end
  elseif zapret_args_changed then
    local ok, out = run("/etc/init.d/pc-router-zapret restart")
    applied.zapret = { ok = ok, output = tail(out, 400) }
  end
  -- VPN-клиент: WireGuard-конфиг -> UCI pcrvpn; killswitch — таблица pcrvpn
  local vpn_conf_applied = false
  if st.vpn_conf ~= nil and trim(tostring(st.vpn_conf)) ~= "" then
    local clean = sanitize_vpn_conf(st.vpn_conf)
    run("mkdir -p /etc/pc-router")
    write_text(WG_CLIENT_CONF, clean)
    chmod600(WG_CLIENT_CONF)
    local res = apply_wg_client(clean)
    vpn_pointer_write("wireguard", WG_CLIENT_CONF, "")
    applied.vpn = res
    vpn_conf_applied = res.ok
  end
  if st.killswitch ~= nil then
    if st.killswitch then
      run("mkdir -p /etc/pc-router")
      write_text(KILLSWITCH_NFT, KILLSWITCH_NFT_TEXT)
      local ok, out = run("/etc/init.d/pc-router-vpn enable 2>/dev/null; nft -f " .. sq(KILLSWITCH_NFT))
      applied.killswitch = { ok = ok, output = tail(out, 400) }
    else
      run("rm -f " .. sq(KILLSWITCH_NFT) .. "; nft delete table inet pcrvpn 2>/dev/null")
      applied.killswitch = { ok = true, output = "killswitch выключен" }
    end
  end
  if st.vpn_enabled ~= nil then
    if st.vpn_enabled then
      local ptr = vpn_pointer_read()
      if ptr and ptr.kind ~= "wireguard" and ptr.kind ~= "" then
        local ok, out = run("/etc/init.d/pc-router-vpn enable; /etc/init.d/pc-router-vpn restart")
        applied.vpn_service = { ok = ok, output = tail(out, 400) }
      else
        local ok, out = run("ifup pcrvpn")
        applied.vpn_service = { ok = ok, output = tail(out, 400) }
      end
    else
      run("ifdown pcrvpn 2>/dev/null; /etc/init.d/pc-router-vpn stop 2>/dev/null")
      applied.vpn_service = { ok = true, output = "VPN-клиент остановлен" }
    end
  elseif vpn_conf_applied then
    local ok, out = run("ifdown pcrvpn 2>/dev/null; ifup pcrvpn")
    applied.vpn_service = { ok = ok, output = tail(out, 400) }
  end
  -- Tailscale (вкл/выкл) — best effort через init-скрипт профиля
  if st.tailscale_enabled ~= nil then
    local cur = eff_settings().tailscale_enabled
    if (st.tailscale_enabled and not cur) or (not st.tailscale_enabled and cur) then
      -- Выбор сохраняем в pc-router.env: eff_settings() и uci-defaults читают
      -- ENABLE_TAILSCALE оттуда; без этого после обновления прошивки
      -- включённость Tailscale сбрасывалась к значению сборки.
      local tsval = st.tailscale_enabled and "1" or "0"
      run("if grep -q '^ENABLE_TAILSCALE=' " .. sq(ENV_FILE)
        .. "; then sed -i \"s/^ENABLE_TAILSCALE=.*/ENABLE_TAILSCALE='" .. tsval .. "'/\" " .. sq(ENV_FILE)
        .. "; else printf \"ENABLE_TAILSCALE='%s'\\n\" '" .. tsval .. "' >> " .. sq(ENV_FILE) .. "; fi")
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
    hint = "Интерфейсы LAN/WAN, маршруты и VPN-клиент pcrvpn. Перезагрузка сети может временно оборвать связь с панелью.",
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
    vpn_restart = "/etc/init.d/network reload",  -- перезапуск netifd: подхватит UCI-интерфейс VPN-клиента pcrvpn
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
  local cur, latest, avail = update_check_data()
  respond(200, { ok = true, current = cur, latest = latest ~= "" and latest or cur,
                 update_available = avail })
elseif route == "/api/update" and method == "POST" then
  local cur, latest = update_check_data()
  local ok, out = run(UPDATE_BIN .. " --system --yes")
  if ok then
    respond(200, { ok = true, from = cur, to = latest, output = tail(out, 600) })
  else
    respond(200, { ok = false, step = "system", from = cur, to = latest,
                   error = "pc-router-update --system не выполнился (см. output)",
                   output = tail(out, 600) })
  end
elseif route == "/api/system-command" and method == "GET" then
  respond(200, { ok = true, command = "pc-router-update --system",
                 notes = { "Обновление с GitHub: скачает образ релиза, проверит sha256, сделает бэкап Home Assistant и выполнит sysupgrade; устройство перезагрузится.",
                           "Конфиги, пароли WiFi/root и данные хранилища (Home Assistant) сохраняются.",
                           "Команда выполняется по SSH (root); страница панели: http://192.168.5.1/pc-router.html" } })
elseif route == "/api/vpn-archive" and method == "POST" then
  local b64 = type(body) == "table" and body.archive_b64 or nil
  local data = b64 and b64_decode(b64) or nil
  if not data then
    respond(400, { ok = false, error = "невалидные данные архива (base64)" })
  else
    local ok, payload = install_vpn_archive(data)
    if ok then
      respond(200, { ok = true, report = payload.report })
    else
      respond(400, { ok = false, error = payload.error })
    end
  end
else
  respond(404, { ok = false, error = "неизвестный маршрут: " .. route })
end
