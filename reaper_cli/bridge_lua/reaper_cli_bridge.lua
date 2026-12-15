--[[
  reaper_cli_bridge.lua

  In-REAPER service that talks to the external Python `reaper-cli` tool via
  JSON files exchanged in a "bridge directory". Polls each defer tick (~30Hz)
  for *.req.json, dispatches, and writes *.res.json atomically.

  Protocol (bridge_version = 2):
    request  : {
      id,
      kind = "eval" | "eval_project" | "ping",
      code?, args?, label?, undo?, project?
    }
    response : { id, ok, result, error, console, bridge_version = 2 }
    `args` (any JSON-encodable table) is exposed inside the eval env as `args`.

  State & single-instance lock (`bridge_state.json` in bridge_dir):
    - Low-frequency idle heartbeat (~1.5s) avoids 30Hz disk write churn.
    - Before synchronous dispatch (e.g. `42230` rendering which blocks REAPER's
      main thread and pauses `reaper.defer`), writes `state = "busy"` with
      `req_id`, `label`, and `busy_since` so waiting clients know the bridge is
      actively working rather than dead.
    - Rejects a second REAPER process sharing the same bridge_dir while allowing
      in-process script reloads via non-persistent ExtState.

  Bridge dir resolution (first match wins):
    1. env REAPER_CLI_BRIDGE_DIR
    2. <REAPER resource path>/Scripts/reaper_cli_bridge_data
]]

local BRIDGE_VERSION = 2

------------------------------------------------------------------------------
-- Locate this script's directory so we can load json.lua sitting next to it.
------------------------------------------------------------------------------
local function script_dir()
  local src = debug.getinfo(1, "S").source
  if src:sub(1, 1) == "@" then src = src:sub(2) end
  return src:match("^(.*[\\/])") or "./"
end

package.path = script_dir() .. "?.lua;" .. package.path
local ok_json, json = pcall(require, "json")
if not ok_json then
  reaper.ShowConsoleMsg("[ReaperCLI] failed to load json.lua: " .. tostring(json) .. "\n")
  return
end

------------------------------------------------------------------------------
-- Bridge directory
------------------------------------------------------------------------------
local function path_sep()
  return package.config:sub(1, 1)
end

local function join(a, b)
  local sep = path_sep()
  if a:sub(-1) == "/" or a:sub(-1) == "\\" then return a .. b end
  return a .. sep .. b
end

local bridge_dir = os.getenv("REAPER_CLI_BRIDGE_DIR")
if not bridge_dir or bridge_dir == "" then
  bridge_dir = join(reaper.GetResourcePath(), "Scripts" .. path_sep() .. "reaper_cli_bridge_data")
end
-- normalize: drop trailing slash
if bridge_dir:sub(-1) == "/" or bridge_dir:sub(-1) == "\\" then
  bridge_dir = bridge_dir:sub(1, -2)
end

reaper.RecursiveCreateDirectory(bridge_dir, 0)

------------------------------------------------------------------------------
-- File helpers
------------------------------------------------------------------------------
local function read_file(path)
  local f, err = io.open(path, "rb")
  if not f then return nil, err end
  local data = f:read("*a")
  f:close()
  return data
end

local function atomic_write(path, data)
  local tmp = path .. ".tmp"
  local f, err = io.open(tmp, "wb")
  if not f then return false, err end
  f:write(data)
  f:close()
  -- os.rename on Windows fails if dst exists; remove first.
  os.remove(path)
  local ok, rerr = os.rename(tmp, path)
  if not ok then
    os.remove(tmp)
    return false, rerr
  end
  return true
end

------------------------------------------------------------------------------
-- Instance identity, single-instance lock & heartbeat state
------------------------------------------------------------------------------
local STATE_FILENAME     = "bridge_state.json"
local state_path         = join(bridge_dir, STATE_FILENAME)
local HEARTBEAT_INTERVAL = 1.5   -- monotonic seconds between idle heartbeats
local INSTANCE_LOCK_TTL  = 6     -- wall-clock seconds before idle lock is stale
local BUSY_LOCK_TTL      = 600   -- wall-clock seconds before busy lock is stale
local EXT_SECTION        = "reaper_cli"

local function fnv1a_hex(s)
  local h = 2166136261
  for i = 1, #s do
    h = ((h ~ s:byte(i)) * 16777619) & 0xFFFFFFFF
  end
  return string.format("%08x", h)
end

local function random_hex(n_bytes)
  local tbl_addr = tonumber(tostring({}):match("0x([%da-fA-F]+)") or tostring({}):match("([%da-fA-F]+)$"), 16) or 0
  local tp = reaper.time_precise and reaper.time_precise() or 0
  local subsec = math.floor((tp % 1) * 1000000000)
  math.randomseed((os.time() ~ subsec ~ tbl_addr) & 0x7FFFFFFF)
  local parts = {}
  for i = 1, n_bytes do
    parts[i] = string.format("%02x", math.random(0, 255))
  end
  return table.concat(parts)
end

local has_ext_state = (type(reaper.GetExtState) == "function" and type(reaper.SetExtState) == "function")
local dir_hash = fnv1a_hex(path_sep() == "\\" and bridge_dir:lower() or bridge_dir)
local inst_ext_key = "instance_id_" .. dir_hash
local gen_ext_key  = "generation_" .. dir_hash

local my_instance_id = ""
if has_ext_state then
  my_instance_id = reaper.GetExtState(EXT_SECTION, inst_ext_key) or ""
end
if my_instance_id == "" then
  my_instance_id = random_hex(8)
  if has_ext_state then
    -- persist=false keeps instance_id strictly in this REAPER process's RAM
    reaper.SetExtState(EXT_SECTION, inst_ext_key, my_instance_id, false)
  end
end

local function read_state_file()
  local raw = read_file(state_path)
  if not raw or raw == "" then return nil end
  local ok_dec, decoded = pcall(json.decode, raw)
  if not ok_dec or type(decoded) ~= "table" then return nil end
  return decoded
end

local function check_competing_instance()
  local st = read_state_file()
  if not st then return false, nil end
  local other_id = st.instance_id
  if type(other_id) ~= "string" or other_id == "" or other_id == my_instance_id then
    return false, nil
  end
  if st.state == "stopped" then
    return false, nil
  end

  local now = os.time()
  if st.state == "busy" then
    local ref = tonumber(st.busy_since) or tonumber(st.heartbeat) or 0
    local age = now - ref
    if age >= -5 and age <= BUSY_LOCK_TTL then
      return true, st
    end
  else
    local hb = tonumber(st.heartbeat) or 0
    local age = now - hb
    if age >= -5 and age <= INSTANCE_LOCK_TTL then
      return true, st
    end
  end
  return false, nil
end

local locked_by_other, other_state = check_competing_instance()
if locked_by_other then
  reaper.ShowConsoleMsg(
    "[ReaperCLI] ERROR: another active REAPER instance ("
      .. tostring(other_state.instance_id)
      .. ") is already listening @ "
      .. bridge_dir
      .. "\n[ReaperCLI] Refusing to start duplicate listener on the same directory. "
      .. "Use a separate portable REAPER install or set REAPER_CLI_BRIDGE_DIR.\n"
  )
  return
end

-- Claim active generation in this REAPER process so any prior in-process
-- defer loop from a manual script reload exits cleanly on its next tick.
local my_gen_id = random_hex(6)
if has_ext_state then
  reaper.SetExtState(EXT_SECTION, gen_ext_key, my_gen_id, false)
end

local state_seq = 0
local last_hb_mono = -1e9

local function now_mono()
  if reaper.time_precise then return reaper.time_precise() end
  return os.clock()
end

local function write_state(state_name, req_id, label, busy_since)
  state_seq = state_seq + 1
  local now = os.time()
  local payload = {
    bridge_version = BRIDGE_VERSION,
    instance_id = my_instance_id,
    state = state_name,
    heartbeat = now,
    seq = state_seq,
    req_id = req_id,
    label = label,
    busy_since = busy_since,
  }
  local ok_enc, encoded = pcall(json.encode, payload)
  if ok_enc and encoded then
    atomic_write(state_path, encoded)
  end
  last_hb_mono = now_mono()
end

------------------------------------------------------------------------------
-- Multi-project tab enumeration & strict selector resolution
------------------------------------------------------------------------------
local function project_handle_id(proj)
  if not proj then return "" end
  local s = tostring(proj)
  local hex = s:match("0x([%da-fA-F]+)") or s:match("([%da-fA-F]+)$")
  if hex then
    return "proj:" .. hex:upper()
  end
  return "proj:" .. s
end

local function norm_project_path(p)
  if type(p) ~= "string" or p == "" then return "" end
  local s = p:gsub("\\", "/")
  local unc = (s:sub(1, 2) == "//")
  s = s:gsub("/+", "/")
  if unc then s = "/" .. s end
  if #s > 1 and s:sub(-1) == "/" then
    s = s:sub(1, -2)
  end
  if path_sep() == "\\" then
    s = s:lower()
  end
  return s
end

local function enum_open_projects()
  local list = {}
  if type(reaper.EnumProjects) ~= "function" then
    return list, nil
  end
  local active_proj = reaper.EnumProjects(-1, "")
  local i = 0
  while true do
    local p, fn = reaper.EnumProjects(i, "")
    if not p then break end
    fn = fn or ""
    list[#list + 1] = {
      tab_index = i,
      proj = p,
      project_id = project_handle_id(p),
      raw_ptr = tostring(p),
      project_path = fn,
      norm_path = norm_project_path(fn),
      is_active = (p == active_proj),
    }
    i = i + 1
  end
  return list, active_proj
end

local function is_project_still_open(proj)
  if not proj or type(reaper.EnumProjects) ~= "function" then return false end
  local i = 0
  while true do
    local p = reaper.EnumProjects(i, "")
    if not p then return false end
    if p == proj then return true end
    i = i + 1
  end
end

local function resolve_target_project(selector)
  if type(selector) ~= "string" then
    return nil, "invalid project selector type: " .. type(selector), nil
  end
  local trimmed = selector:match("^%s*(.-)%s*$")
  if trimmed == "" then
    return nil, "target project selector must not be empty", nil
  end

  local open_list, active_proj = enum_open_projects()

  -- 1. Match by stable session handle ID (`proj:...`) or raw userdata string
  local trimmed_upper = trimmed:upper()
  for _, entry in ipairs(open_list) do
    if trimmed == entry.raw_ptr or trimmed_upper == entry.project_id:upper() then
      return entry.proj, nil, active_proj
    end
  end

  -- 2. Match by normalized full .rpp file path (never guess by basename or tab index)
  local target_norm = norm_project_path(trimmed)
  local path_matches = {}
  if target_norm ~= "" then
    for _, entry in ipairs(open_list) do
      if entry.norm_path ~= "" and entry.norm_path == target_norm then
        path_matches[#path_matches + 1] = entry
      end
    end
  end

  if #path_matches == 1 then
    return path_matches[1].proj, nil, active_proj
  elseif #path_matches > 1 then
    local ids = {}
    for _, m in ipairs(path_matches) do ids[#ids + 1] = m.project_id end
    return nil, string.format(
      "ambiguous project selector %q matches %d open tabs (%s); pass a specific project_id from list_projects",
      selector, #path_matches, table.concat(ids, ", ")
    ), active_proj
  end

  local summary = {}
  for _, entry in ipairs(open_list) do
    local label = (entry.project_path ~= "") and string.format("%q", entry.project_path) or "(unsaved)"
    summary[#summary + 1] = string.format("[%d] %s %s", entry.tab_index, entry.project_id, label)
  end
  local open_desc = (#summary > 0) and table.concat(summary, ", ") or "(none)"
  return nil, string.format(
    "target project not found: %q. Open projects: %s",
    selector, open_desc
  ), active_proj
end

------------------------------------------------------------------------------
-- Eval: run Lua code in a sandboxed-ish env that has `reaper` available,
-- captures `print` output, and serializes the return value.
------------------------------------------------------------------------------
local function safe_jsonable(v, depth)
  depth = depth or 0
  if depth > 6 then return tostring(v) end
  local t = type(v)
  if t == "nil" or t == "boolean" or t == "string" then return v end
  if t == "number" then
    if v ~= v or v == math.huge or v == -math.huge then return tostring(v) end
    return v
  end
  if t == "table" then
    -- detect array vs map
    local out
    local n = 0
    local is_array = true
    for k, _ in pairs(v) do
      n = n + 1
      if type(k) ~= "number" then is_array = false; break end
    end
    if is_array and n == #v then
      out = {}
      for i, x in ipairs(v) do out[i] = safe_jsonable(x, depth + 1) end
    else
      out = {}
      for k, x in pairs(v) do
        out[tostring(k)] = safe_jsonable(x, depth + 1)
      end
    end
    return out
  end
  -- userdata / function / thread -> stringify
  return tostring(v)
end

local function run_eval(code, label, want_undo, args, project_selector)
  local target_proj = nil
  local orig_proj = nil

  if project_selector ~= nil then
    local rerr
    target_proj, rerr, orig_proj = resolve_target_project(project_selector)
    if not target_proj then
      -- Never fall back to the active tab when a target project cannot be resolved.
      return false, nil, rerr, ""
    end
  elseif type(reaper.EnumProjects) == "function" then
    orig_proj = reaper.EnumProjects(-1, "")
  end

  local effective_proj = target_proj or orig_proj
  local console_buf = {}
  local env = setmetatable({
    reaper = reaper,
    args = args or {},
    reaper_cli = {
      bridge_version = BRIDGE_VERSION,
      instance_id = my_instance_id,
      project_id = project_handle_id,
      target_project = effective_proj,
    },
    print = function(...)
      local parts = {}
      for i = 1, select("#", ...) do parts[i] = tostring(select(i, ...)) end
      console_buf[#console_buf + 1] = table.concat(parts, "\t")
    end,
  }, { __index = _G })

  local chunk, cerr = load(code, "=reaper_cli_eval", "t", env)
  if not chunk then
    return false, nil, "compile error: " .. tostring(cerr), table.concat(console_buf, "\n")
  end

  -- Order: switch tab -> Undo_BeginBlock -> execute -> Undo_EndBlock -> restore tab
  local switched = false
  if target_proj and target_proj ~= orig_proj then
    if type(reaper.SelectProjectInstance) ~= "function" then
      return false, nil, "reaper.SelectProjectInstance is unavailable in this REAPER version", ""
    end
    reaper.SelectProjectInstance(target_proj)
    switched = true
  end

  if want_undo then reaper.Undo_BeginBlock() end
  local results = { pcall(chunk) }
  if want_undo then
    if not target_proj or is_project_still_open(target_proj) then
      reaper.Undo_EndBlock("ReaperCLI: " .. (label or "eval"), -1)
    end
  end

  if switched and orig_proj and is_project_still_open(orig_proj) then
    local cur_active = reaper.EnumProjects(-1, "")
    if cur_active ~= orig_proj then
      pcall(reaper.SelectProjectInstance, orig_proj)
    end
  end

  local ok = table.remove(results, 1)
  if not ok then
    return false, nil, tostring(results[1]), table.concat(console_buf, "\n")
  end

  -- Pack results: single value -> that value; multiple -> array
  local result
  if #results == 0 then result = nil
  elseif #results == 1 then result = safe_jsonable(results[1])
  else
    result = {}
    for i, v in ipairs(results) do result[i] = safe_jsonable(v) end
  end
  return true, result, nil, table.concat(console_buf, "\n")
end

------------------------------------------------------------------------------
-- Dispatch
------------------------------------------------------------------------------
local function dispatch(req)
  if req.kind == "ping" then
    return true, {
      pong = true,
      time = reaper.time_precise(),
      bridge_version = BRIDGE_VERSION,
      instance_id = my_instance_id,
    }, nil, ""
  end
  if req.kind == "eval" then
    return run_eval(req.code or "", req.label, req.undo ~= false, req.args, req.project)
  end
  if req.kind == "eval_project" then
    if req.project == nil then
      return false, nil, "eval_project requires a non-empty project selector", ""
    end
    return run_eval(req.code or "", req.label, req.undo ~= false, req.args, req.project)
  end
  return false, nil, "unknown kind: " .. tostring(req.kind), ""
end

-- Responses whose requester died (e.g. Python timed out and cleaned up its
-- request) are never consumed. Track every response we write and reap any
-- still on disk after RES_TTL seconds.
local pending_res = {}  -- res file path -> os.time() when written
local RES_TTL = 600
local CLEANUP_INTERVAL = 60
local last_cleanup = os.time()

local function cleanup_orphans(now)
  for path, written in pairs(pending_res) do
    if now - written > RES_TTL then
      os.remove(path)  -- no-op if the requester already consumed it
      pending_res[path] = nil
    end
  end
end

-- On startup, sweep leftovers from a previous session: any res/tmp file
-- predates this bridge instance, so its requester is gone.
local function sweep_previous_session()
  local names = {}
  local i = 0
  while true do
    local name = reaper.EnumerateFiles(bridge_dir, i)
    if not name then break end
    if name:sub(-9) == ".res.json" or name:sub(-4) == ".tmp" then
      names[#names + 1] = name
    end
    i = i + 1
  end
  for _, name in ipairs(names) do
    os.remove(join(bridge_dir, name))
  end
  if #names > 0 then
    reaper.ShowConsoleMsg("[ReaperCLI] swept " .. #names .. " stale file(s)\n")
  end
end

local function respond(id, ok, result, err, console)
  local payload = {
    id = id,
    ok = ok,
    result = result,
    error = err,
    console = console,
    bridge_version = BRIDGE_VERSION,
  }
  local encoded
  local ok_enc, enc_err = pcall(function() encoded = json.encode(payload) end)
  if not ok_enc then
    -- Result wasn't encodable; coerce to string and retry once.
    payload.result = tostring(payload.result)
    payload.error = (payload.error or "") .. " | encode err: " .. tostring(enc_err)
    payload.ok = false
    encoded = json.encode(payload)
  end
  local out = join(bridge_dir, id .. ".res.json")
  atomic_write(out, encoded)
  pending_res[out] = os.time()
end

------------------------------------------------------------------------------
-- Polling loop
------------------------------------------------------------------------------
local function list_reqs()
  local reqs = {}
  local i = 0
  while true do
    local name = reaper.EnumerateFiles(bridge_dir, i)
    if not name then break end
    -- Match *.req.json but NOT *.req.json.tmp
    if name:sub(-9) == ".req.json" then
      reqs[#reqs + 1] = name
    end
    i = i + 1
  end
  table.sort(reqs) -- stable processing order
  return reqs
end

local function process_one(name)
  local path = join(bridge_dir, name)
  local data = read_file(path)
  if not data then return end -- vanished mid-tick

  -- id = filename without ".req.json"
  local id = name:sub(1, -10)

  local req
  local ok_dec, dec_err = pcall(function() req = json.decode(data) end)
  if not ok_dec or type(req) ~= "table" then
    respond(id, false, nil, "invalid json: " .. tostring(dec_err), "")
    os.remove(path)
    return
  end
  -- prefer id from payload if present (defense-in-depth)
  id = req.id or id

  local busy_label = req.label or req.kind or "request"
  pcall(write_state, "busy", id, tostring(busy_label), os.time())

  local ok, result, err, console = dispatch(req)
  respond(id, ok, result, err, console or "")
  os.remove(path)
end

local function is_superseded()
  if not has_ext_state then return false end
  return reaper.GetExtState(EXT_SECTION, gen_ext_key) ~= my_gen_id
end

local function tick()
  if is_superseded() then
    return
  end

  local handled_any = false
  local ok_iter, items = pcall(list_reqs)
  if ok_iter and items and #items > 0 then
    handled_any = true
    for _, name in ipairs(items) do
      local ok_proc, perr = pcall(process_one, name)
      if not ok_proc then
        reaper.ShowConsoleMsg("[ReaperCLI] process_one error: " .. tostring(perr) .. "\n")
      end
    end
  end

  if handled_any or (now_mono() - last_hb_mono >= HEARTBEAT_INTERVAL) then
    pcall(write_state, "idle", nil, nil, nil)
  end

  local now = os.time()
  if now - last_cleanup >= CLEANUP_INTERVAL then
    last_cleanup = now
    pcall(cleanup_orphans, now)
  end
  reaper.defer(tick)
end

pcall(sweep_previous_session)
pcall(write_state, "idle", nil, nil, nil)
reaper.ShowConsoleMsg(
  "[ReaperCLI] bridge v" .. BRIDGE_VERSION .. " (" .. my_instance_id .. ") listening @ " .. bridge_dir .. "\n"
)
reaper.atexit(function()
  if is_superseded() then return end
  local cur = read_state_file()
  if not cur or cur.instance_id == my_instance_id then
    pcall(write_state, "stopped", nil, nil, nil)
  end
  reaper.ShowConsoleMsg("[ReaperCLI] bridge stopped\n")
end)
tick()
