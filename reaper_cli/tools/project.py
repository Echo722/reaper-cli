"""Project-level read tools, multi-tab discovery, and project file management."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from reaper_cli.bridge_client import eval_lua, ignore_project_target
from reaper_cli.registry import ToolRegistry
from reaper_cli.tools._helpers import ANNOT_DESTRUCTIVE, ANNOT_READ_ONLY, ToolValueError


_PROJECT_HELPERS_LUA = r"""
    local function _project_id(p)
        if not p then return "" end
        if reaper_cli and type(reaper_cli.project_id) == "function" then
            return reaper_cli.project_id(p)
        end
        local s = tostring(p)
        local hex = s:match("0x([%da-fA-F]+)") or s:match("([%da-fA-F]+)$")
        if hex then
            return "proj:" .. hex:upper()
        end
        return "proj:" .. s
    end

    local function _norm_path(p)
        if type(p) ~= "string" or p == "" then return "" end
        local sep = package.config:sub(1, 1)
        local s = p:gsub("\\", "/")
        local unc = (s:sub(1, 2) == "//")
        s = s:gsub("/+", "/")
        if unc then s = "/" .. s end
        if #s > 1 and s:sub(-1) == "/" then
            s = s:sub(1, -2)
        end
        if sep == "\\" then
            s = s:lower()
        end
        return s
    end

    local function _basename(p)
        if type(p) ~= "string" or p == "" then return "" end
        return p:match("([^/\\]+)$") or p
    end
"""


def register(registry: ToolRegistry) -> None:

    @registry.tool(
        description=(
            "List all currently open REAPER project tabs: {tab_index, project_id, "
            "project_path, name, is_active, is_dirty, num_tracks, length_sec}. "
            "In multi-project / multi-agent workflows, call this first and pass "
            "the target's `project_path` (for saved .rpp projects) or `project_id` "
            "('proj:...', stable for the tab's lifetime including unsaved tabs) "
            "via `--project` on every subsequent CLI command."
        ),
        annotations=ANNOT_READ_ONLY,
    )
    async def list_projects() -> list[dict[str, Any]]:
        code = (
            _PROJECT_HELPERS_LUA
            + r"""
            local out = {}
            local active_proj = reaper.EnumProjects(-1, "")
            local i = 0
            while true do
                local p, fn = reaper.EnumProjects(i, "")
                if not p then break end
                fn = fn or ""
                local dirty = false
                if type(reaper.IsProjectDirty) == "function" then
                    dirty = (reaper.IsProjectDirty(p) ~= 0)
                end
                out[#out + 1] = {
                    tab_index = i,
                    project_id = _project_id(p),
                    project_path = fn,
                    name = _basename(fn),
                    is_active = (p == active_proj),
                    is_dirty = dirty,
                    num_tracks = reaper.CountTracks(p),
                    length_sec = reaper.GetProjectLength(p),
                }
                i = i + 1
            end
            return out
        """
        )
        with ignore_project_target():
            return await eval_lua(code, label="list_projects", undo=False)

    @registry.tool(
        description=(
            "Open a `.rpp` project file (or reuse its existing tab if already open) "
            "and return {project_id, project_path, tab_index, already_open, is_active}. "
            "Opens in a new project tab by default (`in_new_tab=true`) without "
            "closing existing tabs. Set `activate=false` to keep the previously "
            "active foreground tab focused after opening."
        ),
        annotations=ANNOT_DESTRUCTIVE,
    )
    async def open_project(
        path: str,
        in_new_tab: bool = True,
        activate: bool = True,
    ) -> dict[str, Any]:
        if not isinstance(path, str) or not path.strip():
            raise ToolValueError("path must be a non-empty .rpp file path")
        cleaned = path.strip()
        if not os.path.isabs(cleaned):
            candidate = Path(cleaned).expanduser()
            if candidate.exists():
                cleaned = str(candidate.resolve())

        code = (
            _PROJECT_HELPERS_LUA
            + r"""
            local req_path   = args[1]
            local in_new_tab = args[2]
            local activate   = args[3]

            local target_norm = _norm_path(req_path)
            local prev_active = reaper.EnumProjects(-1, "")

            -- 1. If already open in a tab, reuse that tab instead of duplicating it.
            local i = 0
            while true do
                local p, fn = reaper.EnumProjects(i, "")
                if not p then break end
                fn = fn or ""
                if fn ~= "" and _norm_path(fn) == target_norm then
                    if activate and p ~= prev_active and type(reaper.SelectProjectInstance) == "function" then
                        reaper.SelectProjectInstance(p)
                    end
                    local cur_active = reaper.EnumProjects(-1, "")
                    return {
                        project_id = _project_id(p),
                        project_path = fn,
                        tab_index = i,
                        already_open = true,
                        is_active = (p == cur_active),
                    }
                end
                i = i + 1
            end

            -- 2. Verify file exists BEFORE calling Main_openProject so REAPER
            --    never pops up a blocking modal error dialog on missing files.
            if type(reaper.file_exists) == "function" and not reaper.file_exists(req_path) then
                error("project file does not exist: " .. req_path)
            end

            if in_new_tab then
                -- 40859 = New project tab
                reaper.Main_OnCommand(40859, 0)
            end
            reaper.Main_openProject("noprompt:" .. req_path)

            local opened_proj, opened_fn = reaper.EnumProjects(-1, "")
            opened_fn = opened_fn or req_path

            if (not activate) and prev_active and prev_active ~= opened_proj
               and type(reaper.SelectProjectInstance) == "function" then
                -- Confirm prev_active is still open before restoring focus.
                local j = 0
                while true do
                    local p = reaper.EnumProjects(j, "")
                    if not p then break end
                    if p == prev_active then
                        reaper.SelectProjectInstance(prev_active)
                        break
                    end
                    j = j + 1
                end
            end

            local final_active = reaper.EnumProjects(-1, "")
            local tab_idx = 0
            local k = 0
            while true do
                local p = reaper.EnumProjects(k, "")
                if not p then break end
                if p == opened_proj then
                    tab_idx = k
                    break
                end
                k = k + 1
            end

            return {
                project_id = _project_id(opened_proj),
                project_path = opened_fn,
                tab_index = tab_idx,
                already_open = false,
                is_active = (opened_proj == final_active),
            }
        """
        )
        with ignore_project_target():
            return await eval_lua(
                code,
                args=[cleaned, in_new_tab, activate],
                label="open_project",
                undo=False,
            )

    @registry.tool(
        description=(
            "Get an overview of the target REAPER project: project_id, file path, "
            "dirty state, sample rate, length in seconds, play state, track count, "
            "region count, marker count, time selection. Call this first to orient yourself."
        ),
        annotations=ANNOT_READ_ONLY,
    )
    async def get_project_info() -> dict[str, Any]:
        code = (
            _PROJECT_HELPERS_LUA
            + r"""
            local proj = 0  -- current (or bridge-routed target) project
            local cur_ptr, path = reaper.EnumProjects(-1, "")
            local dirty = false
            if type(reaper.IsProjectDirty) == "function" then
                dirty = (reaper.IsProjectDirty(proj) ~= 0)
            end
            local sr = reaper.GetSetProjectInfo(proj, "PROJECT_SRATE", 0, false)
            local length = reaper.GetProjectLength(proj)
            local play_state = reaper.GetPlayState()  -- bitfield
            local ts_start, ts_end = reaper.GetSet_LoopTimeRange(false, false, 0, 0, false)
            local _, num_markers, num_regions = reaper.CountProjectMarkers(proj)
            return {
                project_id = _project_id(cur_ptr),
                project_path = path,
                is_dirty = dirty,
                sample_rate = sr,
                length_sec = length,
                num_tracks = reaper.CountTracks(proj),
                num_markers = num_markers,
                num_regions = num_regions,
                play_state = play_state,
                playing = (play_state & 1) == 1,
                recording = (play_state & 4) == 4,
                paused = (play_state & 2) == 2,
                time_selection = { start = ts_start, ["end"] = ts_end },
                cursor_pos = reaper.GetCursorPosition(),
            }
        """
        )
        return await eval_lua(code, label="get_project_info", undo=False)

    @registry.tool(
        description=(
            "List all tracks with index, name, volume (dB), pan (-1..1), mute, "
            "solo, record arm, color (RGB or null if none), item count, FX names."
        ),
        annotations=ANNOT_READ_ONLY,
    )
    async def list_tracks() -> list[dict[str, Any]]:
        code = r"""
            local out = {}
            local n = reaper.CountTracks(0)
            for i = 0, n - 1 do
                local tr = reaper.GetTrack(0, i)
                local _, name = reaper.GetTrackName(tr)
                local vol = reaper.GetMediaTrackInfo_Value(tr, "D_VOL")
                local pan = reaper.GetMediaTrackInfo_Value(tr, "D_PAN")
                local mute = reaper.GetMediaTrackInfo_Value(tr, "B_MUTE") == 1
                local solo = reaper.GetMediaTrackInfo_Value(tr, "I_SOLO") > 0
                local arm = reaper.GetMediaTrackInfo_Value(tr, "I_RECARM") == 1
                local color = reaper.GetTrackColor(tr)
                local r, g, b = reaper.ColorFromNative(color)
                local n_items = reaper.CountTrackMediaItems(tr)
                local n_fx = reaper.TrackFX_GetCount(tr)
                local fx = {}
                for j = 0, n_fx - 1 do
                    local _, fxname = reaper.TrackFX_GetFXName(tr, j, "")
                    fx[j + 1] = fxname
                end
                local depth = reaper.GetMediaTrackInfo_Value(tr, "I_FOLDERDEPTH")
                local tguid = ""
                if type(reaper.GetSetMediaTrackInfo_String) == "function" then
                    local _, g = reaper.GetSetMediaTrackInfo_String(tr, "GUID", "", false)
                    tguid = g or ""
                end
                out[i + 1] = {
                    index = i,
                    track_guid = tguid,
                    name = name,
                    volume_db = (vol > 0) and (20 * math.log(vol, 10)) or -150,
                    pan = pan,
                    muted = mute,
                    soloed = solo,
                    record_armed = arm,
                    color_rgb = (color ~= 0) and { r, g, b } or nil,
                    num_items = n_items,
                    fx = fx,
                    folder_depth = depth,  -- 1 = folder start, -1/-2... = end
                }
            end
            return out
        """
        return await eval_lua(code, label="list_tracks", undo=False)

    @registry.tool(
        description="List all regions in the project: {enum_index, index, name, start_sec, end_sec, color_rgb}.",
        annotations=ANNOT_READ_ONLY,
    )
    async def list_regions() -> list[dict[str, Any]]:
        code = r"""
            local out = {}
            local _, num_markers, num_regions = reaper.CountProjectMarkers(0)
            local total = num_markers + num_regions
            local k = 1
            for i = 0, total - 1 do
                local _, is_rgn, pos, rgnend, name, idx, color = reaper.EnumProjectMarkers3(0, i)
                if is_rgn then
                    local r, g, b = reaper.ColorFromNative(color)
                    out[k] = {
                        enum_index = i,
                        index = idx,
                        name = name,
                        start_sec = pos,
                        end_sec = rgnend,
                        color_rgb = (color ~= 0) and { r, g, b } or nil,
                    }
                    k = k + 1
                end
            end
            return out
        """
        return await eval_lua(code, label="list_regions", undo=False)

    @registry.tool(
        description="List all markers (not regions): {enum_index, index, name, time_sec, color_rgb}.",
        annotations=ANNOT_READ_ONLY,
    )
    async def list_markers() -> list[dict[str, Any]]:
        code = r"""
            local out = {}
            local _, num_markers, num_regions = reaper.CountProjectMarkers(0)
            local total = num_markers + num_regions
            local k = 1
            for i = 0, total - 1 do
                local _, is_rgn, pos, _, name, idx, color = reaper.EnumProjectMarkers3(0, i)
                if not is_rgn then
                    local r, g, b = reaper.ColorFromNative(color)
                    out[k] = {
                        enum_index = i, index = idx, name = name,
                        time_sec = pos,
                        color_rgb = (color ~= 0) and { r, g, b } or nil,
                    }
                    k = k + 1
                end
            end
            return out
        """
        return await eval_lua(code, label="list_markers", undo=False)

    @registry.tool(
        description=(
            "List media items in the project with stable `item_guid`, source slice info, "
            "and persistent cue/layer tags (`cue_id`, `layer_id`, `role`, `peak_src_sec`, "
            "`peak_timeline_sec`). Filter by `track_index` (>=0, or -1 for all tracks), "
            "`selected_only`, `item_guid`, `cue_id`, `layer_id`, `region_index` (>=0), "
            "or `region_name`."
        ),
        annotations=ANNOT_READ_ONLY,
    )
    async def list_items(
        track_index: int = -1,
        selected_only: bool = False,
        cue_id: str = "",
        layer_id: str = "",
        item_guid: str = "",
        region_index: int = -1,
        region_name: str = "",
    ) -> list[dict[str, Any]]:
        code = r"""
            local ti_arg     = args[1]
            local sel_only   = args[2]
            local filt_cue   = args[3] or ""
            local filt_layer = args[4] or ""
            local filt_guid  = args[5] or ""
            local rgn_idx    = args[6]
            local rgn_name   = args[7] or ""

            local rgn_windows = nil
            if (rgn_idx and rgn_idx >= 0) or (rgn_name ~= "") then
                rgn_windows = {}
                local _, nm, nr = reaper.CountProjectMarkers(0)
                for i = 0, nm + nr - 1 do
                    local _, is_rgn, pos, rgnend, name, idx = reaper.EnumProjectMarkers3(0, i)
                    if is_rgn then
                        local idx_ok = (not rgn_idx or rgn_idx < 0) or (idx == rgn_idx)
                        local name_ok = (rgn_name == "") or ((name or "") == rgn_name)
                        if idx_ok and name_ok then
                            rgn_windows[#rgn_windows + 1] = { pos, rgnend }
                        end
                    end
                end
                if #rgn_windows == 0 then
                    error("no region matched filter")
                end
            end

            local function overlaps_regions(pos, len)
                if not rgn_windows then return true end
                local item_end = pos + len
                for _, w in ipairs(rgn_windows) do
                    if len <= 0 then
                        if pos >= w[1] - 1e-9 and pos <= w[2] + 1e-9 then return true end
                    elseif item_end > w[1] + 1e-9 and pos < w[2] - 1e-9 then
                        return true
                    end
                end
                return false
            end

            local has_item_str = (type(reaper.GetSetMediaItemInfo_String) == "function")
            local function get_item_str(it, key)
                if not has_item_str then return "" end
                local _, val = reaper.GetSetMediaItemInfo_String(it, key, "", false)
                return val or ""
            end

            local out = {}

            local function collect_track(tr, ti)
                local _, tr_name = reaper.GetTrackName(tr)
                local n_items = reaper.CountTrackMediaItems(tr)
                for ii = 0, n_items - 1 do
                    local item = reaper.GetTrackMediaItem(tr, ii)
                    local selected = reaper.IsMediaItemSelected(item)
                    if (not sel_only) or selected then
                        local pos = reaper.GetMediaItemInfo_Value(item, "D_POSITION")
                        local len = reaper.GetMediaItemInfo_Value(item, "D_LENGTH")
                        if overlaps_regions(pos, len) then
                            local iguid = get_item_str(item, "GUID")
                            local icue = get_item_str(item, "P_EXT:reaper_cli.cue_id")
                            local ilayer = get_item_str(item, "P_EXT:reaper_cli.layer_id")
                            local irole = get_item_str(item, "P_EXT:reaper_cli.role")
                            local ipeak_s = get_item_str(item, "P_EXT:reaper_cli.peak_src_sec")
                            local irate_s = get_item_str(item, "P_EXT:reaper_cli.base_rate")
                            local ipitch_s = get_item_str(item, "P_EXT:reaper_cli.pitch_semitones")

                            local guid_ok = (filt_guid == "") or (iguid == filt_guid)
                            local cue_ok = (filt_cue == "") or (icue == filt_cue)
                            local layer_ok = (filt_layer == "") or (ilayer == filt_layer)

                            if guid_ok and cue_ok and layer_ok then
                                local muted = reaper.GetMediaItemInfo_Value(item, "B_MUTE") == 1
                                local fi = reaper.GetMediaItemInfo_Value(item, "D_FADEINLEN")
                                local fo = reaper.GetMediaItemInfo_Value(item, "D_FADEOUTLEN")
                                local item_vol = reaper.GetMediaItemInfo_Value(item, "D_VOL")

                                local take = reaper.GetActiveTake(item)
                                local name = ""
                                local is_midi = false
                                local source_file = ""
                                local eff_vol = item_vol
                                local offs = 0.0
                                local rate = 1.0
                                local base_rate = 1.0
                                local pan = 0.0
                                local b_ppitch = false
                                local pitch_semi = 0.0

                                if take then
                                    name = reaper.GetTakeName(take)
                                    is_midi = reaper.TakeIsMIDI(take)
                                    eff_vol = item_vol * math.abs(reaper.GetMediaItemTakeInfo_Value(take, "D_VOL"))
                                    offs = reaper.GetMediaItemTakeInfo_Value(take, "D_STARTOFFS")
                                    rate = reaper.GetMediaItemTakeInfo_Value(take, "D_PLAYRATE")
                                    if rate <= 0 then rate = 1.0 end
                                    pan = reaper.GetMediaItemTakeInfo_Value(take, "D_PAN")
                                    b_ppitch = (reaper.GetMediaItemTakeInfo_Value(take, "B_PPITCH") == 1)
                                    if b_ppitch then
                                        base_rate = rate
                                        pitch_semi = reaper.GetMediaItemTakeInfo_Value(take, "D_PITCH")
                                    else
                                        local ext_r = tonumber(irate_s)
                                        local ext_p = tonumber(ipitch_s)
                                        if ext_r ~= nil and ext_p ~= nil and math.abs((ext_r * (2.0 ^ (ext_p / 12.0))) - rate) < 1e-4 then
                                            base_rate = ext_r
                                            pitch_semi = ext_p
                                        else
                                            base_rate = rate
                                            pitch_semi = 0.0
                                        end
                                    end
                                    if not is_midi then
                                        local src = reaper.GetMediaItemTake_Source(take)
                                        if src then
                                            source_file = reaper.GetMediaSourceFileName(src) or ""
                                        end
                                    end
                                end

                                local rec = {
                                    item_guid = iguid,
                                    track_index = ti,
                                    track_name = tr_name,
                                    item_index = ii,
                                    name = name,
                                    pos_sec = pos,
                                    length_sec = len,
                                    end_sec = pos + len,
                                    src_start_sec = offs,
                                    src_end_sec = offs + len * rate,
                                    rate = base_rate,
                                    playrate = rate,
                                    pitch_semitones = pitch_semi,
                                    preserve_pitch = b_ppitch,
                                    pan = pan,
                                    muted = muted,
                                    selected = selected,
                                    volume_db = (eff_vol > 0) and (20 * math.log(eff_vol, 10)) or -150,
                                    fade_in_sec = fi,
                                    fade_out_sec = fo,
                                    is_midi = is_midi,
                                    source_file = source_file,
                                }
                                if icue ~= "" then rec.cue_id = icue end
                                if ilayer ~= "" then rec.layer_id = ilayer end
                                if irole ~= "" then rec.role = irole end
                                local pnum = tonumber(ipeak_s)
                                if pnum ~= nil then
                                    rec.peak_src_sec = pnum
                                    rec.peak_timeline_sec = pos + ((pnum - offs) / rate)
                                end
                                out[#out + 1] = rec
                            end
                        end
                    end
                end
            end

            if ti_arg >= 0 then
                local tr = reaper.GetTrack(0, ti_arg)
                if not tr then error("no track at index " .. ti_arg) end
                collect_track(tr, ti_arg)
            else
                local n_tracks = reaper.CountTracks(0)
                for ti = 0, n_tracks - 1 do
                    collect_track(reaper.GetTrack(0, ti), ti)
                end
            end
            return out
        """
        return await eval_lua(
            code,
            args=[
                track_index,
                selected_only,
                cue_id,
                layer_id,
                item_guid,
                region_index,
                region_name,
            ],
            label="list_items",
            undo=False,
        )

    @registry.tool(
        description="Save the target project to a specific path (.rpp). Creates parent dirs if needed.",
        annotations=ANNOT_DESTRUCTIVE,
    )
    async def save_project_as(path: str) -> dict[str, Any]:
        code = (
            _PROJECT_HELPERS_LUA
            + r"""
            local p = args[1]
            -- Make sure directory exists
            local dir = p:match("^(.*)[/\\][^/\\]+$")
            if dir then reaper.RecursiveCreateDirectory(dir, 0) end
            reaper.Main_SaveProjectEx(0, p, 0)
            local cur_ptr, actual_path = reaper.EnumProjects(-1, "")
            return {
                saved_to = p,
                project_id = _project_id(cur_ptr),
                project_path = (actual_path and actual_path ~= "") and actual_path or p,
            }
        """
        )
        return await eval_lua(code, args=[path], label="save_project_as")

    @registry.tool(
        description=(
            "Create a brand-new empty project in a new tab and switch to it. "
            "Returns {ok, num_tracks, project_id, tab_index}. Does NOT save the previous project."
        ),
        annotations=ANNOT_DESTRUCTIVE,
    )
    async def new_project() -> dict[str, Any]:
        code = (
            _PROJECT_HELPERS_LUA
            + r"""
            -- 40859 = New project tab
            reaper.Main_OnCommand(40859, 0)
            local new_proj = reaper.EnumProjects(-1, "")
            local tab_idx = 0
            local i = 0
            while true do
                local p = reaper.EnumProjects(i, "")
                if not p then break end
                if p == new_proj then
                    tab_idx = i
                    break
                end
                i = i + 1
            end
            return {
                ok = true,
                num_tracks = reaper.CountTracks(0),
                project_id = _project_id(new_proj),
                tab_index = tab_idx,
            }
        """
        )
        with ignore_project_target():
            return await eval_lua(code, label="new_project", undo=False)
