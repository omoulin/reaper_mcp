--[[
  REAPER MCP bridge
  -----------------
  Run this ReaScript inside REAPER (Actions > Load ReaScript..., then run it,
  or add it to Scripts/__startup.lua). It watches an IPC directory for JSON
  request files written by the reaper-mcp server, executes them with the
  ReaScript API and writes JSON responses back.

  IPC directory: $REAPER_MCP_DIR, or <tmp>/reaper-mcp where <tmp> is
  $TMPDIR / $TEMP / $TMP / /tmp (same rule as the Python side).

  Protocol: <id>.req.json  -> {"cmd": "...", "params": {...}}
            <id>.res.json  <- {"id": "...", "ok": true, "result": ...}
                              {"id": "...", "ok": false, "error": "..."}
]]

local BRIDGE_VERSION = "1.3.0"
local POLL_INTERVAL = 0.025 -- seconds

---------------------------------------------------------------------------
-- IPC directory
---------------------------------------------------------------------------
local function ipc_dir()
  local d = os.getenv("REAPER_MCP_DIR")
  if d and d ~= "" then return (d:gsub("[/\\]+$", "")) end
  local t = os.getenv("TMPDIR")
  if not t or t == "" then t = os.getenv("TEMP") end
  if not t or t == "" then t = os.getenv("TMP") end
  if not t or t == "" then t = "/tmp" end
  t = t:gsub("[/\\]+$", "")
  return t .. "/reaper-mcp"
end

local IPC_DIR = ipc_dir()

---------------------------------------------------------------------------
-- Minimal JSON
---------------------------------------------------------------------------
local json = {}

local ESC = {
  ['"'] = '\\"', ['\\'] = '\\\\', ['\b'] = '\\b', ['\f'] = '\\f',
  ['\n'] = '\\n', ['\r'] = '\\r', ['\t'] = '\\t',
}

local function enc_string(s)
  return '"' .. (s:gsub('[%c"\\]', function(c)
    return ESC[c] or string.format("\\u%04x", c:byte())
  end)) .. '"'
end

local function is_array(t)
  local n = 0
  for k in pairs(t) do
    if type(k) ~= "number" or k <= 0 or math.floor(k) ~= k then return false end
    n = n + 1
  end
  for i = 1, n do if t[i] == nil then return false end end
  return true, n
end

local function enc(v, depth)
  depth = depth or 0
  if depth > 32 then return '"<max depth>"' end
  local tv = type(v)
  if v == nil then return "null"
  elseif tv == "boolean" then return v and "true" or "false"
  elseif tv == "number" then
    if v ~= v or v == math.huge or v == -math.huge then return "null" end
    if math.type(v) == "integer" then return tostring(v) end
    return string.format("%.12g", v)
  elseif tv == "string" then return enc_string(v)
  elseif tv == "table" then
    local arr, n = is_array(v)
    local out = {}
    if arr then
      for i = 1, n do out[i] = enc(v[i], depth + 1) end
      return "[" .. table.concat(out, ",") .. "]"
    end
    for k, val in pairs(v) do
      out[#out + 1] = enc_string(tostring(k)) .. ":" .. enc(val, depth + 1)
    end
    return "{" .. table.concat(out, ",") .. "}"
  else
    return enc_string(tostring(v))
  end
end
json.encode = enc

function json.decode(str)
  local pos = 1
  local function fail(msg) error(("JSON error at char %d: %s"):format(pos, msg), 0) end
  local function ws() pos = str:find("[^ \t\r\n]", pos) or (#str + 1) end
  local value

  local UNESC = { b = "\b", f = "\f", n = "\n", r = "\r", t = "\t", ['"'] = '"', ["\\"] = "\\", ["/"] = "/" }

  local function str_val()
    pos = pos + 1
    local buf = {}
    while true do
      local c = str:sub(pos, pos)
      if c == "" then fail("unterminated string") end
      if c == '"' then pos = pos + 1; break end
      if c == "\\" then
        local e = str:sub(pos + 1, pos + 1)
        if UNESC[e] then
          buf[#buf + 1] = UNESC[e]; pos = pos + 2
        elseif e == "u" then
          local cp = tonumber(str:sub(pos + 2, pos + 5), 16) or fail("bad \\u escape")
          pos = pos + 6
          if cp >= 0xD800 and cp <= 0xDBFF and str:sub(pos, pos + 1) == "\\u" then
            local lo = tonumber(str:sub(pos + 2, pos + 5), 16)
            if lo and lo >= 0xDC00 and lo <= 0xDFFF then
              cp = 0x10000 + (cp - 0xD800) * 0x400 + (lo - 0xDC00)
              pos = pos + 6
            end
          end
          buf[#buf + 1] = utf8.char(cp)
        else
          fail("bad escape")
        end
      else
        local s, e = str:find('^[^"\\]+', pos)
        buf[#buf + 1] = str:sub(s, e)
        pos = e + 1
      end
    end
    return table.concat(buf)
  end

  function value()
    ws()
    local c = str:sub(pos, pos)
    if c == "{" then
      pos = pos + 1
      local obj = {}
      ws()
      if str:sub(pos, pos) == "}" then pos = pos + 1; return obj end
      while true do
        ws()
        if str:sub(pos, pos) ~= '"' then fail("expected key") end
        local k = str_val()
        ws()
        if str:sub(pos, pos) ~= ":" then fail("expected ':'") end
        pos = pos + 1
        obj[k] = value()
        ws()
        local d = str:sub(pos, pos)
        pos = pos + 1
        if d == "}" then return obj end
        if d ~= "," then fail("expected ',' or '}'") end
      end
    elseif c == "[" then
      pos = pos + 1
      local arr, n = {}, 0
      ws()
      if str:sub(pos, pos) == "]" then pos = pos + 1; return arr end
      while true do
        n = n + 1
        arr[n] = value()
        ws()
        local d = str:sub(pos, pos)
        pos = pos + 1
        if d == "]" then return arr end
        if d ~= "," then fail("expected ',' or ']'") end
      end
    elseif c == '"' then
      return str_val()
    elseif str:sub(pos, pos + 3) == "true" then pos = pos + 4; return true
    elseif str:sub(pos, pos + 4) == "false" then pos = pos + 5; return false
    elseif str:sub(pos, pos + 3) == "null" then pos = pos + 4; return nil
    else
      local s, e = str:find("^-?%d+%.?%d*[eE]?[-+]?%d*", pos)
      if not s then fail("unexpected character '" .. c .. "'") end
      pos = e + 1
      return tonumber(str:sub(s, e)) or fail("bad number")
    end
  end

  local v = value()
  ws()
  if pos <= #str then fail("trailing garbage") end
  return v
end

---------------------------------------------------------------------------
-- Helpers
---------------------------------------------------------------------------
local function fail(msg) error(msg, 0) end

local function db_to_vol(db) return 10 ^ (db / 20) end
local function vol_to_db(v)
  if v <= 0 then return -150.0 end
  return 20 * math.log(v, 10)
end

local function to_qn(t) return reaper.TimeMap2_timeToQN(0, t) end
local function from_qn(qn) return reaper.TimeMap2_QNToTime(0, qn) end

-- Resolve a time from params: p[key] (seconds) or p[key .. "_beats"] (quarter notes).
local function time_param(p, key, default)
  if p[key] ~= nil then return p[key] end
  if p[key .. "_beats"] ~= nil then return from_qn(p[key .. "_beats"]) end
  return default
end

local function track_name(tr)
  if tr == reaper.GetMasterTrack(0) then return "MASTER" end
  local _, name = reaper.GetSetMediaTrackInfo_String(tr, "P_NAME", "", false)
  return name
end

local function track_index(tr)
  if tr == reaper.GetMasterTrack(0) then return -1 end
  return math.floor(reaper.GetMediaTrackInfo_Value(tr, "IP_TRACKNUMBER")) - 1
end

-- Track by 0-based index, -1 for master, or by name (exact, then substring, case-insensitive).
local function find_track(ref, what)
  what = what or "track"
  if ref == nil then fail("missing '" .. what .. "' (0-based index, -1 for master, or track name)") end
  if type(ref) == "number" then
    if ref == -1 then return reaper.GetMasterTrack(0) end
    local tr = reaper.GetTrack(0, math.floor(ref))
    if not tr then fail(("no track at index %d (project has %d tracks)"):format(ref, reaper.CountTracks(0))) end
    return tr
  end
  local want = tostring(ref):lower()
  if want == "master" then return reaper.GetMasterTrack(0) end
  local partial
  for i = 0, reaper.CountTracks(0) - 1 do
    local tr = reaper.GetTrack(0, i)
    local name = track_name(tr):lower()
    if name == want then return tr end
    if not partial and name:find(want, 1, true) then partial = tr end
  end
  if partial then return partial end
  fail("no track named '" .. tostring(ref) .. "'")
end

local function fx_name(tr, i)
  local _, name = reaper.TrackFX_GetFXName(tr, i, "")
  return name
end

local function find_fx(tr, ref)
  local n = reaper.TrackFX_GetCount(tr)
  if ref == nil then fail("missing 'fx' (index or name)") end
  if type(ref) == "number" then
    if ref < 0 or ref >= n then fail(("no FX at index %d (track has %d FX)"):format(ref, n)) end
    return math.floor(ref)
  end
  local want = tostring(ref):lower()
  for i = 0, n - 1 do
    if fx_name(tr, i):lower():find(want, 1, true) then return i end
  end
  fail("no FX matching '" .. tostring(ref) .. "' on this track")
end

local function find_param(tr, fx, ref)
  local n = reaper.TrackFX_GetNumParams(tr, fx)
  if ref == nil then fail("missing 'param' (index or name)") end
  if type(ref) == "number" then
    if ref < 0 or ref >= n then fail(("no parameter %d (FX has %d)"):format(ref, n)) end
    return math.floor(ref)
  end
  local want = tostring(ref):lower()
  local partial
  for i = 0, n - 1 do
    local _, name = reaper.TrackFX_GetParamName(tr, fx, i, "")
    name = name:lower()
    if name == want then return i end
    if not partial and name:find(want, 1, true) then partial = i end
  end
  if partial then return partial end
  fail("no parameter matching '" .. tostring(ref) .. "'")
end

local function param_info(tr, fx, i)
  local _, name = reaper.TrackFX_GetParamName(tr, fx, i, "")
  local val, minv, maxv = reaper.TrackFX_GetParam(tr, fx, i)
  local _, fmt = reaper.TrackFX_GetFormattedParamValue(tr, fx, i, "")
  return {
    index = i, name = name, value = val, min = minv, max = maxv,
    normalized = reaper.TrackFX_GetParamNormalized(tr, fx, i), formatted = fmt,
  }
end

local function fx_list(tr)
  local out = {}
  for i = 0, reaper.TrackFX_GetCount(tr) - 1 do
    local _, preset = reaper.TrackFX_GetPreset(tr, i, "")
    out[#out + 1] = {
      index = i, name = fx_name(tr, i), enabled = reaper.TrackFX_GetEnabled(tr, i),
      num_params = reaper.TrackFX_GetNumParams(tr, i), preset = preset,
    }
  end
  return out
end

local function color_to_hex(c)
  if c & 0x1000000 == 0 then return nil end -- no custom color
  local r, g, b = reaper.ColorFromNative(c & 0xFFFFFF)
  return string.format("#%02x%02x%02x", r, g, b)
end

local function hex_to_color(hex)
  local r, g, b = hex:match("^#?(%x%x)(%x%x)(%x%x)$")
  if not r then fail("color must be '#RRGGBB'") end
  return reaper.ColorToNative(tonumber(r, 16), tonumber(g, 16), tonumber(b, 16)) | 0x1000000
end

local function track_info(tr, detailed)
  local info = {
    index = track_index(tr),
    name = track_name(tr),
    volume_db = vol_to_db(reaper.GetMediaTrackInfo_Value(tr, "D_VOL")),
    pan = reaper.GetMediaTrackInfo_Value(tr, "D_PAN"),
    mute = reaper.GetMediaTrackInfo_Value(tr, "B_MUTE") == 1,
    solo = reaper.GetMediaTrackInfo_Value(tr, "I_SOLO") > 0,
    rec_arm = reaper.GetMediaTrackInfo_Value(tr, "I_RECARM") == 1,
    selected = reaper.IsTrackSelected(tr),
    folder_depth = math.floor(reaper.GetMediaTrackInfo_Value(tr, "I_FOLDERDEPTH")),
    color = color_to_hex(math.floor(reaper.GetMediaTrackInfo_Value(tr, "I_CUSTOMCOLOR"))),
    num_items = reaper.CountTrackMediaItems(tr),
    fx = fx_list(tr),
  }
  if detailed then
    local sends = {}
    for i = 0, reaper.GetTrackNumSends(tr, 0) - 1 do
      local dest = reaper.GetTrackSendInfo_Value(tr, 0, i, "P_DESTTRACK")
      sends[#sends + 1] = {
        index = i,
        dest_track = track_index(dest), dest_name = track_name(dest),
        volume_db = vol_to_db(reaper.GetTrackSendInfo_Value(tr, 0, i, "D_VOL")),
        pan = reaper.GetTrackSendInfo_Value(tr, 0, i, "D_PAN"),
        mute = reaper.GetTrackSendInfo_Value(tr, 0, i, "B_MUTE") == 1,
      }
    end
    info.sends = sends
  end
  return info
end

local function global_item_index(item)
  for i = 0, reaper.CountMediaItems(0) - 1 do
    if reaper.GetMediaItem(0, i) == item then return i end
  end
  return -1
end

local function find_item(ref)
  if type(ref) ~= "number" then fail("missing 'item' (0-based project item index, see list_items)") end
  local item = reaper.GetMediaItem(0, math.floor(ref))
  if not item then fail(("no item at index %d (project has %d items)"):format(ref, reaper.CountMediaItems(0))) end
  return item
end

local function item_info(item, index)
  local tr = reaper.GetMediaItem_Track(item)
  local take = reaper.GetActiveTake(item)
  local pos = reaper.GetMediaItemInfo_Value(item, "D_POSITION")
  local len = reaper.GetMediaItemInfo_Value(item, "D_LENGTH")
  local info = {
    index = index or global_item_index(item),
    track = track_index(tr), track_name = track_name(tr),
    position = pos, length = len,
    position_beats = to_qn(pos), length_beats = to_qn(pos + len) - to_qn(pos),
    muted = reaper.GetMediaItemInfo_Value(item, "B_MUTE") == 1,
    selected = reaper.IsMediaItemSelected(item),
    num_takes = reaper.CountTakes(item),
  }
  if take then
    info.take_name = reaper.GetTakeName(take)
    info.is_midi = reaper.TakeIsMIDI(take)
    if not info.is_midi then
      local src = reaper.GetMediaItemTake_Source(take)
      if src then info.source_file = reaper.GetMediaSourceFileName(src, "") end
    else
      local _, notecnt = reaper.MIDI_CountEvts(take)
      info.num_notes = notecnt
    end
  end
  return info
end

local function midi_take(item)
  local take = reaper.GetActiveTake(item)
  if not take or not reaper.TakeIsMIDI(take) then fail("item is not a MIDI item") end
  return take
end

local function insert_notes(take, item_start_qn, notes)
  local count = 0
  for _, n in ipairs(notes or {}) do
    if type(n.pitch) ~= "number" or n.pitch < 0 or n.pitch > 127 then
      fail("each note needs 'pitch' 0-127")
    end
    local s = item_start_qn + (n.start or 0)
    local e = s + (n.length or 1)
    local sp = reaper.MIDI_GetPPQPosFromProjQN(take, s)
    local ep = reaper.MIDI_GetPPQPosFromProjQN(take, e)
    reaper.MIDI_InsertNote(take, false, n.muted == true, sp, ep,
      math.floor(n.channel or 0), math.floor(n.pitch), math.floor(n.velocity or 100), true)
    count = count + 1
  end
  reaper.MIDI_Sort(take)
  return count
end

---------------------------------------------------------------------------
-- Commands
---------------------------------------------------------------------------
local C = {}

-- Commands that must not be wrapped in an undo block.
local NO_UNDO = {
  ping = true, get_project_info = true, list_tracks = true, get_track = true,
  get_fx_params = true, list_items = true, get_midi_notes = true, list_markers = true,
  list_plugins = true, save_fx_chain = true, show_fx = true, transport = true, set_cursor = true, undo = true, redo = true,
  save_project = true, open_project = true, new_project = true, render = true, run_action = true,
  quit = true,
}

function C.ping()
  return {
    bridge_version = BRIDGE_VERSION, reaper_version = reaper.GetAppVersion(), ipc_dir = IPC_DIR,
    resource_path = reaper.GetResourcePath(),
  }
end

function C.get_project_info()
  local _, projfn = reaper.EnumProjects(-1, "")
  local cursor = reaper.GetCursorPosition()
  local num, den, bpm = reaper.TimeMap_GetTimeSigAtTime(0, cursor)
  local ps = reaper.GetPlayState()
  local state = "stopped"
  if ps & 4 ~= 0 then state = "recording"
  elseif ps & 2 ~= 0 then state = "paused"
  elseif ps & 1 ~= 0 then state = "playing" end
  local ls, le = reaper.GetSet_LoopTimeRange2(0, false, true, 0, 0, false)
  local srate = reaper.GetSetProjectInfo(0, "PROJECT_SRATE", 0, false)
  return {
    name = reaper.GetProjectName(0, ""),
    path = projfn,
    dirty = reaper.IsProjectDirty(0) ~= 0,
    length = reaper.GetProjectLength(0),
    tempo = bpm,
    time_signature = { num, den },
    sample_rate = srate > 0 and srate or nil,
    play_state = state,
    cursor_position = cursor,
    cursor_position_beats = to_qn(cursor),
    play_position = reaper.GetPlayPosition(),
    repeat_enabled = reaper.GetSetRepeat(-1) == 1,
    loop_selection = (le > ls) and { start = ls, ["end"] = le } or nil,
    num_tracks = reaper.CountTracks(0),
    num_items = reaper.CountMediaItems(0),
    reaper_version = reaper.GetAppVersion(),
  }
end

function C.list_tracks()
  local out = {}
  for i = 0, reaper.CountTracks(0) - 1 do
    out[#out + 1] = track_info(reaper.GetTrack(0, i), false)
  end
  return { master = track_info(reaper.GetMasterTrack(0), false), tracks = out }
end

function C.get_track(p)
  local tr = find_track(p.track)
  local info = track_info(tr, true)
  local items = {}
  for i = 0, reaper.CountTrackMediaItems(tr) - 1 do
    items[#items + 1] = item_info(reaper.GetTrackMediaItem(tr, i))
  end
  info.items = items
  return info
end

local function apply_track_props(tr, p)
  if p.name ~= nil then reaper.GetSetMediaTrackInfo_String(tr, "P_NAME", p.name, true) end
  if p.volume_db ~= nil then reaper.SetMediaTrackInfo_Value(tr, "D_VOL", db_to_vol(p.volume_db)) end
  if p.pan ~= nil then reaper.SetMediaTrackInfo_Value(tr, "D_PAN", math.max(-1, math.min(1, p.pan))) end
  if p.mute ~= nil then reaper.SetMediaTrackInfo_Value(tr, "B_MUTE", p.mute and 1 or 0) end
  if p.solo ~= nil then reaper.SetMediaTrackInfo_Value(tr, "I_SOLO", p.solo and 2 or 0) end
  if p.rec_arm ~= nil then reaper.SetMediaTrackInfo_Value(tr, "I_RECARM", p.rec_arm and 1 or 0) end
  if p.rec_input ~= nil then
    local v = p.rec_input
    if v == "midi_all" then v = 4096 | (63 << 5)  -- all MIDI inputs, all channels
    elseif v == "none" then v = -1 end
    if type(v) ~= "number" then fail("rec_input must be 'midi_all', 'none' or a raw I_RECINPUT integer") end
    reaper.SetMediaTrackInfo_Value(tr, "I_RECINPUT", v)
  end
  if p.rec_monitor ~= nil then reaper.SetMediaTrackInfo_Value(tr, "I_RECMON", p.rec_monitor and 1 or 0) end
  if p.color ~= nil then
    reaper.SetMediaTrackInfo_Value(tr, "I_CUSTOMCOLOR", p.color == "" and 0 or hex_to_color(p.color))
  end
  if p.folder_depth ~= nil then reaper.SetMediaTrackInfo_Value(tr, "I_FOLDERDEPTH", p.folder_depth) end
  if p.selected ~= nil then reaper.SetTrackSelected(tr, p.selected) end
end

function C.add_track(p)
  local n = reaper.CountTracks(0)
  local idx = p.index
  if idx == nil or idx < 0 or idx > n then idx = n end
  reaper.InsertTrackAtIndex(math.floor(idx), true)
  local tr = reaper.GetTrack(0, math.floor(idx))
  apply_track_props(tr, p)
  reaper.TrackList_AdjustWindows(false)
  return track_info(tr, false)
end

function C.delete_track(p)
  local tr = find_track(p.track)
  if tr == reaper.GetMasterTrack(0) then fail("cannot delete the master track") end
  local name = track_name(tr)
  reaper.DeleteTrack(tr)
  return { deleted = name }
end

function C.set_track(p)
  local tr = find_track(p.track)
  apply_track_props(tr, p)
  reaper.TrackList_AdjustWindows(false)
  return track_info(tr, false)
end

function C.add_send(p)
  local src = find_track(p.track)
  local dst = find_track(p.dest, "dest")
  local idx = reaper.CreateTrackSend(src, dst)
  if idx < 0 then fail("could not create send") end
  if p.volume_db ~= nil then reaper.SetTrackSendInfo_Value(src, 0, idx, "D_VOL", db_to_vol(p.volume_db)) end
  if p.pan ~= nil then reaper.SetTrackSendInfo_Value(src, 0, idx, "D_PAN", p.pan) end
  return track_info(src, true).sends[idx + 1]
end

-- Plugin catalog --------------------------------------------------------

local function read_fxtags()
  local tags = { category = {}, developer = {} }
  local fh = io.open(reaper.GetResourcePath() .. "/reaper-fxtags.ini", "r")
  if not fh then return tags end
  local section
  for line in fh:lines() do
    local sec = line:match("^%[(.-)%]%s*$")
    if sec then
      section = tags[sec]
    elseif section then
      local k, v = line:match("^(.-)=(.*)$")
      if k then section[k:lower()] = v end
    end
  end
  fh:close()
  return tags
end

-- "VST3i: Kontakt 7 (Native Instruments) (64 out)" -> format, instrument?, short name, vendor
local function parse_fx_name(name)
  local fmt, rest = name:match("^([%w]+):%s*(.*)$")
  if not fmt then return nil, false, name, nil end
  local instrument = fmt ~= "JS" and fmt:sub(-1) == "i"
  local short = rest:match("^(.-)%s*%(") or rest
  if short == "" then short = rest end
  local vendor -- last "(...)" group that is not a channel count
  for g in rest:gmatch("%((.-)%)") do
    if not (g:match("^%d+ out$") or g:match("^%d+ch$") or g:match("^%d+ in") or g == "mono") then vendor = g end
  end
  return instrument and fmt:sub(1, -2) or fmt, instrument, short, vendor
end

local function fx_tag_key(ident)
  local path = ident:match("^(.-)<") or ident
  local base = path:match("([^/\\]+)$") or path
  return (base:gsub(" ", "_")):lower()
end

local function list_files_recursive(dir, rel, ext, out, skip)
  local i = 0
  while true do
    local f = reaper.EnumerateFiles(dir, i)
    if not f then break end
    if f:lower():sub(-#ext) == ext then out[#out + 1] = (rel ~= "" and rel .. "/" or "") .. f end
    i = i + 1
  end
  i = 0
  while true do
    local d = reaper.EnumerateSubdirectories(dir, i)
    if not d then break end
    local r = (rel ~= "" and rel .. "/" or "") .. d
    if not (skip and skip(r)) then list_files_recursive(dir .. "/" .. d, r, ext, out, skip) end
    i = i + 1
  end
  return out
end

function C.list_plugins(p)
  if not reaper.EnumInstalledFX then fail("EnumInstalledFX requires REAPER 6.37+") end
  local query = p.query and p.query:lower()
  local kind = p.kind
  local limit = p.limit or 500
  local tags = read_fxtags()
  local out, i = {}, 0
  while #out < limit do
    local ok, name, ident = reaper.EnumInstalledFX(i)
    if not ok then break end
    i = i + 1
    local fmt, instrument, short, vendor = parse_fx_name(name)
    local entry
    if fmt ~= "JS" or p.include_jsfx then
      local key = fx_tag_key(ident)
      local category = tags.category[key]
      if fmt == "JS" and not category then category = ident:match("^([^/]+)/") end
      entry = {
        name = name, short_name = short, format = fmt, instrument = instrument,
        vendor = vendor or tags.developer[key], category = category,
      }
    end
    if entry and kind == "instrument" and not entry.instrument then entry = nil end
    if entry and kind == "effect" and entry.instrument then entry = nil end
    if entry and query then
      local hay = (name .. " " .. (entry.category or "") .. " " .. (entry.vendor or "")):lower()
      if not hay:find(query, 1, true) then entry = nil end
    end
    if entry then out[#out + 1] = entry end
  end
  local chains = {}
  if p.include_chains ~= false then
    chains = list_files_recursive(reaper.GetResourcePath() .. "/FXChains", "", ".rfxchain", {},
      function(r) return r == "reaper-mcp" end)
    if query then
      local filtered = {}
      for _, c in ipairs(chains) do if c:lower():find(query, 1, true) then filtered[#filtered + 1] = c end end
      chains = filtered
    end
  end
  return { plugins = out, fx_chains = chains }
end

-- FX chain files ------------------------------------------------------------

local function split_lines(str)
  local t = {}
  for l in (str .. "\n"):gmatch("(.-)\r?\n") do t[#t + 1] = l end
  if t[#t] == "" then t[#t] = nil end
  return t
end

-- Parse a track chunk: returns lines, the FX blocks of the main FX chain
-- ({first=, last=} line ranges) and the line index of the chain's closing ">".
local function parse_fx_chain(chunk)
  local lines = split_lines(chunk)
  local depth, chain_depth = 0, nil
  local fxs, cur, chain_end = {}, nil, nil
  for i, l in ipairs(lines) do
    local t = l:match("^%s*(.-)%s*$")
    if chain_depth then
      if t == ">" and depth == chain_depth then
        if cur then fxs[#fxs + 1] = cur end
        chain_end = i
        break
      end
      if depth == chain_depth and t:match("^BYPASS ") then
        if cur then fxs[#fxs + 1] = cur end
        cur = { first = i }
      end
      if cur then cur.last = i end
    elseif depth == 1 and t == "<FXCHAIN" then
      chain_depth = depth + 1
    end
    if t:sub(1, 1) == "<" then depth = depth + 1 elseif t == ">" then depth = depth - 1 end
  end
  return lines, fxs, chain_end
end

local function is_abs(path) return path:match("^/") or path:match("^%a:[/\\]") or path:match("^\\\\") end

local function chain_path(path)
  if not path or path == "" then fail("missing 'path'") end
  if not is_abs(path) then path = reaper.GetResourcePath() .. "/FXChains/" .. path end
  if not path:lower():match("%.rfxchain$") then path = path .. ".RfxChain" end
  return path
end

function C.save_fx_chain(p)
  local tr = find_track(p.track)
  local _, chunk = reaper.GetTrackStateChunk(tr, "", false)
  local lines, fxs = parse_fx_chain(chunk)
  local wanted = {}
  if p.fx == nil then
    wanted = fxs
  else
    local fx = find_fx(tr, p.fx)
    wanted = { fxs[fx + 1] or fail("could not locate FX in the track state") }
  end
  if #wanted == 0 then fail("track has no FX to save") end
  local out = {}
  for _, b in ipairs(wanted) do
    for i = b.first, b.last do
      if not lines[i]:match("^%s*FXID ") then out[#out + 1] = lines[i]:match("^%s*(.-)%s*$") end
    end
  end
  local path = chain_path(p.path)
  reaper.RecursiveCreateDirectory(path:match("^(.*)[/\\]") or ".", 0)
  local fh = io.open(path, "wb") or fail("cannot write " .. path)
  local data = table.concat(out, "\n") .. "\n"
  fh:write(data)
  fh:close()
  return { path = path, num_fx = #wanted, bytes = #data }
end

function C.load_fx_chain(p)
  local tr = find_track(p.track)
  local path = chain_path(p.path)
  local fh = io.open(path, "rb") or fail("FX chain not found: " .. path)
  local data = fh:read("a")
  fh:close()
  local before = reaper.TrackFX_GetCount(tr)
  local _, chunk = reaper.GetTrackStateChunk(tr, "", false)
  local lines, _, chain_end = parse_fx_chain(chunk)
  local new_lines = split_lines(data)
  if chain_end then
    for k = #new_lines, 1, -1 do table.insert(lines, chain_end, new_lines[k]) end
  else
    -- no FX chain yet: create one before the first item (or at the end of the track)
    local at = #lines
    for i, l in ipairs(lines) do if l:match("^%s*<ITEM") then at = i; break end end
    local block = { "<FXCHAIN", "SHOW 0", "LASTSEL 0", "DOCKED 0" }
    for _, l in ipairs(new_lines) do block[#block + 1] = l end
    block[#block + 1] = ">"
    for k = #block, 1, -1 do table.insert(lines, at, block[k]) end
  end
  if not reaper.SetTrackStateChunk(tr, table.concat(lines, "\n"), false) then fail("REAPER rejected the FX chain") end
  local added = {}
  for i = before, reaper.TrackFX_GetCount(tr) - 1 do added[#added + 1] = { index = i, name = fx_name(tr, i) } end
  if #added == 0 then fail("no FX were loaded from " .. path) end
  return { path = path, added = added }
end

function C.show_fx(p)
  local tr = find_track(p.track)
  local fx = find_fx(tr, p.fx)
  reaper.TrackFX_Show(tr, fx, p.show == false and 2 or 3)
  return { index = fx, name = fx_name(tr, fx), shown = p.show ~= false }
end

function C.add_fx(p)
  local tr = find_track(p.track)
  local idx = reaper.TrackFX_AddByName(tr, p.name or fail("missing 'name'"), p.input_fx == true, -1)
  if idx < 0 then fail("FX not found: '" .. p.name .. "' (use list_plugins to find exact names)") end
  if p.input_fx then idx = idx + 0x1000000 end
  if p.preset then reaper.TrackFX_SetPreset(tr, idx, p.preset) end
  return { index = idx, name = fx_name(tr, idx), num_params = reaper.TrackFX_GetNumParams(tr, idx) }
end

function C.remove_fx(p)
  local tr = find_track(p.track)
  local fx = find_fx(tr, p.fx)
  local name = fx_name(tr, fx)
  reaper.TrackFX_Delete(tr, fx)
  return { removed = name }
end

function C.set_fx_enabled(p)
  local tr = find_track(p.track)
  local fx = find_fx(tr, p.fx)
  reaper.TrackFX_SetEnabled(tr, fx, p.enabled ~= false)
  return { index = fx, name = fx_name(tr, fx), enabled = reaper.TrackFX_GetEnabled(tr, fx) }
end

function C.set_fx_preset(p)
  local tr = find_track(p.track)
  local fx = find_fx(tr, p.fx)
  if not reaper.TrackFX_SetPreset(tr, fx, p.preset or fail("missing 'preset'")) then
    fail("preset not found: " .. p.preset)
  end
  local _, preset = reaper.TrackFX_GetPreset(tr, fx, "")
  return { index = fx, preset = preset }
end

function C.get_fx_params(p)
  local tr = find_track(p.track)
  local fx = find_fx(tr, p.fx)
  local filter = p.filter and p.filter:lower()
  local limit = p.limit or 500
  local params = {}
  for i = 0, reaper.TrackFX_GetNumParams(tr, fx) - 1 do
    if #params >= limit then break end
    local _, name = reaper.TrackFX_GetParamName(tr, fx, i, "")
    if not filter or name:lower():find(filter, 1, true) then
      params[#params + 1] = param_info(tr, fx, i)
    end
  end
  return { fx_index = fx, fx_name = fx_name(tr, fx), params = params }
end

function C.set_fx_param(p)
  local tr = find_track(p.track)
  local fx = find_fx(tr, p.fx)
  local pi = find_param(tr, fx, p.param)
  if type(p.value) ~= "number" then fail("missing numeric 'value'") end
  if p.normalized == false then
    reaper.TrackFX_SetParam(tr, fx, pi, p.value)
  else
    reaper.TrackFX_SetParamNormalized(tr, fx, pi, math.max(0, math.min(1, p.value)))
  end
  return param_info(tr, fx, pi)
end

function C.transport(p)
  local a = p.action
  if a == "play" then reaper.OnPlayButton()
  elseif a == "stop" then reaper.OnStopButton()
  elseif a == "pause" then reaper.OnPauseButton()
  elseif a == "record" then reaper.CSurf_OnRecord()
  elseif a == "go_to_start" then reaper.CSurf_GoStart()
  elseif a == "go_to_end" then reaper.CSurf_GoEnd()
  else fail("unknown transport action: " .. tostring(a)) end
  return C.get_project_info()
end

function C.set_cursor(p)
  local t = time_param(p, "position")
  if t == nil then fail("give 'position' (seconds) or 'position_beats'") end
  reaper.SetEditCurPos(t, p.move_view ~= false, p.seek_play ~= false)
  return { cursor_position = reaper.GetCursorPosition(), cursor_position_beats = to_qn(reaper.GetCursorPosition()) }
end

function C.set_loop(p)
  if p.start ~= nil or p.start_beats ~= nil then
    local s = time_param(p, "start")
    local e = time_param(p, "end")
    if e == nil or e <= s then fail("loop needs 'end' > 'start'") end
    reaper.GetSet_LoopTimeRange2(0, true, true, s, e, false)
  end
  if p.enabled ~= nil then reaper.GetSetRepeat(p.enabled and 1 or 0) end
  local ls, le = reaper.GetSet_LoopTimeRange2(0, false, true, 0, 0, false)
  return { start = ls, ["end"] = le, repeat_enabled = reaper.GetSetRepeat(-1) == 1 }
end

function C.set_tempo(p)
  local bpm = p.bpm
  local num, den = p.numerator, p.denominator
  if bpm == nil and num == nil then fail("give 'bpm' and/or 'numerator'/'denominator'") end
  if num ~= nil or reaper.CountTempoTimeSigMarkers(0) > 0 then
    local cur_num, cur_den, cur_bpm = reaper.TimeMap_GetTimeSigAtTime(0, 0)
    bpm = bpm or cur_bpm
    num = num or cur_num
    den = den or cur_den
    if reaper.CountTempoTimeSigMarkers(0) > 0 then
      local _, tpos, measure, beat = reaper.GetTempoTimeSigMarker(0, 0)
      reaper.SetTempoTimeSigMarker(0, 0, tpos, measure, beat, bpm, num, den, false)
    else
      reaper.SetTempoTimeSigMarker(0, -1, 0, -1, -1, bpm, num, den, false)
    end
  else
    reaper.SetCurrentBPM(0, bpm, true)
  end
  reaper.UpdateTimeline()
  local n, d, b = reaper.TimeMap_GetTimeSigAtTime(0, 0)
  return { tempo = b, time_signature = { n, d } }
end

function C.list_items(p)
  local out = {}
  local only
  if p.track ~= nil then only = find_track(p.track) end
  for i = 0, reaper.CountMediaItems(0) - 1 do
    local item = reaper.GetMediaItem(0, i)
    if not only or reaper.GetMediaItem_Track(item) == only then
      out[#out + 1] = item_info(item, i)
    end
  end
  return out
end

function C.set_item(p)
  local item = find_item(p.item)
  local t = time_param(p, "position")
  if t ~= nil then reaper.SetMediaItemInfo_Value(item, "D_POSITION", t) end
  if p.length ~= nil then reaper.SetMediaItemInfo_Value(item, "D_LENGTH", p.length) end
  if p.length_beats ~= nil then
    local pos = reaper.GetMediaItemInfo_Value(item, "D_POSITION")
    reaper.SetMediaItemInfo_Value(item, "D_LENGTH", from_qn(to_qn(pos) + p.length_beats) - pos)
  end
  if p.mute ~= nil then reaper.SetMediaItemInfo_Value(item, "B_MUTE", p.mute and 1 or 0) end
  if p.volume_db ~= nil then reaper.SetMediaItemInfo_Value(item, "D_VOL", db_to_vol(p.volume_db)) end
  if p.track ~= nil then reaper.MoveMediaItemToTrack(item, find_track(p.track)) end
  if p.name ~= nil then
    local take = reaper.GetActiveTake(item)
    if take then reaper.GetSetMediaItemTakeInfo_String(take, "P_NAME", p.name, true) end
  end
  return item_info(item)
end

function C.delete_item(p)
  local item = find_item(p.item)
  local tr = reaper.GetMediaItem_Track(item)
  reaper.DeleteTrackMediaItem(tr, item)
  return { deleted = p.item }
end

function C.create_midi_item(p)
  local tr = find_track(p.track)
  local start_qn = p.start_beats
  if start_qn == nil then start_qn = to_qn(p.start or reaper.GetCursorPosition()) end
  local len_qn = p.length_beats or 4
  local item = reaper.CreateNewMIDIItemInProj(tr, start_qn, start_qn + len_qn, true)
  if not item then fail("could not create MIDI item") end
  local take = reaper.GetActiveTake(item)
  if p.name then reaper.GetSetMediaItemTakeInfo_String(take, "P_NAME", p.name, true) end
  insert_notes(take, start_qn, p.notes)
  return item_info(item)
end

function C.add_midi_notes(p)
  local item = find_item(p.item)
  local take = midi_take(item)
  if p.clear then
    local _, notecnt = reaper.MIDI_CountEvts(take)
    for i = notecnt - 1, 0, -1 do reaper.MIDI_DeleteNote(take, i) end
  end
  local start_qn = to_qn(reaper.GetMediaItemInfo_Value(item, "D_POSITION"))
  local n = insert_notes(take, start_qn, p.notes)
  local info = item_info(item)
  info.notes_added = n
  return info
end

function C.get_midi_notes(p)
  local item = find_item(p.item)
  local take = midi_take(item)
  local start_qn = to_qn(reaper.GetMediaItemInfo_Value(item, "D_POSITION"))
  local _, notecnt = reaper.MIDI_CountEvts(take)
  local notes = {}
  for i = 0, notecnt - 1 do
    local _, sel, muted, sppq, eppq, chan, pitch, vel = reaper.MIDI_GetNote(take, i)
    local sq = reaper.MIDI_GetProjQNFromPPQPos(take, sppq)
    local eq = reaper.MIDI_GetProjQNFromPPQPos(take, eppq)
    notes[#notes + 1] = {
      pitch = pitch, velocity = vel, channel = chan, muted = muted,
      start = sq - start_qn, length = eq - sq,
    }
  end
  return { item = p.item, notes = notes }
end

function C.insert_media(p)
  local path = p.path or fail("missing 'path'")
  if not reaper.file_exists(path) then fail("file not found: " .. path) end
  local tr = find_track(p.track)
  local t = time_param(p, "position", reaper.GetCursorPosition())
  reaper.SetOnlyTrackSelected(tr)
  reaper.SelectAllMediaItems(0, false)
  reaper.SetEditCurPos(t, false, false)
  if reaper.InsertMedia(path, 0) == 0 then fail("REAPER could not insert " .. path) end
  local item = reaper.GetSelectedMediaItem(0, 0)
  if not item then return { inserted = path } end
  return item_info(item)
end

function C.add_marker(p)
  local pos = time_param(p, "position", reaper.GetCursorPosition())
  local rgn_end = time_param(p, "end")
  local is_rgn = rgn_end ~= nil
  local color = p.color and hex_to_color(p.color) or 0
  local idx = reaper.AddProjectMarker2(0, is_rgn, pos, rgn_end or 0, p.name or "", -1, color)
  return { number = idx, is_region = is_rgn, position = pos, ["end"] = rgn_end, name = p.name or "" }
end

function C.list_markers()
  local _, nm, nr = reaper.CountProjectMarkers(0)
  local out = {}
  for i = 0, nm + nr - 1 do
    local _, isrgn, pos, rgnend, name, num, color = reaper.EnumProjectMarkers3(0, i)
    out[#out + 1] = {
      number = num, is_region = isrgn, position = pos, position_beats = to_qn(pos),
      ["end"] = isrgn and rgnend or nil, name = name, color = color_to_hex(color),
    }
  end
  return out
end

function C.delete_marker(p)
  if type(p.number) ~= "number" then fail("missing 'number'") end
  if not reaper.DeleteProjectMarker(0, math.floor(p.number), p.is_region == true) then
    fail("marker/region not found")
  end
  return { deleted = p.number }
end

function C.run_action(p)
  local id = p.command
  if type(id) == "string" then
    local n = tonumber(id)
    if n then id = n else
      id = reaper.NamedCommandLookup(id)
      if id == 0 then fail("unknown named command: " .. p.command) end
    end
  end
  if type(id) ~= "number" then fail("missing 'command'") end
  if p.section == "midi_editor" then
    local editor = reaper.MIDIEditor_GetActive()
    if not editor then fail("no active MIDI editor") end
    reaper.MIDIEditor_OnCommand(editor, id)
  else
    reaper.Main_OnCommand(id, 0)
  end
  local name = reaper.kbd_getTextFromCmd and reaper.kbd_getTextFromCmd(id, 0) or nil
  return { command_id = id, name = name ~= "" and name or nil }
end

function C.save_project(p)
  local _, current = reaper.EnumProjects(-1, "")
  if p.path then
    -- An open project with a path keeps it (this writes a copy); an untitled one takes the new path
    -- (8 = save as). Reopening the file instead would reload every plugin, which can crash REAPER.
    reaper.Main_SaveProjectEx(0, p.path, current == "" and 8 or 0)
    if not reaper.file_exists(p.path) then fail("could not write " .. p.path) end
    if current == "" then
      local _, now = reaper.EnumProjects(-1, "")
      if now == "" then reaper.Main_openProject("noprompt:" .. p.path) end -- REAPER too old for flag 8
    end
  else
    reaper.Main_SaveProject(0, false)
  end
  local _, fn = reaper.EnumProjects(-1, "")
  return { path = fn, saved_to = p.path or fn, dirty = reaper.IsProjectDirty(0) ~= 0 }
end

function C.open_project(p)
  local path = p.path or fail("missing 'path'")
  if not reaper.file_exists(path) then fail("file not found: " .. path) end
  reaper.Main_openProject((p.discard_changes and "noprompt:" or "") .. path)
  return C.get_project_info()
end

function C.new_project(p)
  if p.new_tab == false then reaper.Main_OnCommand(40023, 0) -- File: New project
  else reaper.Main_OnCommand(40859, 0) end                    -- New project tab
  return C.get_project_info()
end

-- Quit REAPER. p.unsaved says what to do with project tabs that have unsaved changes:
-- "fail" (default: report them and do not quit), "save" (save each one first) or
-- "discard" (drop the changes). REAPER quits after this response has been sent.
function C.quit(p)
  local mode = p.unsaved or "fail"
  local dirty = {}
  local i = 0
  while true do
    local proj, fn = reaper.EnumProjects(i, "")
    if not proj then break end
    if reaper.IsProjectDirty(proj) ~= 0 then
      dirty[#dirty + 1] = { proj = proj, path = fn ~= "" and fn or nil, tab = i }
    end
    i = i + 1
  end
  local report = {}
  for _, d in ipairs(dirty) do report[#report + 1] = { tab = d.tab, path = d.path or "(untitled)" } end
  if #dirty > 0 and mode == "fail" then
    fail("unsaved changes in " .. #dirty .. " project tab(s): " .. json.encode(report) ..
      " (pass unsaved='save' or 'discard')")
  end
  if mode == "save" then
    for _, d in ipairs(dirty) do
      if not d.path then fail("project tab " .. d.tab .. " is untitled: save it with a path first, or discard") end
    end
    for _, d in ipairs(dirty) do reaper.Main_SaveProject(d.proj, false) end
  elseif mode == "discard" and #dirty > 0 then
    -- Replace each dirty tab by an empty project without a prompt, so Quit asks nothing.
    local blank = IPC_DIR .. "/blank.rpp"
    local fh = io.open(blank, "wb") or fail("cannot write " .. blank)
    fh:write("<REAPER_PROJECT 0.1\n>\n")
    fh:close()
    local current = reaper.EnumProjects(-1, "")
    for _, d in ipairs(dirty) do
      reaper.SelectProjectInstance(d.proj)
      reaper.Main_openProject("noprompt:" .. blank)
      reaper.Main_OnCommand(40023, 0) -- File: New project (clean now, so no prompt), drops the blank path
    end
    if reaper.ValidatePtr(current, "ReaProject*") then reaper.SelectProjectInstance(current) end
  end
  reaper.defer(function() reaper.Main_OnCommand(40004, 0) end) -- File: Quit REAPER
  return { quitting = true, unsaved = mode, dirty_projects = report }
end

function C.undo()
  local desc = reaper.Undo_CanUndo2(0)
  if not desc then fail("nothing to undo") end
  reaper.Undo_DoUndo2(0)
  return { undone = desc }
end

function C.redo()
  local desc = reaper.Undo_CanRedo2(0)
  if not desc then fail("nothing to redo") end
  reaper.Undo_DoRedo2(0)
  return { redone = desc }
end

function C.render(p)
  if p.directory then reaper.GetSetProjectInfo_String(0, "RENDER_FILE", p.directory, true) end
  if p.filename then reaper.GetSetProjectInfo_String(0, "RENDER_PATTERN", p.filename, true) end
  if p.bounds then
    local flags = { custom = 0, project = 1, time_selection = 2, all_regions = 3, selected_items = 4 }
    local b = flags[p.bounds] or fail("bounds must be one of project, time_selection, all_regions, selected_items, custom")
    reaper.GetSetProjectInfo(0, "RENDER_BOUNDSFLAG", b, true)
  end
  local _, targets = reaper.GetSetProjectInfo_String(0, "RENDER_TARGETS", "", false)
  local files, existing = {}, {}
  for f in (targets or ""):gmatch("[^;]+") do
    files[#files + 1] = f
    if reaper.file_exists(f) then existing[#existing + 1] = f end
  end
  -- REAPER would stop on a modal "file exists" warning, blocking the bridge: decide here instead.
  if #existing > 0 then
    if not p.overwrite then
      fail("render target already exists (pass overwrite=true to replace it): " .. table.concat(existing, ", "))
    end
    for _, f in ipairs(existing) do
      local ok, err = os.remove(f)
      if not ok then fail("cannot replace " .. f .. ": " .. tostring(err)) end
    end
  end
  -- File: Render project, using the most recent render settings, auto-close render dialog
  reaper.Main_OnCommand(42230, 0)
  return { files = files, replaced = existing }
end

function C.eval_lua(p)
  local code = p.code or fail("missing 'code'")
  local output = {}
  local env = setmetatable({}, { __index = _G })
  env.json = json
  env.print = function(...)
    local parts = {}
    for i = 1, select("#", ...) do parts[#parts + 1] = tostring((select(i, ...))) end
    output[#output + 1] = table.concat(parts, "\t")
  end
  local f, err = load(code, "=mcp_eval", "t", env)
  if not f then fail("compile error: " .. err) end
  local res = table.pack(xpcall(f, function(e)
    -- keep only the frames of the user's code, not the bridge's
    local tb = debug.traceback(tostring(e), 2)
    return (tb:gsub("\n%s*%[C%]: in function 'xpcall'.*$", ""))
  end))
  if not res[1] then fail(tostring(res[2]) .. (#output > 0 and ("\noutput:\n" .. table.concat(output, "\n")) or "")) end
  local ret
  if res.n == 2 then ret = res[2] elseif res.n > 2 then ret = { table.unpack(res, 2, res.n) } end
  return { result = ret, output = table.concat(output, "\n") }
end

---------------------------------------------------------------------------
-- Request loop
---------------------------------------------------------------------------
local function dispatch(req)
  local cmd = req.cmd
  local handler = C[cmd]
  if not handler then return { ok = false, error = "unknown command: " .. tostring(cmd) } end
  local params = type(req.params) == "table" and req.params or {}
  local undoable = not NO_UNDO[cmd]
  if undoable then
    reaper.Undo_BeginBlock2(0)
    reaper.PreventUIRefresh(1)
  end
  -- fail() raises plain strings; anything else (bridge bug) gets a traceback.
  local ok, res = xpcall(handler, function(e)
    if type(e) == "string" then return e end
    return debug.traceback(tostring(e), 2)
  end, params)
  if undoable then
    reaper.PreventUIRefresh(-1)
    reaper.Undo_EndBlock2(0, "MCP: " .. cmd, -1)
    reaper.UpdateArrange()
  end
  if ok then return { ok = true, result = res } end
  return { ok = false, error = tostring(res) }
end

local function write_file(path, data)
  local tmp = path .. ".tmp"
  local fh = io.open(tmp, "wb")
  if not fh then return false end
  fh:write(data)
  fh:close()
  return os.rename(tmp, path)
end

local function handle(fname)
  local path = IPC_DIR .. "/" .. fname
  local fh = io.open(path, "rb")
  if not fh then return end
  local content = fh:read("a")
  fh:close()
  os.remove(path)
  local id = fname:sub(1, -#".req.json" - 1)
  local resp
  local ok, req = pcall(json.decode, content)
  if not ok or type(req) ~= "table" then
    resp = { ok = false, error = "invalid request: " .. tostring(req) }
  else
    resp = dispatch(req)
  end
  resp.id = id
  local ok_enc, data = pcall(json.encode, resp)
  if not ok_enc then data = json.encode({ id = id, ok = false, error = "could not encode result: " .. tostring(data) }) end
  write_file(IPC_DIR .. "/" .. id .. ".res.json", data)
end

local last_poll = 0
local function loop()
  local now = reaper.time_precise()
  if now - last_poll >= POLL_INTERVAL then
    last_poll = now
    reaper.EnumerateFiles(IPC_DIR, -1) -- invalidate the directory cache
    local reqs, i = {}, 0
    while true do
      local f = reaper.EnumerateFiles(IPC_DIR, i)
      if not f then break end
      if f:sub(-9) == ".req.json" then reqs[#reqs + 1] = f end
      i = i + 1
    end
    table.sort(reqs) -- ids start with a timestamp, so this is FIFO
    for _, f in ipairs(reqs) do handle(f) end
  end
  reaper.defer(loop)
end

local STATUS_FILE = IPC_DIR .. "/bridge.json"

reaper.RecursiveCreateDirectory(IPC_DIR, 0)
write_file(STATUS_FILE, json.encode({ bridge_version = BRIDGE_VERSION, reaper_version = reaper.GetAppVersion(), started = os.time() }))
-- Show the script as "on" in the action list / toolbar.
local _, _, section_id, cmd_id = reaper.get_action_context()
local has_toggle = cmd_id and cmd_id > 0
if has_toggle then
  reaper.SetToggleCommandState(section_id, cmd_id, 1)
  reaper.RefreshToolbar2(section_id, cmd_id)
end

reaper.atexit(function()
  os.remove(STATUS_FILE)
  if has_toggle then
    reaper.SetToggleCommandState(section_id, cmd_id, 0)
    reaper.RefreshToolbar2(section_id, cmd_id)
  end
end)

loop()
