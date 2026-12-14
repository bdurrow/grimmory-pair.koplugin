--[[
Headless tests for grimmory-pair.koplugin/main.lua: KOReader's modules are replaced by small stand-ins,
so this needs only a Lua interpreter (LuaJIT or Lua 5.1 to 5.4), no KOReader and no network.

    lua test_plugin.lua            (from this folder)
    ./luajit <path>/test_plugin.lua  (the KOReader emulator's own interpreter)

It checks the plugin's logic: what it writes to the progress-sync, OPDS and Library Sync settings, the
Wi-Fi setting for auto sync, and the polling flow (deadlines, lost replies, confirmation, QR code).
It cannot check that KOReader's real modules behave like the stand-ins; that is the emulator's job.
Run it again after a KOReader or Library Sync update, then pair once in the emulator.
]]

local here = (arg and arg[0] or ""):match("^(.*)/[^/]*$") or "."
local PLUGIN_DIR = here .. "/grimmory-pair.koplugin"

-- ───────────────────────────── stand-ins for KOReader ─────────────────────────────

local world  -- everything a test may set up or look at; rebuilt by reset()

local function class()
    local c = {}
    c.__index = c
    function c:extend(o)
        o = o or {}
        o.__index = o
        return setmetatable(o, { __index = self })
    end
    function c:new(o)
        o = setmetatable(o or {}, { __index = self })
        if o.init then o:init() end
        return o
    end
    return c
end

local function widget(kind)
    local c = class()
    c.kind = kind
    return c
end

-- "JSON": tables are passed by reference under a token, so no parser is needed here.
local json_seq, json_store = 0, {}
local rapidjson = {
    encode = function(value)
        json_seq = json_seq + 1
        local token = "json:" .. json_seq
        json_store[token] = value
        return token
    end,
    decode = function(text)
        if json_store[text] == nil then return nil, "not JSON" end
        return json_store[text]
    end,
}

local function deepcopy(value)
    if type(value) ~= "table" then return value end
    local copy = {}
    for k, v in pairs(value) do copy[k] = deepcopy(v) end
    return copy
end

local LuaSettings = {}
LuaSettings.__index = LuaSettings
function LuaSettings:open(path)
    world.files[path] = world.files[path] or {}
    return setmetatable({ path = path, data = world.files[path], flushes = 0 }, LuaSettings)
end
function LuaSettings:readSetting(key, default)
    if self.data[key] == nil and default ~= nil then self.data[key] = default end
    return self.data[key]
end
function LuaSettings:saveSetting(key, value) self.data[key] = value end
function LuaSettings:flush() self.flushes = self.flushes + 1 end
function LuaSettings:close() end

local UIManager = {}
function UIManager:show(w, refresh) table.insert(world.shown, w) world.last_refresh = refresh end
function UIManager:close(w)
    table.insert(world.closed, w)
    if w and w.dismiss_callback then w.dismiss_callback() end
    if w and w.onCloseWidget then w:onCloseWidget() end
end
function UIManager:setDirty(widget, refresh) world.dirty = refresh end
function UIManager:scheduleIn(seconds, task) table.insert(world.scheduled, { seconds = seconds, task = task }) end
function UIManager:unschedule(task)
    world.unscheduled = world.unscheduled + 1
    for i = #world.scheduled, 1, -1 do
        if world.scheduled[i].task == task then table.remove(world.scheduled, i) end
    end
end
function UIManager:askForRestart(text) world.restart_text = text end

local NetworkMgr = {}
function NetworkMgr:isConnected() return world.connected end
function NetworkMgr:willRerunWhenConnected() return false end

local Device = { model = "KindleVoyage", input = { group = { Any = "any key" } } }
Device.screen = {
    getWidth = function() return world.screen[1] end,
    getHeight = function() return world.screen[2] end,
}
function Device:hasSeamlessWifiToggle() return world.seamless_wifi end
function Device:hasKeys() return true end
function Device:isTouchDevice() return true end

-- Widgets that take their fields from new{} and give each instance its own event tables, as KOReader's do.
local InputContainer = class()
function InputContainer:new(o)
    o = setmetatable(o or {}, { __index = self })
    o.key_events, o.ges_events = {}, {}
    if o.init then o:init() end
    return o
end

local http = {}
function http.request(req)
    local body = rapidjson.decode(req.source())
    table.insert(world.requests, { url = req.url, body = body, headers = req.headers,
                                   timeouts = { world.timeout_block, world.timeout_total } })
    local code, reply = world.respond(req.url, body)
    if code == nil then return nil, reply or "timeout" end
    if reply ~= nil then req.sink(type(reply) == "table" and rapidjson.encode(reply) or reply) end
    return 1, code, {}, "HTTP/1.1 " .. code
end

local socketutil = {}
function socketutil:set_timeout(block, total) world.timeout_block, world.timeout_total = block, total end
function socketutil:reset_timeout() world.timeout_block, world.timeout_total = "default", "default" end

local preload = {
    ["gettext"] = function(text) return text end,
    ["ffi/util"] = { template = function(text, ...)
        local args = { ... }
        return (text:gsub("%%(%d)", function(i) return tostring(args[tonumber(i)]) end))
    end },
    ["datastorage"] = { getSettingsDir = function() return "/settings" end },
    ["device"] = Device,
    ["luasettings"] = LuaSettings,
    ["ui/network/manager"] = NetworkMgr,
    ["ui/uimanager"] = UIManager,
    ["ui/widget/buttondialog"] = widget("ButtonDialog"),
    ["ui/widget/infomessage"] = widget("InfoMessage"),
    ["ui/widget/inputdialog"] = (function()
        local c = widget("InputDialog")
        function c:getInputText() return world.typed end
        function c:onShowKeyboard() end
        return c
    end)(),
    ["ui/widget/qrwidget"] = widget("QRWidget"),
    ["ui/widget/container/inputcontainer"] = InputContainer,
    ["ui/widget/container/framecontainer"] = widget("FrameContainer"),
    ["ui/widget/container/centercontainer"] = widget("CenterContainer"),
    ["ui/geometry"] = widget("Geom"),
    ["ui/gesturerange"] = widget("GestureRange"),
    ["ffi/blitbuffer"] = { COLOR_WHITE = "white" },
    ["ui/widget/container/widgetcontainer"] = class(),
    ["socket.http"] = http,
    ["socket"] = { skip = function(n, ...) return select(n + 1, ...) end },
    ["socketutil"] = socketutil,
    ["ltn12"] = {
        source = { string = function(text) return function() return text end end },
        sink = { table = function(t) return function(chunk) if chunk then table.insert(t, chunk) end return 1 end end },
    },
    ["rapidjson"] = rapidjson,
    ["logger"] = { warn = function() end, dbg = function() end, info = function() end },
    ["util"] = { tableDeepCopy = deepcopy },
    ["pluginloader"] = {},
}
for name, module in pairs(preload) do
    package.loaded[name] = module  -- loaded, not preload: some interpreters ship a real "socket"
end

local reader_settings = {}
function reader_settings:readSetting(key) return world.reader[key] end
function reader_settings:saveSetting(key, value) world.reader[key] = value end
function reader_settings:flush() world.reader_flushes = world.reader_flushes + 1 end
G_reader_settings = reader_settings  -- KOReader's global

local function reset()
    world = {
        files = {}, reader = {}, reader_flushes = 0, connected = true, seamless_wifi = true,
        screen = { 1072, 1448 },  -- a Kindle Voyage
        shown = {}, closed = {}, scheduled = {}, unscheduled = 0, requests = {},
        respond = function() return nil, "connection refused" end,
    }
    preload["pluginloader"].enabled_plugins = {}
    preload["pluginloader"].loaded_plugins = {}
end

reset()
local GrimmoryPair = assert(loadfile(PLUGIN_DIR .. "/main.lua"))()

-- ───────────────────────────── a very small test runner ─────────────────────────────

local passed, failed = 0, {}
local function test(name, fn)
    reset()
    local ok, err = xpcall(fn, function(e) return debug.traceback(tostring(e), 2) end)
    if ok then passed = passed + 1 else table.insert(failed, name .. "\n" .. err) end
end
local function eq(actual, expected, what)
    if actual ~= expected then
        error((what or "value") .. ": expected " .. tostring(expected) .. ", got " .. tostring(actual), 2)
    end
end
local function has(text, part, what)
    if not tostring(text):find(part, 1, true) then
        error((what or "text") .. ": expected to find '" .. part .. "' in '" .. tostring(text) .. "'", 2)
    end
end
local function last(list) return list[#list] end

local function newPlugin()
    return GrimmoryPair:new{ path = PLUGIN_DIR, ui = { menu = { registerToMainMenu = function() end } } }
end

local START = {
    device_code = "device-code-1", user_code = "MHSG-PHZF", interval = 5, expires_in = 600,
    verification_uri = "http://pair.test/pair", verification_uri_complete = "http://pair.test/pair?code=MHSG-PHZF",
}
local function librarySync(version)
    local saved = 0
    return {
        version = version or "0.7.7", server_type = "", server_url = "", username = "", password = "",
        api_username = "", api_password = "", selected_feed = "", selected_feed_label = "",
        mirror_selected_sync_source = false, sync_author_images = false, local_path = "/default",
        fetchSyncSources = function() end,
        saveSettings = function(self) saved = saved + 1 self.saved = saved end,
    }
end
local BUNDLE = {
    version = 1, reader = { username = "kidtest", name = "Kid" },
    kosync = { custom_server = "http://nas/api/koreader", username = "kidtest-kosync", userkey = "abc123", auto_sync = true },
    opds = { title = "Grimmory", url = "http://nas/api/v1/opds", username = "kid-opds", password = "pw" },
    library_sync = { server_type = "grimmory", server_url = "http://nas", username = "kid-opds", password = "pw",
                     api_username = "", api_password = "", sync_author_images = false,
                     selected_feed = "/api/v1/opds/catalog?magicShelfId=3", selected_feed_label = "[Magic] kidtest",
                     mirror_selected_sync_source = true },
}

-- ───────────────────────────── requests ─────────────────────────────

test("requests use short timeouts and put the defaults back", function()
    world.respond = function() return 200, { ok = true } end
    local code, data = GrimmoryPair.postJson("http://pair.test/pair/device", { device_name = "Kindle" })
    eq(code, 200) eq(data.ok, true)
    eq(world.requests[1].timeouts[1], 5, "block timeout") eq(world.requests[1].timeouts[2], 10, "total timeout")
    eq(world.timeout_block, "default", "timeout after the request")
    eq(world.requests[1].body.device_name, "Kindle")
end)

test("a network error and a non-JSON answer are told apart from a JSON one", function()
    local code, data, err = GrimmoryPair.postJson("http://pair.test/x", {})
    eq(code, nil) eq(data, nil) eq(err, "connection refused")
    world.respond = function() return 404, "<html>some other service</html>" end
    code, data = GrimmoryPair.postJson("http://pair.test/x", {})
    eq(code, 404) eq(data, nil)
end)

-- ───────────────────────────── progress sync ─────────────────────────────

test("progress sync: written to kosync.lua, other settings kept", function()
    world.files["/settings/kosync.lua"] = { settings = { sync_forward = 2, username = "old" } }
    eq(GrimmoryPair.applyKosync(BUNDLE.kosync), true)
    local s = world.files["/settings/kosync.lua"].settings
    eq(s.custom_server, "http://nas/api/koreader") eq(s.username, "kidtest-kosync") eq(s.userkey, "abc123")
    eq(s.auto_sync, true) eq(s.sync_forward, 2, "untouched setting")
end)

test("progress sync: goes through kosync's own cached settings when the plugin is loaded", function()
    local live = { auto_sync = false, checksum_method = 0 }
    local store = LuaSettings:open("/settings/kosync.lua")
    store.data.settings = live
    preload["pluginloader"].enabled_plugins = { { name = "kosync", settings_obj = store, default_settings = {} } }
    GrimmoryPair.applyKosync(BUNDLE.kosync)
    eq(live.userkey, "abc123", "the table kosync itself holds") eq(live.auto_sync, true) eq(store.flushes, 1)
end)

test("progress sync: starts from kosync's defaults when nothing is stored yet", function()
    preload["pluginloader"].enabled_plugins = { { name = "kosync", default_settings = { sync_backward = 3 } } }
    GrimmoryPair.applyKosync(BUNDLE.kosync)
    local s = world.files["/settings/kosync.lua"].settings
    eq(s.sync_backward, 3) eq(s.username, "kidtest-kosync")
end)

test("auto sync: sets the Wi-Fi action on devices that switch Wi-Fi by themselves", function()
    world.reader.wifi_enable_action = "prompt"
    eq(GrimmoryPair.allowWifiForAutoSync(), true)
    eq(world.reader.wifi_enable_action, "turn_on") eq(world.reader_flushes, 1)
    eq(GrimmoryPair.allowWifiForAutoSync(), false, "already set")
end)

test("auto sync: leaves the Wi-Fi action alone where it plays no part (the emulator)", function()
    world.seamless_wifi = false
    eq(GrimmoryPair.allowWifiForAutoSync(), false)
    eq(world.reader.wifi_enable_action, nil)
end)

-- ───────────────────────────── OPDS ─────────────────────────────

test("OPDS: added first, KOReader's default catalogs kept", function()
    preload["pluginloader"].enabled_plugins = { { name = "opds", default_servers = { { title = "Gutenberg", url = "https://g" } } } }
    GrimmoryPair.applyOpds(BUNDLE.opds)
    local servers = world.files["/settings/opds.lua"].servers
    eq(#servers, 2) eq(servers[1].title, "Grimmory") eq(servers[1].password, "pw") eq(servers[2].title, "Gutenberg")
end)

test("OPDS: pairing again replaces the entry instead of adding a second one", function()
    world.files["/settings/opds.lua"] = { servers = {
        { title = "Gutenberg", url = "https://g" },
        { title = "Old name", url = "http://nas/api/v1/opds/", username = "old", password = "old" },
    } }
    GrimmoryPair.applyOpds(BUNDLE.opds)
    local servers = world.files["/settings/opds.lua"].servers
    eq(#servers, 2) eq(servers[2].username, "kid-opds") eq(servers[2].title, "Grimmory")
end)

test("OPDS: uses the OPDS plugin's open settings when it has them", function()
    local store = LuaSettings:open("/settings/opds.lua")
    local live = { { title = "Gutenberg", url = "https://g" } }
    GrimmoryPair.applyOpds(BUNDLE.opds, { settings = store, servers = live })
    eq(#live, 2) eq(live[1].title, "Grimmory") eq(store.flushes, 1)
end)

-- ───────────────────────────── Library Sync ─────────────────────────────

test("Library Sync: found by what it can do, whatever its folder is called", function()
    local instance = librarySync()
    preload["pluginloader"].loaded_plugins = { somethingelse = { saveSettings = function() end }, grimmorysync = instance }
    eq(GrimmoryPair.findLibrarySync({}), instance)
    preload["pluginloader"].loaded_plugins = {}
    eq(GrimmoryPair.findLibrarySync({ other = {}, anyname = instance }), instance)
    eq(GrimmoryPair.findLibrarySync({}), nil)
end)

test("Library Sync: fields set, download folder is the home folder, saved by the plugin itself", function()
    local instance = librarySync()
    local ok, note = GrimmoryPair.applyLibrarySync(BUNDLE.library_sync, instance, "/mnt/us/books")
    eq(ok, true) eq(note, nil, "no note for the tested version")
    eq(instance.server_type, "grimmory") eq(instance.username, "kid-opds")
    eq(instance.selected_feed, "/api/v1/opds/catalog?magicShelfId=3") eq(instance.mirror_selected_sync_source, true)
    eq(instance.local_path, "/mnt/us/books") eq(instance.saved, 1)
end)

test("Library Sync: not installed is reported, not an error", function()
    local ok, message = GrimmoryPair.applyLibrarySync(BUNDLE.library_sync, nil, "/home")
    eq(ok, false) has(message, "isn't installed")
end)

test("Library Sync: a release without one of the known fields is left untouched", function()
    local instance = librarySync("0.9.0")
    instance.selected_feed = nil  -- as if a release had renamed it
    local ok, message = GrimmoryPair.applyLibrarySync(BUNDLE.library_sync, instance, "/home")
    eq(ok, false) has(message, "selected_feed") has(message, "0.9.0") has(message, "0.7.7")
    eq(instance.username, "", "nothing written") eq(instance.saved, nil, "not saved") eq(instance.local_path, "/default")
end)

test("Library Sync: another minor release works but is pointed out; a patch release is not", function()
    local ok, note = GrimmoryPair.applyLibrarySync(BUNDLE.library_sync, librarySync("0.8.1"), "")
    eq(ok, true) has(note, "0.8.1") has(note, "0.7.7")
    ok, note = GrimmoryPair.applyLibrarySync(BUNDLE.library_sync, librarySync("0.7.12"), "")
    eq(ok, true) eq(note, nil)
end)

test("Library Sync: a failed save is reported", function()
    local instance = librarySync()
    instance.saveSettings = function() return false end
    local ok, message = GrimmoryPair.applyLibrarySync(BUNDLE.library_sync, instance, "")
    eq(ok, false) has(message, "couldn't be saved")
end)

-- ───────────────────────────── the pairing flow ─────────────────────────────

local function started(plugin)
    world.respond = function(url) if url:find("/pair/device", 1, true) then return 200, START end end
    world.reader.grimmory_pair_server = "http://pair.test/"
    plugin:startPairing()
    return plugin
end

test("first use: asks for the service's address before anything is sent, then carries on", function()
    local plugin = newPlugin()
    world.respond = function(url) if url:find("/pair/device", 1, true) then return 200, START end end
    plugin:startPairing()
    local dialog = last(world.shown)
    eq(dialog.kind, "InputDialog") eq(dialog.input, "http://") eq(#world.requests, 0, "nothing sent yet")
    local save = dialog.buttons[1][2].callback
    world.typed = "192.168.1.10:30383"  -- no scheme
    save()
    eq(world.reader.grimmory_pair_server, nil, "not stored") has(last(world.shown).text, "must start with http")
    eq(#world.requests, 0)
    world.typed = " http://pair.test/ "
    save()
    eq(world.reader.grimmory_pair_server, "http://pair.test", "stored without spaces or trailing slash")
    eq(world.requests[1].url, "http://pair.test/pair/device") eq(last(world.shown).kind, "ButtonDialog")
end)

test("the address survives in KOReader's settings; config.lua is only a fallback", function()
    local plugin = newPlugin()
    eq(plugin:serverUrl(), "", "the shipped config.lua has no address")
    plugin.config.server = "http://from-config.test:1/"
    eq(plugin:serverUrl(), "http://from-config.test:1")
    world.reader.grimmory_pair_server = "http://typed.test"
    eq(plugin:serverUrl(), "http://typed.test")
end)

test("start: shows the code, offers the QR code, polls at the service's interval", function()
    local plugin = started(newPlugin())
    eq(world.requests[1].url, "http://pair.test/pair/device") eq(world.requests[1].body.device_name, "KindleVoyage")
    local dialog = last(world.shown)
    eq(dialog.kind, "ButtonDialog") has(dialog.title, "MHSG-PHZF") has(dialog.title, "http://pair.test/pair")
    eq(dialog.dismissable, false)
    eq(#dialog.buttons, 2) eq(dialog.buttons[1][1].text, "Show QR code") eq(dialog.buttons[2][1].text, "Cancel")
    eq(#world.scheduled, 1) eq(world.scheduled[1].seconds, 5)
end)

test("start: an answer from something that isn't the pairing service is reported", function()
    local plugin = newPlugin()
    world.respond = function() return 404, "<html>another app on that port</html>" end
    world.reader.grimmory_pair_server = "http://pair.test"
    plugin:startPairing()
    eq(last(world.shown).kind, "InfoMessage") has(last(world.shown).text, "Couldn't reach the pairing service")
    eq(plugin.pending, nil) eq(#world.scheduled, 0)
end)

test("QR code: a full-screen white view with a large code holding the address and the code", function()
    local plugin = started(newPlugin())
    last(world.shown).buttons[1][1].callback()
    local view = last(world.shown)
    eq(view, plugin.qr) eq(view.covers_fullscreen, true) eq(world.last_refresh, "full")
    local frame = view[1]
    eq(frame.kind, "FrameContainer") eq(frame.background, "white") eq(frame.bordersize, 0)
    eq(frame[1].kind, "CenterContainer") eq(frame[1].dimen.w, 1072) eq(frame[1].dimen.h, 1448)
    local qr = frame[1][1]
    eq(qr.kind, "QRWidget") eq(qr.text, "http://pair.test/pair?code=MHSG-PHZF")
    eq(qr.width, 804, "three quarters of the Voyage's width") eq(qr.height, 804) eq(qr.scale_factor, 1, "not stretched")
    eq(view.ges_events.TapClose[1].ges, "tap") eq(view.ges_events.TapClose[1].range.w, 1072)
    eq(view.key_events.AnyKeyPressed[1][1], "any key")
end)

test("QR code: a tap closes it and the code dialog is repainted; polling goes on", function()
    local plugin = started(newPlugin())
    last(world.shown).buttons[1][1].callback()
    local view = plugin.qr
    eq(view:onTapClose(), true)
    eq(last(world.closed), view) eq(plugin.qr, nil) eq(world.dirty, "full")
    if not plugin.pending then error("closing the QR code must not end the pairing") end
    eq(#world.scheduled, 1)
end)

test("QR code: closing the pairing closes it too", function()
    local plugin = started(newPlugin())
    last(world.shown).buttons[1][1].callback()
    plugin:stopPairing()
    eq(plugin.qr, nil) eq(plugin.dialog, nil) eq(plugin.pending, nil)
end)

test("QR code: leaves a quiet zone of at least four modules on any screen", function()
    for _, screen in ipairs({ { 1072, 1448 }, { 758, 1024 }, { 1236, 1648 }, { 1448, 1072 } }) do
        local side = GrimmoryPair.qrSide(screen[1], screen[2])
        local short = math.min(screen[1], screen[2])
        for _, modules in ipairs({ 29, 33, 37 }) do
            local module_px = math.floor(side / modules)  -- what QRWidget does with the size
            local margin = (short - module_px * modules) / 2
            if margin < 4 * module_px then
                error(string.format("%dx%d, %d modules: margin %d px < 4 x %d px", screen[1], screen[2], modules, margin, module_px))
            end
            if module_px < 10 then error("modules too small to scan: " .. module_px) end
        end
    end
end)

test("QR code: if it can't be drawn, the code dialog stays and says so", function()
    local plugin = started(newPlugin())
    local real = GrimmoryPair.newQrView
    GrimmoryPair.newQrView = function() error("no qrencode") end
    plugin:showQr()
    GrimmoryPair.newQrView = real
    eq(plugin.qr, nil) has(last(world.shown).text, "Couldn't draw the QR code")
    if not plugin.pending then error("the pairing must go on") end
end)

test("no QR button when the service sends no ready-made address", function()
    local plugin = newPlugin()
    local reply = deepcopy(START)
    reply.verification_uri_complete = nil
    world.respond = function() return 200, reply end
    world.reader.grimmory_pair_server = "http://pair.test"
    plugin:startPairing()
    eq(#last(world.shown).buttons, 1) eq(last(world.shown).buttons[1][1].text, "Cancel")
end)

test("poll: waiting moves the deadline to what the service says is left", function()
    local plugin = started(newPlugin())
    world.respond = function() return 400, { error = "authorization_pending", expires_in = 250 } end
    plugin.pending.deadline = os.time() + 3
    plugin:poll()
    local left = plugin.pending.deadline - os.time()
    if left < 248 or left > 251 then error("deadline should be about 250 s away, is " .. left) end
    eq(last(world.scheduled).seconds, 5) eq(last(world.requests).body.device_code, "device-code-1")
end)

test("poll: slow_down lengthens the interval", function()
    local plugin = started(newPlugin())
    world.respond = function() return 400, { error = "slow_down", expires_in = 500 } end
    plugin:poll()
    eq(plugin.pending.interval, 10) eq(last(world.scheduled).seconds, 10)
end)

test("poll: with Wi-Fi off nothing is sent; it waits and asks again as soon as the network is back", function()
    local plugin = started(newPlugin())
    local sent = #world.requests
    world.connected = false
    plugin:poll()
    eq(#world.requests, sent, "no request while disconnected") eq(last(world.scheduled).seconds, 5)
    world.connected = true
    plugin:onNetworkConnected()
    eq(#world.scheduled, 1, "one poll scheduled, not two") eq(world.scheduled[1].seconds, 1)
    plugin:onResume()
    eq(#world.scheduled, 1) eq(world.scheduled[1].seconds, 1)
end)

test("poll: network events do nothing when no pairing is running", function()
    local plugin = newPlugin()
    plugin:onNetworkConnected()
    plugin:onResume()
    eq(#world.scheduled, 0)
end)

test("poll: a lost reply is survived; the settings are written once and receipt is confirmed", function()
    local plugin = started(newPlugin())
    plugin.ui.anyname = librarySync()
    world.reader.home_dir = "/mnt/us/books"
    world.reader.wifi_enable_action = "prompt"
    world.respond = function() return nil, "timeout" end  -- the reply with the settings got lost
    plugin:poll()
    if not plugin.pending then error("a network error must not end the pairing") end
    world.respond = function(url)
        if url:find("/pair/token", 1, true) then return 200, deepcopy(BUNDLE) end
        if url:find("/pair/ack", 1, true) then return 200, {} end
    end
    plugin:poll()
    eq(plugin.pending, nil) eq(plugin.dialog, nil)
    eq(world.files["/settings/kosync.lua"].settings.userkey, "abc123")
    eq(world.files["/settings/opds.lua"].servers[1].username, "kid-opds")
    eq(plugin.ui.anyname.username, "kid-opds") eq(plugin.ui.anyname.local_path, "/mnt/us/books")
    eq(world.reader.wifi_enable_action, "turn_on")
    local ack = last(world.requests)
    eq(ack.url, "http://pair.test/pair/ack") eq(ack.body.device_code, "device-code-1")
    has(world.restart_text, "Paired for Kid") has(world.restart_text, "progress sync, OPDS catalog, Library Sync")
    has(world.restart_text, "Wi-Fi now turns on by itself") has(world.restart_text, "needs to restart")
    eq(#world.scheduled, 0, "polling stopped")
end)

test("poll: a failed confirmation changes nothing for the user", function()
    local plugin = started(newPlugin())
    world.respond = function(url)
        if url:find("/pair/token", 1, true) then return 200, { version = 1, reader = { username = "kidtest" }, kosync = BUNDLE.kosync } end
        return nil, "timeout"
    end
    plugin:poll()
    has(world.restart_text, "Paired for kidtest") has(world.restart_text, "progress sync")
end)

test("summary: names what Library Sync keeps, and shows the service's notes", function()
    local plugin = started(newPlugin())
    plugin.ui.anyname = librarySync()
    local bundle = deepcopy(BUNDLE)
    bundle.notes = { "No metadata account: only a Grimmory admin can create one." }
    plugin:apply(bundle)
    has(world.restart_text, "Library Sync keeps: [Magic] kidtest")
    has(world.restart_text, "No metadata account")
    bundle = deepcopy(BUNDLE)
    bundle.library_sync.selected_feed, bundle.library_sync.selected_feed_label = "", ""
    plugin:apply(bundle)
    has(world.restart_text, "Library Sync keeps: all books this reader can see")
    plugin.ui.anyname = nil
    plugin:apply(deepcopy(BUNDLE))
    if world.restart_text:find("Library Sync keeps", 1, true) then error("not set up, so no shelf line") end
    bundle = deepcopy(BUNDLE)
    bundle.notes = "not a list"
    plugin:apply(bundle)  -- ignored, not an error
end)

test("summary: what couldn't be set up and what to look over are both shown", function()
    local plugin = started(newPlugin())
    plugin.ui.anyname = librarySync("0.8.0")
    world.seamless_wifi = false
    plugin:apply(deepcopy(BUNDLE))
    has(world.restart_text, "Library Sync 0.8.0 is installed")
    plugin.ui.anyname = nil
    plugin:apply(deepcopy(BUNDLE))
    has(world.restart_text, "Not set up: Library Sync isn't installed")
end)

test("poll: refused, expired and out-of-time each end with their message", function()
    local cases = {
        { reply = { error = "access_denied" }, text = "refused" },
        { reply = { error = "expired_token" }, text = "expired" },
    }
    for _, case in ipairs(cases) do
        reset()
        local plugin = started(newPlugin())
        world.respond = function() return 400, case.reply end
        plugin:poll()
        eq(plugin.pending, nil) eq(last(world.shown).kind, "InfoMessage") has(last(world.shown).text, case.text)
        eq(#world.scheduled, 0)
    end
    reset()
    local plugin = started(newPlugin())
    local sent = #world.requests
    plugin.pending.deadline = os.time() - 1
    plugin:poll()
    eq(#world.requests, sent, "no request after the deadline") has(last(world.shown).text, "expired")
end)

-- ───────────────────────────── result ─────────────────────────────

for _, failure in ipairs(failed) do print("FAIL: " .. failure .. "\n") end
print(string.format("%d passed, %d failed (%s)", passed, #failed, _VERSION))
os.exit(#failed == 0 and 0 or 1)
