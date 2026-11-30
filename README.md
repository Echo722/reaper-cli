# reaper-mcp-bridge

[中文文档](README.zh-CN.md)

Control [REAPER](https://www.reaper.fm/) from AI agents — Claude (Desktop / Code), Codex, or any MCP-capable client. Build projects, manage tracks, record and edit, write MIDI, mix, run loudness QC, render, and batch-rename/export — either over MCP or via the zero-overhead CLI + Skill workflow.

```
Claude / Codex / any MCP client (or shell agent via CLI + SKILL.md)
        │  MCP (stdio, JSON-RPC)  ──or──  reaper-mcp-bridge tools / call / eval
        ▼
Python server / CLI  (this package, mcp >= 2.2)
        │  file IPC: writes <id>.req.json / reads <id>.res.json
        ▼
Lua bridge script  (resident inside REAPER via reaper.defer)
        │  ReaScript API
        ▼
REAPER
```

Design highlights:

- **No extra moving parts** — no reapy, no network ports, no firewall prompts. The Python server and REAPER talk through JSON files in a directory.
- **Two modes of use**:
  - **MCP stdio server** (`reaper-mcp-bridge`) with `ToolAnnotations` (`readOnlyHint`, `destructiveHint`, `idempotentHint`) so clients can auto-approve read-only inspections while gating destructive actions;
  - **CLI + Skill mode** (`reaper-mcp-bridge tools` / `call` / `eval` + [skills/reaper-mcp-bridge/SKILL.md](skills/reaper-mcp-bridge/SKILL.md)) for zero idle context token overhead when you only automate REAPER occasionally.
- **Two layers of tools**:
  - ~50+ typed, discoverable, undo-friendly tools (project / tracks / editing / MIDI / mixing / render / batch / audio QC);
  - `reaper_eval` (`eval` in CLI) as an escape hatch — run arbitrary Lua inside REAPER for anything not covered.
- **Undoable** — every mutating tool is wrapped in a single REAPER undo block. Ctrl+Z works, and tool names show up in REAPER's undo history.

## Quick start

Prerequisites:

- REAPER
- [uv](https://docs.astral.sh/uv/) (`winget install astral-sh.uv` / `brew install uv`). uv fetches a suitable Python and the dependencies on its own, so no separate Python install is needed.
- [Git](https://git-scm.com/downloads), which uv uses to download this repository. No Git? See [Install without Git](#install-without-git).

### 1. Install the package (once)

```sh
uv tool install git+https://github.com/Echo722/reaper-mcp-bridge
```

This puts a `reaper-mcp-bridge` command on your PATH. Your agent starts it locally, so it keeps working without network access. If the command isn't found afterwards, run `uv tool update-shell` and open a new terminal.

### 2. Install the Lua bridge into REAPER (once)

```sh
reaper-mcp-bridge install-bridge --autostart
```

This auto-detects your REAPER install (portable installs: add `--reaper-dir "D:\REAPER"`), copies the bridge script into REAPER's `Scripts/` folder, and wires it to load on startup. Restart REAPER; its console should show:

```
[MCP] bridge listening @ <...>/Scripts/reaper_mcp_bridge_data
```

Verify end-to-end:

```sh
reaper-mcp-bridge doctor
```

### 3. Register the server (or use CLI + Skill mode)

#### Option A: Register as an MCP stdio server

**Claude Code**

```sh
claude mcp add --scope user reaper -- reaper-mcp-bridge
```

**Claude Desktop** — merge [examples/claude_desktop_config.example.json](examples/claude_desktop_config.example.json) into your `claude_desktop_config.json`, then fully quit and relaunch Claude Desktop.

**Codex CLI** — add to `~/.codex/config.toml` (see [examples/codex_config.example.toml](examples/codex_config.example.toml)):

```toml
[mcp_servers.reaper]
command = "reaper-mcp-bridge"
```

**Google Antigravity** — add to `~/.gemini/config/mcp_config.json` (inspectable in the UI under **Additional Options (...) > MCP Servers**):

```json
{
  "mcpServers": {
    "reaper": {
      "command": "reaper-mcp-bridge"
    }
  }
}
```

**Cursor** — add the same `"reaper"` block under `"mcpServers"` in `~/.cursor/mcp.json` (global) or `<project>/.cursor/mcp.json` (project).

**Gemini CLI** — add the same `"reaper"` block under `"mcpServers"` in `~/.gemini/settings.json` (verify inside a session with `/mcp`).

**Any other stdio MCP client** (VS Code extensions such as Cline / Roo Code, OpenCode, etc.) — configure a stdio server with command `reaper-mcp-bridge` and no arguments. If a GUI client doesn't inherit your shell `PATH`, give it the full executable path (`uv tool dir --bin` prints the folder it lives in).

#### Option B: CLI + Skill mode (zero idle context overhead)

For coding agents with shell access (Claude Code, Codex, Antigravity, Cursor, Gemini CLI, etc.), you can skip keeping 50+ MCP tool schemas in context on every turn and install the bundled [skills/reaper-mcp-bridge/SKILL.md](skills/reaper-mcp-bridge/SKILL.md) with one command:

```sh
reaper-mcp-bridge install-skill                      # ~/.agents/skills/ (default: Antigravity, Codex, OpenCode, etc.)
reaper-mcp-bridge install-skill --target antigravity # ~/.gemini/config/skills/
reaper-mcp-bridge install-skill --target claude      # ~/.claude/skills/
reaper-mcp-bridge install-skill --target cursor      # ~/.cursor/skills/
reaper-mcp-bridge install-skill --target gemini      # ~/.gemini/skills/
reaper-mcp-bridge install-skill --dir /custom/skills # custom directory
```

Then drive REAPER from any folder via the CLI:

```sh
reaper-mcp-bridge tools
reaper-mcp-bridge call get_project_info
reaper-mcp-bridge call measure_items_loudness '{"check_silence": true}'
reaper-mcp-bridge eval "return reaper.GetNumTracks()" --no-undo
```

> **Windows PowerShell tip:** PowerShell 5.1 strips unescaped inner double quotes when calling native `.exe` tools — either pipe JSON via stdin (`'{"check_silence": true}' | reaper-mcp-bridge call measure_items_loudness --args-file -`) or escape quotes (`'{\"check_silence\": true}'`).

### 4. Use it

Open REAPER, then ask your agent things like:

- "Look at the current project: list all tracks and describe the structure."
- "Measure loudness and true peak across all items and flag any clipping or silent items."
- "Create a track called Drums and color it dark red."
- "Insert a 4-bar C–Am–F–G progression on track 0, one chord per bar."
- "Rename all regions to `Take_$num` starting from 01."
- "Export every region to `D:\bounces\session1\`, named after the region."

## Updating

```sh
uv tool upgrade reaper-mcp-bridge
```

Then restart your agent (or reconnect the `reaper` server) so it starts the new version.

## Install without Git

Install from GitHub's zip download of the `main` branch instead:

```sh
uv tool install https://github.com/Echo722/reaper-mcp-bridge/archive/refs/heads/main.zip
```

To update, run the same command with `--reinstall` added. Everything else in [Quick start](#quick-start) stays the same.

## Tool overview

| Domain | Tools |
|--------|-------|
| Diagnostics | `ping`, `bridge_status`, `reaper_eval` |
| Project | `get_project_info`, `list_tracks`, `list_regions`, `list_markers`, `list_items`, `new_project`, `save_project_as` |
| Tracks | `add_track`, `delete_track`, `rename_track`, `set_track_volume_db`, `set_track_pan`, `set_track_mute`, `set_track_solo`, `set_track_record_arm`, `set_track_color`, `set_track_folder_depth`, `select_tracks` |
| Record / edit | `play`, `stop`, `record`, `set_cursor`, `set_time_selection`, `clear_time_selection`, `split_items_at_time`, `move_selected_items`, `set_selected_item_fades`, `glue_selected_items`, `set_record_input`, `select_items_on_track` |
| MIDI | `insert_midi_item`, `insert_midi_notes`, `create_chord_progression`, `quantize_midi_item` |
| Mixing | `add_fx`, `remove_fx`, `list_fx`, `set_fx_param`, `set_fx_enabled`, `set_master_volume_db` |
| Render | `render_with_current_settings`, `render`, `get_render_settings` |
| Batch | `batch_rename_items`, `batch_rename_regions`, `rename_regions`, `batch_export_regions`, `normalize_loudness`, `apply_template` |
| Analysis / QC | `measure_items_loudness` |

`reaper_eval` covers anything else via the [ReaScript API](https://www.reaper.fm/sdk/reascript/reascripthelp.html).

## Security

**`reaper_eval` is arbitrary code execution on your machine.** The Lua environment inside REAPER has full access to `os`, `io`, etc. — any agent allowed to call this server can, in principle, run any command as you. This is by design (it is the escape hatch that makes the tool set complete), and it is fine for the intended use: a trusted, local agent you operate yourself. Do **not** expose this server to untrusted clients, and review your agent's tool-permission settings if you want a human in the loop for `reaper_eval`.

## Concurrency

Multiple agents can be registered (and even connected) at the same time — each spawns its own server process, and requests never collide thanks to per-request IDs. However, the tools are **not** coordinated across agents: two agents editing the same project simultaneously will interleave undo entries and stomp on each other's selections. Recommended usage: let one agent work at a time.

## Custom bridge directory

By default the bridge data dir lives at `<REAPER resource path>/Scripts/reaper_mcp_bridge_data`, and `install-bridge` records its location so the Python side finds it automatically (env `REAPER_MCP_BRIDGE_DIR` > locator file > platform default). To relocate it, set `REAPER_MCP_BRIDGE_DIR` in both the environment REAPER starts from and the `env` block of your MCP client config.

## Troubleshooting

- **"timeout waiting for bridge response"** — REAPER isn't open, or the bridge script isn't running. Run `reaper-mcp-bridge doctor`.
- **No `[MCP] bridge listening` line in REAPER's console** — re-run `reaper-mcp-bridge install-bridge --autostart` and restart REAPER, or load `Scripts/reaper_mcp_bridge.lua` manually via the Actions list.
- **REAPER is open but the bridge never starts** — a startup dialog (e.g. "Choose Project" / crash recovery) blocks `__startup.lua` until dismissed. Close the dialog; the bridge loads right after.
- **Doctor says the dir exists but ping fails** — make sure the dir REAPER prints in its console matches the one doctor prints.

## Development

```sh
git clone https://github.com/Echo722/reaper-mcp-bridge && cd reaper-mcp-bridge
uv run reaper-mcp-bridge doctor      # uv creates the env on first run
uv run --with pytest pytest          # unit tests (no REAPER needed)
uv run python tests/e2e_ping.py      # end-to-end (REAPER + bridge running)
```

Repo layout:

```
server/
  app.py            # MCPServer entry point (tool registration, mcp >= 2.2)
  cli.py            # console entry: serve / install-bridge / install-skill / doctor / tools / call / eval
  installer.py      # cross-platform Lua bridge & skill installer
  bridge_client.py  # file IPC client + bridge dir resolution
  bridge_lua/       # the Lua side (shipped as package data)
  skill_data/       # bundled SKILL.md (shipped as package data for `install-skill`)
  tools/            # typed tools by domain (incl. analysis.py)
skills/
  reaper-mcp-bridge/SKILL.md  # agent skill for CLI + Lua eval workflow
examples/           # MCP client config templates
tests/
```

## License

MIT. `server/bridge_lua/json.lua` is [rxi/json.lua](https://github.com/rxi/json.lua) (MIT, copyright header retained in file).
