"""Rendering / bouncing. Configures project render settings via
GetSetProjectInfo and triggers REAPER's render action (42230, render via most
recent settings, auto-close render dialog) — i.e. no dialog popup."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

from reaper_cli.bridge_client import eval_lua
from reaper_cli.registry import ToolRegistry
from reaper_cli.tools._helpers import ANNOT_DESTRUCTIVE, ANNOT_READ_ONLY, ToolValueError
from reaper_cli.tools._wav_utils import scale_wav_file_in_place


# REAPER RENDER_BOUNDSFLAG values:
#   0 = custom time bounds, 1 = entire project, 2 = time selection,
#   3 = project regions (all), 4 = selected media items,
#   5 = selected project regions
_BOUNDS_MAP = {
    "custom":        0,
    "entire_project": 1,
    "time_selection": 2,
    "all_regions":   3,
    "selected_items": 4,
    "selected_regions": 5,
}

# REAPER RENDER_SETTINGS bitmask values (render source):
RENDER_SOURCE_MAP = {
    "master": 0,
    "master_and_stems": 1,
    "stems": 2,
    "region_matrix": 8,
    "selected_items": 32,
    "selected_items_via_master": 64,
    "selected_tracks_via_master": 128,
}

EMPTY_MATRIX_GUARD_LUA = r"""
    if (math.floor(eff_settings) & 8) ~= 0 then
        local has_matrix_entry = false
        local _, nm, nr = reaper.CountProjectMarkers(0)
        for i = 0, nm + nr - 1 do
            local _, is_rgn, _, _, _, rgn_idx = reaper.EnumProjectMarkers3(0, i)
            if is_rgn and reaper.EnumRegionRenderMatrix(0, rgn_idx, 0) ~= nil then
                has_matrix_entry = true
                break
            end
        end
        if not has_matrix_entry then
            error("RENDER_SETTINGS is set to Region Render Matrix (8) but no tracks are assigned in the Region Render Matrix; pass source='master' or assign tracks in the matrix first.")
        end
    end
"""

OFFLINE_MEDIA_CHECK_LUA = r"""
    local function _check_offline_media(windows, selected_items_only)
        local problems = {}
        local n_tracks = reaper.CountTracks(0)

        local any_solo = false
        for ti = 0, n_tracks - 1 do
            local tr = reaper.GetTrack(0, ti)
            if (reaper.GetMediaTrackInfo_Value(tr, "I_SOLO") or 0) > 0 then
                any_solo = true
                break
            end
        end

        local folder_muted_stack = {}
        local folder_solo_stack = {}
        local depth_level = 0

        local function overlaps_any(pos, item_end)
            if not windows or #windows == 0 then
                return true
            end
            for _, w in ipairs(windows) do
                if item_end > (w[1] + 1e-9) and pos < (w[2] - 1e-9) then
                    return true
                end
            end
            return false
        end

        for ti = 0, n_tracks - 1 do
            local tr = reaper.GetTrack(0, ti)
            local self_muted = (reaper.GetMediaTrackInfo_Value(tr, "B_MUTE") == 1)
            local self_solo = ((reaper.GetMediaTrackInfo_Value(tr, "I_SOLO") or 0) > 0)
            local parent_muted = (depth_level > 0 and folder_muted_stack[depth_level]) or false
            local parent_solo = (depth_level > 0 and folder_solo_stack[depth_level]) or false
            local eff_track_muted = self_muted or parent_muted
            local eff_track_audible = (not eff_track_muted) and ((not any_solo) or self_solo or parent_solo)

            if eff_track_audible then
                local _, tr_name = reaper.GetTrackName(tr)
                local n_items = reaper.CountTrackMediaItems(tr)
                for ii = 0, n_items - 1 do
                    local it = reaper.GetTrackMediaItem(tr, ii)
                    local item_muted = (reaper.GetMediaItemInfo_Value(it, "B_MUTE") == 1)
                    local sel_ok = (not selected_items_only) or reaper.IsMediaItemSelected(it)
                    if (not item_muted) and sel_ok then
                        local pos = reaper.GetMediaItemInfo_Value(it, "D_POSITION")
                        local len = reaper.GetMediaItemInfo_Value(it, "D_LENGTH")
                        if overlaps_any(pos, pos + len) then
                            local take = reaper.GetActiveTake(it)
                            if take and not reaper.TakeIsMIDI(take) then
                                local tname = reaper.GetTakeName(take) or ""
                                local src = reaper.GetMediaItemTake_Source(take)
                                local root_src = src
                                if root_src and type(reaper.GetMediaSourceParent) == "function" then
                                    local parent = reaper.GetMediaSourceParent(root_src)
                                    if parent then root_src = parent end
                                end

                                local reason = nil
                                local fname = ""
                                if not root_src then
                                    reason = "missing PCM source"
                                else
                                    fname = reaper.GetMediaSourceFileName(root_src) or ""
                                    if fname ~= "" then
                                        if type(reaper.file_exists) == "function" and not reaper.file_exists(fname) then
                                            reason = "file not found on disk"
                                        elseif type(reaper.CF_GetMediaSourceOnline) == "function" and not reaper.CF_GetMediaSourceOnline(root_src) then
                                            reason = "media offline"
                                        else
                                            local sr = reaper.GetMediaSourceSampleRate(root_src) or 0
                                            local nch = reaper.GetMediaSourceNumChannels(root_src) or 0
                                            if sr <= 0 or nch <= 0 then
                                                reason = "media offline or unreadable"
                                            end
                                        end
                                    end
                                end

                                if reason then
                                    problems[#problems + 1] = string.format(
                                        "track[%d] %q item[%d] %q @ %.3fs (%s: %s)",
                                        ti, tr_name or "", ii, tname, pos, reason, fname ~= "" and fname or "<no-file>"
                                    )
                                end
                            end
                        end
                    end
                end
            end

            local fdepth = math.floor(reaper.GetMediaTrackInfo_Value(tr, "I_FOLDERDEPTH") or 0)
            if fdepth == 1 then
                depth_level = depth_level + 1
                folder_muted_stack[depth_level] = eff_track_muted
                folder_solo_stack[depth_level] = self_solo or parent_solo
            elseif fdepth < 0 then
                for _ = 1, -fdepth do
                    if depth_level > 0 then
                        folder_muted_stack[depth_level] = nil
                        folder_solo_stack[depth_level] = nil
                        depth_level = depth_level - 1
                    end
                end
            end
        end

        if #problems > 0 then
            error(
                "offline or missing media detected before render ("
                .. tostring(#problems)
                .. " item(s); pass check_offline_media=false to bypass): "
                .. table.concat(problems, "; ")
            )
        end
    end
"""


def resolve_render_source(source: str) -> int:
    """Validate optional render `source` string and return RENDER_SETTINGS int or -1."""
    if not source:
        return -1
    val = RENDER_SOURCE_MAP.get(source)
    if val is None:
        raise ToolValueError(
            f"source must be one of {sorted(RENDER_SOURCE_MAP)} or '' (got {source!r})"
        )
    return val


_PREVIEW_VARIANTS = ("full", "solo", "mute")
_PREVIEW_BIT_DEPTHS = frozenset({16, 24, 32})


def _wav_render_format_b64(bit_depth: int) -> str:
    """Build REAPER's base64 `RENDER_FORMAT` config blob for uncompressed WAV."""
    return base64.b64encode(bytes([0x65, 0x76, 0x61, 0x77, bit_depth, 0, 0, 0])).decode("ascii")


def register(registry: ToolRegistry) -> None:

    @registry.tool(
        description=(
            "Trigger a render using REAPER's current render-dialog settings "
            "(action 42230, auto-closes render progress). Note: REAPER modal "
            "dialogs (e.g. overwrite prompts or render-stats popups) can block "
            "completion until dismissed."
        ),
        annotations=ANNOT_DESTRUCTIVE,
    )
    async def render_with_current_settings() -> dict[str, Any]:
        # 42230 = File: Render project, using the most recent render settings, auto-close render dialog
        code = r"""
            reaper.Main_OnCommand(42230, 0)
            return { ok = true }
        """
        return await eval_lua(code, label="render", undo=False, timeout=300.0)

    @registry.tool(
        description=(
            "Render to a directory with the given bounds and file pattern. "
            "`bounds` ∈ {'custom','entire_project','time_selection','all_regions',"
            "'selected_items','selected_regions'} (when `bounds='custom'`, pass "
            "`start_sec` and `end_sec`). "
            "`source` ∈ {'','master','master_and_stems','stems','region_matrix',"
            "'selected_items','selected_items_via_master','selected_tracks_via_master'} "
            "(empty keeps the project's current RENDER_SETTINGS; pass 'master' if the "
            "project defaults to an empty Region Render Matrix). "
            "`file_name_pattern` uses REAPER's wildcards: e.g. '$project', "
            "'$region', '$track', '$item'. Extension comes from current render "
            "format (configure via REAPER once). Checks active items for offline/missing "
            "media beforehand when `check_offline_media=true`. Restores prior project "
            "render settings afterwards by default (`restore_settings=true`)."
        ),
        annotations=ANNOT_DESTRUCTIVE,
    )
    async def render(
        output_dir: str,
        bounds: str = "entire_project",
        file_name_pattern: str = "$project",
        sample_rate: int = 0,
        restore_settings: bool = True,
        source: str = "",
        start_sec: float | None = None,
        end_sec: float | None = None,
        check_offline_media: bool = True,
    ) -> dict[str, Any]:
        flag = _BOUNDS_MAP.get(bounds)
        if flag is None:
            raise ToolValueError(
                f"bounds must be one of {sorted(_BOUNDS_MAP)} (got {bounds!r})"
            )
        if bounds == "custom":
            if start_sec is None or end_sec is None:
                raise ToolValueError("bounds='custom' requires both start_sec and end_sec")
            if start_sec < 0 or end_sec <= start_sec:
                raise ToolValueError(
                    f"custom bounds require 0 <= start_sec < end_sec (got {start_sec}..{end_sec})"
                )
        elif start_sec is not None or end_sec is not None:
            raise ToolValueError("start_sec and end_sec are only valid when bounds='custom'")

        src_flag = resolve_render_source(source)

        code = (
            r"""
            local out_dir   = args[1]
            local flag      = args[2]
            local pattern   = args[3]
            local sr        = args[4]
            local restore   = args[6]
            local src_flag  = args[7]
            local start_sec = args[9]
            local end_sec   = args[10]
            local chk_media = args[11]

            local prev_settings = reaper.GetSetProjectInfo(0, "RENDER_SETTINGS", 0, false)
            local eff_settings  = (src_flag >= 0) and src_flag or prev_settings
            """
            + EMPTY_MATRIX_GUARD_LUA
            + OFFLINE_MEDIA_CHECK_LUA
            + r"""
            if chk_media and (math.floor(eff_settings) & 8) == 0 then
                local should_check = false
                local wins = nil
                local sel_only = false
                if flag == 0 and start_sec and end_sec then
                    wins = { { start_sec, end_sec } }
                    should_check = true
                elseif flag == 1 then
                    should_check = true
                elseif flag == 2 then
                    local ts_s, ts_e = reaper.GetSet_LoopTimeRange(false, false, 0, 0, false)
                    if ts_e > ts_s then
                        wins = { { ts_s, ts_e } }
                        should_check = true
                    end
                elseif flag == 3 then
                    wins = {}
                    local _, nm, nr = reaper.CountProjectMarkers(0)
                    for i = 0, nm + nr - 1 do
                        local _, is_rgn, pos, rgnend = reaper.EnumProjectMarkers3(0, i)
                        if is_rgn then wins[#wins + 1] = { pos, rgnend } end
                    end
                    should_check = (#wins > 0)
                elseif flag == 4 then
                    sel_only = true
                    should_check = true
                end
                if should_check then
                    _check_offline_media(wins, sel_only)
                end
            end

            local prev_bounds = reaper.GetSetProjectInfo(0, "RENDER_BOUNDSFLAG", 0, false)
            local _, prev_file = reaper.GetSetProjectInfo_String(0, "RENDER_FILE", "", false)
            local _, prev_pat  = reaper.GetSetProjectInfo_String(0, "RENDER_PATTERN", "", false)
            local prev_sr      = reaper.GetSetProjectInfo(0, "RENDER_SRATE", 0, false)
            local prev_spos    = reaper.GetSetProjectInfo(0, "RENDER_STARTPOS", 0, false)
            local prev_epos    = reaper.GetSetProjectInfo(0, "RENDER_ENDPOS", 0, false)

            reaper.RecursiveCreateDirectory(out_dir, 0)
            if src_flag >= 0 then
                reaper.GetSetProjectInfo(0, "RENDER_SETTINGS", src_flag, true)
            end
            reaper.GetSetProjectInfo(0, "RENDER_BOUNDSFLAG", flag, true)
            if flag == 0 and start_sec and end_sec then
                reaper.GetSetProjectInfo(0, "RENDER_STARTPOS", start_sec, true)
                reaper.GetSetProjectInfo(0, "RENDER_ENDPOS", end_sec, true)
            end
            reaper.GetSetProjectInfo_String(0, "RENDER_FILE", out_dir, true)
            reaper.GetSetProjectInfo_String(0, "RENDER_PATTERN", pattern, true)
            if sr > 0 then
                reaper.GetSetProjectInfo(0, "RENDER_SRATE", sr, true)
            end

            -- Render through last-used format (RENDER_FORMAT cfg blob is kept).
            local ok_cmd, err_cmd = pcall(reaper.Main_OnCommand, 42230, 0)

            if restore then
                reaper.GetSetProjectInfo(0, "RENDER_SETTINGS", prev_settings, true)
                reaper.GetSetProjectInfo(0, "RENDER_BOUNDSFLAG", prev_bounds, true)
                reaper.GetSetProjectInfo_String(0, "RENDER_FILE", prev_file, true)
                reaper.GetSetProjectInfo_String(0, "RENDER_PATTERN", prev_pat, true)
                reaper.GetSetProjectInfo(0, "RENDER_SRATE", prev_sr, true)
                reaper.GetSetProjectInfo(0, "RENDER_STARTPOS", prev_spos, true)
                reaper.GetSetProjectInfo(0, "RENDER_ENDPOS", prev_epos, true)
            end
            if not ok_cmd then
                error(err_cmd)
            end

            local out = {
                output_dir = out_dir,
                bounds = args[5],
                pattern = pattern,
                sr = sr,
                source = args[8],
                render_settings = eff_settings,
                restored_settings = restore,
            }
            if flag == 0 then
                out.start_sec = start_sec
                out.end_sec = end_sec
            end
            return out
        """
        )
        return await eval_lua(
            code,
            args=[
                output_dir,
                flag,
                file_name_pattern,
                sample_rate,
                bounds,
                restore_settings,
                src_flag,
                source or None,
                start_sec,
                end_sec,
                check_offline_media,
            ],
            label=f"render -> {output_dir}",
            undo=False,
            timeout=300.0,  # rendering can take a while
        )

    @registry.tool(
        description=(
            "Get the current render settings: render_settings bitmask, source name, "
            "bounds flag, output file/dir, pattern, sample rate, channels."
        ),
        annotations=ANNOT_READ_ONLY,
    )
    async def get_render_settings() -> dict[str, Any]:
        code = r"""
            local _, file = reaper.GetSetProjectInfo_String(0, "RENDER_FILE", "", false)
            local _, pat  = reaper.GetSetProjectInfo_String(0, "RENDER_PATTERN", "", false)
            local rs = reaper.GetSetProjectInfo(0, "RENDER_SETTINGS", 0, false)
            local src_names = {
                [0] = "master",
                [1] = "master_and_stems",
                [2] = "stems",
                [8] = "region_matrix",
                [32] = "selected_items",
                [64] = "selected_items_via_master",
                [128] = "selected_tracks_via_master",
            }
            return {
                render_settings = rs,
                source = src_names[rs] or "custom",
                bounds_flag = reaper.GetSetProjectInfo(0, "RENDER_BOUNDSFLAG", 0, false),
                file = file,
                pattern = pat,
                sample_rate = reaper.GetSetProjectInfo(0, "RENDER_SRATE", 0, false),
                channels = reaper.GetSetProjectInfo(0, "RENDER_CHANNELS", 0, false),
            }
        """
        return await eval_lua(code, label="get_render_settings", undo=False)

    @registry.tool(
        description=(
            "Stateless local preview bounce to uncompressed PCM WAV through the Master Mix, "
            "restoring all project render settings and mute states afterwards with zero undo "
            "pollution. Target bounds via `start_sec`+`end_sec`, `region_index`, `region_name`, "
            "or `cue_id` (plus optional `tail_sec`). "
            "Pass `variants` (subset of `['full', 'solo', 'mute']`, default `['full']`) with "
            "`focus_layer_id`, `focus_item_guids`, or `focus_track_indices` to render the "
            "full mix, the target layer soloed through bus/master FX, and the mix-minus "
            "(target layer muted) in one call. Measures each rendered WAV's post-master "
            "LUFS-I and True Peak, and optionally loudness-matches outputs to `match_lufs` "
            "(clamped by `max_true_peak_db`) while preserving transient dynamics."
        ),
        annotations=ANNOT_DESTRUCTIVE,
    )
    async def render_preview(
        output_dir: str,
        file_prefix: str = "preview",
        start_sec: float | None = None,
        end_sec: float | None = None,
        region_index: int = -1,
        region_name: str = "",
        cue_id: str = "",
        tail_sec: float = 0.0,
        variants: list[str] | None = None,
        focus_layer_id: str = "",
        focus_item_guids: list[str] | None = None,
        focus_track_indices: list[int] | None = None,
        sample_rate: int = 0,
        bit_depth: int = 24,
        match_lufs: float | None = None,
        max_true_peak_db: float = -0.5,
        check_offline_media: bool = True,
    ) -> dict[str, Any]:
        if not output_dir or not output_dir.strip():
            raise ToolValueError("output_dir must be a non-empty directory path")
        clean_prefix = (file_prefix or "").strip()
        if clean_prefix.lower().endswith(".wav"):
            clean_prefix = clean_prefix[:-4]
        if not clean_prefix:
            raise ToolValueError("file_prefix must be a non-empty filename stem")

        if (start_sec is None) != (end_sec is None):
            raise ToolValueError("provide both start_sec and end_sec, or neither")
        if start_sec is not None and end_sec is not None:
            if start_sec < 0 or end_sec <= start_sec:
                raise ToolValueError(
                    f"preview bounds require 0 <= start_sec < end_sec (got {start_sec}..{end_sec})"
                )
        if tail_sec < 0:
            raise ToolValueError(f"tail_sec must be >= 0 (got {tail_sec})")
        if bit_depth not in _PREVIEW_BIT_DEPTHS:
            raise ToolValueError(
                f"bit_depth must be one of {sorted(_PREVIEW_BIT_DEPTHS)} (got {bit_depth})"
            )

        req_variants = ["full"] if variants is None else list(variants)
        if not req_variants:
            raise ToolValueError("variants must be a non-empty list")
        dedup_variants: list[str] = []
        for v in req_variants:
            if v not in _PREVIEW_VARIANTS:
                raise ToolValueError(
                    f"variants entries must be in {list(_PREVIEW_VARIANTS)} (got {v!r})"
                )
            if v not in dedup_variants:
                dedup_variants.append(v)

        needs_focus = ("solo" in dedup_variants) or ("mute" in dedup_variants)
        has_focus = (
            bool(focus_layer_id.strip())
            or bool(focus_item_guids)
            or bool(focus_track_indices)
        )
        if needs_focus and not has_focus:
            raise ToolValueError(
                "variants 'solo'/'mute' require at least one focus selector: "
                "focus_layer_id, focus_item_guids, or focus_track_indices"
            )

        wav_fmt_b64 = _wav_render_format_b64(bit_depth)

        code = (
            OFFLINE_MEDIA_CHECK_LUA
            + r"""
            local out_dir       = args.output_dir
            local prefix        = args.file_prefix
            local req_start     = args.start_sec
            local req_end       = args.end_sec
            local rgn_idx       = args.region_index
            local rgn_name      = args.region_name or ""
            local cue_id        = args.cue_id or ""
            local tail_sec      = args.tail_sec or 0.0
            local variants      = args.variants
            local focus_layer   = args.focus_layer_id or ""
            local focus_guids   = args.focus_item_guids
            local focus_tracks  = args.focus_track_indices
            local sr            = args.sample_rate or 0
            local wav_fmt_b64   = args.wav_fmt_b64
            local chk_media     = args.check_offline_media

            local sep = package.config:sub(1, 1)
            local function join_path(a, b)
                if a:sub(-1) == "/" or a:sub(-1) == "\\" then return a .. b end
                return a .. sep .. b
            end

            local has_item_str = (type(reaper.GetSetMediaItemInfo_String) == "function")
            local function get_item_str(it, key)
                if not has_item_str then return "" end
                local _, val = reaper.GetSetMediaItemInfo_String(it, key, "", false)
                return val or ""
            end

            -- 1. Resolve preview time window [raw_start, raw_end]
            local raw_start = nil
            local raw_end   = nil
            local bounds_source = ""

            if req_start ~= nil and req_end ~= nil then
                raw_start = req_start
                raw_end = req_end
                bounds_source = "explicit"
            elseif (rgn_idx and rgn_idx >= 0) or (rgn_name ~= "") then
                local _, nm, nr = reaper.CountProjectMarkers(0)
                for i = 0, nm + nr - 1 do
                    local _, is_rgn, pos, rgnend, name, idx = reaper.EnumProjectMarkers3(0, i)
                    if is_rgn then
                        local idx_ok = (not rgn_idx or rgn_idx < 0) or (idx == rgn_idx)
                        local name_ok = (rgn_name == "") or ((name or "") == rgn_name)
                        if idx_ok and name_ok then
                            raw_start = pos
                            raw_end = rgnend
                            bounds_source = "region"
                            break
                        end
                    end
                end
                if raw_start == nil then
                    error("no region matched region_index/region_name for render_preview")
                end
            elseif cue_id ~= "" then
                local n_tr = reaper.CountTracks(0)
                for ti = 0, n_tr - 1 do
                    local tr = reaper.GetTrack(0, ti)
                    for ii = 0, reaper.CountTrackMediaItems(tr) - 1 do
                        local it = reaper.GetTrackMediaItem(tr, ii)
                        if get_item_str(it, "P_EXT:reaper_cli.cue_id") == cue_id then
                            local pos = reaper.GetMediaItemInfo_Value(it, "D_POSITION")
                            local iend = pos + reaper.GetMediaItemInfo_Value(it, "D_LENGTH")
                            if raw_start == nil or pos < raw_start then raw_start = pos end
                            if raw_end == nil or iend > raw_end then raw_end = iend end
                        end
                    end
                end
                if raw_start ~= nil then
                    bounds_source = "cue_items"
                else
                    -- Fallback: check if a region is named after cue_id
                    local _, nm, nr = reaper.CountProjectMarkers(0)
                    for i = 0, nm + nr - 1 do
                        local _, is_rgn, pos, rgnend, name = reaper.EnumProjectMarkers3(0, i)
                        if is_rgn and (name or "") == cue_id then
                            raw_start = pos
                            raw_end = rgnend
                            bounds_source = "cue_region"
                            break
                        end
                    end
                end
                if raw_start == nil then
                    error("no items or region matched cue_id " .. string.format("%q", cue_id))
                end
            else
                local ts_s, ts_e = reaper.GetSet_LoopTimeRange(false, false, 0, 0, false)
                if ts_e > ts_s then
                    raw_start = ts_s
                    raw_end = ts_e
                    bounds_source = "time_selection"
                else
                    raw_start = 0.0
                    raw_end = reaper.GetProjectLength(0)
                    bounds_source = "entire_project"
                end
            end

            local eff_start = math.max(0.0, raw_start)
            local eff_end   = raw_end + tail_sec
            if eff_end <= eff_start then
                error(string.format("resolved preview range is empty (%.6g..%.6g)", eff_start, eff_end))
            end

            if chk_media then
                _check_offline_media({ { eff_start, eff_end } }, false)
            end

            -- 2. Collect overlapping items and identify focus layer items when solo/mute is requested
            local needs_focus = false
            for _, v in ipairs(variants) do
                if v == "solo" or v == "mute" then needs_focus = true; break end
            end

            local guid_set = nil
            if focus_guids ~= nil then
                guid_set = {}
                for _, g in ipairs(focus_guids) do guid_set[g] = true end
            end
            local tr_set = nil
            if focus_tracks ~= nil then
                tr_set = {}
                for _, ti in ipairs(focus_tracks) do tr_set[ti] = true end
            end

            local overlapping = {}
            local focus_count = 0
            local n_tracks = reaper.CountTracks(0)
            for ti = 0, n_tracks - 1 do
                local tr = reaper.GetTrack(0, ti)
                for ii = 0, reaper.CountTrackMediaItems(tr) - 1 do
                    local it = reaper.GetTrackMediaItem(tr, ii)
                    local pos = reaper.GetMediaItemInfo_Value(it, "D_POSITION")
                    local len = reaper.GetMediaItemInfo_Value(it, "D_LENGTH")
                    if (pos + len) > (eff_start + 1e-9) and pos < (eff_end - 1e-9) then
                        local orig_mute = reaper.GetMediaItemInfo_Value(it, "B_MUTE")
                        local is_focus = false
                        if needs_focus then
                            local iguid = get_item_str(it, "GUID")
                            local icue = get_item_str(it, "P_EXT:reaper_cli.cue_id")
                            local ilayer = get_item_str(it, "P_EXT:reaper_cli.layer_id")
                            if guid_set and guid_set[iguid] then
                                is_focus = true
                            end
                            if (not is_focus) and focus_layer ~= "" and ilayer == focus_layer then
                                if cue_id == "" or icue == cue_id then
                                    is_focus = true
                                end
                            end
                            if (not is_focus) and tr_set and tr_set[ti] then
                                is_focus = true
                            end
                            if is_focus and orig_mute == 0 then
                                focus_count = focus_count + 1
                            end
                        end
                        overlapping[#overlapping + 1] = {
                            item = it,
                            orig_mute = orig_mute,
                            is_focus = is_focus,
                        }
                    end
                end
            end

            if needs_focus and focus_count == 0 then
                error("no active (unmuted) items in preview window matched focus selector")
            end

            local function measure_file_loudness(fpath)
                if not reaper.CalculateNormalization then
                    return {}
                end
                if type(reaper.file_exists) == "function" and not reaper.file_exists(fpath) then
                    return { exists = false }
                end
                local src = reaper.PCM_Source_CreateFromFile(fpath)
                if not src then
                    return { exists = true, readable = false }
                end
                local ok_m, metrics = pcall(function()
                    local function m_db(kind)
                        local g = reaper.CalculateNormalization(src, kind, 0.0, 0.0, 0.0)
                        if not g or g <= 0 then return nil end
                        if math.abs(g - 1.0) < 1e-9 then
                            local g2 = reaper.CalculateNormalization(src, kind, -20.0, 0.0, 0.0)
                            if not g2 or g2 <= 0 or math.abs(g2 - 1.0) < 1e-6 then
                                return nil
                            end
                        end
                        return -20.0 * (math.log(g) / math.log(10.0))
                    end
                    local lufs = m_db(0)
                    local peak = m_db(2)
                    local tp   = m_db(3)
                    local f_sr = reaper.GetMediaSourceSampleRate(src)
                    local f_ch = reaper.GetMediaSourceNumChannels(src)
                    local f_dur = reaper.GetMediaSourceLength(src)
                    return {
                        exists = true,
                        readable = true,
                        sample_rate = f_sr,
                        channels = f_ch,
                        duration_sec = f_dur,
                        is_silent = (lufs == nil and peak == nil),
                        lufs_i = lufs,
                        peak_db = peak,
                        true_peak_db = tp,
                    }
                end)
                pcall(reaper.PCM_Source_Destroy, src)
                if not ok_m then return { exists = true, readable = false, error = tostring(metrics) } end
                return metrics
            end

            -- 3. Snapshot all render settings & run preview bounce(s)
            local prev_settings  = reaper.GetSetProjectInfo(0, "RENDER_SETTINGS", 0, false)
            local prev_bounds    = reaper.GetSetProjectInfo(0, "RENDER_BOUNDSFLAG", 0, false)
            local prev_spos      = reaper.GetSetProjectInfo(0, "RENDER_STARTPOS", 0, false)
            local prev_epos      = reaper.GetSetProjectInfo(0, "RENDER_ENDPOS", 0, false)
            local prev_sr        = reaper.GetSetProjectInfo(0, "RENDER_SRATE", 0, false)
            local prev_tailflag  = reaper.GetSetProjectInfo(0, "RENDER_TAILFLAG", 0, false)
            local prev_addtoproj = reaper.GetSetProjectInfo(0, "RENDER_ADDTOPROJ", 0, false)
            local prev_norm      = reaper.GetSetProjectInfo(0, "RENDER_NORMALIZE", 0, false)
            local prev_dither    = reaper.GetSetProjectInfo(0, "RENDER_DITHER", 0, false)
            local _, prev_file   = reaper.GetSetProjectInfo_String(0, "RENDER_FILE", "", false)
            local _, prev_pat    = reaper.GetSetProjectInfo_String(0, "RENDER_PATTERN", "", false)
            local _, prev_fmt    = reaper.GetSetProjectInfo_String(0, "RENDER_FORMAT", "", false)
            local _, prev_fmt2   = reaper.GetSetProjectInfo_String(0, "RENDER_FORMAT2", "", false)

            reaper.RecursiveCreateDirectory(out_dir, 0)
            local rendered = {}

            local ok_run, err_run = xpcall(function()
                reaper.GetSetProjectInfo(0, "RENDER_SETTINGS", 0, true)      -- master mix
                reaper.GetSetProjectInfo(0, "RENDER_BOUNDSFLAG", 0, true)    -- custom time bounds
                reaper.GetSetProjectInfo(0, "RENDER_STARTPOS", eff_start, true)
                reaper.GetSetProjectInfo(0, "RENDER_ENDPOS", eff_end, true)
                reaper.GetSetProjectInfo(0, "RENDER_TAILFLAG", 0, true)
                reaper.GetSetProjectInfo(0, "RENDER_ADDTOPROJ", 0, true)
                reaper.GetSetProjectInfo(0, "RENDER_NORMALIZE", 0, true)     -- keep true mix levels across full/solo/mute
                reaper.GetSetProjectInfo(0, "RENDER_DITHER", 0, true)
                reaper.GetSetProjectInfo_String(0, "RENDER_FILE", out_dir, true)
                reaper.GetSetProjectInfo_String(0, "RENDER_FORMAT", wav_fmt_b64, true)
                reaper.GetSetProjectInfo_String(0, "RENDER_FORMAT2", "", true)
                if sr > 0 then
                    reaper.GetSetProjectInfo(0, "RENDER_SRATE", sr, true)
                end

                local single_full = (#variants == 1 and variants[1] == "full")

                for idx, v in ipairs(variants) do
                    reaper.PreventUIRefresh(1)
                    for _, entry in ipairs(overlapping) do
                        local m = entry.orig_mute
                        if v == "solo" then
                            m = entry.is_focus and entry.orig_mute or 1
                        elseif v == "mute" then
                            m = entry.is_focus and 1 or entry.orig_mute
                        end
                        reaper.SetMediaItemInfo_Value(entry.item, "B_MUTE", m)
                    end
                    reaper.PreventUIRefresh(-1)
                    reaper.UpdateArrange()

                    local stem = single_full and prefix or (prefix .. "_" .. v)
                    local target_wav = join_path(out_dir, stem .. ".wav")
                    -- Remove existing preview file beforehand so REAPER never triggers an overwrite dialog;
                    -- abort if locked on disk rather than risking a modal popup.
                    if type(reaper.file_exists) == "function" and reaper.file_exists(target_wav) then
                        pcall(os.remove, target_wav)
                        if reaper.file_exists(target_wav) then
                            error("cannot overwrite existing preview file (file may be locked by another process): " .. target_wav)
                        end
                    else
                        pcall(os.remove, target_wav)
                    end

                    reaper.GetSetProjectInfo_String(0, "RENDER_PATTERN", stem, true)
                    reaper.Main_OnCommand(42230, 0)

                    local metrics = measure_file_loudness(target_wav)
                    if metrics.exists == false or metrics.readable == false then
                        error(string.format(
                            "render_preview did not produce a readable WAV for variant %q at %s",
                            v, target_wav
                        ))
                    end
                    metrics.variant = v
                    metrics.file_path = target_wav
                    rendered[idx] = metrics
                end
            end, debug.traceback)

            -- Unconditionally restore item mute states and render settings
            reaper.PreventUIRefresh(1)
            for _, entry in ipairs(overlapping) do
                pcall(reaper.SetMediaItemInfo_Value, entry.item, "B_MUTE", entry.orig_mute)
            end
            reaper.PreventUIRefresh(-1)
            reaper.UpdateArrange()

            reaper.GetSetProjectInfo(0, "RENDER_SETTINGS", prev_settings, true)
            reaper.GetSetProjectInfo(0, "RENDER_BOUNDSFLAG", prev_bounds, true)
            reaper.GetSetProjectInfo(0, "RENDER_STARTPOS", prev_spos, true)
            reaper.GetSetProjectInfo(0, "RENDER_ENDPOS", prev_epos, true)
            reaper.GetSetProjectInfo(0, "RENDER_SRATE", prev_sr, true)
            reaper.GetSetProjectInfo(0, "RENDER_TAILFLAG", prev_tailflag, true)
            reaper.GetSetProjectInfo(0, "RENDER_ADDTOPROJ", prev_addtoproj, true)
            reaper.GetSetProjectInfo(0, "RENDER_NORMALIZE", prev_norm, true)
            reaper.GetSetProjectInfo(0, "RENDER_DITHER", prev_dither, true)
            reaper.GetSetProjectInfo_String(0, "RENDER_FILE", prev_file, true)
            reaper.GetSetProjectInfo_String(0, "RENDER_PATTERN", prev_pat, true)
            reaper.GetSetProjectInfo_String(0, "RENDER_FORMAT", prev_fmt, true)
            reaper.GetSetProjectInfo_String(0, "RENDER_FORMAT2", prev_fmt2, true)

            if not ok_run then
                error(err_run, 0)
            end

            return {
                output_dir = out_dir,
                bounds_source = bounds_source,
                start_sec = eff_start,
                end_sec = eff_end,
                duration_sec = eff_end - eff_start,
                focus_items_matched = needs_focus and focus_count or nil,
                restored_settings = true,
                files = rendered,
            }
        """
        )

        result = await eval_lua(
            code,
            args={
                "output_dir": output_dir,
                "file_prefix": clean_prefix,
                "start_sec": start_sec,
                "end_sec": end_sec,
                "region_index": region_index,
                "region_name": region_name.strip(),
                "cue_id": cue_id.strip(),
                "tail_sec": tail_sec,
                "variants": dedup_variants,
                "focus_layer_id": focus_layer_id.strip(),
                "focus_item_guids": focus_item_guids,
                "focus_track_indices": focus_track_indices,
                "sample_rate": sample_rate,
                "wav_fmt_b64": wav_fmt_b64,
                "check_offline_media": check_offline_media,
            },
            label=f"render_preview ({clean_prefix})",
            undo=False,
            timeout=300.0,
        )

        if match_lufs is not None and isinstance(result, dict):
            for entry in result.get("files") or []:
                raw_lufs = entry.get("lufs_i")
                fpath_str = entry.get("file_path")
                if raw_lufs is None or not fpath_str:
                    entry["loudness_matched"] = False
                    continue
                wav_path = Path(fpath_str)
                if not wav_path.is_file():
                    entry["loudness_matched"] = False
                    continue
                desired_db = float(match_lufs) - float(raw_lufs)
                applied_db = desired_db
                clamped = False
                raw_tp = entry.get("true_peak_db")
                if raw_tp is not None and (float(raw_tp) + desired_db) > max_true_peak_db:
                    applied_db = float(max_true_peak_db) - float(raw_tp)
                    clamped = True
                scale_wav_file_in_place(wav_path, applied_db)
                entry["raw_lufs_i"] = raw_lufs
                entry["raw_true_peak_db"] = raw_tp
                entry["applied_gain_db"] = round(applied_db, 4)
                entry["gain_clamped_by_peak"] = clamped
                entry["lufs_i"] = round(float(raw_lufs) + applied_db, 4)
                if raw_tp is not None:
                    entry["true_peak_db"] = round(float(raw_tp) + applied_db, 4)
                entry["loudness_matched"] = True
            result["match_lufs"] = match_lufs

        return result
