---
name: reaper-cli
description: Control the REAPER DAW via the zero-dependency reaper-cli tool and in-DAW Lua bridge. Use when inspecting projects, managing tracks/items/MIDI/FX, batch-renaming regions, measuring loudness/QC, rendering, or running ReaScript Lua via `reaper-cli call` and `reaper-cli eval`.
---

# Controlling REAPER via `reaper-cli`

Drive REAPER directly from the shell with zero idle context token cost, 50+ typed tools, and single-step REAPER undo blocks.

## 1. Quick Health Check & Discovery

```sh
# Check bridge connectivity (REAPER must be open with reaper_cli_bridge.lua running)
reaper-cli doctor

# List all available tools with [read-only] / [write] / [destructive] tags
reaper-cli tools

# Dump full JSON input schemas if you need exact parameter names
reaper-cli tools --json
```

If `doctor` times out while REAPER is open, check whether REAPER has a modal popup open (startup project chooser, crash recovery, missing plugin, or render-stats/overwrite prompt) — modal dialogs pause `reaper.defer()` until dismissed.

## 2. Calling Typed Tools vs. Raw Lua (`eval`)

```sh
# Typed tool call (JSON object argument)
reaper-cli call get_project_info
reaper-cli call list_tracks
reaper-cli call list_items '{"track_index": 0}'
reaper-cli call list_fx '{"track_index": 0, "include_params": true, "param_filter": "gain"}'

# Read arguments from a file or stdin (avoids shell quoting headaches, esp. PowerShell)
reaper-cli call rename_regions --args-file renames.json
'{"track_index": 0}' | reaper-cli call list_fx --args-file -
# On Windows PowerShell inline, escape inner quotes:
reaper-cli call list_fx '{\"track_index\": 0}'

# Run arbitrary ReaScript Lua (supports --file, --args, --label, --no-undo)
reaper-cli eval "return { tracks = reaper.CountTracks(0) }" --no-undo
reaper-cli eval --file script.lua --args '{"prefix": "SFX_"}' --label "custom batch"
```

Prefer typed tools for standard operations (`tracks`, `editing`, `midi`, `mixing`, `render`, `batch`, `analysis`); use `eval` when you need custom logic in one round-trip.

## 3. Common Workflows

### Inspect Project & Audio QC (Read-Only)
```sh
reaper-cli call get_project_info
reaper-cli call list_regions
reaper-cli call list_items
reaper-cli call measure_items_loudness '{"check_silence": true}'
```
`measure_items_loudness` computes LUFS-I, Peak dBFS, True Peak dBTP, clipping flags, and optional leading/trailing silence without writing files or triggering `RENDER_STATS` dialogs.

### Rename Regions Precisely
```sh
# Map specific region indices
reaper-cli call rename_regions '{"renames": [{"region_index": 1, "name": "UI_Click"}, {"region_index": 2, "name": "UI_Hover"}]}'

# Fill only unnamed regions in timeline order
reaper-cli call rename_regions '{"names_in_order": ["Intro", "Loop", "Outro"], "only_unnamed": true}'
```

### Inspect & Tune FX in Real Units
```sh
# Compact FX list (params omitted by default)
reaper-cli call list_fx '{"track_index": 0}'

# Filter parameters and inspect formatted display strings (dB / Hz / ms)
reaper-cli call list_fx '{"track_index": 0, "include_params": true, "param_filter": "freq"}'

# Adjust normalized (0..1) or native value and get updated formatted string back
reaper-cli call set_fx_param '{"track_index": 0, "fx_index": 0, "param_index": 1, "value": 0.5}'
```

### Render / Batch Export Regions
```sh
# Render all regions to a directory (restores prior project render settings by default).
# Pass "source": "master" if the project's Render dialog defaults to Region Render Matrix (RENDER_SETTINGS = 8).
reaper-cli call batch_export_regions '{"output_dir": "D:/bounces/sfx", "file_name_pattern": "$region", "source": "master"}'
```

## 4. ReaScript Lua Cheat Sheet & Pitfalls (for `eval`)

- **Pass inputs via `args`, not string interpolation**: `--args '{"name": "50% Hit"}'` exposes `args` inside Lua and avoids escaping bugs.
- **Undo blocks**: `eval` wraps execution in `Undo_BeginBlock` / `Undo_EndBlock` by default. Pass `--no-undo` for read-only inspections.
- **Cross-platform track/region colors**: Always use `reaper.ColorToNative(r, g, b) | 0x1000000` inside Lua (Windows and macOS have opposite RGB/BGR byte order).
- **`reaper.CalculateNormalization(source, norm_to, target_db, start_sec, end_sec)`**:
  - First argument is **`PCM_source*`** (`reaper.GetMediaItemTake_Source(take)`), **NOT** `MediaItem`.
  - Returns a **linear gain multiplier**, not dB (`gain_db = 20 * math.log(gain, 10)`). On digital silence, REAPER can return `1.0` (no-op) regardless of target rather than `0.0` — probe a second target when `gain == 1.0` to distinguish silence from exact `0 dB`.
  - Compensate for non-unity take volume (`math.abs(GetMediaItemTakeInfo_Value(take, "D_VOL"))`) when setting item `D_VOL`.
- **`I_RECINPUT` values**: `-1` means **No Input**; `6112` (`4096 | (63 << 5)`) means **All MIDI Inputs / All Channels**; `1024 + ch` is stereo audio pair.
- **FX formatted display values**: Use `reaper.TrackFX_GetFormattedParamValue(tr, fx, param, "")` to see human units (`-6.0 dB`, `100.0 Hz`).
- **AudioAccessors**: Always pair `reaper.CreateTakeAudioAccessor(take)` with `reaper.DestroyAudioAccessor(accessor)` (ideally around `pcall`) to avoid leaked handles.
- **Clearing marker/region names**: `reaper.SetProjectMarkerByIndex2(..., flags)` ignores `""` unless `flags` includes bit `1`.
- **Non-interactive rendering**: Action `42230` renders with last-used settings and auto-closes the progress window (prefer over `41824`).
- **Avoid `RENDER_STATS`**: Reading `RENDER_STATS` can open a modal dialog in REAPER setups where render statistics saving is disabled.
- **Lua `gsub` with `%`**: When substituting user strings into patterns, use a function callback (`pat:gsub("%$(%a+)", fn)`) so `%` characters in take/region names are not treated as captures.
