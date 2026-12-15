"""
Reaper CLI tool registry assembly.

Registers core diagnostics (`ping`, `reaper_eval`, `bridge_status`) and all
domain tool modules (`project`, `tracks`, `editing`, `midi`, `mixing`,
`render`, `batch`, `analysis`) onto the shared `registry` instance.
"""

from __future__ import annotations

from typing import Any

from reaper_cli.bridge_client import (
    BridgeError,
    eval_lua,
    ping as bridge_ping,
    read_bridge_state,
    resolve_bridge_dir,
)
from reaper_cli.registry import ToolRegistry
from reaper_cli.tools import (
    analysis,
    batch,
    editing,
    midi,
    mixing,
    project,
    render,
    tracks,
)
from reaper_cli.tools._helpers import ANNOT_EVAL, ANNOT_READ_ONLY


registry = ToolRegistry()


@registry.tool(
    description=(
        "Health check: confirm the REAPER bridge is running. "
        "Returns {pong: true, time: <reaper time>} on success."
    ),
    annotations=ANNOT_READ_ONLY,
)
async def ping() -> dict[str, Any]:
    return await bridge_ping()


@registry.tool(
    description=(
        "Execute arbitrary Lua inside REAPER. The `reaper` global is available; "
        "values you `return` are sent back as JSON. Use this for anything not "
        "covered by a typed tool. Example: `return reaper.GetNumTracks()`. "
        "If you pass `args`, it is exposed in the chunk as the variable `args`."
    ),
    annotations=ANNOT_EVAL,
)
async def reaper_eval(
    code: str,
    label: str = "eval",
    undo: bool = True,
    args: Any = None,
) -> Any:
    return await eval_lua(code, args=args, label=label, undo=undo)


@registry.tool(
    description=(
        "Print the bridge directory and state the Python side is using. Useful "
        "when diagnosing setup issues (it must match the Lua side)."
    ),
    annotations=ANNOT_READ_ONLY,
)
async def bridge_status() -> dict[str, Any]:
    d, source = resolve_bridge_dir()
    state = read_bridge_state(d)
    try:
        info = await bridge_ping(timeout=2.0, wait_if_busy=False)
        running = True
    except BridgeError as e:
        info = {"error": str(e)}
        running = bool(state and state.get("state") == "busy")
    return {
        "bridge_dir": str(d),
        "bridge_dir_source": source,
        "bridge_dir_exists": d.exists(),
        "bridge_running": running,
        "bridge_state": state,
        "ping": info,
    }


project.register(registry)
tracks.register(registry)
editing.register(registry)
midi.register(registry)
mixing.register(registry)
render.register(registry)
batch.register(registry)
analysis.register(registry)
