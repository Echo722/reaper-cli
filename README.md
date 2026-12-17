# Reaper CLI (`reaper-cli`)

[中文文档](README.zh-CN.md)

Control [REAPER](https://www.reaper.fm/) from AI coding agents (Claude Code, Codex, Antigravity, Cursor, Gemini CLI, OpenCode, ...) or directly from your terminal. Build projects, manage tracks, record and edit, write MIDI, mix, run loudness QC, render, and batch-rename/export — with **zero external Python dependencies** and **zero idle context token overhead**.

```
AI coding agent (via SKILL.md) or terminal user
        │  reaper-cli tools / call / eval / doctor
        ▼
Python CLI  (this package — 100% Python stdlib, zero dependencies)
        │  file IPC: writes <id>.req.json / reads <id>.res.json
        ▼
Lua bridge script  (resident inside REAPER via reaper.defer)
        │  ReaScript API
        ▼
REAPER
```

Design highlights:

- **Zero dependencies, no extra moving parts** — pure Python 3.12+ standard library, no reapy, no network ports, no firewall prompts, no background daemon processes. Python and REAPER talk through JSON files in a bridge directory.
- **Zero idle context overhead** — ships with a bundled Agent Skill ([skills/reaper-cli/SKILL.md](skills/reaper-cli/SKILL.md)) containing workflows and ReaScript pitfalls instead of bloating every conversation turn with 50+ tool JSON schemas.
- **Two layers of tools**:
  - 60 typed, discoverable, `[read-only]` / `[write]` / `[destructive]` tagged tools (project / tracks / editing & layer revision / MIDI / mixing / render & preview / batch / delivery QC);
  - `reaper-cli eval` (`reaper_eval`) as an escape hatch — run arbitrary Lua inside REAPER for anything not covered.
- **Undoable** — every mutating tool is wrapped in a single REAPER undo block (`ReaperCLI: <label>`). Ctrl+Z works cleanly.

## Quick start

Prerequisites:

- REAPER
- [uv](https://docs.astral.sh/uv/) (`winget install astral-sh.uv` / `brew install uv`). uv fetches a suitable Python on its own, so no separate Python install is needed.
- [Git](https://git-scm.com/downloads), which uv uses to download this repository. No Git? See [Install without Git](#install-without-git).

### 1. Install the CLI (once)

```sh
uv tool install git+https://github.com/Echo722/reaper-cli
```

This puts `reaper-cli` on your `PATH`. If the command isn't found afterwards, run `uv tool update-shell` and open a new terminal.

### 2. Install the Lua bridge into REAPER (once)

```sh
reaper-cli install-bridge --autostart
```

This auto-detects your REAPER install (portable installs: add `--reaper-dir "D:\REAPER"`), copies `reaper_cli_bridge.lua` and `json.lua` into REAPER's `Scripts/` folder, and wires it to load on startup. Restart REAPER; its console should show:

```
[ReaperCLI] bridge listening @ <...>/Scripts/reaper_cli_bridge_data
```

Verify end-to-end (use `--wait` right after launching REAPER to wait until the bridge and optional `--project` are ready):

```sh
reaper-cli doctor
reaper-cli doctor --wait --timeout 30
```

### 3. Install the Agent Skill (once)

Install the bundled [skills/reaper-cli/SKILL.md](skills/reaper-cli/SKILL.md) into your coding agent's global skills directory:

```sh
reaper-cli install-skill                      # ~/.agents/skills/ (default: Antigravity, Codex, OpenCode, etc.)
reaper-cli install-skill --target antigravity # ~/.gemini/config/skills/
reaper-cli install-skill --target claude      # ~/.claude/skills/
reaper-cli install-skill --target codex       # ~/.codex/skills/
reaper-cli install-skill --target cursor      # ~/.cursor/skills/
reaper-cli install-skill --target gemini      # ~/.gemini/skills/
reaper-cli install-skill --dir /custom/skills # custom directory
```

### 4. Use it

Drive REAPER directly from the CLI or ask your coding agent in natural language:

```sh
reaper-cli tools
reaper-cli tools --json
reaper-cli call get_project_info
reaper-cli call measure_items_loudness '{"check_silence": true}'
reaper-cli eval "return reaper.CountTracks(0)" --no-undo
```

> **Windows PowerShell tip:** PowerShell 5.1 strips unescaped inner double quotes when calling native `.exe` tools — either pipe JSON via stdin (`'{"check_silence": true}' | reaper-cli call measure_items_loudness --args-file -`) or escape quotes (`'{\"check_silence\": true}'`).

Example prompts for your agent:

- "Look at the current REAPER project: list all tracks and describe the structure."
- "Measure loudness and true peak across all items and flag any clipping or silent items."
- "Create a track called Drums and color it dark red."
- "Insert a 4-bar C–Am–F–G progression on track 0, one chord per bar."
- "Rename all regions to `Take_$num` starting from 01."
- "Export every region to `D:\bounces\session1\`, named after the region."

## Updating

```sh
uv tool upgrade reaper-cli
```

Re-run `reaper-cli install-bridge --autostart` and `reaper-cli install-skill` if a release updates the Lua bridge or `SKILL.md`.

## Install without Git

Install from GitHub's zip download of the `main` branch instead:

```sh
uv tool install https://github.com/Echo722/reaper-cli/archive/refs/heads/main.zip
```

To update, run the same command with `--reinstall` added.

## Tool overview

| Domain | Tools |
|--------|-------|
| Diagnostics | `ping`, `bridge_status`, `reaper_eval` |
| Project | `list_projects`, `open_project`, `get_project_info`, `list_tracks`, `list_regions`, `list_markers`, `list_items`, `new_project`, `save_project_as` |
| Tracks | `add_track`, `delete_track`, `rename_track`, `set_track_volume_db`, `set_track_pan`, `set_track_mute`, `set_track_solo`, `set_track_record_arm`, `set_track_color`, `set_track_folder_depth`, `select_tracks` |
| Record / edit | `play`, `stop`, `record`, `set_cursor`, `set_time_selection`, `clear_time_selection`, `insert_audio_items`, `update_audio_items`, `delete_items`, `split_items_at_time`, `move_selected_items`, `set_selected_item_fades`, `glue_selected_items`, `set_record_input`, `select_items_on_track` |
| MIDI | `insert_midi_item`, `insert_midi_notes`, `create_chord_progression`, `quantize_midi_item` |
| Mixing | `add_fx`, `remove_fx`, `list_fx`, `set_fx_param`, `set_fx_enabled`, `set_master_volume_db` |
| Render | `render_with_current_settings`, `render`, `render_preview`, `get_render_settings` |
| Batch | `batch_rename_items`, `batch_rename_regions`, `rename_regions`, `batch_export_regions`, `normalize_loudness`, `apply_template` |
| Analysis / QC | `measure_items_loudness`, `verify_audio_files` |

`reaper-cli eval` (`reaper_eval`) covers anything else via the [ReaScript API](https://www.reaper.fm/sdk/reascript/reascripthelp.html).

## Security

**`reaper-cli eval` executes arbitrary Lua inside REAPER on your machine.** REAPER's Lua runtime has full access to `os`, `io`, etc. This is intentional — it is the escape hatch that makes the tool set complete for local workflows you operate yourself. Do not expose this bridge directory to untrusted processes or network shares.

## Concurrency & multi-project workflows

- **Multiple agents across separate project tabs (single REAPER instance)**: call `reaper-cli call list_projects` (or `open_project`) once to obtain the target tab's full `.rpp` path or `project_id` (`proj:...`), then pass `--project "<path_or_id>"` on every `call` and `eval` (interactive shells can also set `REAPER_CLI_PROJECT`). The bridge switches to that tab before opening the undo block, runs the command, closes the undo block, and restores the prior foreground tab; if the target tab isn't open, it errors out immediately instead of mutating the active tab.
- **Long renders & queue behavior**: synchronous render actions (`42230`) block REAPER's main thread. The bridge marks `bridge_state.json` as `busy` before dispatching, so concurrent requests from other agents automatically wait in queue rather than timing out at 30 seconds, while closed or modal-frozen idle bridges fast-fail within a few seconds.
- **True parallel rendering (separate portable REAPER)**: if you need to edit one project while another renders uninterrupted, install the bridge into a second portable REAPER (`reaper-cli install-bridge --reaper-dir "D:\REAPER_Render" --autostart`) and point the rendering agent at it via `REAPER_CLI_BRIDGE_DIR="D:\REAPER_Render\Scripts\reaper_cli_bridge_data"`. (If your primary audio interface uses an exclusive ASIO driver, set the background REAPER instance to WASAPI Shared or Dummy Audio.) A single-instance lock prevents two REAPER processes from accidentally consuming requests from the same bridge directory.
- **Same project tab**: do not point two agents at the *same* project tab simultaneously — their undo entries and item/track selections will still interleave.

## Custom bridge directory

By default the bridge data dir lives at `<REAPER resource path>/Scripts/reaper_cli_bridge_data`, and `install-bridge` records its location in a per-user locator file so `reaper-cli` finds portable REAPER installs automatically (resolution order: env `REAPER_CLI_BRIDGE_DIR` > locator file > platform default). To relocate it, set `REAPER_CLI_BRIDGE_DIR` in both REAPER's environment and your shell environment.

## Troubleshooting

- **"timeout waiting for bridge response"** — REAPER isn't open, or the bridge script isn't running. Run `reaper-cli doctor`.
- **No `[ReaperCLI] bridge listening` line in REAPER's console** — re-run `reaper-cli install-bridge --autostart` and restart REAPER, or load `Scripts/reaper_cli_bridge.lua` manually via the Actions list.
- **REAPER is open but the bridge never starts** — a modal dialog (e.g. "Choose Project", crash recovery, missing plugin, or render-stats popup) pauses `reaper.defer()` until dismissed. Close the dialog and retry.
- **Doctor says the dir exists but ping fails** — make sure the directory REAPER prints in its console matches `bridge data dir` from `reaper-cli doctor`.

## Development

```sh
git clone https://github.com/Echo722/reaper-cli && cd reaper-cli
uv run reaper-cli doctor             # check connectivity
uv run --with pytest pytest          # unit tests (no REAPER needed)
uv run python tests/e2e_ping.py      # end-to-end smoke test (REAPER + bridge running)
```

Repo layout:

```
reaper_cli/
  app.py            # Assembles all domain tool modules onto the shared ToolRegistry
  registry.py       # Zero-dependency tool registry, JSON Schema builder & validator
  cli.py            # CLI entry point: install-bridge / install-skill / doctor / tools / call / eval
  installer.py      # Cross-platform Lua bridge & Skill installer
  bridge_client.py  # File IPC client and bridge directory resolution
  bridge_lua/       # In-REAPER Lua bridge script + json.lua
  skill_data/       # Bundled SKILL.md distributed with the package
  tools/            # Domain tool modules (project, tracks, editing, midi, mixing, render, batch, analysis)
skills/
  reaper-cli/SKILL.md
tests/
```

## License

MIT. `reaper_cli/bridge_lua/json.lua` is [rxi/json.lua](https://github.com/rxi/json.lua) (MIT, copyright header preserved in file).
