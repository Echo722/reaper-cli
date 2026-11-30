---
name: reaper-mcp-bridge
description: Control the REAPER DAW via the reaper-mcp-bridge CLI and in-DAW Lua bridge without keeping 50+ MCP tool schemas loaded in context. Use when inspecting projects, managing tracks/items/MIDI/FX, batch-renaming regions, measuring loudness/QC, rendering, or running ReaScript Lua via `reaper-mcp-bridge call` and `reaper-mcp-bridge eval`.
---

# Controlling REAPER via `reaper-mcp-bridge` CLI

Use the CLI instead of keeping a permanent MCP server connected when you only automate REAPER occasionally — zero idle context token cost, identical underlying tools and undo blocks.

## 1. Quick Health Check & Discovery

```sh
# Check bridge connectivity (REAPER must be open with reaper_mcp_bridge.lua running)
reaper-mcp-bridge doctor

# List all available tools with [read-only] / [write] / [destructive] tags
reaper-mcp-bridge tools

# Dump full JSON input/output schemas if you need exact parameter names
reaper-mcp-bridge tools --json
```

If `doctor` times out while REAPER is open, check whether REAPER has a modal popup open (startup project chooser, crash recovery, missing plugin, or render-stats/overwrite prompt) — modal dialogs pause `reaper.defer()` until dismissed.

## 2. Calling Typed Tools vs. Raw Lua (`eval`)

```sh
# Typed tool call (JSON object argument)
reaper-mcp-bridge call get_project_info
reaper-mcp-bridge call list_tracks
reaper-mcp-bridge call list_items '{"track_index": 0}'
reaper-mcp-bridge call list_fx '{"track_index": 0, "include_params": true, "param_filter": "gain"}'

# Read arguments from a file or stdin (avoids shell quoting headaches, esp. PowerShell)
reaper-mcp-bridge call rename_regions --args-file renames.json
'{"track_index": 0}' | reaper-mcp-bridge call list_fx --args-file -
# On Windows PowerShell inline, escape inner quotes:
reaper-mcp-bridge call list_fx '{\"track_index\": 0}'

# Run arbitrary ReaScript Lua (supports --file, --args, --label, --no-undo)
reaper-mcp-bridge eval "return { tracks = reaper.CountTracks(0) }" --no-undo
reaper-mcp-bridge eval --file script.lua --args '{"prefix": "SFX_"}' --label "custom batch"
```

Prefer typed tools for standard operations (`tracks`, `editing`, `midi`, `mixing`, `render`, `batch`, `analysis`); use `eval` when you need custom logic in one round-trip.

## 3. Common Workflows

### Inspect Project & Audio QC (Read-Only)
```sh
reaper-mcp-bridge call get_project_info
reaper-mcp-bridge call list_regions
reaper-mcp-bridge call list_items
reaper-mcp-bridge call measure_items_loudness '{"check_silence": true}'
```
`measure_items_loudness` computes LUFS-I, Peak dBFS, True Peak dBTP, clipping flags, and optional leading/trailing silence without writing files or triggering `RENDER_STATS` dialogs.

### Rename Regions Precisely
```sh
# Map specific region indices
reaper-mcp-bridge call rename_regions '{"renames": [{"region_index": 1, "name": "UI_Click"}, {"region_index": 2, "name": "UI_Hover"}]}'

# Fill only unnamed regions in timeline order
reaper-mcp-bridge call rename_regions '{"names_in_order": ["Intro", "Loop", "Outro"], "only_unnamed": true}'
```

### Inspect & Tune FX in Real Units
```sh
# Compact FX list (params omitted by default)
reaper-mcp-bridge call list_fx '{"track_index": 0}'

# Filter parameters and inspect formatted display strings (dB / Hz / ms)
reaper-mcp-bridge call list_fx '{"track_index": 0, "include_params": true, "param_filter": "freq"}'

# Adjust normalized (0..1) or native value and get updated formatted string back
reaper-mcp-bridge call set_fx_param '{"track_index": 0, "fx_index": 0, "param_index": 1, "value": 0.5}'
```

### Render / Batch Export Regions
```sh
# Render all regions to a directory (restores prior project render settings by default).
# Pass "source": "master" if the project's Render dialog defaults to Region Render Matrix (RENDER_SETTINGS = 8).
reaper-mcp-bridge call batch_export_regions '{"output_dir": "D:/bounces/sfx", "file_name_pattern": "$region", "source": "master"}'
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
