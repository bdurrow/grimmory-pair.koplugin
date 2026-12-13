--[[--
Pair with Grimmory: set up KOReader on this device without typing passwords on it.

The device asks the pairing service for a short code and shows it (with a QR code for the phone, where
KOReader has the widget). An admin enters the code, picks the reader, and the service creates that
reader's logins. This plugin polls until it receives them, confirms receipt, and writes:

- KOReader progress sync (kosync.koplugin settings: server, username, key, auto sync), and the
  network setting auto sync needs on a Kindle ("Action when Wi-Fi is off" = turn on);
- an OPDS catalog entry (opds.koplugin settings);
- the Library Sync plugin's settings, if that plugin is installed.

Pairing service: grimmory_pair.py, in the same repository as this plugin. Its address is asked for on
first use and kept in KOReader's settings, so replacing the plugin folder (an update) doesn't lose it.

@module koplugin.grimmorypair
]]

local ButtonDialog = require("ui/widget/buttondialog")
local DataStorage = require("datastorage")
local Device = require("device")
local InfoMessage = require("ui/widget/infomessage")
local InputDialog = require("ui/widget/inputdialog")
local LuaSettings = require("luasettings")
local NetworkMgr = require("ui/network/manager")
local UIManager = require("ui/uimanager")
local WidgetContainer = require("ui/widget/container/widgetcontainer")
local http = require("socket.http")
local logger = require("logger")
local ltn12 = require("ltn12")
local rapidjson = require("rapidjson")
local socket = require("socket")
local socketutil = require("socketutil")
local util = require("util")
local _ = require("gettext")
local T = require("ffi/util").template
-- Not in every KOReader release; without it the code is typed, as before.
local has_qr, QRMessage = pcall(require, "ui/widget/qrmessage")

local SETTING_SERVER = "grimmory_pair_server"
-- Requests run on the UI thread, so they give up quickly (seconds without data, seconds in total):
-- the service is on the home network and answers at once, and a stuck request freezes the screen.
local TIMEOUT_BLOCK, TIMEOUT_TOTAL = 5, 10
-- The Library Sync release whose settings fields this plugin was checked against.
local LIBRARY_SYNC_TESTED = "0.7.7"

local GrimmoryPair = WidgetContainer:extend{
    name = "grimmory-pair",
    is_doc_only = false,
}

-- ───────────────────────────── helpers (no UI; tested headless) ─────────────────────────────

local function loadConfig(path)
    local ok, config = pcall(dofile, path .. "/config.lua")
    return ok and type(config) == "table" and config or {}
end

local function trimSlash(url)
    return (tostring(url or ""):gsub("%s+", ""):gsub("/+$", ""))
end

--- POST a JSON body; returns status code and decoded body (or nil).
function GrimmoryPair.postJson(url, body)
    local payload = rapidjson.encode(body)
    local sink = {}
    socketutil:set_timeout(TIMEOUT_BLOCK, TIMEOUT_TOTAL)
    local code, _headers, status = socket.skip(1, http.request{
        url = url,
        method = "POST",
        source = ltn12.source.string(payload),
        sink = ltn12.sink.table(sink),
        headers = {
            ["Content-Type"] = "application/json",
            ["Content-Length"] = #payload,
            ["Accept"] = "application/json",
        },
    })
    socketutil:reset_timeout()
    if type(code) ~= "number" then
        return nil, nil, status or code or "network unreachable"
    end
    local decoded = sink[1] and rapidjson.decode(table.concat(sink)) or nil
    return code, decoded
end

--- Library Sync's folder name varies between releases (library-sync, grimmory-sync, …), and KOReader
--- names plugin instances after their folder, so find it by what it can do.
function GrimmoryPair.findLibrarySync(ui)
    local ok, PluginLoader = pcall(require, "pluginloader")
    local candidates = {}
    if ok and PluginLoader.loaded_plugins then
        for _, instance in pairs(PluginLoader.loaded_plugins) do table.insert(candidates, instance) end
    end
    for _, instance in pairs(ui or {}) do table.insert(candidates, instance) end
    for _, instance in ipairs(candidates) do
        if type(instance) == "table" and type(instance.fetchSyncSources) == "function"
                and type(instance.saveSettings) == "function" and instance.selected_feed ~= nil then
            return instance
        end
    end
    return nil
end

local function pluginModule(name)
    local ok, PluginLoader = pcall(require, "pluginloader")
    if not ok or not PluginLoader.enabled_plugins then return nil end
    for _, plugin in ipairs(PluginLoader.enabled_plugins) do
        if plugin.name == name then return plugin end
    end
    return nil
end

--- Progress sync. Uses kosync's cached settings object when it exists, so a later flush by kosync
--- can't overwrite what we write.
function GrimmoryPair.applyKosync(conf, settings_dir)
    local module = pluginModule("kosync")
    local store = module and module.settings_obj
    local own_store = false
    if not store then
        store = LuaSettings:open((settings_dir or DataStorage:getSettingsDir()) .. "/kosync.lua")
        own_store = true
    end
    local s = store:readSetting("settings")
    if type(s) ~= "table" then
        s = module and util.tableDeepCopy(module.default_settings) or {}
    end
    s.custom_server = conf.custom_server
    s.username = conf.username
    s.userkey = conf.userkey
    if conf.auto_sync ~= nil then s.auto_sync = conf.auto_sync end
    store:saveSetting("settings", s)
    store:flush()
    if own_store then store:close() end
    return true
end

--- Auto sync only survives a restart if KOReader may switch Wi-Fi on by itself: on devices that can do
--- that (Kindles; not the emulator), kosync turns auto_sync off again at every start unless the network
--- setting "Action when Wi-Fi is off" is "turn on". Sets it; returns true if it had to be changed.
function GrimmoryPair.allowWifiForAutoSync()
    if not Device:hasSeamlessWifiToggle() then return false end
    if G_reader_settings:readSetting("wifi_enable_action") == "turn_on" then return false end
    G_reader_settings:saveSetting("wifi_enable_action", "turn_on")
    G_reader_settings:flush()
    return true
end

--- OPDS catalog: replace an entry with the same URL or title, else add it first.
function GrimmoryPair.applyOpds(conf, opds_instance, settings_dir)
    local store, servers
    if opds_instance and opds_instance.settings then
        store, servers = opds_instance.settings, opds_instance.servers
    else
        store = LuaSettings:open((settings_dir or DataStorage:getSettingsDir()) .. "/opds.lua")
        servers = store:readSetting("servers")
        if type(servers) ~= "table" then
            local module = pluginModule("opds")
            servers = module and util.tableDeepCopy(module.default_servers) or {}
        end
    end
    local entry = { title = conf.title, url = conf.url, username = conf.username, password = conf.password }
    local replaced = false
    for i, server in ipairs(servers) do
        if trimSlash(server.url) == trimSlash(conf.url) or server.title == conf.title then
            servers[i] = entry
            replaced = true
            break
        end
    end
    if not replaced then table.insert(servers, 1, entry) end
    store:saveSetting("servers", servers)
    store:flush()
    return true
end

local LIBRARY_SYNC_FIELDS = {
    "server_type", "server_url", "username", "password", "api_username", "api_password",
    "selected_feed", "selected_feed_label", "mirror_selected_sync_source", "sync_author_images",
}

--- "0.7" from "0.7.7".
local function minorOf(version)
    return tostring(version or ""):match("^(%d+%.%d+)")
end

--- Library Sync: set the fields on its live instance and let it save its own settings file, so every
--- other key keeps the plugin's own defaults and format. Library Sync offers no interface for this, so
--- it is only done while the instance still has every field we know: after a release that renamed one,
--- writing the rest would save half a setup. Returns ok and, optionally, a message for the summary.
function GrimmoryPair.applyLibrarySync(conf, instance, home_dir)
    if not instance or type(instance.saveSettings) ~= "function" then
        return false, _("Library Sync isn't installed; skipped.")
    end
    local version = tostring(instance.version or "?")
    for i, key in ipairs(LIBRARY_SYNC_FIELDS) do
        if instance[key] == nil then
            return false, T(_("Library Sync %1 has no setting \"%2\" (this plugin knows Library Sync %3); skipped."),
                version, key, LIBRARY_SYNC_TESTED)
        end
    end
    for i, key in ipairs(LIBRARY_SYNC_FIELDS) do
        if conf[key] ~= nil then instance[key] = conf[key] end
    end
    if home_dir and home_dir ~= "" then
        instance.local_path = home_dir
    end
    if instance.saveSettings(instance) == false then
        return false, _("Library Sync settings couldn't be saved.")
    end
    if minorOf(version) ~= minorOf(LIBRARY_SYNC_TESTED) then
        return true, T(_("Library Sync %1 is installed; pairing was checked with %2. Look over its settings once."),
            version, LIBRARY_SYNC_TESTED)
    end
    return true
end

-- ───────────────────────────── UI ─────────────────────────────

function GrimmoryPair:init()
    self.config = loadConfig(self.path)
    self.ui.menu:registerToMainMenu(self)
end

function GrimmoryPair:serverUrl()
    return trimSlash(G_reader_settings:readSetting(SETTING_SERVER) or self.config.server or "")
end

function GrimmoryPair:addToMainMenu(menu_items)
    menu_items.grimmory_pair = {
        text = _("Pair with Grimmory"),
        sorting_hint = "tools",
        sub_item_table = {
            {
                text = _("Pair this device"),
                callback = function() self:startPairing() end,
            },
            {
                text_func = function()
                    local url = self:serverUrl()
                    return T(_("Pairing service address: %1"), url ~= "" and url or _("not set"))
                end,
                keep_menu_open = true,
                callback = function(touchmenu_instance) self:editServer(touchmenu_instance) end,
            },
        },
    }
end

--- Ask for the service's address. on_saved, if given, runs after a valid address has been stored.
function GrimmoryPair:editServer(touchmenu_instance, on_saved)
    local current = self:serverUrl()
    local dialog
    dialog = InputDialog:new{
        title = _("Pairing service address"),
        description = _("Where the grimmory-pair service runs on your network, for example http://192.168.1.10:30383"),
        input = current ~= "" and current or "http://",
        buttons = {{
            { text = _("Cancel"), id = "close", callback = function() UIManager:close(dialog) end },
            { text = _("Save"), is_enter_default = true, callback = function()
                local url = trimSlash(dialog:getInputText())
                if not url:match("^https?://[^/]") then
                    UIManager:show(InfoMessage:new{ text = _("The address must start with http:// or https://") })
                    return
                end
                G_reader_settings:saveSetting(SETTING_SERVER, url)
                UIManager:close(dialog)
                if touchmenu_instance then touchmenu_instance:updateItems() end
                if on_saved then on_saved() end
            end },
        }},
    }
    UIManager:show(dialog)
    dialog:onShowKeyboard()
end

function GrimmoryPair:startPairing()
    local base = self:serverUrl()
    if base == "" then
        -- First use on this device: ask once, then carry on.
        return self:editServer(nil, function() self:startPairing() end)
    end
    -- "Connected", not "online": the service is on the home network; Internet access isn't needed.
    if NetworkMgr:willRerunWhenConnected(function() self:startPairing() end) then return end
    local code, data, err = GrimmoryPair.postJson(base .. "/pair/device", { device_name = Device.model or "Kindle" })
    if code ~= 200 or type(data) ~= "table" or not data.device_code then
        logger.warn("GrimmoryPair: start failed", code, err)
        UIManager:show(InfoMessage:new{ text = T(_("Couldn't reach the pairing service at %1.\n\n%2"), base, err or code or "") })
        return
    end
    self.pending = {
        base = base,
        device_code = data.device_code,
        interval = math.max(tonumber(data.interval) or 5, 2),
        deadline = os.time() + (tonumber(data.expires_in) or 600),
        -- The address with the code already in it, for the QR code.
        qr_text = type(data.verification_uri_complete) == "string" and data.verification_uri_complete or nil,
    }
    local buttons = {}
    if has_qr and self.pending.qr_text then
        table.insert(buttons, { { text = _("Show QR code"), callback = function() self:showQr() end } })
    end
    table.insert(buttons, { { text = _("Cancel"), callback = function() self:stopPairing() end } })
    self.dialog = ButtonDialog:new{
        title = T(_("On your phone, open\n%1\n\nand enter the code\n\n%2"), data.verification_uri, data.user_code),
        title_align = "center",
        buttons = buttons,
        dismissable = false,
    }
    UIManager:show(self.dialog)
    self.poll_task = function() self:poll() end
    UIManager:scheduleIn(self.pending.interval, self.poll_task)
end

--- The pairing page's address with the code filled in, as a QR code. A tap closes it; polling goes on.
function GrimmoryPair:showQr()
    if not (has_qr and self.pending and self.pending.qr_text) then return end
    self.qr = QRMessage:new{
        text = self.pending.qr_text,
        dismiss_callback = function() self.qr = nil end,
    }
    UIManager:show(self.qr)
end

function GrimmoryPair:stopPairing(message)
    if self.poll_task then UIManager:unschedule(self.poll_task) end
    self.poll_task, self.pending = nil, nil
    if self.qr then UIManager:close(self.qr) end
    self.qr = nil
    if self.dialog then UIManager:close(self.dialog) end
    self.dialog = nil
    if message then UIManager:show(InfoMessage:new{ text = message }) end
end

--- Ask again in a moment instead of waiting out the interval. Used when the network or the device comes
--- back while a code is on screen. Nothing here switches Wi-Fi on: poll() just skips while it is off.
function GrimmoryPair:pollSoon()
    if not (self.pending and self.poll_task) then return end
    UIManager:unschedule(self.poll_task)
    UIManager:scheduleIn(1, self.poll_task)
end

function GrimmoryPair:onNetworkConnected()
    self:pollSoon()
end

function GrimmoryPair:onResume()
    self:pollSoon()
end

function GrimmoryPair:poll()
    local pending = self.pending
    if not pending then return end
    if os.time() > pending.deadline then
        return self:stopPairing(_("The code expired. Start pairing again."))
    end
    if not NetworkMgr:isConnected() then
        -- Asleep, or Wi-Fi dropped: a request now would only freeze the screen until it times out.
        -- onNetworkConnected asks again as soon as the network is back.
        return UIManager:scheduleIn(pending.interval, self.poll_task)
    end
    local code, data = GrimmoryPair.postJson(pending.base .. "/pair/token", { device_code = pending.device_code })
    if code == 200 and type(data) == "table" then
        local base, device_code = pending.base, pending.device_code
        self:stopPairing()
        self:apply(data)
        -- Tell the service the settings arrived, so it forgets them now and not after its two-minute
        -- window. Had this reply been lost instead, the next poll would have fetched them again.
        pcall(GrimmoryPair.postJson, base .. "/pair/ack", { device_code = device_code })
        return
    end
    local error_code = type(data) == "table" and data.error or nil
    if error_code == "access_denied" then
        return self:stopPairing(_("Pairing was refused."))
    elseif error_code == "expired_token" then
        return self:stopPairing(_("The code expired. Start pairing again."))
    elseif error_code == "slow_down" then
        pending.interval = pending.interval + 5
    end
    -- The service keeps the code alive longer once an admin has entered it, and says how long is left.
    local remaining = type(data) == "table" and tonumber(data.expires_in)
    if remaining then pending.deadline = os.time() + remaining end
    -- authorization_pending, or a network hiccup: keep waiting.
    UIManager:scheduleIn(pending.interval, self.poll_task)
end

function GrimmoryPair:apply(bundle)
    local done, skipped, notes = {}, {}, {}
    local function try(label, fn)
        local ok, result, message = pcall(fn)
        if ok and result then
            table.insert(done, label)
            if message then table.insert(notes, message) end
        else
            logger.warn("GrimmoryPair: applying", label, "failed:", result, message)
            table.insert(skipped, message or label)
        end
    end
    local wifi_changed = false
    if bundle.kosync then
        try(_("progress sync"), function()
            local ok = GrimmoryPair.applyKosync(bundle.kosync)
            if ok and bundle.kosync.auto_sync then
                wifi_changed = GrimmoryPair.allowWifiForAutoSync()
            end
            return ok
        end)
    end
    if bundle.opds then
        try(_("OPDS catalog"), function() return GrimmoryPair.applyOpds(bundle.opds, self.ui.opds) end)
    end
    if bundle.library_sync then
        try(_("Library Sync"), function()
            return GrimmoryPair.applyLibrarySync(bundle.library_sync, GrimmoryPair.findLibrarySync(self.ui),
                G_reader_settings:readSetting("home_dir"))
        end)
    end
    local reader = bundle.reader and (bundle.reader.name or bundle.reader.username) or "?"
    local text = T(_("Paired for %1.\n\nSet up: %2"), reader, #done > 0 and table.concat(done, ", ") or _("nothing"))
    if #skipped > 0 then
        text = text .. "\n\n" .. T(_("Not set up: %1"), table.concat(skipped, "; "))
    end
    if wifi_changed then
        text = text .. "\n\n" .. _("Wi-Fi now turns on by itself when KOReader needs it (Network → Action when Wi-Fi is off). Automatic progress sync requires that.")
    end
    if #notes > 0 then
        text = text .. "\n\n" .. table.concat(notes, "\n")
    end
    -- One dialog: the summary, then "Restart now" / "Restart later" (or just the text if it can't restart).
    UIManager:askForRestart(text .. "\n\n" .. _("KOReader needs to restart to use the new settings."))
end

return GrimmoryPair
