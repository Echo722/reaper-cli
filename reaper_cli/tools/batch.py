"""Batch operations: rename items/regions, batch-export regions, LUFS
normalize, apply a track template."""

from __future__ import annotations

from typing import Any

from reaper_cli.bridge_client import eval_lua
from reaper_cli.registry import ToolRegistry
from reaper_cli.tools._helpers import (
    ANNOT_DESTRUCTIVE,
    ANNOT_MUTATE_ADDITIVE,
    ANNOT_MUTATE_IDEMPOTENT,
    ToolValueError,
    clamp_rgb,
)
from reaper_cli.tools.render import (
    EMPTY_MATRIX_GUARD_LUA,
    OFFLINE_MEDIA_CHECK_LUA,
    resolve_render_source,
)


_LUA_MAGIC_CHARS = frozenset("^$()%.[]+-")
_UTF8_ANY_CHAR_SENTINEL = "__REAPER_CLI_UTF8_Q__"


def _ascii_lower(s: str) -> str:
    """Fold ASCII A-Z to a-z so Python preprocessing matches Lua's byte-level `:lower()`."""
    return "".join(ch.lower() if "A" <= ch <= "Z" else ch for ch in s)


def _compile_region_matcher(only_matching: str) -> tuple[str, str]:
    """Compile `only_matching` into ('none'|'substr'|'glob', pattern_ascii_lower).

    Plain strings use literal case-insensitive substring matching (safe on
    hyphens, '%', brackets, and Unicode); strings containing '*' or '?' are
    converted into an anchored Lua pattern where '?' expands inside Lua to
    `utf8.charpattern` (matching one full ASCII or multi-byte UTF-8 character)
    and all Lua magic chars are escaped.
    """
    if not only_matching:
        return "none", ""
    low = _ascii_lower(only_matching)
    if "*" not in low and "?" not in low:
        return "substr", low
    out = ["^"]
    for ch in low:
        if ch == "*":
            out.append(".*")
        elif ch == "?":
            out.append(_UTF8_ANY_CHAR_SENTINEL)
        elif ch in _LUA_MAGIC_CHARS:
            out.append("%" + ch)
        else:
            out.append(ch)
    out.append("$")
    return "glob", "".join(out)


# Loudness target codes accepted by reaper.CalculateNormalization (REAPER 6.40+):
#   0 = LUFS-I, 1 = RMS-I, 2 = Peak, 3 = True Peak, 4 = LUFS-M max, 5 = LUFS-S max
_NORM_KIND = {
    "LUFS-I":     0,
    "RMS-I":      1,
    "peak":       2,
    "true_peak":  3,
    "LUFS-M_max": 4,
    "LUFS-S_max": 5,
}


def register(registry: ToolRegistry) -> None:

    # ------------------------------------------------------------------
    # Renaming
    # ------------------------------------------------------------------

    @registry.tool(
        description=(
            "Rename items on a track in order. `pattern` supports tokens: "
            "$num (1-based, zero-padded to pad_width), $idx (1-based, no padding), "
            "$name (original active-take name), $track (track name). "
            "If track_index = -1, applies across ALL tracks in track-then-position order. "
            "Returns the list of renames applied."
        ),
        annotations=ANNOT_MUTATE_ADDITIVE,
    )
    async def batch_rename_items(
        pattern: str,
        track_index: int = -1,
        start_num: int = 1,
        pad_width: int = 2,
    ) -> dict[str, Any]:
        code = r"""
            local pat   = args[1]
            local ti    = args[2]
            local start = args[3]
            local pad   = args[4]

            local function format_num(n)
                local s = tostring(n)
                while #s < pad do s = "0" .. s end
                return s
            end

            local renames = {}
            local function rename_track_items(tr, t_idx)
                local _, tr_name = reaper.GetTrackName(tr)
                local n = reaper.CountTrackMediaItems(tr)
                for i = 0, n - 1 do
                    local item = reaper.GetTrackMediaItem(tr, i)
                    local take = reaper.GetActiveTake(item)
                    if take then
                        local orig = reaper.GetTakeName(take)
                        local idx = #renames + 1
                        local num = start + idx - 1
                        local tokens = {
                            num = format_num(num),
                            idx = tostring(idx),
                            name = orig,
                            track = tr_name,
                        }
                        local new = pat:gsub("%$(%a+)", function(tok)
                            return tokens[tok] or ("$" .. tok)
                        end)
                        reaper.GetSetMediaItemTakeInfo_String(take, "P_NAME", new, true)
                        renames[idx] = { track = t_idx, item = i, from = orig, to = new }
                    end
                end
            end

            if ti < 0 then
                local n = reaper.CountTracks(0)
                for ti2 = 0, n - 1 do
                    rename_track_items(reaper.GetTrack(0, ti2), ti2)
                end
            else
                local tr = reaper.GetTrack(0, ti)
                if not tr then error("no track at " .. ti) end
                rename_track_items(tr, ti)
            end
            reaper.UpdateArrange()
            return { count = #renames, renames = renames }
        """
        return await eval_lua(
            code,
            args=[pattern, track_index, start_num, pad_width],
            label="batch_rename_items",
        )

    @registry.tool(
        description=(
            "Rename ALL regions in the project in time order. Pattern tokens: "
            "$num (1-based, zero-padded to pad_width), $idx, $name (original name)."
        ),
        annotations=ANNOT_MUTATE_ADDITIVE,
    )
    async def batch_rename_regions(
        pattern: str,
        start_num: int = 1,
        pad_width: int = 2,
    ) -> dict[str, Any]:
        code = r"""
            local pat   = args[1]
            local start = args[2]
            local pad   = args[3]

            local function format_num(n)
                local s = tostring(n)
                while #s < pad do s = "0" .. s end
                return s
            end

            -- collect regions in time order
            local regions = {}
            local _, nm, nr = reaper.CountProjectMarkers(0)
            for i = 0, nm + nr - 1 do
                local _, is_rgn, pos, rgnend, name, idx, color = reaper.EnumProjectMarkers3(0, i)
                if is_rgn then
                    regions[#regions + 1] = {
                        enum_index = i, region_index = idx, pos = pos,
                        rgnend = rgnend, name = name, color = color,
                    }
                end
            end
            table.sort(regions, function(a, b) return a.pos < b.pos end)

            local renames = {}
            for k, r in ipairs(regions) do
                local num = start + k - 1
                local tokens = {
                    num = format_num(num),
                    idx = tostring(k),
                    name = r.name,
                }
                local new = pat:gsub("%$(%a+)", function(tok)
                    return tokens[tok] or ("$" .. tok)
                end)
                reaper.SetProjectMarkerByIndex2(
                    0, r.enum_index, true, r.pos, r.rgnend, r.region_index, new, r.color,
                    (new == "") and 1 or 0
                )
                renames[k] = { region_index = r.region_index, from = r.name, to = new }
            end
            return { count = #renames, renames = renames }
        """
        return await eval_lua(
            code, args=[pattern, start_num, pad_width],
            label="batch_rename_regions",
        )

    @registry.tool(
        description=(
            "Precisely rename regions using either an explicit mapping `renames` "
            "([{region_index, name}] or [{enum_index, name}]) OR an ordered list "
            "`names_in_order` (optionally with `only_unnamed=true` to fill only "
            "blank regions in timeline order). Provide exactly one of `renames` "
            "or `names_in_order`."
        ),
        annotations=ANNOT_MUTATE_IDEMPOTENT,
    )
    async def rename_regions(
        renames: list[dict[str, Any]] | None = None,
        names_in_order: list[str] | None = None,
        only_unnamed: bool = False,
    ) -> dict[str, Any]:
        if (renames is None) == (names_in_order is None):
            raise ToolValueError("Provide exactly one of `renames` or `names_in_order`.")

        code = r"""
            local mode_map = args[1]
            local entries  = args[2]
            local only_un  = args[3]

            local regions = {}
            local by_enum = {}
            local by_rgn_idx = {}
            local _, nm, nr = reaper.CountProjectMarkers(0)
            for i = 0, nm + nr - 1 do
                local _, is_rgn, pos, rgnend, name, idx, color = reaper.EnumProjectMarkers3(0, i)
                if is_rgn then
                    local rec = {
                        enum_index = i,
                        region_index = idx,
                        pos = pos,
                        rgnend = rgnend,
                        name = name or "",
                        color = color,
                    }
                    regions[#regions + 1] = rec
                    by_enum[i] = rec
                    if not by_rgn_idx[idx] then
                        by_rgn_idx[idx] = rec
                    end
                end
            end

            local applied = {}
            local matched = 0
            local skipped = 0

            if mode_map then
                for _, item in ipairs(entries) do
                    local target = nil
                    if item.enum_index ~= nil then
                        target = by_enum[item.enum_index]
                    elseif item.region_index ~= nil then
                        target = by_rgn_idx[item.region_index]
                    end
                    if target then
                        matched = matched + 1
                        local new_name = tostring(item.name or "")
                        local flags = (new_name == "") and 1 or 0
                        reaper.SetProjectMarkerByIndex2(
                            0, target.enum_index, true, target.pos, target.rgnend,
                            target.region_index, new_name, target.color, flags
                        )
                        applied[#applied + 1] = {
                            enum_index = target.enum_index,
                            region_index = target.region_index,
                            pos_sec = target.pos,
                            from = target.name,
                            to = new_name,
                        }
                        target.name = new_name
                    else
                        skipped = skipped + 1
                    end
                end
            else
                local targets = {}
                for _, r in ipairs(regions) do
                    if (not only_un) or (r.name == "") then
                        targets[#targets + 1] = r
                    end
                end
                table.sort(targets, function(a, b) return a.pos < b.pos end)
                matched = #targets
                local n = math.min(#targets, #entries)
                skipped = math.max(0, #entries - n)
                for k = 1, n do
                    local target = targets[k]
                    local new_name = tostring(entries[k] or "")
                    local flags = (new_name == "") and 1 or 0
                    reaper.SetProjectMarkerByIndex2(
                        0, target.enum_index, true, target.pos, target.rgnend,
                        target.region_index, new_name, target.color, flags
                    )
                    applied[#applied + 1] = {
                        enum_index = target.enum_index,
                        region_index = target.region_index,
                        pos_sec = target.pos,
                        from = target.name,
                        to = new_name,
                    }
                end
            end

            return {
                matched = matched,
                renamed = #applied,
                skipped = skipped,
                renames = applied,
            }
        """
        if renames is not None:
            args_payload = [True, renames, False]
        else:
            args_payload = [False, names_in_order, only_unnamed]
        return await eval_lua(
            code,
            args=args_payload,
            label="rename_regions",
        )

    # ------------------------------------------------------------------
    # Batch export regions
    # ------------------------------------------------------------------

    @registry.tool(
        description=(
            "Render project regions to individual files using the project's "
            "currently-configured render FORMAT. Filter which regions are exported "
            "with `region_indices` (list of REAPER region IDs), `region_names` "
            "(exact names), and/or `only_matching` (case-insensitive substring or "
            "'*'/'?' wildcard glob) so untouched regions are not re-rendered. "
            "`file_name_pattern` supports REAPER wildcards (default '$region'). "
            "Optional `source` overrides RENDER_SETTINGS (e.g. 'master' if the "
            "project defaults to an empty Region Render Matrix). Checks active items "
            "for offline/missing media beforehand when `check_offline_media=true`. "
            "Restores prior render settings and Region Render Matrix afterwards when "
            "`restore_settings=true` (note: when `source='region_matrix'` is used with "
            "region filtering, REAPER's `EnumRegionRenderMatrix` API does not expose "
            "per-cell mono/stereo overrides on temporarily excluded regions, so those "
            "cells restore with default track channel routing; `source='master'` leaves "
            "any existing Region Render Matrix untouched)."
        ),
        annotations=ANNOT_DESTRUCTIVE,
    )
    async def batch_export_regions(
        output_dir: str,
        file_name_pattern: str = "$region",
        only_matching: str = "",
        restore_settings: bool = True,
        source: str = "",
        region_indices: list[int] | None = None,
        region_names: list[str] | None = None,
        check_offline_media: bool = True,
    ) -> dict[str, Any]:
        if region_indices is not None and len(region_indices) == 0:
            raise ToolValueError("region_indices must not be empty when provided")
        if region_names is not None and len(region_names) == 0:
            raise ToolValueError("region_names must not be empty when provided")

        match_mode, match_pat = _compile_region_matcher(only_matching)
        src_flag = resolve_render_source(source)
        code = (
            r"""
            local out_dir    = args[1]
            local pattern    = args[2]
            local restore    = args[3]
            local src_flag   = args[4]
            local match_mode = args[6]
            local match_pat  = args[7]
            local rgn_idxs   = args[8]
            local rgn_names  = args[9]
            local chk_media  = args[10]

            local prev_settings = reaper.GetSetProjectInfo(0, "RENDER_SETTINGS", 0, false)
            local eff_settings  = (src_flag >= 0) and src_flag or prev_settings
            """
            + EMPTY_MATRIX_GUARD_LUA
            + OFFLINE_MEDIA_CHECK_LUA
            + r"""
            -- Enumerate all project regions in timeline order
            local all_regions = {}
            local unique_rgn_ids = {}
            local seen_rgn_id = {}
            local _, nm, nr = reaper.CountProjectMarkers(0)
            for i = 0, nm + nr - 1 do
                local _, is_rgn, pos, rgnend, name, idx = reaper.EnumProjectMarkers3(0, i)
                if is_rgn then
                    all_regions[#all_regions + 1] = {
                        enum_index = i,
                        region_index = idx,
                        start_sec = pos,
                        end_sec = rgnend,
                        name = name or "",
                    }
                    if not seen_rgn_id[idx] then
                        seen_rgn_id[idx] = true
                        unique_rgn_ids[#unique_rgn_ids + 1] = idx
                    end
                end
            end
            table.sort(all_regions, function(a, b) return a.start_sec < b.start_sec end)

            local has_explicit = (rgn_idxs ~= nil) or (rgn_names ~= nil)
            local has_filter   = has_explicit or (match_mode ~= "none")

            if has_filter and #all_regions == 0 then
                error("project has no regions to export")
            end

            local idx_set = nil
            if rgn_idxs ~= nil then
                idx_set = {}
                for _, id in ipairs(rgn_idxs) do idx_set[id] = false end
            end
            local name_set = nil
            if rgn_names ~= nil then
                name_set = {}
                for _, nm_req in ipairs(rgn_names) do name_set[nm_req] = false end
            end

            local lua_glob_pat = match_pat
            if match_mode == "glob" then
                local u8_pat = (utf8 and utf8.charpattern) or "."
                lua_glob_pat = match_pat:gsub("__REAPER_CLI_UTF8_Q__", function() return u8_pat end)
            end

            local matched_regions = {}
            local matched_id_set = {}
            local unmatched_id_set = {}

            for _, r in ipairs(all_regions) do
                local explicit_ok = true
                if has_explicit then
                    explicit_ok = false
                    if idx_set and idx_set[r.region_index] ~= nil then
                        idx_set[r.region_index] = true
                        explicit_ok = true
                    end
                    if name_set and name_set[r.name] ~= nil then
                        name_set[r.name] = true
                        explicit_ok = true
                    end
                end

                local pat_ok = true
                if match_mode == "substr" then
                    pat_ok = (string.find(r.name:lower(), match_pat, 1, true) ~= nil)
                elseif match_mode == "glob" then
                    pat_ok = (string.find(r.name:lower(), lua_glob_pat) ~= nil)
                end

                if explicit_ok and pat_ok then
                    matched_regions[#matched_regions + 1] = r
                    matched_id_set[r.region_index] = true
                else
                    unmatched_id_set[r.region_index] = true
                end
            end

            if idx_set then
                local missing = {}
                for _, id in ipairs(rgn_idxs) do
                    if not idx_set[id] then missing[#missing + 1] = tostring(id) end
                end
                if #missing > 0 then
                    error("requested region_indices not found in project: " .. table.concat(missing, ", "))
                end
            end
            if name_set then
                local missing = {}
                for _, nm_req in ipairs(rgn_names) do
                    if not name_set[nm_req] then missing[#missing + 1] = string.format("%q", nm_req) end
                end
                if #missing > 0 then
                    error("requested region_names not found in project: " .. table.concat(missing, ", "))
                end
            end
            if has_filter and #matched_regions == 0 then
                error("no regions matched filter")
            end

            if chk_media and #matched_regions > 0 then
                local wins = {}
                for _, r in ipairs(matched_regions) do
                    wins[#wins + 1] = { r.start_sec, r.end_sec }
                end
                _check_offline_media(wins, false)
            end

            local prev_bounds   = reaper.GetSetProjectInfo(0, "RENDER_BOUNDSFLAG", 0, false)
            local _, prev_file  = reaper.GetSetProjectInfo_String(0, "RENDER_FILE", "", false)
            local _, prev_pat   = reaper.GetSetProjectInfo_String(0, "RENDER_PATTERN", "", false)
            local prev_spos     = reaper.GetSetProjectInfo(0, "RENDER_STARTPOS", 0, false)
            local prev_epos     = reaper.GetSetProjectInfo(0, "RENDER_ENDPOS", 0, false)
            local prev_tailflag = reaper.GetSetProjectInfo(0, "RENDER_TAILFLAG", 0, false)
            local prev_tailms   = reaper.GetSetProjectInfo(0, "RENDER_TAILMS", 0, false)

            reaper.RecursiveCreateDirectory(out_dir, 0)

            -- Inspect whether the project already has custom Region Render Matrix assignments.
            -- EnumRegionRenderMatrix does not expose per-cell channel flags (mono/stereo), so if
            -- a Master export runs on a project with pre-existing matrix entries, we use the
            -- non-matrix custom-bounds path to leave the user's matrix 100% untouched.
            local has_existing_matrix = false
            if type(reaper.EnumRegionRenderMatrix) == "function" then
                for _, rgn_id in ipairs(unique_rgn_ids) do
                    if reaper.EnumRegionRenderMatrix(0, rgn_id, 0) ~= nil then
                        has_existing_matrix = true
                        break
                    end
                end
            end

            local id_collision = false
            for id, _ in pairs(matched_id_set) do
                if unmatched_id_set[id] then
                    id_collision = true
                    break
                end
            end

            local SOURCE_MASK = 1 | 2 | 8 | 32 | 64 | 128
            local eff_int = math.floor(eff_settings)
            local is_master_src = ((eff_int & SOURCE_MASK) == 0)
            local is_matrix_src = ((eff_int & 8) ~= 0)
            -- Preserve higher RENDER_SETTINGS option bits (metadata, 2nd-pass, mono-media) when setting matrix bit 8
            local matrix_render_settings = (eff_int & (~SOURCE_MASK)) | 8

            local can_use_matrix = (
                has_filter
                and (not id_collision)
                and ((is_master_src and (not has_existing_matrix)) or is_matrix_src)
                and type(reaper.SetRegionRenderMatrix) == "function"
                and type(reaper.EnumRegionRenderMatrix) == "function"
            )

            local saved_matrix = {}
            local temp_added = {}

            local function sanitize_filename_token(s)
                local cleaned = (s or ""):gsub('[\\/:*?"<>|]', "_")
                return cleaned
            end

            local ok_cmd, err_cmd = pcall(function()
                if not has_filter then
                    if src_flag >= 0 then
                        reaper.GetSetProjectInfo(0, "RENDER_SETTINGS", src_flag, true)
                    end
                    reaper.GetSetProjectInfo(0, "RENDER_BOUNDSFLAG", 3, true)  -- all regions
                    reaper.GetSetProjectInfo_String(0, "RENDER_FILE", out_dir, true)
                    reaper.GetSetProjectInfo_String(0, "RENDER_PATTERN", pattern, true)
                    reaper.Main_OnCommand(42230, 0)
                elseif can_use_matrix then
                    if is_matrix_src then
                        -- Snapshot and temporarily remove only UNMATCHED regions so matched regions keep exact channel flags
                        for _, rgn_id in ipairs(unique_rgn_ids) do
                            if not matched_id_set[rgn_id] then
                                local k = 0
                                local tracks_for_rgn = {}
                                while true do
                                    local tr = reaper.EnumRegionRenderMatrix(0, rgn_id, k)
                                    if not tr then break end
                                    tracks_for_rgn[#tracks_for_rgn + 1] = tr
                                    k = k + 1
                                end
                                if #tracks_for_rgn > 0 then
                                    saved_matrix[rgn_id] = tracks_for_rgn
                                    for _, tr in ipairs(tracks_for_rgn) do
                                        reaper.SetRegionRenderMatrix(0, rgn_id, tr, -1)
                                    end
                                end
                            else
                                if reaper.EnumRegionRenderMatrix(0, rgn_id, 0) == nil then
                                    error(string.format(
                                        "matched region_index %d has no tracks assigned in Region Render Matrix; pass source='master' or assign tracks first",
                                        rgn_id
                                    ))
                                end
                            end
                        end
                    else
                        local master_tr = reaper.GetMasterTrack(0)
                        for rgn_id, _ in pairs(matched_id_set) do
                            reaper.SetRegionRenderMatrix(0, rgn_id, master_tr, 1)
                            temp_added[#temp_added + 1] = { rgn_id, master_tr }
                        end
                    end

                    reaper.GetSetProjectInfo(0, "RENDER_SETTINGS", matrix_render_settings, true)
                    reaper.GetSetProjectInfo(0, "RENDER_BOUNDSFLAG", 3, true)
                    reaper.GetSetProjectInfo_String(0, "RENDER_FILE", out_dir, true)
                    reaper.GetSetProjectInfo_String(0, "RENDER_PATTERN", pattern, true)
                    reaper.Main_OnCommand(42230, 0)
                else
                    -- Non-matrix per-region custom-bounds path (preserves pre-existing Region Render Matrix,
                    -- handles duplicate region IDs and non-master sources, and applies region tail + filename sanitization)
                    if src_flag >= 0 then
                        reaper.GetSetProjectInfo(0, "RENDER_SETTINGS", src_flag, true)
                    end
                    -- Bit 3 (value 8) in RENDER_TAILFLAG enables tail for all-regions render in REAPER
                    local rgn_tail_sec = 0.0
                    if (math.floor(prev_tailflag) & 8) ~= 0 and prev_tailms and prev_tailms > 0 then
                        rgn_tail_sec = prev_tailms / 1000.0
                    end
                    reaper.GetSetProjectInfo(0, "RENDER_TAILFLAG", 0, true)
                    reaper.GetSetProjectInfo(0, "RENDER_BOUNDSFLAG", 0, true)
                    reaper.GetSetProjectInfo_String(0, "RENDER_FILE", out_dir, true)
                    for k, r in ipairs(matched_regions) do
                        local r_num = string.format("%02d", r.region_index)
                        local safe_name = sanitize_filename_token(r.name)
                        local tokens = {
                            region = (safe_name ~= "") and safe_name or ("region_" .. r_num),
                            regionnumber = r_num,
                            idx = tostring(k),
                        }
                        local resolved_pat = pattern:gsub("%$(%a+)", function(tok)
                            return tokens[tok] or ("$" .. tok)
                        end)
                        reaper.GetSetProjectInfo(0, "RENDER_STARTPOS", r.start_sec, true)
                        reaper.GetSetProjectInfo(0, "RENDER_ENDPOS", r.end_sec + rgn_tail_sec, true)
                        reaper.GetSetProjectInfo_String(0, "RENDER_PATTERN", resolved_pat, true)
                        reaper.Main_OnCommand(42230, 0)
                    end
                end
            end)

            -- Always restore temporary Region Render Matrix mutations
            if #temp_added > 0 or next(saved_matrix) ~= nil then
                for _, pair in ipairs(temp_added) do
                    pcall(reaper.SetRegionRenderMatrix, 0, pair[1], pair[2], -1)
                end
                for rgn_id, tr_list in pairs(saved_matrix) do
                    for _, tr in ipairs(tr_list) do
                        pcall(reaper.SetRegionRenderMatrix, 0, rgn_id, tr, 1)
                    end
                end
            end

            if restore or has_filter then
                if restore then
                    reaper.GetSetProjectInfo(0, "RENDER_SETTINGS", prev_settings, true)
                    reaper.GetSetProjectInfo(0, "RENDER_BOUNDSFLAG", prev_bounds, true)
                    reaper.GetSetProjectInfo_String(0, "RENDER_FILE", prev_file, true)
                    reaper.GetSetProjectInfo_String(0, "RENDER_PATTERN", prev_pat, true)
                    reaper.GetSetProjectInfo(0, "RENDER_STARTPOS", prev_spos, true)
                    reaper.GetSetProjectInfo(0, "RENDER_ENDPOS", prev_epos, true)
                    reaper.GetSetProjectInfo(0, "RENDER_TAILFLAG", prev_tailflag, true)
                else
                    reaper.GetSetProjectInfo(0, "RENDER_TAILFLAG", prev_tailflag, true)
                    if can_use_matrix and not is_matrix_src then
                        -- Even if restore_settings=false, don't leave RENDER_SETTINGS stuck on an empty matrix (8)
                        reaper.GetSetProjectInfo(0, "RENDER_SETTINGS", eff_settings, true)
                    end
                end
            end

            if not ok_cmd then
                error(err_cmd)
            end

            local exported = {}
            for i, r in ipairs(matched_regions) do
                exported[i] = {
                    region_index = r.region_index,
                    name = r.name,
                    start_sec = r.start_sec,
                    end_sec = r.end_sec,
                }
            end

            return {
                output_dir = out_dir,
                pattern = pattern,
                source = args[5],
                render_settings = eff_settings,
                restored_settings = restore,
                filtered = has_filter,
                total_regions = #all_regions,
                exported_count = #exported,
                exported_regions = exported,
            }
        """
        )
        return await eval_lua(
            code,
            args=[
                output_dir,
                file_name_pattern,
                restore_settings,
                src_flag,
                source or None,
                match_mode,
                match_pat,
                region_indices,
                region_names,
                check_offline_media,
            ],
            label=f"export regions -> {output_dir}",
            undo=False,
            timeout=600.0,
        )

    # ------------------------------------------------------------------
    # LUFS normalization
    # ------------------------------------------------------------------

    @registry.tool(
        description=(
            "Normalize the perceived loudness of audio items by adjusting each item's "
            "volume (D_VOL) to compensate for its active take source loudness. "
            "Doesn't modify audio data. "
            "`target_db`: e.g. -14 for streaming, -23 for broadcast EBU R128. "
            "`kind`: 'LUFS-I' (default), 'RMS-I', 'peak', 'true_peak', "
            "'LUFS-M_max', 'LUFS-S_max'. "
            "`selected_only`: true = only currently selected items; "
            "false = every item in the project. Requires REAPER 6.40+."
        ),
        annotations=ANNOT_MUTATE_IDEMPOTENT,
    )
    async def normalize_loudness(
        target_db: float = -14.0,
        kind: str = "LUFS-I",
        selected_only: bool = False,
    ) -> dict[str, Any]:
        kind_code = _NORM_KIND.get(kind)
        if kind_code is None:
            raise ToolValueError(f"kind must be one of {sorted(_NORM_KIND)} (got {kind!r})")
        code = r"""
            local target   = args[1]   -- dB
            local kind     = args[2]
            local sel_only = args[3]

            local items = {}
            if sel_only then
                local n = reaper.CountSelectedMediaItems(0)
                for i = 0, n - 1 do items[#items + 1] = reaper.GetSelectedMediaItem(0, i) end
            else
                local n_tracks = reaper.CountTracks(0)
                for ti = 0, n_tracks - 1 do
                    local tr = reaper.GetTrack(0, ti)
                    for ii = 0, reaper.CountTrackMediaItems(tr) - 1 do
                        items[#items + 1] = reaper.GetTrackMediaItem(tr, ii)
                    end
                end
            end

            if not reaper.CalculateNormalization then
                error("reaper.CalculateNormalization unavailable — REAPER 6.40+ required")
            end

            local results = {}
            for _, it in ipairs(items) do
                local take = reaper.GetActiveTake(it)
                if not take then
                    results[#results + 1] = { ok = false, reason = "no active take" }
                elseif reaper.TakeIsMIDI(take) then
                    results[#results + 1] = { ok = false, reason = "midi take" }
                else
                    local source = reaper.GetMediaItemTake_Source(take)
                    if not source then
                        results[#results + 1] = { ok = false, reason = "no media source" }
                    else
                        local offs = reaper.GetMediaItemTakeInfo_Value(take, "D_STARTOFFS")
                        local len  = reaper.GetMediaItemInfo_Value(it, "D_LENGTH")
                        local rate = reaper.GetMediaItemTakeInfo_Value(take, "D_PLAYRATE")
                        if rate <= 0 then rate = 1.0 end
                        local gain = reaper.CalculateNormalization(
                            source, kind, target, offs, offs + len * rate
                        )
                        local valid = (gain and gain > 0)
                        if valid and math.abs(gain - 1.0) < 1e-9 then
                            -- REAPER returns 1.0 (no-op) on digital silence regardless of target.
                            local probe = (math.abs(target - (-20.0)) > 1.0) and -20.0 or -10.0
                            local g2 = reaper.CalculateNormalization(
                                source, kind, probe, offs, offs + len * rate
                            )
                            if not g2 or g2 <= 0 or math.abs(g2 - 1.0) < 1e-6 then
                                valid = false
                            end
                        end
                        if valid then
                            local abs_tv = math.abs(reaper.GetMediaItemTakeInfo_Value(take, "D_VOL"))
                            local item_vol = (abs_tv > 0) and (gain / abs_tv) or gain
                            reaper.SetMediaItemInfo_Value(it, "D_VOL", item_vol)
                            results[#results + 1] = {
                                ok = true,
                                gain = gain,
                                gain_db = 20 * math.log(gain, 10),
                                item_vol = item_vol,
                            }
                        else
                            results[#results + 1] = { ok = false, reason = "silent or unreadable source" }
                        end
                    end
                end
            end
            reaper.UpdateArrange()
            local succ = 0
            for _, r in ipairs(results) do if r.ok then succ = succ + 1 end end
            return {
                processed = #results,
                successful = succ,
                target_db = target,
                kind_code = kind,
                results = results,
            }
        """
        return await eval_lua(
            code,
            args=[target_db, kind_code, selected_only],
            label=f"normalize {target_db} {kind}",
            timeout=120.0,
        )

    # ------------------------------------------------------------------
    # Template projects
    # ------------------------------------------------------------------

    @registry.tool(
        description=(
            "Build a track layout from a template. `tracks` is a list, processed "
            "in order. Each entry may contain: "
            "{name, color:[r,g,b]?, volume_db?, pan?, folder_start?:bool, "
            " folder_end?:int (1=close one, 2=close two, ...), record_armed?:bool, "
            " record_input?:int, fx?:[name,name,...]}. "
            "Appends to the current project; does not clear existing tracks. "
            "Returns the indices and names of the new tracks."
        ),
        annotations=ANNOT_MUTATE_ADDITIVE,
    )
    async def apply_template(tracks: list[dict[str, Any]]) -> dict[str, Any]:
        # Clamp RGB in Python; convert to platform-native color in Lua.
        prepared: list[dict[str, Any]] = []
        for t in tracks:
            t2 = dict(t)
            c = t2.pop("color", None)
            if c and len(c) == 3:
                t2["color_rgb"] = clamp_rgb(c[0], c[1], c[2])
            prepared.append(t2)

        code = r"""
            local specs = args[1]
            local created = {}
            local base = reaper.CountTracks(0)
            for i, spec in ipairs(specs) do
                local pos = base + i - 1
                reaper.InsertTrackAtIndex(pos, true)
                local tr = reaper.GetTrack(0, pos)
                if spec.name then
                    reaper.GetSetMediaTrackInfo_String(tr, "P_NAME", spec.name, true)
                end
                if spec.color_rgb then
                    local c = spec.color_rgb
                    if c[1] ~= 0 or c[2] ~= 0 or c[3] ~= 0 then
                        reaper.SetTrackColor(tr, reaper.ColorToNative(c[1], c[2], c[3]) | 0x1000000)
                    end
                end
                if spec.volume_db then
                    local db = spec.volume_db
                    local amp = (db <= -150) and 0 or (10 ^ (db / 20))
                    reaper.SetMediaTrackInfo_Value(tr, "D_VOL", amp)
                end
                if spec.pan then
                    reaper.SetMediaTrackInfo_Value(tr, "D_PAN",
                        math.max(-1, math.min(1, spec.pan)))
                end
                if spec.record_armed then
                    reaper.SetMediaTrackInfo_Value(tr, "I_RECARM", 1)
                end
                if spec.record_input ~= nil then
                    reaper.SetMediaTrackInfo_Value(tr, "I_RECINPUT", spec.record_input)
                end
                if spec.folder_start then
                    reaper.SetMediaTrackInfo_Value(tr, "I_FOLDERDEPTH", 1)
                elseif spec.folder_end then
                    reaper.SetMediaTrackInfo_Value(tr, "I_FOLDERDEPTH", -spec.folder_end)
                end
                if spec.fx then
                    for _, name in ipairs(spec.fx) do
                        reaper.TrackFX_AddByName(tr, name, false, -1)
                    end
                end
                created[#created + 1] = { index = pos, name = spec.name or "" }
            end
            reaper.UpdateArrange()
            return { added = #created, tracks = created }
        """
        return await eval_lua(
            code, args=[prepared], label=f"apply_template ({len(prepared)} tracks)",
        )
