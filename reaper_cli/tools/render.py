"""Rendering / bouncing. Configures project render settings via
GetSetProjectInfo and triggers REAPER's render action (42230, render via most
recent settings, auto-close render dialog) — i.e. no dialog popup."""

from __future__ import annotations

from typing import Any

from reaper_cli.bridge_client import eval_lua
from reaper_cli.registry import ToolRegistry
from reaper_cli.tools._helpers import ANNOT_DESTRUCTIVE, ANNOT_READ_ONLY, ToolValueError


# REAPER RENDER_BOUNDSFLAG values:
#   0 = custom time bounds, 1 = entire project, 2 = time selection,
#   3 = project regions (all), 4 = selected media items,
#   5 = selected project regions
_BOUNDS_MAP = {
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
            "`bounds` ∈ {'entire_project','time_selection','all_regions',"
            "'selected_items','selected_regions'}. "
            "`source` ∈ {'','master','master_and_stems','stems','region_matrix',"
            "'selected_items','selected_items_via_master','selected_tracks_via_master'} "
            "(empty keeps the project's current RENDER_SETTINGS; pass 'master' if the "
            "project defaults to an empty Region Render Matrix). "
            "`file_name_pattern` uses REAPER's wildcards: e.g. '$project', "
            "'$region', '$track', '$item'. Extension comes from current render "
            "format (configure via REAPER once). Restores prior project render "
            "settings afterwards by default (`restore_settings=true`)."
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
    ) -> dict[str, Any]:
        flag = _BOUNDS_MAP.get(bounds)
        if flag is None:
            raise ToolValueError(
                f"bounds must be one of {sorted(_BOUNDS_MAP)} (got {bounds!r})"
            )
        src_flag = resolve_render_source(source)

        code = (
            r"""
            local out_dir  = args[1]
            local flag     = args[2]
            local pattern  = args[3]
            local sr       = args[4]
            local restore  = args[6]
            local src_flag = args[7]

            local prev_settings = reaper.GetSetProjectInfo(0, "RENDER_SETTINGS", 0, false)
            local eff_settings  = (src_flag >= 0) and src_flag or prev_settings
            """
            + EMPTY_MATRIX_GUARD_LUA
            + r"""
            local prev_bounds = reaper.GetSetProjectInfo(0, "RENDER_BOUNDSFLAG", 0, false)
            local _, prev_file = reaper.GetSetProjectInfo_String(0, "RENDER_FILE", "", false)
            local _, prev_pat  = reaper.GetSetProjectInfo_String(0, "RENDER_PATTERN", "", false)
            local prev_sr      = reaper.GetSetProjectInfo(0, "RENDER_SRATE", 0, false)

            reaper.RecursiveCreateDirectory(out_dir, 0)
            if src_flag >= 0 then
                reaper.GetSetProjectInfo(0, "RENDER_SETTINGS", src_flag, true)
            end
            reaper.GetSetProjectInfo(0, "RENDER_BOUNDSFLAG", flag, true)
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
            end
            if not ok_cmd then
                error(err_cmd)
            end

            return {
                output_dir = out_dir,
                bounds = args[5],
                pattern = pattern,
                sr = sr,
                source = args[8],
                render_settings = eff_settings,
                restored_settings = restore,
            }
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
