"""Read-only audio QC & loudness analysis tools."""

from __future__ import annotations

from typing import Any

from reaper_cli.bridge_client import eval_lua
from reaper_cli.registry import ToolRegistry
from reaper_cli.tools._helpers import ANNOT_READ_ONLY


def register(registry: ToolRegistry) -> None:

    @registry.tool(
        description=(
            "Read-only audio QC measurement for media items (LUFS-I, Peak dBFS, "
            "True Peak dBTP, clipping flag, and optional leading/trailing silence scan). "
            "Uses REAPER's CalculateNormalization on each active audio take without "
            "modifying the project or triggering render-stats dialogs. "
            "Set `track_index=-1` for all tracks, `selected_only=true` for selected items, "
            "`check_silence=true` to scan leading/trailing silence via AudioAccessor."
        ),
        annotations=ANNOT_READ_ONLY,
    )
    async def measure_items_loudness(
        track_index: int = -1,
        selected_only: bool = False,
        clip_threshold_db: float = -0.1,
        check_silence: bool = False,
        silence_threshold_db: float = -60.0,
    ) -> dict[str, Any]:
        code = r"""
            local ti_arg       = args[1]
            local sel_only     = args[2]
            local clip_thresh  = args[3]
            local check_sil    = args[4]
            local sil_thresh   = args[5]

            if not reaper.CalculateNormalization then
                error("reaper.CalculateNormalization unavailable — REAPER 6.40+ required")
            end

            local targets = {}
            local function collect_track(tr, ti)
                local _, tr_name = reaper.GetTrackName(tr)
                local n = reaper.CountTrackMediaItems(tr)
                for ii = 0, n - 1 do
                    local it = reaper.GetTrackMediaItem(tr, ii)
                    if (not sel_only) or reaper.IsMediaItemSelected(it) then
                        targets[#targets + 1] = {
                            item = it,
                            track_index = ti,
                            track_name = tr_name,
                            item_index = ii,
                        }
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

            local function measure_db(source, kind, offs, end_offs, vol_offset_db)
                local g = reaper.CalculateNormalization(source, kind, 0.0, offs, end_offs)
                if not g or g <= 0 then
                    return nil
                end
                -- REAPER returns 1.0 (no-op) for digital silence regardless of target;
                -- disambiguate true 0 dBFS from silence with a secondary target.
                if math.abs(g - 1.0) < 1e-9 then
                    local g2 = reaper.CalculateNormalization(source, kind, -20.0, offs, end_offs)
                    if not g2 or g2 <= 0 or math.abs(g2 - 1.0) < 1e-6 then
                        return nil
                    end
                end
                return -20 * math.log(g, 10) + vol_offset_db
            end

            local function scan_silence(take, sr, nch, thresh_db)
                local accessor = reaper.CreateTakeAudioAccessor(take)
                if not accessor then
                    return nil
                end
                local ok_scan, res_or_err = pcall(function()
                    local acc_start = reaper.GetAudioAccessorStartTime(accessor)
                    local acc_end   = reaper.GetAudioAccessorEndTime(accessor)
                    local dur = math.max(0, acc_end - acc_start)
                    if dur <= 0 then
                        return {
                            is_silent = true,
                            leading_silence_sec = 0.0,
                            trailing_silence_sec = 0.0,
                        }
                    end

                    local thresh_lin = 10 ^ (thresh_db / 20)
                    local block_sec = (dur <= 60.0) and 0.05 or 0.1
                    local max_samples = math.max(1, math.ceil(sr * block_sec))
                    local buf = reaper.new_array(max_samples * nch)

                    -- Forward scan for first non-silent sample
                    local found_first = false
                    local first_sound_t = acc_end
                    local cur = acc_start
                    while cur < acc_end and not found_first do
                        local read_end = math.min(acc_end, cur + block_sec)
                        local n_smp = math.max(1, math.floor((read_end - cur) * sr + 0.5))
                        if n_smp > max_samples then n_smp = max_samples end
                        buf.clear()
                        local rv = reaper.GetAudioAccessorSamples(accessor, sr, nch, cur, n_smp, buf)
                        if rv > 0 then
                            local tbl = buf.table()
                            local limit = math.min(#tbl, n_smp * nch)
                            for idx = 1, limit do
                                if math.abs(tbl[idx]) >= thresh_lin then
                                    local frame = math.floor((idx - 1) / nch)
                                    first_sound_t = cur + frame / sr
                                    found_first = true
                                    break
                                end
                            end
                        end
                        cur = read_end
                    end

                    if not found_first then
                        return {
                            is_silent = true,
                            leading_silence_sec = dur,
                            trailing_silence_sec = dur,
                        }
                    end

                    -- Backward scan for last non-silent sample
                    local found_last = false
                    local last_sound_t = acc_start
                    local cur_end = acc_end
                    while cur_end > acc_start and not found_last do
                        local read_start = math.max(acc_start, cur_end - block_sec)
                        local n_smp = math.max(1, math.floor((cur_end - read_start) * sr + 0.5))
                        if n_smp > max_samples then n_smp = max_samples end
                        buf.clear()
                        local rv = reaper.GetAudioAccessorSamples(accessor, sr, nch, read_start, n_smp, buf)
                        if rv > 0 then
                            local tbl = buf.table()
                            local limit = math.min(#tbl, n_smp * nch)
                            for idx = limit, 1, -1 do
                                if math.abs(tbl[idx]) >= thresh_lin then
                                    local frame = math.floor((idx - 1) / nch)
                                    last_sound_t = read_start + (frame + 1) / sr
                                    found_last = true
                                    break
                                end
                            end
                        end
                        cur_end = read_start
                    end

                    local lead = math.max(0.0, first_sound_t - acc_start)
                    local trail = found_last and math.max(0.0, acc_end - last_sound_t) or dur
                    return {
                        is_silent = false,
                        leading_silence_sec = lead,
                        trailing_silence_sec = trail,
                    }
                end)
                reaper.DestroyAudioAccessor(accessor)
                if not ok_scan then
                    error(res_or_err)
                end
                return res_or_err
            end

            local out_items = {}
            local audio_items = 0
            local midi_items = 0
            local clipping_count = 0
            local silent_count = 0
            local lufs_min = nil
            local lufs_max = nil
            local tp_max = nil

            for _, entry in ipairs(targets) do
                local it = entry.item
                local pos = reaper.GetMediaItemInfo_Value(it, "D_POSITION")
                local len = reaper.GetMediaItemInfo_Value(it, "D_LENGTH")
                local item_vol = reaper.GetMediaItemInfo_Value(it, "D_VOL")
                local take = reaper.GetActiveTake(it)

                if not take then
                    out_items[#out_items + 1] = {
                        track_index = entry.track_index,
                        track_name = entry.track_name,
                        item_index = entry.item_index,
                        name = "",
                        pos_sec = pos,
                        length_sec = len,
                        is_midi = false,
                        error = "no active take",
                    }
                elseif reaper.TakeIsMIDI(take) then
                    midi_items = midi_items + 1
                    out_items[#out_items + 1] = {
                        track_index = entry.track_index,
                        track_name = entry.track_name,
                        item_index = entry.item_index,
                        name = reaper.GetTakeName(take),
                        pos_sec = pos,
                        length_sec = len,
                        is_midi = true,
                    }
                else
                    audio_items = audio_items + 1
                    local take_name = reaper.GetTakeName(take)
                    local source = reaper.GetMediaItemTake_Source(take)
                    if not source then
                        out_items[#out_items + 1] = {
                            track_index = entry.track_index,
                            track_name = entry.track_name,
                            item_index = entry.item_index,
                            name = take_name,
                            pos_sec = pos,
                            length_sec = len,
                            is_midi = false,
                            error = "no media source",
                        }
                    else
                        local sr = reaper.GetMediaSourceSampleRate(source)
                        local nch = reaper.GetMediaSourceNumChannels(source)
                        local eff_vol = item_vol * math.abs(reaper.GetMediaItemTakeInfo_Value(take, "D_VOL"))
                        local vol_offset_db = (eff_vol > 0) and (20 * math.log(eff_vol, 10)) or -150

                        local offs = reaper.GetMediaItemTakeInfo_Value(take, "D_STARTOFFS")
                        local rate = reaper.GetMediaItemTakeInfo_Value(take, "D_PLAYRATE")
                        if rate <= 0 then rate = 1.0 end
                        local end_offs = offs + len * rate

                        local lufs_i = measure_db(source, 0, offs, end_offs, vol_offset_db)
                        local peak_db = measure_db(source, 2, offs, end_offs, vol_offset_db)
                        local tp_db = measure_db(source, 3, offs, end_offs, vol_offset_db)
                        local clipping = (tp_db ~= nil and tp_db >= clip_thresh)

                        if clipping then clipping_count = clipping_count + 1 end
                        if lufs_i ~= nil then
                            if lufs_min == nil or lufs_i < lufs_min then lufs_min = lufs_i end
                            if lufs_max == nil or lufs_i > lufs_max then lufs_max = lufs_i end
                        end
                        if tp_db ~= nil then
                            if tp_max == nil or tp_db > tp_max then tp_max = tp_db end
                        end

                        local sil = nil
                        if check_sil then
                            sil = scan_silence(
                                take,
                                (sr > 0) and sr or 44100,
                                (nch > 0) and nch or 1,
                                sil_thresh
                            )
                            if sil and sil.is_silent then
                                silent_count = silent_count + 1
                            end
                        elseif lufs_i == nil and peak_db == nil then
                            silent_count = silent_count + 1
                        end

                        local rec = {
                            track_index = entry.track_index,
                            track_name = entry.track_name,
                            item_index = entry.item_index,
                            name = take_name,
                            pos_sec = pos,
                            length_sec = len,
                            is_midi = false,
                            sample_rate = sr,
                            channels = nch,
                            lufs_i = lufs_i,
                            peak_db = peak_db,
                            true_peak_db = tp_db,
                            clipping = clipping,
                        }
                        if sil then
                            rec.is_silent = sil.is_silent
                            rec.leading_silence_sec = sil.leading_silence_sec
                            rec.trailing_silence_sec = sil.trailing_silence_sec
                        end
                        out_items[#out_items + 1] = rec
                    end
                end
            end

            return {
                count = #out_items,
                summary = {
                    total_items = #out_items,
                    audio_items = audio_items,
                    midi_items = midi_items,
                    clipping_count = clipping_count,
                    silent_count = silent_count,
                    lufs_i_min = lufs_min,
                    lufs_i_max = lufs_max,
                    true_peak_max = tp_max,
                },
                items = out_items,
            }
        """
        return await eval_lua(
            code,
            args=[
                track_index,
                selected_only,
                clip_threshold_db,
                check_silence,
                silence_threshold_db,
            ],
            label="measure_items_loudness",
            undo=False,
            timeout=120.0,
        )
