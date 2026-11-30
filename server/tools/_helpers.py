"""Shared utilities and ToolAnnotations presets for tool modules.

All tools push Lua snippets through `eval_lua`. Pass dynamic values via `args`
(JSON-encoded by the bridge and exposed as `args` inside the Lua chunk) rather
than f-string interpolation — keeps it safe from injection and avoids escaping
bugs.
"""

from __future__ import annotations

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations


class ToolValueError(ToolError, ValueError):
    """Invalid tool argument whose message is surfaced to MCP clients."""


class ToolNotImplementedError(ToolError, NotImplementedError):
    """Unsupported tool option whose message is surfaced to MCP clients."""


ANNOT_READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)

ANNOT_MUTATE_IDEMPOTENT = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)

ANNOT_MUTATE_ADDITIVE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)

ANNOT_DESTRUCTIVE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=False,
)

ANNOT_EVAL = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=True,
)


def clamp_rgb(r: int, g: int, b: int) -> list[int]:
    """Clamp RGB channels to 0..255."""
    return [max(0, min(255, int(v))) for v in (r, g, b)]


def db_to_amp_snippet(var: str = "db") -> str:
    """Lua expression converting dB to REAPER's linear gain. REAPER uses
    10^(dB/20). Inserts via f-string: f'{db_to_amp_snippet("db")}' -> '10 ^ (db / 20)'.
    """
    return f"10 ^ ({var} / 20)"


def amp_to_db_snippet(var: str = "amp") -> str:
    """Inverse of db_to_amp_snippet — REAPER returns linear gain in many getters."""
    return f"(20 * (math.log({var}) / math.log(10)))"
