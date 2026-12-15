"""FX (add / remove / list / set param), master volume."""

from __future__ import annotations

from typing import Any

from reaper_cli.bridge_client import eval_lua
from reaper_cli.registry import ToolRegistry
from reaper_cli.tools._helpers import (
    ANNOT_DESTRUCTIVE,
    ANNOT_MUTATE_ADDITIVE,
    ANNOT_MUTATE_IDEMPOTENT,
    ANNOT_READ_ONLY,
)


def register(registry: ToolRegistry) -> None:

    @registry.tool(
        description=(
            "Add an FX plugin to a track. `fx_name` is matched the way REAPER's "
            "FX browser matches: e.g. 'ReaEQ', 'VST:Pro-Q 3', 'ReaComp'. "
            "Returns the new FX index on that track, or -1 if not found."
        ),
        annotations=ANNOT_MUTATE_ADDITIVE,
    )
    async def add_fx(track_index: int, fx_name: str) -> dict[str, Any]:
        code = r"""
            local tr = reaper.GetTrack(0, args[1])
            if not tr then error("no track at " .. args[1]) end
            local idx = reaper.TrackFX_AddByName(tr, args[2], false, -1)
            return { track = args[1], fx_index = idx, requested = args[2] }
        """
        return await eval_lua(
            code, args=[track_index, fx_name], label=f"add_fx {fx_name}"
        )

    @registry.tool(
        description="Remove an FX from a track by FX index.",
        annotations=ANNOT_DESTRUCTIVE,
    )
    async def remove_fx(track_index: int, fx_index: int) -> dict[str, Any]:
        code = r"""
            local tr = reaper.GetTrack(0, args[1])
            if not tr then error("no track at " .. args[1]) end
            local ok = reaper.TrackFX_Delete(tr, args[2])
            return { ok = ok, track = args[1], fx_index = args[2] }
        """
        return await eval_lua(code, args=[track_index, fx_index], label="remove_fx")

    @registry.tool(
        description=(
            "List FX on a track. Defaults to `include_params=false` to keep responses "
            "compact on large VST3 plugins. Set `include_params=true` (optionally with "
            "`param_filter` substring and `max_params` cap) to inspect parameter values "
            "and formatted display strings (e.g. '-6.0 dB', '120.0 Hz')."
        ),
        annotations=ANNOT_READ_ONLY,
    )
    async def list_fx(
        track_index: int,
        include_params: bool = False,
        param_filter: str = "",
        max_params: int = 100,
    ) -> list[dict[str, Any]]:
        code = r"""
            local tr = reaper.GetTrack(0, args[1])
            if not tr then error("no track at " .. args[1]) end
            local inc = args[2]
            local filt = (args[3] or ""):lower()
            local cap = args[4] or 100
            local out = {}
            local n = reaper.TrackFX_GetCount(tr)
            for i = 0, n - 1 do
                local _, name = reaper.TrackFX_GetFXName(tr, i, "")
                local enabled = reaper.TrackFX_GetEnabled(tr, i)
                local np = reaper.TrackFX_GetNumParams(tr, i)
                local params = nil
                local truncated = false
                if inc then
                    params = {}
                    for p = 0, np - 1 do
                        local _, pname = reaper.TrackFX_GetParamName(tr, i, p, "")
                        if filt == "" or string.find(pname:lower(), filt, 1, true) then
                            if cap > 0 and #params >= cap then
                                truncated = true
                                break
                            end
                            local val, mn, mx = reaper.TrackFX_GetParam(tr, i, p)
                            local norm = reaper.TrackFX_GetParamNormalized(tr, i, p)
                            local _, fmt = reaper.TrackFX_GetFormattedParamValue(tr, i, p, "")
                            params[#params + 1] = {
                                index = p,
                                name = pname,
                                value = val,
                                value_normalized = norm,
                                formatted = fmt,
                                min = mn,
                                max = mx,
                            }
                        end
                    end
                end
                out[i + 1] = {
                    index = i,
                    name = name,
                    enabled = enabled,
                    num_params = np,
                    params = params,
                    params_truncated = truncated,
                }
            end
            return out
        """
        return await eval_lua(
            code,
            args=[track_index, include_params, param_filter, max_params],
            label="list_fx",
            undo=False,
        )

    @registry.tool(
        description=(
            "Set an FX parameter. `normalized=true` (default) means `value` is in "
            "0..1. Set normalized=false to use the plugin's native units. Returns "
            "the resulting native, normalized, and formatted display values."
        ),
        annotations=ANNOT_MUTATE_IDEMPOTENT,
    )
    async def set_fx_param(
        track_index: int,
        fx_index: int,
        param_index: int,
        value: float,
        normalized: bool = True,
    ) -> dict[str, Any]:
        code = r"""
            local tr = reaper.GetTrack(0, args[1])
            if not tr then error("no track at " .. args[1]) end
            local ok
            if args[5] then
                ok = reaper.TrackFX_SetParamNormalized(tr, args[2], args[3], args[4])
            else
                ok = reaper.TrackFX_SetParam(tr, args[2], args[3], args[4])
            end
            local _, pname = reaper.TrackFX_GetParamName(tr, args[2], args[3], "")
            local val = reaper.TrackFX_GetParam(tr, args[2], args[3])
            local norm = reaper.TrackFX_GetParamNormalized(tr, args[2], args[3])
            local _, fmt = reaper.TrackFX_GetFormattedParamValue(tr, args[2], args[3], "")
            return {
                ok = ok,
                param = pname,
                set_to = args[4],
                normalized = args[5],
                value = val,
                value_normalized = norm,
                formatted = fmt,
            }
        """
        return await eval_lua(
            code,
            args=[track_index, fx_index, param_index, value, normalized],
            label=f"set_fx_param {param_index}",
        )

    @registry.tool(
        description="Bypass / enable an FX on a track.",
        annotations=ANNOT_MUTATE_IDEMPOTENT,
    )
    async def set_fx_enabled(track_index: int, fx_index: int, enabled: bool) -> dict[str, Any]:
        code = r"""
            local tr = reaper.GetTrack(0, args[1])
            if not tr then error("no track at " .. args[1]) end
            reaper.TrackFX_SetEnabled(tr, args[2], args[3])
            return { fx_index = args[2], enabled = args[3] }
        """
        return await eval_lua(
            code, args=[track_index, fx_index, enabled], label="set_fx_enabled",
        )

    @registry.tool(
        description="Set master track volume in dB. 0 = unity.",
        annotations=ANNOT_MUTATE_IDEMPOTENT,
    )
    async def set_master_volume_db(db: float) -> dict[str, Any]:
        code = r"""
            local m = reaper.GetMasterTrack(0)
            local amp = (args[1] <= -150) and 0 or (10 ^ (args[1] / 20))
            reaper.SetMediaTrackInfo_Value(m, "D_VOL", amp)
            return { master_db = args[1], amp = amp }
        """
        return await eval_lua(code, args=[db], label=f"master {db}dB")
