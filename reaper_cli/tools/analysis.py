"""Read-only audio QC, item loudness, and rendered delivery verification tools."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from reaper_cli.bridge_client import eval_lua
from reaper_cli.registry import ToolRegistry
from reaper_cli.tools._helpers import ANNOT_READ_ONLY, ToolValueError
from reaper_cli.tools._wav_utils import inspect_wav_file, sha256_file


_VERIFY_FILE_SPEC_KEYS = frozenset({
    "path",
    "file_path",
    "expected_sha256",
    "must_match_path",
    "expected_sample_rate",
    "expected_channels",
    "expected_bit_depth",
    "expected_duration_sec",
    "expected_samples",
    "target_lufs",
    "min_lufs",
    "max_lufs",
    "max_true_peak_db",
    "min_mtime",
})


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
        cue_id: str = "",
        layer_id: str = "",
    ) -> dict[str, Any]:
        code = r"""
            local ti_arg       = args[1]
            local sel_only     = args[2]
            local clip_thresh  = args[3]
            local check_sil    = args[4]
            local sil_thresh   = args[5]
            local filt_cue     = args[6] or ""
            local filt_layer   = args[7] or ""

            if not reaper.CalculateNormalization then
                error("reaper.CalculateNormalization unavailable — REAPER 6.40+ required")
            end

            local has_item_str = (type(reaper.GetSetMediaItemInfo_String) == "function")
            local function get_item_str(it, key)
                if not has_item_str then return "" end
                local _, val = reaper.GetSetMediaItemInfo_String(it, key, "", false)
                return val or ""
            end

            local targets = {}
            local function collect_track(tr, ti)
                local _, tr_name = reaper.GetTrackName(tr)
                local n = reaper.CountTrackMediaItems(tr)
                for ii = 0, n - 1 do
                    local it = reaper.GetTrackMediaItem(tr, ii)
                    if (not sel_only) or reaper.IsMediaItemSelected(it) then
                        local icue = get_item_str(it, "P_EXT:reaper_cli.cue_id")
                        local ilayer = get_item_str(it, "P_EXT:reaper_cli.layer_id")
                        local cue_ok = (filt_cue == "") or (icue == filt_cue)
                        local layer_ok = (filt_layer == "") or (ilayer == filt_layer)
                        if cue_ok and layer_ok then
                            targets[#targets + 1] = {
                                item = it,
                                item_guid = get_item_str(it, "GUID"),
                                cue_id = icue,
                                layer_id = ilayer,
                                track_index = ti,
                                track_name = tr_name,
                                item_index = ii,
                            }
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
                            item_guid = entry.item_guid,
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
                        if entry.cue_id ~= "" then rec.cue_id = entry.cue_id end
                        if entry.layer_id ~= "" then rec.layer_id = entry.layer_id end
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
                cue_id.strip(),
                layer_id.strip(),
            ],
            label="measure_items_loudness",
            undo=False,
            timeout=120.0,
        )

    @registry.tool(
        description=(
            "Read-only post-render delivery QC and regression verification across "
            "WAV, MP3, OGG, and FLAC files using REAPER's native decoder (`PCM_Source`, "
            "zero `RENDER_STATS` modal popups) plus pure-Python RIFF/SHA-256 inspection. "
            "Pass `files` (list of file path strings or per-file spec dicts "
            "`{path, expected_sha256?, must_match_path?, expected_sample_rate?, "
            "expected_channels?, expected_bit_depth?, expected_duration_sec?, "
            "expected_samples?, target_lufs?, min_lufs?, max_lufs?, max_true_peak_db?, "
            "min_mtime?}`) and/or `directory` (filtered by `extensions`). "
            "Always measures and returns decoded LUFS-I, Peak, True Peak, sample rate, "
            "channels, duration, and SHA-256; validates existence, readability, "
            "accidental silence (`check_silence=true`), and any specified thresholds or "
            "`unchanged_hashes`."
        ),
        annotations=ANNOT_READ_ONLY,
    )
    async def verify_audio_files(
        files: list[Any] | None = None,
        directory: str = "",
        extensions: list[str] | None = None,
        expected_count: int | None = None,
        expected_sample_rate: int | None = None,
        expected_channels: int | None = None,
        expected_bit_depth: int | None = None,
        target_lufs: float | None = None,
        lufs_tolerance_db: float = 2.0,
        min_lufs: float | None = None,
        max_lufs: float | None = None,
        max_true_peak_db: float | None = None,
        expected_duration_sec: float | None = None,
        duration_tolerance_sec: float = 0.02,
        expected_samples: int | None = None,
        sample_tolerance: int = 2,
        min_mtime: float | None = None,
        check_silence: bool = True,
        check_tail_truncation: bool = False,
        tail_window_ms: float = 10.0,
        tail_max_db: float = -35.0,
        check_loop_seam: bool = False,
        loop_max_step: float = 0.05,
        unchanged_hashes: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if not files and not directory.strip():
            raise ToolValueError("provide at least one of `files` or `directory`")
        if lufs_tolerance_db < 0:
            raise ToolValueError("lufs_tolerance_db must be >= 0")
        if duration_tolerance_sec < 0 or sample_tolerance < 0:
            raise ToolValueError("duration_tolerance_sec and sample_tolerance must be >= 0")

        exts = (
            [e.lower() if e.startswith(".") else f".{e.lower()}" for e in extensions]
            if extensions is not None
            else [".wav", ".mp3", ".ogg", ".flac"]
        )

        entries: list[dict[str, Any]] = []
        seen_paths: set[str] = set()

        if files:
            for idx, item in enumerate(files):
                if isinstance(item, str):
                    if not item.strip():
                        raise ToolValueError(f"files[{idx}] must be a non-empty path")
                    spec = {"path": item.strip()}
                elif isinstance(item, dict):
                    unknown = set(item) - _VERIFY_FILE_SPEC_KEYS
                    if unknown:
                        raise ToolValueError(
                            f"files[{idx}] has unknown field(s): {', '.join(sorted(unknown))}"
                        )
                    has_p = item.get("path") is not None
                    has_fp = item.get("file_path") is not None
                    if has_p and has_fp:
                        raise ToolValueError(
                            f"files[{idx}]: provide either 'path' or 'file_path', not both"
                        )
                    p_val = item.get("path") if has_p else item.get("file_path")
                    if not isinstance(p_val, str) or not p_val.strip():
                        raise ToolValueError(f"files[{idx}].path must be a non-empty string")
                    spec = dict(item)
                    spec["path"] = p_val.strip()
                else:
                    raise ToolValueError(
                        f"files[{idx}] must be a path string or spec object, got {type(item).__name__}"
                    )
                norm_key = os_norm_key(spec["path"])
                seen_paths.add(norm_key)
                entries.append(spec)

        if directory.strip():
            dir_path = Path(directory.strip())
            if not dir_path.is_dir():
                raise ToolValueError(f"directory does not exist: {dir_path}")
            for child in sorted(dir_path.iterdir(), key=lambda p: p.name.lower()):
                if child.is_file() and child.suffix.lower() in exts:
                    norm_key = os_norm_key(str(child))
                    if norm_key not in seen_paths:
                        seen_paths.add(norm_key)
                        entries.append({"path": str(child)})

        # Normalize unchanged_hashes lookup (exact path match first; basename fallback only when unambiguous)
        path_hash_map: dict[str, str] = {}
        basename_hash_map: dict[str, str] = {}
        ambiguous_basenames: set[str] = set()
        bare_basename_keys: set[str] = set()
        if unchanged_hashes:
            for k, v in unchanged_hashes.items():
                if not isinstance(v, str) or not v.strip():
                    raise ToolValueError(f"unchanged_hashes[{k!r}] must be a non-empty sha256 string")
                digest_low = v.strip().lower()
                norm_k = os_norm_key(k)
                path_hash_map[norm_k] = digest_low
                bname = Path(k).name.lower()
                if "/" not in norm_k:
                    bare_basename_keys.add(bname)
                if bname in basename_hash_map and basename_hash_map[bname] != digest_low:
                    ambiguous_basenames.add(bname)
                else:
                    basename_hash_map[bname] = digest_low

        if bare_basename_keys or ambiguous_basenames:
            entry_bname_counts: dict[str, int] = {}
            for e in entries:
                bn = Path(e["path"]).name.lower()
                entry_bname_counts[bn] = entry_bname_counts.get(bn, 0) + 1
            for bn in bare_basename_keys:
                if entry_bname_counts.get(bn, 0) > 1:
                    raise ToolValueError(
                        f"unchanged_hashes basename key {bn!r} matches multiple checked files; "
                        "use full file paths as keys instead"
                    )
            for bn, cnt in entry_bname_counts.items():
                if cnt > 1:
                    ambiguous_basenames.add(bn)

        # Pass 1: local filesystem, SHA-256, and WAV RIFF header / loop-seam inspection
        existing_paths: list[str] = []
        records: list[tuple[dict[str, Any], dict[str, Any]]] = []

        for spec in entries:
            raw_path = spec["path"]
            p = Path(raw_path)
            rec: dict[str, Any] = {
                "path": raw_path,
                "name": p.name,
                "exists": p.is_file(),
                "issues": [],
            }
            if not rec["exists"]:
                rec["issues"].append(f"missing_file: {raw_path} does not exist")
                records.append((spec, rec))
                continue

            st = p.stat()
            rec["size_bytes"] = st.st_size
            rec["mtime"] = st.st_mtime
            if st.st_size == 0:
                rec["issues"].append("empty_file: 0 bytes")

            eff_min_mtime = spec.get("min_mtime", min_mtime)
            if eff_min_mtime is not None and st.st_mtime + 1e-3 < float(eff_min_mtime):
                rec["issues"].append(
                    f"stale_mtime: file mtime {st.st_mtime:.3f} < required {float(eff_min_mtime):.3f}"
                )

            digest = sha256_file(p)
            rec["sha256"] = digest

            exp_hash = spec.get("expected_sha256")
            if exp_hash is None:
                norm_p = os_norm_key(raw_path)
                bname_low = p.name.lower()
                if norm_p in path_hash_map:
                    exp_hash = path_hash_map[norm_p]
                elif bname_low not in ambiguous_basenames:
                    exp_hash = basename_hash_map.get(bname_low)
                elif bname_low in ambiguous_basenames and bname_low in basename_hash_map:
                    raise ToolValueError(
                        f"unchanged_hashes has ambiguous basename {p.name!r} across multiple entries; "
                        "pass matching full file paths"
                    )
            if exp_hash is not None and digest.lower() != str(exp_hash).strip().lower():
                rec["issues"].append(
                    f"hash_mismatch: sha256 {digest} != expected {str(exp_hash).strip().lower()}"
                )

            ref_match = spec.get("must_match_path")
            if ref_match:
                ref_p = Path(str(ref_match))
                if not ref_p.is_file():
                    rec["issues"].append(f"missing_reference_file: {ref_match} does not exist")
                else:
                    ref_hash = sha256_file(ref_p)
                    rec["reference_sha256"] = ref_hash
                    if digest != ref_hash:
                        rec["issues"].append(
                            f"hash_mismatch: sha256 {digest} != reference {ref_match} ({ref_hash})"
                        )

            if p.suffix.lower() == ".wav" and st.st_size > 0:
                try:
                    wav_meta = inspect_wav_file(p)
                    rec["audio_format"] = wav_meta["audio_format"]
                    rec["bit_depth"] = wav_meta["bit_depth"]
                    rec["num_frames"] = wav_meta["num_frames"]
                    rec["wav_sample_rate"] = wav_meta["sample_rate"]
                    rec["wav_channels"] = wav_meta["channels"]
                    rec["wav_duration_sec"] = wav_meta["duration_sec"]
                    rec["loop_seam_max_delta"] = wav_meta["loop_seam_max_delta"]
                except ValueError as e:
                    rec["issues"].append(f"invalid_wav_header: {e}")

            existing_paths.append(raw_path)
            records.append((spec, rec))

        # Pass 2: decode & measure loudness / True Peak / tail window in REAPER
        decoded_by_path: dict[str, dict[str, Any]] = {}
        if existing_paths:
            lua_code = r"""
                local paths     = args[1]
                local chk_tail  = args[2]
                local tail_sec  = args[3]

                if not reaper.CalculateNormalization then
                    error("reaper.CalculateNormalization unavailable — REAPER 6.40+ required")
                end

                local function measure_span_db(src, kind, s_sec, e_sec)
                    local g = reaper.CalculateNormalization(src, kind, 0.0, s_sec, e_sec)
                    if not g or g <= 0 then return nil end
                    if math.abs(g - 1.0) < 1e-9 then
                        local g2 = reaper.CalculateNormalization(src, kind, -20.0, s_sec, e_sec)
                        if not g2 or g2 <= 0 or math.abs(g2 - 1.0) < 1e-6 then
                            return nil
                        end
                    end
                    return -20.0 * (math.log(g) / math.log(10.0))
                end

                local out = {}
                for i, fpath in ipairs(paths) do
                    local src = reaper.PCM_Source_CreateFromFile(fpath)
                    if not src then
                        out[i] = { path = fpath, readable = false }
                    else
                        local ok_m, res_m = pcall(function()
                            local sr = reaper.GetMediaSourceSampleRate(src)
                            local nch = reaper.GetMediaSourceNumChannels(src)
                            local dur, is_qn = reaper.GetMediaSourceLength(src)
                            if is_qn then
                                dur = reaper.TimeMap2_QNToTime(0, dur)
                            end
                            if not sr or sr <= 0 or not nch or nch <= 0 or not dur or dur <= 0 then
                                return {
                                    path = fpath,
                                    readable = false,
                                    sample_rate = sr,
                                    channels = nch,
                                    duration_sec = dur,
                                }
                            end
                            local lufs_i = measure_span_db(src, 0, 0.0, 0.0)
                            local peak_db = measure_span_db(src, 2, 0.0, 0.0)
                            local tp_db = measure_span_db(src, 3, 0.0, 0.0)
                            local tail_peak_db = nil
                            if chk_tail and tail_sec > 0 and dur > tail_sec then
                                tail_peak_db = measure_span_db(src, 2, dur - tail_sec, dur)
                            end
                            return {
                                path = fpath,
                                readable = true,
                                sample_rate = sr,
                                channels = nch,
                                duration_sec = dur,
                                is_silent = (lufs_i == nil and peak_db == nil),
                                lufs_i = lufs_i,
                                peak_db = peak_db,
                                true_peak_db = tp_db,
                                tail_peak_db = tail_peak_db,
                            }
                        end)
                        pcall(reaper.PCM_Source_Destroy, src)
                        if ok_m then
                            out[i] = res_m
                        else
                            out[i] = { path = fpath, readable = false, error = tostring(res_m) }
                        end
                    end
                end
                return out
            """
            tail_sec = max(0.001, float(tail_window_ms) / 1000.0)
            lua_results = await eval_lua(
                lua_code,
                args=[existing_paths, check_tail_truncation, tail_sec],
                label=f"verify_audio_files ({len(existing_paths)})",
                undo=False,
                timeout=180.0,
            )
            if isinstance(lua_results, list):
                for item_res in lua_results:
                    if isinstance(item_res, dict) and isinstance(item_res.get("path"), str):
                        decoded_by_path[item_res["path"]] = item_res

        # Pass 3: evaluate QC thresholds per file
        top_issues: list[str] = []
        if expected_count is not None and len(records) != expected_count:
            top_issues.append(
                f"file_count_mismatch: checked {len(records)} file(s), expected {expected_count}"
            )

        final_files: list[dict[str, Any]] = []
        passed_count = 0

        for spec, rec in records:
            raw_path = rec["path"]
            dec = decoded_by_path.get(raw_path)

            if rec["exists"]:
                if not dec or not dec.get("readable"):
                    rec["readable"] = False
                    rec["issues"].append("unreadable_audio: REAPER could not decode audio stream")
                else:
                    rec["readable"] = True
                    sr = int(dec["sample_rate"])
                    nch = int(dec["channels"])
                    dur = float(dec["duration_sec"])
                    if "num_frames" not in rec and sr > 0:
                        rec["num_frames"] = int(round(dur * sr))
                    rec["sample_rate"] = rec.get("wav_sample_rate", sr)
                    rec["channels"] = rec.get("wav_channels", nch)
                    rec["duration_sec"] = rec.get("wav_duration_sec", dur)
                    rec["is_silent"] = bool(dec.get("is_silent"))
                    rec["lufs_i"] = dec.get("lufs_i")
                    rec["peak_db"] = dec.get("peak_db")
                    rec["true_peak_db"] = dec.get("true_peak_db")
                    if check_tail_truncation:
                        rec["tail_peak_db"] = dec.get("tail_peak_db")

                    eff_sr = spec.get("expected_sample_rate", expected_sample_rate)
                    if eff_sr is not None and rec["sample_rate"] != int(eff_sr):
                        rec["issues"].append(
                            f"sample_rate_mismatch: {rec['sample_rate']} Hz != expected {int(eff_sr)} Hz"
                        )

                    eff_ch = spec.get("expected_channels", expected_channels)
                    if eff_ch is not None and rec["channels"] != int(eff_ch):
                        rec["issues"].append(
                            f"channels_mismatch: {rec['channels']} ch != expected {int(eff_ch)} ch"
                        )

                    eff_bd = spec.get("expected_bit_depth", expected_bit_depth)
                    if eff_bd is not None and "bit_depth" in rec and rec["bit_depth"] != int(eff_bd):
                        rec["issues"].append(
                            f"bit_depth_mismatch: {rec['bit_depth']}-bit != expected {int(eff_bd)}-bit"
                        )

                    eff_samples = spec.get("expected_samples", expected_samples)
                    if eff_samples is not None and "num_frames" in rec:
                        diff_smp = abs(int(rec["num_frames"]) - int(eff_samples))
                        if diff_smp > sample_tolerance:
                            rec["issues"].append(
                                f"sample_count_mismatch: {rec['num_frames']} frames != expected {int(eff_samples)} (±{sample_tolerance})"
                            )

                    eff_dur = spec.get("expected_duration_sec", expected_duration_sec)
                    if eff_dur is not None:
                        diff_dur = abs(float(rec["duration_sec"]) - float(eff_dur))
                        if diff_dur > duration_tolerance_sec:
                            rec["issues"].append(
                                f"duration_mismatch: {rec['duration_sec']:.4f}s != expected {float(eff_dur):.4f}s (±{duration_tolerance_sec}s)"
                            )

                    if check_silence and rec["is_silent"]:
                        rec["issues"].append("unexpected_silence: decoded audio is completely silent")

                    eff_target_lufs = spec.get("target_lufs", target_lufs)
                    eff_min_lufs = spec.get("min_lufs", min_lufs)
                    eff_max_lufs = spec.get("max_lufs", max_lufs)
                    if eff_target_lufs is not None:
                        lo = float(eff_target_lufs) - lufs_tolerance_db
                        hi = float(eff_target_lufs) + lufs_tolerance_db
                        if rec["lufs_i"] is None or not (lo <= float(rec["lufs_i"]) <= hi):
                            rec["issues"].append(
                                f"lufs_out_of_range: {rec['lufs_i']} LUFS outside [{lo:.2f}, {hi:.2f}]"
                            )
                    else:
                        if eff_min_lufs is not None and (
                            rec["lufs_i"] is None or float(rec["lufs_i"]) < float(eff_min_lufs)
                        ):
                            rec["issues"].append(
                                f"lufs_out_of_range: {rec['lufs_i']} LUFS < min {float(eff_min_lufs):.2f}"
                            )
                        if eff_max_lufs is not None and (
                            rec["lufs_i"] is not None and float(rec["lufs_i"]) > float(eff_max_lufs)
                        ):
                            rec["issues"].append(
                                f"lufs_out_of_range: {rec['lufs_i']} LUFS > max {float(eff_max_lufs):.2f}"
                            )

                    eff_max_tp = spec.get("max_true_peak_db", max_true_peak_db)
                    if eff_max_tp is not None and rec["true_peak_db"] is not None:
                        if float(rec["true_peak_db"]) > float(eff_max_tp):
                            rec["issues"].append(
                                f"true_peak_exceeded: {rec['true_peak_db']:.2f} dBTP > max {float(eff_max_tp):.2f} dBTP"
                            )

                    if check_tail_truncation:
                        tpk = rec.get("tail_peak_db")
                        if tpk is not None and float(tpk) > tail_max_db:
                            rec["issues"].append(
                                f"tail_truncated: final {tail_window_ms:.0f}ms peaks at {float(tpk):.2f} dBFS (> {tail_max_db:.2f} dBFS)"
                            )

                    if check_loop_seam and rec.get("loop_seam_max_delta") is not None:
                        step = float(rec["loop_seam_max_delta"])
                        if step > loop_max_step:
                            rec["issues"].append(
                                f"loop_seam_jump: boundary step {step:.4f} > max {loop_max_step:.4f}"
                            )

                for temp_k in ("wav_sample_rate", "wav_channels", "wav_duration_sec"):
                    rec.pop(temp_k, None)

            rec["passed"] = len(rec["issues"]) == 0
            if rec["passed"]:
                passed_count += 1
            else:
                for iss in rec["issues"]:
                    top_issues.append(f"{rec['name']}: {iss}")
            final_files.append(rec)

        failed_count = len(final_files) - passed_count
        overall_passed = (failed_count == 0) and (len(top_issues) == 0)
        return {
            "passed": overall_passed,
            "checked_count": len(final_files),
            "passed_count": passed_count,
            "failed_count": failed_count,
            "issues": top_issues,
            "files": final_files,
        }


def os_norm_key(p: str) -> str:
    """Case- and slash-normalized path key for hash dictionary lookups."""
    s = p.strip().replace("\\", "/")
    while "//" in s[2:]:
        s = s[:2] + s[2:].replace("//", "/")
    return s.rstrip("/").lower()
