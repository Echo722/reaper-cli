---
name: reaper-cli
description: Control the REAPER DAW via the zero-dependency reaper-cli tool and in-DAW Lua bridge. Use when inspecting projects, managing tracks/items/MIDI/FX, batch-inserting and incrementally revising tagged multi-layer audio items, rendering local full/solo/mix-minus previews, selectively exporting regions, verifying rendered WAV/MP3/OGG loudness/specs/hashes, or running ReaScript Lua via `reaper-cli call` and `reaper-cli eval`.
---

# Controlling REAPER via `reaper-cli`

Drive REAPER directly from the shell with zero idle context token cost, 60 typed tools, and single-step REAPER undo blocks.

## 1. Quick Health Check, Startup Readiness & Discovery

```sh
# Check bridge connectivity immediately
reaper-cli doctor

# Right after launching REAPER (or opening a large .rpp), wait until bridge + target project are ready
reaper-cli doctor --wait --timeout 30 --project "D:/Projects/UI_SFX.rpp"

# List all available tools with [read-only] / [write] / [destructive] tags
reaper-cli tools

# Dump full JSON input schemas if you need exact parameter names
reaper-cli tools --json
```

- Always use `reaper-cli doctor --wait` right after starting `reaper.exe` instead of ad-hoc sleep loops or retrying write commands.
- If `doctor` times out while REAPER is open, check whether REAPER has a modal popup open (startup project chooser, crash recovery, missing plugin, or render-stats/overwrite prompt) — modal dialogs pause `reaper.defer()` until dismissed.

## 2. Multi-Project Tabs & Multi-Agent Targeting (`--project`)

When multiple project tabs are open (or multiple agent sessions share one REAPER instance), **lock onto your target project at the start of the session and pass `--project` on every `call` and `eval`** (agent subshells do not persist environment variables across commands):

```sh
# 1. Discover all open project tabs (returns project_id, project_path, is_active, ...)
reaper-cli call list_projects

# Or open / reuse a .rpp in its own tab without closing existing tabs
reaper-cli call open_project --args-file open.json

# 2. Target by full .rpp path (saved projects) or stable session handle (proj:..., works for unsaved tabs too)
reaper-cli call list_tracks --project "D:/Projects/UI_SFX.rpp"
reaper-cli call add_track '{"name": "SFX_Hit"}' --project "proj:000001F4A2B8C000"
reaper-cli eval "return reaper.CountTracks(0)" --no-undo --project "proj:000001F4A2B8C000"
```

- Never target by `tab_index` (closing an earlier tab shifts indices). Use full `.rpp` path or `project_id` (`proj:...`, which remains valid for the tab's lifetime even after `save_project_as`).
- The bridge switches to the target tab **before** `Undo_BeginBlock`, runs the tool, closes `Undo_EndBlock`, and restores the previous foreground tab; if the target project is not open, it fails immediately instead of mutating the active tab.

## 3. Calling Typed Tools vs. Raw Lua (`eval`)

```sh
# Typed tool call (bash / zsh / Git Bash / pwsh 7.3+)
reaper-cli call get_project_info
reaper-cli call list_tracks
reaper-cli call list_items '{"cue_id": "magic_strike"}'

# Read UTF-8 arguments from a file or stdin (shell-agnostic; recommended for multi-field JSON)
reaper-cli call rename_regions --args-file renames.json
'{"track_index": 0}' | reaper-cli call list_fx --args-file -

# Windows PowerShell 5.1 only (escape inner double quotes on inline JSON; for non-ASCII stdin pipes use --args-file <utf8.json>):
reaper-cli call list_fx '{\"track_index\": 0, \"include_params\": true, \"param_filter\": \"gain\"}'

# Run arbitrary ReaScript Lua (supports --file, --args, --label, --no-undo, --project)
reaper-cli eval "return { tracks = reaper.CountTracks(0) }" --no-undo
reaper-cli eval --file script.lua --args '{"prefix": "SFX_"}' --label "custom batch"
```

Prefer typed tools for standard operations (`tracks`, `editing`, `midi`, `mixing`, `render`, `batch`, `analysis`); use `eval` when you need custom logic in one round-trip.

## 4. Common Workflows

### Inspect Project & Audio QC (Read-Only)
```sh
reaper-cli call get_project_info
reaper-cli call list_regions
reaper-cli call list_items '{"cue_id": "magic_strike"}'
reaper-cli call measure_items_loudness '{"check_silence": true}'
```
`measure_items_loudness` computes pre-FX take LUFS-I, Peak dBFS, True Peak dBTP, clipping flags, and optional leading/trailing silence without writing files or triggering `RENDER_STATS` dialogs.

### Insert, Tag & Revise Multi-Layer Audio Items
```sh
reaper-cli call insert_audio_items --args-file layers.json
```
```json
{
  "cue_id": "magic_strike",
  "sync_at_sec": 1.0,
  "create_missing_tracks": true,
  "on_negative_pos": "shift_group",
  "items": [
    {
      "file_path": "D:/SFX/Whoosh_Heavy_01.wav",
      "track_name": "SFX_Whoosh",
      "layer_id": "whoosh",
      "src_start_sec": 0.0,
      "src_end_sec": 0.85,
      "peak_src_sec": 0.62,
      "gain_db": -3.0,
      "pitch_semitones": -2.0,
      "fade_in_sec": 0.02,
      "fade_out_sec": 0.08
    },
    {
      "file_path": "D:/SFX/Thunder_Cracks.wav",
      "track_name": "SFX_Electricity",
      "layer_id": "electricity",
      "src_start_sec": 2.40,
      "src_end_sec": 3.10,
      "peak_src_sec": 2.415,
      "gain_db": 0.0,
      "pitch_semitones": 1.5,
      "fade_in_sec": 0.002,
      "fade_out_sec": 0.15
    }
  ]
}
```
- Prefer `peak_src_sec` (timestamp relative to source `0s`) over `peak_rel_sec` so tweaking `src_start_sec` never drifts the aligned transient.
- `cue_id`, `layer_id`, `role`, `base_rate`, `pitch_semitones`, and `peak_src_sec` are persisted on each `MediaItem` (`P_EXT:reaper_cli.*` in `.rpp`) alongside REAPER's native `item_guid`, surviving track reordering, take renaming, and manual timeline nudges.
- To swap a single layer or tweak its mix in-place without rebuilding the cue (single-step Undo):
```sh
reaper-cli call update_audio_items --args-file update_layers.json
```
```json
{
  "updates": [
    {
      "cue_id": "magic_strike",
      "layer_id": "electricity",
      "file_path": "D:/SFX/Arc_Burst_03.wav",
      "src_start_sec": 0.10,
      "src_end_sec": 0.85,
      "peak_src_sec": 0.14
    },
    {
      "cue_id": "magic_strike",
      "layer_id": "whoosh",
      "gain_db": -1.0
    }
  ]
}
```
- When replacing `file_path` with a new `peak_src_sec`/`peak_rel_sec`, the new transient aligns to the item's live timeline sync anchor; when replacing `file_path` *without* a peak, the item's existing `pos_sec` is preserved (`gain_delta_db` and bare `offset_sec` are relative increments — pass `"dry_run": true` to inspect diffs before applying or retrying). Use `delete_items` to remove obsolete layers by `item_guids` or `cue_id`+`layer_id`.

### Stateless Local Preview & Mix-Minus Audition (`render_preview`)
Render a cue or region through Track/Folder/Master FX to temporary uncompressed WAV (temporarily disabling render normalize/dither and restoring all project render settings and mute states afterwards):
```sh
reaper-cli call render_preview --args-file preview.json
```
```json
{
  "output_dir": "D:/bounces/_preview",
  "file_prefix": "magic_strike_check",
  "cue_id": "magic_strike",
  "tail_sec": 0.15,
  "variants": ["full", "solo", "mute"],
  "focus_layer_id": "electricity",
  "match_lufs": -16.0
}
```
- Emits `full` (complete mix), `solo` (focus layer alone through bus/master FX), and `mute` (mix-minus without the focus layer), returning post-master LUFS-I and True Peak for each variant.

### Rename Regions Precisely
```sh
reaper-cli call rename_regions --args-file renames.json
```

### Inspect & Tune FX in Real Units
```sh
reaper-cli call list_fx '{"track_index": 0}'
reaper-cli call list_fx '{"track_index": 0, "include_params": true, "param_filter": "freq"}'
reaper-cli call set_fx_param '{"track_index": 0, "fx_index": 0, "param_index": 1, "value": 0.5}'
```

### Selective Region Export & Post-Render Delivery Verification
```sh
# Export all regions, or filter by region_indices / region_names / only_matching (glob or substring)
# so unedited regions stay byte-identical on disk. Pre-checks active items for offline/missing media.
reaper-cli call batch_export_regions --args-file export_subset.json

# Decode rendered WAV / MP3 / OGG / FLAC files via REAPER to verify post-master/post-codec specs,
# LUFS-I, True Peak, silence, sample frame counts, tail truncation, loop seams, and untouched hashes:
reaper-cli call verify_audio_files --args-file delivery_qc.json
```
```json
{
  "directory": "D:/bounces/sfx",
  "expected_sample_rate": 48000,
  "max_true_peak_db": -1.0,
  "check_silence": true,
  "unchanged_hashes": {
    "UI_Hover.wav": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
  }
}
```

## 5. ReaScript Lua Cheat Sheet & Pitfalls (for `eval`)

- **Pass inputs via `args`, not string interpolation**: `--args '{"name": "50% Hit"}'` (or `'{\"name\": \"50% Hit\"}'` in Windows PowerShell 5.1) exposes `args` inside Lua and avoids escaping bugs.
- **Undo blocks**: `eval` wraps execution in `Undo_BeginBlock` / `Undo_EndBlock` by default. Pass `--no-undo` for read-only inspections.
- **Cross-platform track/region colors**: Always use `reaper.ColorToNative(r, g, b) | 0x1000000` inside Lua (Windows and macOS have opposite RGB/BGR byte order).
- **`reaper.CalculateNormalization(source, norm_to, target_db, start_sec, end_sec)`**:
  - First argument is **`PCM_source*`** (`reaper.GetMediaItemTake_Source(take)`), **NOT** `MediaItem`.
  - Returns a **linear gain multiplier**, not dB (`gain_db = 20 * math.log(gain, 10)`). On digital silence, REAPER can return `1.0` (no-op) regardless of target rather than `0.0` — probe a second target when `gain == 1.0` to distinguish silence from exact `0 dB`.
  - Compensate for non-unity take volume (`math.abs(GetMediaItemTakeInfo_Value(take, "D_VOL"))`) when setting item `D_VOL`.
- **`I_RECINPUT` values**: `-1` means **No Input**; `6112` (`4096 | (63 << 5)`) means **All MIDI Inputs / All Channels**; `1024 + ch` is stereo audio pair.
- **FX formatted display values**: Use `reaper.TrackFX_GetFormattedParamValue(tr, fx, param, "")` to see human units (`-6.0 dB`, `100.0 Hz`).
- **AudioAccessors & `PCM_source` ownership**: Always pair `CreateTakeAudioAccessor` with `DestroyAudioAccessor` (`pcall`). For `PCM_Source_CreateFromFile`, destroy standalone temporary sources with `PCM_Source_Destroy`, but **never** destroy a `PCM_source` once handed to `SetMediaItemTake_Source` (or previously owned by a take), as REAPER's Undo history manages it.
- **Clearing marker/region names**: `reaper.SetProjectMarkerByIndex2(..., flags)` ignores `""` unless `flags` includes bit `1`.
- **Non-interactive rendering**: Action `42230` renders with last-used settings and auto-closes the progress window (prefer over `41824`).
- **Avoid `RENDER_STATS`**: Reading `RENDER_STATS` can open a modal dialog in REAPER setups where render statistics saving is disabled.
- **Lua `gsub` with `%`**: When substituting user strings into patterns, use a function callback (`pat:gsub("%$(%a+)", fn)`) so `%` characters in take/region names are not treated as captures.
