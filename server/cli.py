"""Console entry point for reaper-mcp-bridge.

Subcommands:
    serve           Run the MCP server over stdio (default when no args, so
                    MCP client configs don't need a subcommand).
    install-bridge  Copy the Lua bridge into REAPER and (optionally) auto-start it.
    install-skill   Install the bundled SKILL.md for CLI + Skill agent workflows.
    doctor          Diagnose bridge connectivity.
    tools           List registered tools (human-readable table or JSON schemas).
    call            Invoke a registered tool directly from the CLI.
    eval            Execute raw Lua inside REAPER via the bridge.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any


def _cmd_serve(_args: argparse.Namespace) -> int:
    from server.app import main as serve_main

    serve_main()
    return 0


def _cmd_install_bridge(args: argparse.Namespace) -> int:
    from server.installer import InstallError, install_bridge

    try:
        install_bridge(
            reaper_dir=args.reaper_dir,
            resource_dir=args.resource_dir,
            autostart=args.autostart,
        )
    except InstallError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


def _cmd_install_skill(args: argparse.Namespace) -> int:
    from server.installer import InstallError, install_skill

    try:
        install_skill(target=args.target, skills_dir=args.dir)
    except InstallError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


def _cmd_doctor(_args: argparse.Namespace) -> int:
    from server.bridge_client import BridgeError, ping, resolve_bridge_dir

    d, source = resolve_bridge_dir()
    print(f"bridge data dir : {d}")
    print(f"resolved via    : {source}")
    print(f"dir exists      : {d.exists()}")

    try:
        info = asyncio.run(ping(timeout=3.0))
    except BridgeError as e:
        print("bridge running  : NO")
        print(f"  {e}")
        print()
        print("Checklist:")
        print("  - Is REAPER open?")
        print("  - Did you run `reaper-mcp-bridge install-bridge --autostart` and restart REAPER?")
        print("  - REAPER's console should show: [MCP] bridge listening @ <dir>")
        print("  - That <dir> must match the bridge data dir above.")
        return 1
    print(f"bridge running  : YES (pong, reaper time {info.get('time')})")
    return 0


def _annotation_tag(annotations: Any) -> str:
    if annotations is None:
        return "write"
    if getattr(annotations, "read_only_hint", False):
        return "read-only"
    if getattr(annotations, "destructive_hint", False):
        return "destructive"
    return "write"


def _cmd_tools(args: argparse.Namespace) -> int:
    from server.app import mcp

    tools = asyncio.run(mcp.list_tools())
    if args.json:
        payload = [t.model_dump(by_alias=True, exclude_none=True) for t in tools]
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    name_width = max((len(t.name) for t in tools), default=10)
    tag_width = 13  # len("[destructive]")
    for t in tools:
        tag = f"[{_annotation_tag(t.annotations)}]"
        desc = (t.description or "").strip().splitlines()[0] if t.description else ""
        print(f"{t.name:<{name_width}}  {tag:<{tag_width}}  {desc}")
    return 0


def _extract_text_blocks(content: list[Any]) -> list[str]:
    texts: list[str] = []
    for item in content:
        text = getattr(item, "text", None)
        texts.append(text if text is not None else str(item))
    return texts


def _unwrap_call_result(tool_name: str, res: Any, tool_meta: Any) -> Any:
    structured = getattr(res, "structured_content", None)
    if structured is not None:
        schema = getattr(tool_meta, "output_schema", None) if tool_meta else None
        props = schema.get("properties", {}) if isinstance(schema, dict) else {}
        if (
            isinstance(structured, dict)
            and len(structured) == 1
            and "result" in structured
            and set(props.keys()) == {"result"}
        ):
            return structured["result"]
        return structured

    texts = _extract_text_blocks(getattr(res, "content", []) or [])
    if not texts:
        return None
    if len(texts) == 1:
        try:
            return json.loads(texts[0])
        except json.JSONDecodeError:
            return texts[0]

    parsed: list[Any] = []
    for t in texts:
        try:
            parsed.append(json.loads(t))
        except json.JSONDecodeError:
            parsed.append(t)
    return parsed


async def invoke_tool_cli(tool_name: str, arguments: dict[str, Any]) -> tuple[int, str, str]:
    """Invoke a registered MCP tool and return (exit_code, stdout_text, stderr_text)."""
    from server.app import mcp

    tools = await mcp.list_tools()
    tool_map = {t.name: t for t in tools}

    try:
        res = await mcp.call_tool(tool_name, arguments)
    except Exception as e:
        cause = e.__cause__ or e
        return 1, "", f"error: {cause}"

    if getattr(res, "is_error", False):
        texts = _extract_text_blocks(getattr(res, "content", []) or [])
        msg = "\n".join(texts).strip() or "tool returned an error"
        return 1, "", f"error: {msg}"

    value = _unwrap_call_result(tool_name, res, tool_map.get(tool_name))
    if isinstance(value, str):
        return 0, value, ""
    return 0, json.dumps(value, indent=2, ensure_ascii=False), ""


def _read_json_args(json_args: str | None, args_file: str | None) -> dict[str, Any]:
    if args_file is not None and json_args is not None:
        raise ValueError("pass either positional json_args or --args-file, not both")

    if args_file is not None:
        raw = sys.stdin.read() if args_file == "-" else Path(args_file).read_text(encoding="utf-8-sig")
    elif json_args is not None:
        raw = json_args
    else:
        return {}

    raw = raw.lstrip("\ufeff")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("tool arguments must be a JSON object")
    return parsed


def _cmd_call(args: argparse.Namespace) -> int:
    try:
        arguments = _read_json_args(args.json_args, args.args_file)
    except (OSError, json.JSONDecodeError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    code, out, err = asyncio.run(invoke_tool_cli(args.tool_name, arguments))
    if out:
        print(out)
    if err:
        print(err, file=sys.stderr)
    return code


def _read_lua_source(code_arg: str | None, file_arg: str | None) -> str:
    if code_arg is not None and file_arg is not None:
        raise ValueError("pass either inline Lua code or --file, not both")
    if file_arg is not None:
        src = sys.stdin.read() if file_arg == "-" else Path(file_arg).read_text(encoding="utf-8-sig")
    elif code_arg is not None:
        src = code_arg
    else:
        src = sys.stdin.read()
    return src.lstrip("\ufeff")


def _cmd_eval(args: argparse.Namespace) -> int:
    from server.bridge_client import eval_lua

    try:
        lua_code = _read_lua_source(args.code, args.file)
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    if not lua_code.strip():
        print("error: empty Lua code", file=sys.stderr)
        return 1

    parsed_args: Any = None
    if args.args is not None:
        try:
            parsed_args = json.loads(args.args)
        except json.JSONDecodeError as e:
            print(f"error: invalid --args JSON: {e}", file=sys.stderr)
            return 1

    try:
        result = asyncio.run(
            eval_lua(
                lua_code,
                args=parsed_args,
                label=args.label,
                undo=not args.no_undo,
                timeout=args.timeout,
            )
        )
    except Exception as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="reaper-mcp-bridge",
        description="MCP server and CLI for controlling the REAPER DAW.",
    )
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("serve", help="run the MCP server over stdio (default)")

    p_install = sub.add_parser(
        "install-bridge", help="install the Lua bridge into REAPER"
    )
    p_install.add_argument(
        "--reaper-dir",
        help="REAPER program folder (portable installs: where reaper.exe and reaper.ini live)",
    )
    p_install.add_argument(
        "--resource-dir",
        help="REAPER resource folder, overrides detection (where Scripts/ lives)",
    )
    p_install.add_argument(
        "--autostart",
        action="store_true",
        help="load the bridge automatically on REAPER startup (via Scripts/__startup.lua)",
    )

    p_skill = sub.add_parser(
        "install-skill",
        help="install the bundled SKILL.md into an agent's skills directory",
    )
    p_skill.add_argument(
        "--target",
        choices=["agents", "antigravity", "claude", "codex", "cursor", "gemini"],
        default="agents",
        help=(
            "agent skills root (default: agents -> ~/.agents/skills/; "
            "antigravity -> ~/.gemini/config/skills/; "
            "claude -> ~/.claude/skills/; codex -> ~/.codex/skills/; "
            "cursor -> ~/.cursor/skills/; gemini -> ~/.gemini/skills/)"
        ),
    )
    p_skill.add_argument(
        "--dir",
        help="custom skills root directory (overrides --target)",
    )

    sub.add_parser("doctor", help="diagnose bridge connectivity")

    p_tools = sub.add_parser("tools", help="list registered REAPER tools")
    p_tools.add_argument(
        "--json",
        action="store_true",
        help="emit full MCP tool schemas as JSON",
    )

    p_call = sub.add_parser("call", help="invoke a registered tool from the CLI")
    p_call.add_argument("tool_name", help="name of the tool to call")
    p_call.add_argument(
        "json_args",
        nargs="?",
        default=None,
        help="JSON object string of arguments (optional)",
    )
    p_call.add_argument(
        "--args-file",
        help="path to JSON file of arguments ('-' for stdin)",
    )

    p_eval = sub.add_parser("eval", help="run raw Lua inside REAPER via the bridge")
    p_eval.add_argument(
        "code",
        nargs="?",
        default=None,
        help="inline Lua chunk (reads stdin if omitted and --file is not set)",
    )
    p_eval.add_argument(
        "--file",
        help="path to a Lua file ('-' for stdin)",
    )
    p_eval.add_argument(
        "--args",
        default=None,
        help="JSON value exposed as `args` inside the Lua chunk",
    )
    p_eval.add_argument(
        "--label",
        default="cli_eval",
        help="REAPER undo label (default: cli_eval)",
    )
    p_eval.add_argument(
        "--no-undo",
        action="store_true",
        help="do not wrap execution in a REAPER undo block",
    )
    p_eval.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="bridge timeout in seconds (default: 30.0)",
    )

    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    command = args.command or "serve"
    handler = {
        "serve": _cmd_serve,
        "install-bridge": _cmd_install_bridge,
        "install-skill": _cmd_install_skill,
        "doctor": _cmd_doctor,
        "tools": _cmd_tools,
        "call": _cmd_call,
        "eval": _cmd_eval,
    }[command]
    sys.exit(handler(args))


if __name__ == "__main__":
    main()
