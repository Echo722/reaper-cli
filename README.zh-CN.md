# Reaper CLI (`reaper-cli`)

[English](README.md)

让 AI Coding Agent（Claude Code、Codex、Antigravity、Cursor、Gemini CLI、OpenCode 等）或终端命令行直接操控 [REAPER](https://www.reaper.fm/)：建工程、管轨道、录音编辑、MIDI 编曲、混音、响度质检、渲染、批量命名与导出。**零第三方 Python 依赖，平时零上下文 Token 占用。**

```
AI Coding Agent (通过 SKILL.md 按需激活) 或终端用户
        │  reaper-cli tools / call / eval / doctor
        ▼
Python CLI (本包 —— 100% Python 标准库，零外部依赖)
        │  文件 IPC：写 <id>.req.json / 读 <id>.res.json
        ▼
Lua 桥脚本 (经 reaper.defer 常驻 REAPER 内)
        │  ReaScript API
        ▼
REAPER
```

设计要点：

- **零第三方依赖、零额外组件**——纯 Python 3.12+ 标准库实现，不用 reapy、不开网络端口、不碰防火墙、无常驻后台守护进程，Python 与 REAPER 之间直接通过本地目录中的 JSON 文件通信。
- **零闲置上下文开销**——内置 Agent Skill（[skills/reaper-cli/SKILL.md](skills/reaper-cli/SKILL.md)），平时不往对话里塞 50+ 工具的 JSON Schema，只在操控 REAPER 时按需调用并附带 ReaScript 实战避坑指南。
- **双层工具设计**：60 个带类型校验与 `[read-only]` / `[write]` / `[destructive]` 标记的高层工具（工程/轨道/编辑与按层返工/MIDI/混音/渲染与局部试听/批量按需导出/成品解码质检），加上 `reaper-cli eval`（`reaper_eval`）任意 Lua 逃生口。
- **单步可撤销**——所有写操作自动包在单个 REAPER undo block（`ReaperCLI: <label>`）中，随时 `Ctrl+Z`。

## 快速开始

前置条件：

- REAPER
- [uv](https://docs.astral.sh/uv/)（`winget install astral-sh.uv` / `brew install uv`）。uv 会自动管理合适的 Python 运行时，无需单独安装 Python。
- [Git](https://git-scm.com/downloads)，供 uv 从 GitHub 拉取仓库。没有 Git？见[不用 Git 安装](#不用-git-安装)。

### 1. 安装 CLI（一次性）

```sh
uv tool install git+https://github.com/Echo722/reaper-cli
```

装好后终端即拥有 `reaper-cli` 命令。若提示找不到命令，运行 `uv tool update-shell` 后重新打开终端。

### 2. 将 Lua 桥装进 REAPER（一次性）

```sh
reaper-cli install-bridge --autostart
```

自动探测 REAPER 安装位置（便携版请加 `--reaper-dir "D:\REAPER"`），将 `reaper_cli_bridge.lua` 与 `json.lua` 拷入 `Scripts/` 并配置启动自动加载。重启 REAPER，控制台应显示：

```
[ReaperCLI] bridge listening @ <...>/Scripts/reaper_cli_bridge_data
```

验证连通性（刚拉起 REAPER 时可加 `--wait` 等待桥接与指定 `--project` 就绪）：

```sh
reaper-cli doctor
reaper-cli doctor --wait --timeout 30
```

### 3. 安装 Agent Skill（一次性）

一条命令将内置的 [skills/reaper-cli/SKILL.md](skills/reaper-cli/SKILL.md) 安装到对应 Coding Agent 的全局技能目录：

```sh
reaper-cli install-skill                      # ~/.agents/skills/ (默认：Antigravity、Codex、OpenCode 等通用)
reaper-cli install-skill --target antigravity # ~/.gemini/config/skills/
reaper-cli install-skill --target claude      # ~/.claude/skills/
reaper-cli install-skill --target codex       # ~/.codex/skills/
reaper-cli install-skill --target cursor      # ~/.cursor/skills/
reaper-cli install-skill --target gemini      # ~/.gemini/skills/
reaper-cli install-skill --dir /custom/skills # 自定义目录
```

### 4. 开始使用

可在任意目录通过命令行直接调用，或用自然语言让 Agent 操作：

```sh
reaper-cli tools
reaper-cli tools --json
reaper-cli call get_project_info
reaper-cli call measure_items_loudness '{"check_silence": true}'
reaper-cli eval "return reaper.CountTracks(0)" --no-undo
```

> **Windows PowerShell 提示：** PowerShell 5.1 调用原生 `.exe` 时会剥掉未转义的内部双引号，建议通过标准输入传参（`'{"check_silence": true}' | reaper-cli call measure_items_loudness --args-file -`）或转义双引号（`'{\"check_silence\": true}'`）。

常见自然语言指令示例：

- "看一下当前 REAPER 工程：列出所有轨道，告诉我大致结构。"
- "检查当前所有音频 item 的 LUFS 和 True Peak，标记是否有削波或静音素材。"
- "新建一条叫 Drums 的轨道，颜色设成暗红色。"
- "在轨道 0 插一段 4 小节的 C–Am–F–G 进行，每个和弦一小节。"
- "把所有 region 重命名成 `Take_$num` 格式，从 01 开始。"
- "把所有 region 导出到 `D:\bounces\session1\`，文件名用 region 名字。"

## 更新

```sh
uv tool upgrade reaper-cli
```

如果新版本更新了 Lua 桥脚本或 `SKILL.md`，重跑一次 `reaper-cli install-bridge --autostart` 和 `reaper-cli install-skill` 即可同步。

## 不用 Git 安装

直接通过 GitHub `main` 分支源码压缩包安装：

```sh
uv tool install https://github.com/Echo722/reaper-cli/archive/refs/heads/main.zip
```

更新时在同一条命令后加上 `--reinstall`。

## 工具速览

| 模块 | 工具 |
|------|------|
| 诊断 | `ping`, `bridge_status`, `reaper_eval` |
| 工程 | `list_projects`, `open_project`, `get_project_info`, `list_tracks`, `list_regions`, `list_markers`, `list_items`, `new_project`, `save_project_as` |
| 轨道 | `add_track`, `delete_track`, `rename_track`, `set_track_volume_db`, `set_track_pan`, `set_track_mute`, `set_track_solo`, `set_track_record_arm`, `set_track_color`, `set_track_folder_depth`, `select_tracks` |
| 录音/编辑 | `play`, `stop`, `record`, `set_cursor`, `set_time_selection`, `clear_time_selection`, `insert_audio_items`, `update_audio_items`, `delete_items`, `split_items_at_time`, `move_selected_items`, `set_selected_item_fades`, `glue_selected_items`, `set_record_input`, `select_items_on_track` |
| MIDI | `insert_midi_item`, `insert_midi_notes`, `create_chord_progression`, `quantize_midi_item` |
| 混音 | `add_fx`, `remove_fx`, `list_fx`, `set_fx_param`, `set_fx_enabled`, `set_master_volume_db` |
| 渲染 | `render_with_current_settings`, `render`, `render_preview`, `get_render_settings` |
| 批量 | `batch_rename_items`, `batch_rename_regions`, `rename_regions`, `batch_export_regions`, `normalize_loudness`, `apply_template` |
| 音频分析 / QC | `measure_items_loudness`, `verify_audio_files` |

其余 ReaScript 操作均可通过 `reaper-cli eval`（`reaper_eval`）一行跑完，参考 [ReaScript API](https://www.reaper.fm/sdk/reascript/reascripthelp.html)。

## 安全

**`reaper-cli eval` 可以在本机 REAPER 的 Lua 环境中执行任意代码**（包含 `os`、`io` 等标准库）。这是为了让本机可信 Agent 拥有完整 ReaScript 能力而保留的逃生口。请勿将桥接数据目录暴露在不可信进程或公共网络共享目录中。

## 并发与多工程工作流

- **单 REAPER 实例内多 Agent 分别操控不同工程 Tab**：先调用 `reaper-cli call list_projects`（或 `open_project`）获取目标 Tab 的完整 `.rpp` 路径或 `project_id`（`proj:...`），随后在每条 `call` 与 `eval` 命令上显式带上 `--project "<路径或ID>"`（人手敲终端也可设环境变量 `REAPER_CLI_PROJECT`）。Lua 桥会在开启 Undo 块前自动切到目标 Tab、执行完关闭 Undo 块并切回原前台 Tab；若目标工程未打开会立即报错拦截，绝不会退回并误改当前激活 Tab。
- **渲染阻塞与智能排队**：`42230` 渲染期间 REAPER 主线程同步阻塞，桥在分发前会将 `bridge_state.json` 标记为 `busy`，其他 Agent 的并发请求会自动排队等待而不会在 30 秒时误超时；而当 REAPER 未启动或在空闲时被模态弹窗卡死时，客户端会在数秒内快速报错。
- **真正并行的后台长渲染（独立便携版 REAPER）**：如果需要一边长时间离线渲染、一边零打断编辑另一个工程，可额外准备一套独立便携版 REAPER（`reaper-cli install-bridge --reaper-dir "D:\REAPER_Render" --autostart`），让负责渲染的终端设置 `REAPER_CLI_BRIDGE_DIR="D:\REAPER_Render\Scripts\reaper_cli_bridge_data"` 即可物理隔离并行（若主实例占用独占 ASIO 驱动，后台便携版可设为 WASAPI Shared 或 Dummy Audio）。同一桥目录内置单实例锁，会自动阻止同配置双开的第二个 REAPER 争抢请求。
- **同一工程 Tab**：请勿让两个 Agent 同时修改**同一个**工程 Tab，否则 Undo 历史与轨道/Item 选区仍会互相穿插。

## 自定义桥目录

桥数据目录默认位于 `<REAPER resource path>/Scripts/reaper_cli_bridge_data`，`install-bridge` 会将实际路径写入用户级 locator 配置文件，因此便携版 REAPER 也无需手配环境变量（解析优先级：环境变量 `REAPER_CLI_BRIDGE_DIR` > locator 文件 > 平台默认路径）。如需自定义目录，在 REAPER 启动环境与终端环境中同时设置 `REAPER_CLI_BRIDGE_DIR` 即可。

## 故障排查

- **"timeout waiting for bridge response"**——REAPER 未启动或桥脚本未加载，执行 `reaper-cli doctor` 检查。
- **REAPER 控制台没有 `[ReaperCLI] bridge listening`**——重跑 `reaper-cli install-bridge --autostart` 并重启 REAPER，或在 Actions 列表手动加载 `Scripts/reaper_cli_bridge.lua`。
- **REAPER 开着但 `doctor` 超时**——REAPER 存在模态弹窗（如工程选择框、崩溃恢复、缺失插件提示、渲染统计/覆盖确认弹窗）时会暂停 `reaper.defer()` 循环，关闭弹窗后立即恢复。
- **`doctor` 显示目录存在但 ping 失败**——核对 REAPER 控制台输出的监听目录与 `reaper-cli doctor` 输出的 `bridge data dir` 是否一致。

## 开发

```sh
git clone https://github.com/Echo722/reaper-cli && cd reaper-cli
uv run reaper-cli doctor             # 检查桥接状态
uv run --with pytest pytest          # 运行单元测试（不需要启动 REAPER）
uv run python tests/e2e_ping.py      # 端到端冒烟测试（需启动 REAPER 并加载桥脚本）
```

仓库结构：

```
reaper_cli/
  app.py            # 汇总注册全部领域工具模块
  registry.py       # 零依赖工具注册器、JSON Schema 生成与参数校验
  cli.py            # CLI 入口：install-bridge / install-skill / doctor / tools / call / eval
  installer.py      # 跨平台 Lua 桥与 Skill 安装器
  bridge_client.py  # 文件 IPC 客户端与目录解析
  bridge_lua/       # REAPER 内驻 Lua 桥脚本与 json.lua
  skill_data/       # 随包分发的内置 SKILL.md
  tools/            # 分域工具模块（project / tracks / editing / midi / mixing / render / batch / analysis）
skills/
  reaper-cli/SKILL.md
tests/
```

## 许可

MIT。`reaper_cli/bridge_lua/json.lua` 来自 [rxi/json.lua](https://github.com/rxi/json.lua)（MIT，版权声明保留在文件头内）。
