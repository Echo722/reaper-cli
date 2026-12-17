"""Console entry point for reaper-cli.

Subcommands:
    install-bridge  Copy the Lua bridge into REAPER and (optionally) auto-start it.
    install-skill   Install the bundled SKILL.md for AI coding agent workflows.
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
import time
from pathlib import Path
from typing import Any

from reaper_cli import __version__


def _configure_stdio_utf8() -> None:
    """Ensure stdout/stderr emit UTF-8 on Windows consoles/pipes instead of GBK/CP1252."""
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        reconf = getattr(stream, "reconfigure", None)
        if not callable(reconf):
            continue
        enc = (getattr(stream, "encoding", None) or "").lower().replace("-", "")
        if enc != "utf8":
            try:
                reconf(encoding="utf-8")
            except (OSError, ValueError):
                pass


def _read_stdin_utf8() -> str:
    """Read stdin strictly as UTF-8 (with BOM tolerance), bypassing locale ANSI
    codepages (such as CP936/GBK on Windows PowerShell pipes)."""
    buf = getattr(sys.stdin, "buffer", None)
    if buf is not None:
        raw_bytes = buf.read()
        try:
            return raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError as e:
            raise ValueError(
                f"stdin is not valid UTF-8 ({e}); ensure piped input is UTF-8 encoded"
            ) from e
    return sys.stdin.read().lstrip("\ufeff")


def _resolve_cli_project(args: argparse.Namespace) -> str | None:
    top = getattr(args, "project", None)
    sub = getattr(args, "sub_project", None)
    if top is not None and sub is not None and top != sub:
        raise ValueError(f"conflicting --project values: {top!r} vs {sub!r}")
    return sub if sub is not None else top


def _cmd_install_bridge(args: argparse.Namespace) -> int:
    from reaper_cli.installer import InstallError, install_bridge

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
    from reaper_cli.installer import InstallError, install_skill

    try:
        install_skill(target=args.target, skills_dir=args.dir)
    except InstallError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    from reaper_cli.bridge_client import (
        BridgeError,
        MAX_BUSY_WAIT_SEC,
        ping,
        read_bridge_state,
        resolve_bridge_dir,
        wait_for_bridge_sync,
    )

    try:
        target_project = _resolve_cli_project(args)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    wait_mode = bool(getattr(args, "wait", False))
    emit_json = bool(getattr(args, "json", False))
    raw_timeout = getattr(args, "timeout", None)
    eff_timeout = float(raw_timeout) if raw_timeout is not None else (30.0 if wait_mode else 3.0)

    d, source = resolve_bridge_dir()

    if wait_mode or target_project is not None:
        try:
            ready_kwargs: dict[str, Any] = {
                "timeout": eff_timeout,
                "fast_fail_stale": not wait_mode,
            }
            if target_project is not None:
                ready_kwargs["project"] = target_project
            report = wait_for_bridge_sync(**ready_kwargs)
        except BridgeError as e:
            if emit_json:
                err_payload = {
                    "ok": False,
                    "ready": False,
                    "error": str(e),
                    "bridge_dir": str(d),
                    "bridge_dir_source": source,
                    "dir_exists": d.exists(),
                    **e.details,
                }
                print(json.dumps(err_payload, indent=2, ensure_ascii=False))
                return 1
            print(f"bridge data dir : {d}")
            print(f"resolved via    : {source}")
            print(f"dir exists      : {d.exists()}")
            if target_project:
                print(f"target project  : {target_project}")
            print("bridge running  : NO")
            print(f"  {e}")
            return 1

        if emit_json:
            print(json.dumps({"ok": True, **report}, indent=2, ensure_ascii=False))
            return 0

        info = report.get("ping") or {}
        ver = info.get("bridge_version")
        inst = info.get("instance_id")
        meta = f"reaper time {info.get('time')}"
        if ver is not None:
            meta += f", protocol v{ver}"
        if inst:
            meta += f", instance {inst}"
        if wait_mode:
            meta += f", ready in {report.get('elapsed_sec', 0.0):.2f}s"

        print(f"bridge data dir : {d}")
        print(f"resolved via    : {source}")
        print(f"dir exists      : {d.exists()}")
        print(f"bridge running  : YES (pong, {meta})")
        proj_info = report.get("project")
        if isinstance(proj_info, dict):
            ppath = proj_info.get("project_path") or "(unsaved)"
            print(
                f"project ready   : YES ({proj_info.get('project_id')} {ppath}, "
                f"{proj_info.get('num_tracks')} tracks)"
            )
        return 0

    try:
        info = asyncio.run(ping(timeout=eff_timeout, wait_if_busy=False))
    except BridgeError as e:
        st = read_bridge_state(d)
        if st and st.get("state") == "busy":
            busy_since = st.get("busy_since") or st.get("heartbeat")
            age = (time.time() - busy_since) if isinstance(busy_since, (int, float)) else 0.0
            if 0.0 <= age <= MAX_BUSY_WAIT_SEC:
                label = st.get("label") or "request"
                inst = st.get("instance_id") or "unknown"
                if emit_json:
                    print(
                        json.dumps(
                            {
                                "ok": True,
                                "ready": True,
                                "busy": True,
                                "bridge_dir": str(d),
                                "bridge_dir_source": source,
                                "bridge_state": st,
                            },
                            indent=2,
                            ensure_ascii=False,
                        )
                    )
                    return 0
                print(f"bridge data dir : {d}")
                print(f"resolved via    : {source}")
                print(f"dir exists      : {d.exists()}")
                print(
                    f"bridge running  : YES (busy executing {label!r} for {age:.0f}s, "
                    f"instance {inst})"
                )
                return 0

        if emit_json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "ready": False,
                        "error": str(e),
                        "bridge_dir": str(d),
                        "bridge_dir_source": source,
                        "dir_exists": d.exists(),
                        "bridge_state": st,
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 1

        print(f"bridge data dir : {d}")
        print(f"resolved via    : {source}")
        print(f"dir exists      : {d.exists()}")
        print("bridge running  : NO")
        print(f"  {e}")
        print()
        print("Checklist:")
        print("  - Is REAPER open (and free of modal popups)?")
        print("  - Did you run `reaper-cli install-bridge --autostart` and restart REAPER?")
        print("  - REAPER's console should show: [ReaperCLI] bridge ... listening @ <dir>")
        print("  - That <dir> must match the bridge data dir above.")
        return 1

    if emit_json:
        print(
            json.dumps(
                {
                    "ok": True,
                    "ready": True,
                    "bridge_dir": str(d),
                    "bridge_dir_source": source,
                    "ping": info,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    ver = info.get("bridge_version")
    inst = info.get("instance_id")
    meta = f"reaper time {info.get('time')}"
    if ver is not None:
        meta += f", protocol v{ver}"
    if inst:
        meta += f", instance {inst}"
    print(f"bridge data dir : {d}")
    print(f"resolved via    : {source}")
    print(f"dir exists      : {d.exists()}")
    print(f"bridge running  : YES (pong, {meta})")
    return 0


def _cmd_tools(args: argparse.Namespace) -> int:
    from reaper_cli.app import registry

    tools = registry.list_tools()
    if args.json:
        payload = [t.to_dict() for t in tools]
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    name_width = max((len(t.name) for t in tools), default=10)
    tag_width = 13  # len("[destructive]")
    for t in tools:
        tag = f"[{t.annotations.tag}]"
        desc = (t.description or "").strip().splitlines()[0] if t.description else ""
        print(f"{t.name:<{name_width}}  {tag:<{tag_width}}  {desc}")
    return 0


async def invoke_tool_cli(
    tool_name: str,
    arguments: dict[str, Any],
    *,
    project: str | None = None,
) -> tuple[int, str, str]:
    """Invoke a registered tool and return (exit_code, stdout_text, stderr_text)."""
    from reaper_cli.app import registry
    from reaper_cli.bridge_client import use_project

    try:
        if project is not None:
            with use_project(project):
                value = await registry.call_tool(tool_name, arguments)
        else:
            value = await registry.call_tool(tool_name, arguments)
    except Exception as e:
        cause = e.__cause__ or e
        return 1, "", f"error: {cause}"

    if isinstance(value, str):
        return 0, value, ""
    return 0, json.dumps(value, indent=2, ensure_ascii=False), ""


def _read_json_args(json_args: str | None, args_file: str | None) -> dict[str, Any]:
    if args_file is not None and json_args is not None:
        raise ValueError("pass either positional json_args or --args-file, not both")

    if args_file is not None:
        raw = _read_stdin_utf8() if args_file == "-" else Path(args_file).read_text(encoding="utf-8-sig")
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
        target_project = _resolve_cli_project(args)
        arguments = _read_json_args(args.json_args, args.args_file)
    except (OSError, json.JSONDecodeError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    code, out, err = asyncio.run(
        invoke_tool_cli(args.tool_name, arguments, project=target_project)
    )
    if out:
        print(out)
    if err:
        print(err, file=sys.stderr)
    return code


def _read_lua_source(code_arg: str | None, file_arg: str | None) -> str:
    if code_arg is not None and file_arg is not None:
        raise ValueError("pass either inline Lua code or --file, not both")
    if file_arg is not None:
        src = _read_stdin_utf8() if file_arg == "-" else Path(file_arg).read_text(encoding="utf-8-sig")
    elif code_arg is not None:
        src = code_arg
    else:
        src = _read_stdin_utf8()
    return src.lstrip("\ufeff")


def _cmd_eval(args: argparse.Namespace) -> int:
    from reaper_cli.bridge_client import eval_lua

    try:
        target_project = _resolve_cli_project(args)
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

    eval_kwargs: dict[str, Any] = {
        "args": parsed_args,
        "label": args.label,
        "undo": not args.no_undo,
        "timeout": args.timeout,
    }
    if target_project is not None:
        eval_kwargs["project"] = target_project

    try:
        result = asyncio.run(eval_lua(lua_code, **eval_kwargs))
    except Exception as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


_PROJECT_HELP = (
    "target a specific open REAPER project tab by full .rpp path or "
    "project_id ('proj:...' from list_projects); errors if not found "
    "(env fallback: REAPER_CLI_PROJECT)"
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="reaper-cli",
        description="Zero-dependency CLI for controlling the REAPER DAW.",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "-p",
        "--project",
        default=None,
        help=_PROJECT_HELP,
    )
    sub = parser.add_subparsers(dest="command")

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

    p_doctor = sub.add_parser("doctor", help="diagnose bridge connectivity (or --wait until ready)")
    p_doctor.add_argument(
        "-w",
        "--wait",
        action="store_true",
        help="wait up to --timeout seconds for REAPER bridge (and optional --project) to become ready",
    )
    p_doctor.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="readiness timeout in seconds (default: 30.0 with --wait, 3.0 otherwise)",
    )
    p_doctor.add_argument(
        "--json",
        action="store_true",
        help="emit machine-readable JSON diagnostics",
    )
    p_doctor.add_argument(
        "-p",
        "--project",
        dest="sub_project",
        default=None,
        help=_PROJECT_HELP,
    )

    p_tools = sub.add_parser("tools", help="list registered REAPER tools")
    p_tools.add_argument(
        "--json",
        action="store_true",
        help="emit full tool input schemas and annotations as JSON",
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
    p_call.add_argument(
        "-p",
        "--project",
        dest="sub_project",
        default=None,
        help=_PROJECT_HELP,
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
    p_eval.add_argument(
        "-p",
        "--project",
        dest="sub_project",
        default=None,
        help=_PROJECT_HELP,
    )

    return parser


def main(argv: list[str] | None = None) -> None:
    _configure_stdio_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        sys.exit(0)

    handler = {
        "install-bridge": _cmd_install_bridge,
        "install-skill": _cmd_install_skill,
        "doctor": _cmd_doctor,
        "tools": _cmd_tools,
        "call": _cmd_call,
        "eval": _cmd_eval,
    }[args.command]
    sys.exit(handler(args))


if __name__ == "__main__":
    main()
