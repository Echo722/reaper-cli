"""Time selection, transport, audio item insertion, item move/split/glue/fade, record input."""

from __future__ import annotations

import math
import re
from typing import Any

from reaper_cli.bridge_client import eval_lua
from reaper_cli.registry import ToolRegistry
from reaper_cli.tools._helpers import (
    ANNOT_MUTATE_ADDITIVE,
    ANNOT_MUTATE_IDEMPOTENT,
    ToolValueError,
)


_PREVIEW_SENTINELS = ("__preview_", "do_not_insert")
_NEGATIVE_POS_POLICIES = frozenset({"shift_group", "clamp", "error"})
_AUDIO_ITEM_KEYS = frozenset({
    "file_path",
    "path",
    "track_index",
    "track_name",
    "pos_sec",
    "sync_at_sec",
    "offset_sec",
    "src_start_sec",
    "start_offs_sec",
    "src_end_sec",
    "peak_src_sec",
    "peak_rel_sec",
    "gain_db",
    "pan",
    "pitch_semitones",
    "rate",
    "preserve_pitch",
    "fade_in_sec",
    "fade_out_sec",
    "fade_in_shape",
    "fade_out_shape",
    "take_name",
    "name",
    "muted",
})


def _item_float(idx: int, field: str, val: Any) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ToolValueError(f"items[{idx}].{field} must be a number, got {type(val).__name__}")
    f = float(val)
    if not math.isfinite(f):
        raise ToolValueError(f"items[{idx}].{field} must be finite, got {val!r}")
    return f


def _item_int(idx: int, field: str, val: Any) -> int:
    if isinstance(val, bool):
        raise ToolValueError(f"items[{idx}].{field} must be an integer, got bool")
    if isinstance(val, int):
        return val
    if isinstance(val, float) and val.is_integer():
        return int(val)
    raise ToolValueError(f"items[{idx}].{field} must be an integer, got {type(val).__name__}")


def _item_bool(idx: int, field: str, val: Any) -> bool:
    if not isinstance(val, bool):
        raise ToolValueError(f"items[{idx}].{field} must be a boolean, got {type(val).__name__}")
    return val


def _prepare_audio_item(idx: int, raw: Any, *, allow_preview: bool) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ToolValueError(f"items[{idx}] must be an object, got {type(raw).__name__}")

    unknown = set(raw) - _AUDIO_ITEM_KEYS
    if unknown:
        raise ToolValueError(
            f"items[{idx}] has unknown field(s): {', '.join(sorted(unknown))}"
        )

    has_fp = "file_path" in raw and raw["file_path"] is not None
    has_p = "path" in raw and raw["path"] is not None
    if has_fp and has_p:
        raise ToolValueError(f"items[{idx}]: provide either 'file_path' or 'path', not both")
    file_path = raw.get("file_path") if has_fp else raw.get("path")
    if not isinstance(file_path, str) or not file_path.strip():
        raise ToolValueError(f"items[{idx}].file_path must be a non-empty string")

    if not allow_preview:
        lowered = file_path.lower()
        for sentinel in _PREVIEW_SENTINELS:
            if sentinel in lowered:
                raise ToolValueError(
                    f"items[{idx}]: refused preview/temporary audio file {file_path!r} "
                    f"(matched {sentinel!r}); pass the full-quality source file or set "
                    "allow_preview=true"
                )

    has_ti = raw.get("track_index") is not None
    has_tn = raw.get("track_name") is not None
    if has_ti == has_tn:
        raise ToolValueError(
            f"items[{idx}]: provide exactly one of 'track_index' or 'track_name'"
        )
    track_index: int | None = None
    track_name: str | None = None
    if has_ti:
        track_index = _item_int(idx, "track_index", raw["track_index"])
        if track_index < 0:
            raise ToolValueError(f"items[{idx}].track_index must be >= 0 (got {track_index})")
    else:
        raw_tn = raw["track_name"]
        if not isinstance(raw_tn, str) or not raw_tn.strip():
            raise ToolValueError(f"items[{idx}].track_name must be a non-empty string")
        track_name = raw_tn

    if raw.get("src_start_sec") is not None and raw.get("start_offs_sec") is not None:
        raise ToolValueError(
            f"items[{idx}]: provide at most one of 'src_start_sec' or 'start_offs_sec'"
        )
    raw_src_start = (
        raw["src_start_sec"]
        if raw.get("src_start_sec") is not None
        else raw.get("start_offs_sec")
    )
    src_start_sec = 0.0 if raw_src_start is None else _item_float(idx, "src_start_sec", raw_src_start)
    if src_start_sec < 0.0:
        raise ToolValueError(f"items[{idx}].src_start_sec must be >= 0 (got {src_start_sec})")

    src_end_sec: float | None = None
    if raw.get("src_end_sec") is not None:
        src_end_sec = _item_float(idx, "src_end_sec", raw["src_end_sec"])
        if src_end_sec <= src_start_sec:
            raise ToolValueError(
                f"items[{idx}].src_end_sec ({src_end_sec}) must be > src_start_sec ({src_start_sec})"
            )

    peak_src_sec: float | None = None
    if raw.get("peak_src_sec") is not None:
        peak_src_sec = _item_float(idx, "peak_src_sec", raw["peak_src_sec"])
    peak_rel_sec: float | None = None
    if raw.get("peak_rel_sec") is not None:
        peak_rel_sec = _item_float(idx, "peak_rel_sec", raw["peak_rel_sec"])

    if peak_src_sec is not None and peak_rel_sec is not None:
        raise ToolValueError(
            f"items[{idx}]: provide at most one of 'peak_src_sec' or 'peak_rel_sec', not both"
        )
    if peak_src_sec is not None:
        if peak_src_sec < src_start_sec - 1e-6:
            raise ToolValueError(
                f"items[{idx}].peak_src_sec ({peak_src_sec}) must be >= src_start_sec ({src_start_sec})"
            )
        if src_end_sec is not None and peak_src_sec > src_end_sec + 1e-4:
            raise ToolValueError(
                f"items[{idx}].peak_src_sec ({peak_src_sec}) must be <= src_end_sec ({src_end_sec})"
            )
    if peak_rel_sec is not None:
        if peak_rel_sec < 0.0:
            raise ToolValueError(f"items[{idx}].peak_rel_sec must be >= 0 (got {peak_rel_sec})")
        if src_end_sec is not None and peak_rel_sec > (src_end_sec - src_start_sec) + 1e-4:
            raise ToolValueError(
                f"items[{idx}].peak_rel_sec ({peak_rel_sec}) exceeds slice duration "
                f"({src_end_sec - src_start_sec:.6g}s); pass 'peak_src_sec' for absolute source timestamps"
            )

    pos_sec: float | None = None
    if raw.get("pos_sec") is not None:
        pos_sec = _item_float(idx, "pos_sec", raw["pos_sec"])
        if pos_sec < 0.0:
            raise ToolValueError(f"items[{idx}].pos_sec must be >= 0 (got {pos_sec})")

    item_sync_sec: float | None = None
    if raw.get("sync_at_sec") is not None:
        item_sync_sec = _item_float(idx, "sync_at_sec", raw["sync_at_sec"])

    if pos_sec is not None and (
        peak_src_sec is not None or peak_rel_sec is not None or item_sync_sec is not None
    ):
        raise ToolValueError(
            f"items[{idx}]: 'pos_sec' cannot be combined with 'peak_src_sec', 'peak_rel_sec', or 'sync_at_sec'"
        )

    offset_sec = 0.0 if raw.get("offset_sec") is None else _item_float(idx, "offset_sec", raw["offset_sec"])
    gain_db = 0.0 if raw.get("gain_db") is None else _item_float(idx, "gain_db", raw["gain_db"])
    pan_raw = 0.0 if raw.get("pan") is None else _item_float(idx, "pan", raw["pan"])
    pan = max(-1.0, min(1.0, pan_raw))

    pitch_semitones = (
        0.0 if raw.get("pitch_semitones") is None else _item_float(idx, "pitch_semitones", raw["pitch_semitones"])
    )
    rate = 1.0 if raw.get("rate") is None else _item_float(idx, "rate", raw["rate"])
    if rate <= 0.0:
        raise ToolValueError(f"items[{idx}].rate must be > 0 (got {rate})")

    preserve_pitch = (
        False if raw.get("preserve_pitch") is None else _item_bool(idx, "preserve_pitch", raw["preserve_pitch"])
    )

    fade_in_sec = 0.0 if raw.get("fade_in_sec") is None else _item_float(idx, "fade_in_sec", raw["fade_in_sec"])
    fade_out_sec = 0.0 if raw.get("fade_out_sec") is None else _item_float(idx, "fade_out_sec", raw["fade_out_sec"])
    if fade_in_sec < 0.0:
        raise ToolValueError(f"items[{idx}].fade_in_sec must be >= 0 (got {fade_in_sec})")
    if fade_out_sec < 0.0:
        raise ToolValueError(f"items[{idx}].fade_out_sec must be >= 0 (got {fade_out_sec})")

    fade_in_shape: int | None = None
    if raw.get("fade_in_shape") is not None:
        fade_in_shape = _item_int(idx, "fade_in_shape", raw["fade_in_shape"])
        if not (0 <= fade_in_shape <= 6):
            raise ToolValueError(f"items[{idx}].fade_in_shape must be in 0..6 (got {fade_in_shape})")

    fade_out_shape: int | None = None
    if raw.get("fade_out_shape") is not None:
        fade_out_shape = _item_int(idx, "fade_out_shape", raw["fade_out_shape"])
        if not (0 <= fade_out_shape <= 6):
            raise ToolValueError(f"items[{idx}].fade_out_shape must be in 0..6 (got {fade_out_shape})")

    if raw.get("take_name") is not None and raw.get("name") is not None:
        raise ToolValueError(f"items[{idx}]: provide at most one of 'take_name' or 'name'")
    raw_take_name = raw["take_name"] if raw.get("take_name") is not None else raw.get("name")
    if raw_take_name is not None and not isinstance(raw_take_name, str):
        raise ToolValueError(f"items[{idx}].take_name must be a string")
    default_basename = re.split(r"[/\\]", file_path.rstrip("/\\"))[-1] or "Audio"
    take_name = raw_take_name if (raw_take_name and raw_take_name != "") else default_basename

    muted = False if raw.get("muted") is None else _item_bool(idx, "muted", raw["muted"])

    spec: dict[str, Any] = {
        "file_path": file_path,
        "src_start_sec": src_start_sec,
        "offset_sec": offset_sec,
        "gain_db": gain_db,
        "pan": pan,
        "pitch_semitones": pitch_semitones,
        "rate": rate,
        "preserve_pitch": preserve_pitch,
        "fade_in_sec": fade_in_sec,
        "fade_out_sec": fade_out_sec,
        "take_name": take_name,
        "muted": muted,
    }
    if track_index is not None:
        spec["track_index"] = track_index
    if track_name is not None:
        spec["track_name"] = track_name
    if src_end_sec is not None:
        spec["src_end_sec"] = src_end_sec
    if peak_src_sec is not None:
        spec["peak_src_sec"] = peak_src_sec
    if peak_rel_sec is not None:
        spec["peak_rel_sec"] = peak_rel_sec
    if pos_sec is not None:
        spec["pos_sec"] = pos_sec
    if item_sync_sec is not None:
        spec["sync_at_sec"] = item_sync_sec
    if fade_in_shape is not None:
        spec["fade_in_shape"] = fade_in_shape
    if fade_out_shape is not None:
        spec["fade_out_shape"] = fade_out_shape
    return spec


def register(registry: ToolRegistry) -> None:

    # --- transport -----------------------------------------------------------

    @registry.tool(
        description="Start playback from the edit cursor.",
        annotations=ANNOT_MUTATE_IDEMPOTENT,
    )
    async def play() -> dict[str, Any]:
        return await eval_lua(
            "reaper.OnPlayButton(); return { ok = true }",
            label="play", undo=False,
        )

    @registry.tool(
        description="Stop playback or recording.",
        annotations=ANNOT_MUTATE_IDEMPOTENT,
    )
    async def stop() -> dict[str, Any]:
        return await eval_lua(
            "reaper.OnStopButton(); return { ok = true }",
            label="stop", undo=False,
        )

    @registry.tool(
        description="Start recording on all armed tracks.",
        annotations=ANNOT_MUTATE_ADDITIVE,
    )
    async def record() -> dict[str, Any]:
        return await eval_lua(
            "reaper.CSurf_OnRecord(); return { ok = true }",
            label="record", undo=False,
        )

    @registry.tool(
        description="Move the edit cursor to `time_sec`.",
        annotations=ANNOT_MUTATE_IDEMPOTENT,
    )
    async def set_cursor(time_sec: float) -> dict[str, Any]:
        code = r"""
            reaper.SetEditCurPos(args[1], true, false)
            return { cursor = args[1] }
        """
        return await eval_lua(code, args=[time_sec], label="set_cursor", undo=False)

    # --- time selection ------------------------------------------------------

    @registry.tool(
        description="Set the time selection (loop range) in seconds.",
        annotations=ANNOT_MUTATE_IDEMPOTENT,
    )
    async def set_time_selection(start_sec: float, end_sec: float) -> dict[str, Any]:
        code = r"""
            reaper.GetSet_LoopTimeRange(true, false, args[1], args[2], false)
            return { start = args[1], ["end"] = args[2] }
        """
        return await eval_lua(code, args=[start_sec, end_sec], label="set_time_selection")

    @registry.tool(
        description="Clear the time selection.",
        annotations=ANNOT_MUTATE_IDEMPOTENT,
    )
    async def clear_time_selection() -> dict[str, Any]:
        code = "reaper.GetSet_LoopTimeRange(true, false, 0, 0, false); return { cleared = true }"
        return await eval_lua(code, label="clear_time_selection")

    # --- items ---------------------------------------------------------------

    @registry.tool(
        description=(
            "Split every item that crosses `time_sec` at that time. If "
            "`selected_only` is true, only split currently-selected items. "
            "Returns count of items created."
        ),
        annotations=ANNOT_MUTATE_ADDITIVE,
    )
    async def split_items_at_time(time_sec: float, selected_only: bool = False) -> dict[str, Any]:
        code = r"""
            local t = args[1]
            local sel_only = args[2]
            local created = 0
            local n_tracks = reaper.CountTracks(0)
            for ti = 0, n_tracks - 1 do
                local tr = reaper.GetTrack(0, ti)
                local n_items = reaper.CountTrackMediaItems(tr)
                for ii = n_items - 1, 0, -1 do  -- reverse so SplitMediaItem indices remain valid
                    local item = reaper.GetTrackMediaItem(tr, ii)
                    if (not sel_only) or reaper.IsMediaItemSelected(item) then
                        local pos = reaper.GetMediaItemInfo_Value(item, "D_POSITION")
                        local len = reaper.GetMediaItemInfo_Value(item, "D_LENGTH")
                        if pos < t and (pos + len) > t then
                            reaper.SplitMediaItem(item, t)
                            created = created + 1
                        end
                    end
                end
            end
            return { split_count = created, at = t }
        """
        return await eval_lua(code, args=[time_sec, selected_only], label="split_at_cursor")

    @registry.tool(
        description="Shift the position of all currently selected items by `delta_sec` seconds.",
        annotations=ANNOT_MUTATE_ADDITIVE,
    )
    async def move_selected_items(delta_sec: float) -> dict[str, Any]:
        code = r"""
            local d = args[1]
            local n = reaper.CountSelectedMediaItems(0)
            for i = 0, n - 1 do
                local item = reaper.GetSelectedMediaItem(0, i)
                local pos = reaper.GetMediaItemInfo_Value(item, "D_POSITION")
                reaper.SetMediaItemInfo_Value(item, "D_POSITION", pos + d)
            end
            return { moved = n, delta = d }
        """
        return await eval_lua(code, args=[delta_sec], label=f"move_selected {delta_sec}s")

    @registry.tool(
        description=(
            "Set fade-in and fade-out (seconds) on every selected media item. "
            "Pass -1 for either to leave it unchanged."
        ),
        annotations=ANNOT_MUTATE_IDEMPOTENT,
    )
    async def set_selected_item_fades(fade_in_sec: float = -1, fade_out_sec: float = -1) -> dict[str, Any]:
        code = r"""
            local fi, fo = args[1], args[2]
            local n = reaper.CountSelectedMediaItems(0)
            for i = 0, n - 1 do
                local item = reaper.GetSelectedMediaItem(0, i)
                if fi >= 0 then
                    reaper.SetMediaItemInfo_Value(item, "D_FADEINLEN", fi)
                end
                if fo >= 0 then
                    reaper.SetMediaItemInfo_Value(item, "D_FADEOUTLEN", fo)
                end
            end
            return { affected = n }
        """
        return await eval_lua(code, args=[fade_in_sec, fade_out_sec], label="set_fades")

    @registry.tool(
        description=(
            "Glue (consolidate) currently selected items. Each contiguous group "
            "on a track becomes one item. Useful after a lot of editing."
        ),
        annotations=ANNOT_MUTATE_ADDITIVE,
    )
    async def glue_selected_items() -> dict[str, Any]:
        # 41588 = Item: Glue items
        code = r"""
            reaper.Main_OnCommand(41588, 0)
            return { ok = true, selected_count = reaper.CountSelectedMediaItems(0) }
        """
        return await eval_lua(code, label="glue_items")

    @registry.tool(
        description=(
            "Set the record input for a track (`I_RECINPUT` bitmask): "
            "-1 = no input (none), 0..N-1 = mono audio input, "
            "1024+ch = stereo audio pair starting at ch, "
            "6112 (4096 | (63 << 5)) = MIDI all devices / all channels, "
            "4096 | (dev << 5) | ch = specific MIDI device and channel (0 = all channels)."
        ),
        annotations=ANNOT_MUTATE_IDEMPOTENT,
    )
    async def set_record_input(track_index: int, input: int) -> dict[str, Any]:
        code = r"""
            local tr = reaper.GetTrack(0, args[1])
            if not tr then error("no track at " .. args[1]) end
            reaper.SetMediaTrackInfo_Value(tr, "I_RECINPUT", args[2])
            return { track = args[1], input = args[2] }
        """
        return await eval_lua(code, args=[track_index, input], label="set_record_input")

    @registry.tool(
        description=(
            "Select items on a track by index range. Pass start=-1, end=-1 to "
            "select all items on the track. `replace` = clear other selections first."
        ),
        annotations=ANNOT_MUTATE_IDEMPOTENT,
    )
    async def select_items_on_track(
        track_index: int,
        start_item: int = -1,
        end_item: int = -1,
        replace: bool = True,
    ) -> dict[str, Any]:
        code = r"""
            local ti, s, e, rep = args[1], args[2], args[3], args[4]
            local tr = reaper.GetTrack(0, ti)
            if not tr then error("no track at " .. ti) end
            if rep then
                reaper.SelectAllMediaItems(0, false)
            end
            local n = reaper.CountTrackMediaItems(tr)
            if s < 0 then s = 0 end
            if e < 0 or e >= n then e = n - 1 end
            for i = s, e do
                reaper.SetMediaItemSelected(reaper.GetTrackMediaItem(tr, i), true)
            end
            return { selected_range = { s, e }, total_on_track = n }
        """
        return await eval_lua(
            code,
            args=[track_index, start_item, end_item, replace],
            label="select_items",
        )

    @registry.tool(
        description=(
            "Batch-insert one or more audio items onto tracks in a single undo block, "
            "with optional multi-layer transient peak alignment, source sub-clip slicing, "
            "varispeed/preserve-pitch transposition, gain (dB), pan, and clamped fades. "
            "Each entry in `items`: "
            "{file_path: str, track_index?: int | track_name?: str (exactly one), "
            "src_start_sec?: float (default 0.0; alias start_offs_sec), "
            "src_end_sec?: float (source end timestamp; defaults to source file length; "
            "timeline item length = (src_end_sec - src_start_sec) / playrate), "
            "peak_src_sec?: float (preferred: peak timestamp relative to source 0s, invariant "
            "when tweaking src_start_sec) | peak_rel_sec?: float (peak offset relative to "
            "src_start_sec; mutually exclusive with peak_src_sec), "
            "pos_sec?: float (explicit timeline start; omit when aligning via sync_at_sec), "
            "sync_at_sec?: float (per-item override of top-level sync_at_sec), "
            "offset_sec?: float (timeline nudge in seconds, default 0.0), "
            "gain_db?: float (default 0.0), pan?: float (-1..1, default 0.0), "
            "pitch_semitones?: float (default 0.0), rate?: float (>0, default 1.0), "
            "preserve_pitch?: bool (default false = clean SFX varispeed resample; "
            "true = Elastique time-stretch pitch shift), "
            "fade_in_sec?: float (default 0.0), fade_out_sec?: float (default 0.0; "
            "proportionally clamped if fade_in_sec + fade_out_sec > item_len), "
            "fade_in_shape?: 0..6, fade_out_shape?: 0..6, take_name?: str, muted?: bool}. "
            "`create_missing_tracks=true` auto-creates missing `track_name` tracks and "
            "reuses same-named tracks across the batch. `on_negative_pos` ('shift_group' | "
            "'clamp' | 'error') shifts the entire batch right by default if pre-peak layers "
            "would land before 0.0s, preserving inter-layer transient sync. Rejects preview "
            "sentinel files (__PREVIEW_ / DO_NOT_INSERT) unless `allow_preview=true`."
        ),
        annotations=ANNOT_MUTATE_ADDITIVE,
    )
    async def insert_audio_items(
        items: list[dict[str, Any]],
        sync_at_sec: float | None = None,
        create_missing_tracks: bool = True,
        on_negative_pos: str = "shift_group",
        allow_preview: bool = False,
        select_inserted: bool = True,
    ) -> dict[str, Any]:
        if not items:
            raise ToolValueError("items must be a non-empty list")
        if on_negative_pos not in _NEGATIVE_POS_POLICIES:
            raise ToolValueError(
                f"on_negative_pos must be one of {sorted(_NEGATIVE_POS_POLICIES)} "
                f"(got {on_negative_pos!r})"
            )
        if sync_at_sec is not None and not math.isfinite(sync_at_sec):
            raise ToolValueError(f"sync_at_sec must be finite (got {sync_at_sec!r})")

        prepared = [
            _prepare_audio_item(idx, raw, allow_preview=allow_preview)
            for idx, raw in enumerate(items)
        ]

        code = r"""
            local specs          = args.items
            local top_sync       = args.sync_at_sec
            local create_tracks  = args.create_missing_tracks
            local neg_policy     = args.on_negative_pos
            local allow_preview  = args.allow_preview
            local select_new     = args.select_inserted

            local cursor_pos = reaper.GetCursorPosition()
            local n_existing = reaper.CountTracks(0)
            local existing_by_name = {}
            for ti = 0, n_existing - 1 do
                local tr = reaper.GetTrack(0, ti)
                local _, tname = reaper.GetSetMediaTrackInfo_String(tr, "P_NAME", "", false)
                if tname and tname ~= "" and not existing_by_name[tname] then
                    existing_by_name[tname] = { tr = tr, index = ti }
                end
            end

            -- Phase 1: atomic pre-flight (validate files/tracks/slices/peaks before any mutation)
            local plans = {}
            local function destroy_unowned()
                for _, p in ipairs(plans) do
                    if p.src and not p.source_owned then
                        pcall(reaper.PCM_Source_Destroy, p.src)
                        p.src = nil
                    end
                end
            end
            local function abort(msg)
                destroy_unowned()
                error(msg, 0)
            end

            for i, spec in ipairs(specs) do
                local label = string.format("items[%d]", i - 1)
                local fpath = spec.file_path

                if not allow_preview then
                    local low = fpath:lower()
                    if low:find("__preview_", 1, true) or low:find("do_not_insert", 1, true) then
                        abort(label .. ": refused preview/temporary audio file " .. fpath)
                    end
                end

                if spec.track_index ~= nil then
                    if spec.track_index < 0 or spec.track_index >= n_existing then
                        abort(string.format("%s: no track at index %d (project has %d track(s))",
                            label, spec.track_index, n_existing))
                    end
                else
                    if (not existing_by_name[spec.track_name]) and (not create_tracks) then
                        abort(string.format("%s: no track named %q and create_missing_tracks=false",
                            label, spec.track_name))
                    end
                end

                if not reaper.file_exists(fpath) then
                    abort(label .. ": audio file does not exist: " .. fpath)
                end

                local src = reaper.PCM_Source_CreateFromFile(fpath)
                if not src then
                    abort(label .. ": REAPER could not open audio source: " .. fpath)
                end

                local src_len, len_is_qn = reaper.GetMediaSourceLength(src)
                if len_is_qn then
                    src_len = reaper.TimeMap2_QNToTime(0, src_len)
                end
                if not src_len or src_len <= 0 then
                    pcall(reaper.PCM_Source_Destroy, src)
                    abort(label .. ": invalid or zero-length audio source: " .. fpath)
                end

                local src_start = spec.src_start_sec or 0.0
                if src_start < 0 or src_start >= src_len then
                    pcall(reaper.PCM_Source_Destroy, src)
                    abort(string.format("%s: src_start_sec (%.6g) out of range for source length %.6gs",
                        label, src_start, src_len))
                end

                local eff_src_end = src_len
                if spec.src_end_sec ~= nil then
                    eff_src_end = math.min(spec.src_end_sec, src_len)
                end
                if eff_src_end <= src_start then
                    pcall(reaper.PCM_Source_Destroy, src)
                    abort(string.format("%s: effective src_end_sec (%.6g) must be > src_start_sec (%.6g)",
                        label, eff_src_end, src_start))
                end
                local span_src = eff_src_end - src_start

                local eff_playrate, take_pitch, b_ppitch
                if spec.preserve_pitch then
                    eff_playrate = spec.rate
                    take_pitch = spec.pitch_semitones
                    b_ppitch = 1
                else
                    eff_playrate = spec.rate * (2.0 ^ (spec.pitch_semitones / 12.0))
                    take_pitch = 0.0
                    b_ppitch = 0
                end
                if eff_playrate <= 0 then
                    pcall(reaper.PCM_Source_Destroy, src)
                    abort(label .. ": effective playrate must be > 0")
                end

                local item_len = span_src / eff_playrate

                local delta_src = 0.0
                local has_peak = false
                if spec.peak_src_sec ~= nil then
                    if spec.peak_src_sec < src_start - 1e-6 or spec.peak_src_sec > eff_src_end + 1e-4 then
                        pcall(reaper.PCM_Source_Destroy, src)
                        abort(string.format(
                            "%s: peak_src_sec (%.6g) outside slice [%.6g, %.6g]",
                            label, spec.peak_src_sec, src_start, eff_src_end
                        ))
                    end
                    delta_src = math.max(0.0, math.min(span_src, spec.peak_src_sec - src_start))
                    has_peak = true
                elseif spec.peak_rel_sec ~= nil then
                    if spec.peak_rel_sec < -1e-6 or spec.peak_rel_sec > span_src + 1e-4 then
                        pcall(reaper.PCM_Source_Destroy, src)
                        abort(string.format(
                            "%s: peak_rel_sec (%.6g) outside slice length %.6gs",
                            label, spec.peak_rel_sec, span_src
                        ))
                    end
                    delta_src = math.max(0.0, math.min(span_src, spec.peak_rel_sec))
                    has_peak = true
                end

                local pos_sec
                if spec.pos_sec ~= nil then
                    pos_sec = spec.pos_sec + spec.offset_sec
                else
                    local anchor = cursor_pos
                    if spec.sync_at_sec ~= nil then
                        anchor = spec.sync_at_sec
                    elseif top_sync ~= nil then
                        anchor = top_sync
                    end
                    pos_sec = anchor - (delta_src / eff_playrate) + spec.offset_sec
                end

                local fi = spec.fade_in_sec
                local fo = spec.fade_out_sec
                local fades_clamped = false
                if (fi + fo) > item_len then
                    if item_len <= 0 then
                        fi, fo = 0.0, 0.0
                    else
                        local scale = item_len / (fi + fo)
                        fi = fi * scale
                        fo = fo * scale
                        if (fi + fo) > item_len then
                            fo = math.max(0.0, item_len - fi)
                        end
                    end
                    fades_clamped = true
                end

                local db = spec.gain_db
                local amp = (db <= -150) and 0.0 or (10.0 ^ (db / 20.0))

                plans[i] = {
                    spec = spec,
                    src = src,
                    source_owned = false,
                    src_len = src_len,
                    src_start = src_start,
                    eff_src_end = eff_src_end,
                    eff_playrate = eff_playrate,
                    take_pitch = take_pitch,
                    b_ppitch = b_ppitch,
                    item_len = item_len,
                    delta_src = delta_src,
                    has_peak = has_peak,
                    pos_sec = pos_sec,
                    fi = fi,
                    fo = fo,
                    fades_clamped = fades_clamped,
                    amp = amp,
                }
            end

            local min_pos = plans[1].pos_sec
            local min_idx = 0
            for i = 2, #plans do
                if plans[i].pos_sec < min_pos then
                    min_pos = plans[i].pos_sec
                    min_idx = i - 1
                end
            end

            local group_shift = 0.0
            if min_pos < -1e-9 then
                if neg_policy == "error" then
                    abort(string.format(
                        "items[%d] computed negative timeline position %.6gs (increase sync_at_sec or use on_negative_pos='shift_group')",
                        min_idx, min_pos
                    ))
                elseif neg_policy == "shift_group" then
                    group_shift = -min_pos
                    for _, p in ipairs(plans) do
                        p.pos_sec = p.pos_sec + group_shift
                    end
                elseif neg_policy == "clamp" then
                    for _, p in ipairs(plans) do
                        if p.pos_sec < 0.0 then p.pos_sec = 0.0 end
                    end
                end
            end
            for _, p in ipairs(plans) do
                if math.abs(p.pos_sec) < 1e-12 then p.pos_sec = 0.0 end
            end

            -- Phase 2: commit tracks & media items inside PreventUIRefresh
            local created_tracks = {}
            local track_cache = {}
            for tname, entry in pairs(existing_by_name) do
                track_cache[tname] = entry
            end

            reaper.PreventUIRefresh(1)
            local ok_commit, err_commit = xpcall(function()
                for _, p in ipairs(plans) do
                    local spec = p.spec
                    local tr, ti, tname
                    if spec.track_index ~= nil then
                        ti = spec.track_index
                        tr = reaper.GetTrack(0, ti)
                        local _, nm = reaper.GetTrackName(tr)
                        tname = nm
                    else
                        local cached = track_cache[spec.track_name]
                        if cached then
                            tr = cached.tr
                            ti = cached.index
                            tname = spec.track_name
                        else
                            ti = reaper.CountTracks(0)
                            reaper.InsertTrackAtIndex(ti, true)
                            tr = reaper.GetTrack(0, ti)
                            if not tr then error("failed to create track " .. spec.track_name) end
                            reaper.GetSetMediaTrackInfo_String(tr, "P_NAME", spec.track_name, true)
                            tname = spec.track_name
                            local entry = { tr = tr, index = ti }
                            track_cache[tname] = entry
                            created_tracks[#created_tracks + 1] = {
                                track_index = ti,
                                track_name = tname,
                            }
                        end
                    end

                    local item = reaper.AddMediaItemToTrack(tr)
                    if not item then error("failed to create MediaItem on track " .. tostring(ti)) end
                    local take = reaper.AddTakeToMediaItem(item)
                    if not take then error("failed to create MediaItem_Take") end

                    reaper.SetMediaItemTake_Source(take, p.src)
                    p.source_owned = true

                    reaper.SetMediaItemInfo_Value(item, "B_LOOPSRC", 0)
                    reaper.SetMediaItemInfo_Value(item, "D_POSITION", p.pos_sec)
                    reaper.SetMediaItemInfo_Value(item, "D_LENGTH", p.item_len)
                    reaper.SetMediaItemInfo_Value(item, "D_VOL", p.amp)
                    reaper.SetMediaItemInfo_Value(item, "B_MUTE", spec.muted and 1 or 0)
                    reaper.SetMediaItemInfo_Value(item, "D_FADEINLEN", p.fi)
                    reaper.SetMediaItemInfo_Value(item, "D_FADEOUTLEN", p.fo)
                    if spec.fade_in_shape ~= nil then
                        reaper.SetMediaItemInfo_Value(item, "C_FADEINSHAPE", spec.fade_in_shape)
                    end
                    if spec.fade_out_shape ~= nil then
                        reaper.SetMediaItemInfo_Value(item, "C_FADEOUTSHAPE", spec.fade_out_shape)
                    end

                    reaper.SetMediaItemTakeInfo_Value(take, "D_STARTOFFS", p.src_start)
                    reaper.SetMediaItemTakeInfo_Value(take, "D_PLAYRATE", p.eff_playrate)
                    reaper.SetMediaItemTakeInfo_Value(take, "D_PITCH", p.take_pitch)
                    reaper.SetMediaItemTakeInfo_Value(take, "B_PPITCH", p.b_ppitch)
                    reaper.SetMediaItemTakeInfo_Value(take, "D_PAN", spec.pan)
                    reaper.GetSetMediaItemTakeInfo_String(take, "P_NAME", spec.take_name, true)

                    reaper.UpdateItemInProject(item)

                    p.tr = tr
                    p.track_index = ti
                    p.track_name = tname
                    p.item = item
                end

                if select_new then
                    reaper.SelectAllMediaItems(0, false)
                    for _, p in ipairs(plans) do
                        reaper.SetMediaItemSelected(p.item, true)
                    end
                end
            end, debug.traceback)
            reaper.PreventUIRefresh(-1)
            reaper.UpdateArrange()

            if not ok_commit then
                destroy_unowned()
                error(err_commit, 0)
            end

            -- Build any missing waveform peaks asynchronously (non-blocking)
            pcall(reaper.Main_OnCommand, 40047, 0)

            -- Resolve final per-track item_index after REAPER sorts items by position
            local out_items = {}
            for i, p in ipairs(plans) do
                local spec = p.spec
                local item_idx = -1
                local n_tr_items = reaper.CountTrackMediaItems(p.tr)
                for ii = 0, n_tr_items - 1 do
                    if reaper.GetTrackMediaItem(p.tr, ii) == p.item then
                        item_idx = ii
                        break
                    end
                end
                local rec = {
                    track_index = p.track_index,
                    track_name = p.track_name,
                    item_index = item_idx,
                    take_name = spec.take_name,
                    file_path = spec.file_path,
                    pos_sec = p.pos_sec,
                    end_sec = p.pos_sec + p.item_len,
                    length_sec = p.item_len,
                    src_start_sec = p.src_start,
                    src_end_sec = p.eff_src_end,
                    source_length_sec = p.src_len,
                    playrate = p.eff_playrate,
                    pitch_semitones = spec.pitch_semitones,
                    preserve_pitch = spec.preserve_pitch,
                    gain_db = spec.gain_db,
                    pan = spec.pan,
                    fade_in_sec = p.fi,
                    fade_out_sec = p.fo,
                    fades_clamped = p.fades_clamped,
                }
                if p.has_peak then
                    rec.peak_timeline_sec = p.pos_sec + (p.delta_src / p.eff_playrate)
                end
                out_items[i] = rec
            end

            local out = {
                inserted = #out_items,
                group_shift_sec = group_shift,
                created_tracks = created_tracks,
                items = out_items,
            }
            if top_sync ~= nil then
                out.sync_at_sec = top_sync
                out.actual_sync_at_sec = top_sync + group_shift
            end
            return out
        """
        return await eval_lua(
            code,
            args={
                "items": prepared,
                "sync_at_sec": sync_at_sec,
                "create_missing_tracks": create_missing_tracks,
                "on_negative_pos": on_negative_pos,
                "allow_preview": allow_preview,
                "select_inserted": select_inserted,
            },
            label=f"insert_audio_items ({len(prepared)})",
        )
