"""
File-based IPC client to the in-REAPER Lua bridge.

Writes <id>.req.json into the bridge dir (atomically), polls for <id>.res.json,
returns the decoded payload. Sync impl exposed as `call_sync`; an async wrapper
`call` runs it in a thread for async tool handlers.

Supports:
  - Per-call / context-var / env-var target project routing (`--project` /
    `REAPER_CLI_PROJECT`) via protocol kind `eval_project` so outdated bridges
    reject targeted calls cleanly instead of silently mutating the active tab.
  - State-aware waiting via `bridge_state.json`: fast-fails when the bridge is
    stopped or has a stale idle heartbeat (e.g. REAPER closed or blocked on an
    idle modal popup), and extends queue wait time when REAPER's main thread is
    synchronously busy executing another request (e.g. `42230` rendering).
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import os
import sys
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from reaper_cli.registry import ToolError


BRIDGE_DATA_DIRNAME = "reaper_cli_bridge_data"
BRIDGE_STATE_FILENAME = "bridge_state.json"
BRIDGE_ENV_VAR = "REAPER_CLI_BRIDGE_DIR"
PROJECT_ENV_VAR = "REAPER_CLI_PROJECT"

DEFAULT_TIMEOUT = 30.0          # seconds for own execution
POLL_INTERVAL = 0.05            # 50 ms
STALE_HEARTBEAT_SEC = 8.0       # idle heartbeat older than this => dead / modal-blocked
FAST_FAIL_GRACE_SEC = 2.0       # wait at least this long before declaring stale/stopped
MAX_BUSY_WAIT_SEC = 600.0       # max queue wait while bridge is busy on another request


_UNSET = object()
_IGNORE_PROJECT = object()
_project_ctx: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "reaper_cli_target_project",
    default=_UNSET,
)


class BridgeError(ToolError, RuntimeError):
    """Raised when the bridge returns ok=false or never responds."""

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.details: dict[str, Any] = details or {}


@dataclass
class BridgeResponse:
    ok: bool
    result: Any
    error: str | None
    console: str
    bridge_version: int | None = None

    def raise_for_error(self) -> "BridgeResponse":
        if not self.ok:
            err_text = self.error or "unknown bridge error"
            if "unknown kind: eval_project" in err_text:
                raise BridgeError(
                    "The running in-REAPER Lua bridge is outdated and does not "
                    "support --project targeting. Run `reaper-cli install-bridge "
                    "--autostart` and restart REAPER."
                )
            msg = err_text
            if self.console:
                msg = f"{msg}\n--- console ---\n{self.console}"
            raise BridgeError(msg)
        return self


@contextlib.contextmanager
def use_project(project: str) -> Iterator[None]:
    """Bind an explicit target project selector for nested `eval_lua` calls."""
    token = _project_ctx.set(project)
    try:
        yield
    finally:
        _project_ctx.reset(token)


@contextlib.contextmanager
def ignore_project_target() -> Iterator[None]:
    """Temporarily bypass target-project routing (used by `list_projects` and
    `open_project` so they still work even when `REAPER_CLI_PROJECT` or
    `--project` points at a closed or not-yet-opened project)."""
    token = _project_ctx.set(_IGNORE_PROJECT)
    try:
        yield
    finally:
        _project_ctx.reset(token)


def _normalize_project_selector(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise BridgeError(
            "target project selector must be a non-empty string "
            "(full .rpp path or 'proj:...' id from list_projects)"
        )
    sel = raw.strip()
    lower = sel.lower()
    if not lower.startswith(("proj:", "userdata:")) and not os.path.isabs(sel):
        candidate = Path(sel).expanduser()
        if candidate.is_file():
            sel = str(candidate.resolve())
    return sel


def resolve_target_project(explicit: Any = _UNSET) -> str | None:
    """Resolve the active target project selector.

    Priority: explicit argument > `use_project` / `ignore_project_target`
    context > `REAPER_CLI_PROJECT` environment variable > None (active tab).
    """
    if explicit is not _UNSET:
        if explicit is None:
            return None
        return _normalize_project_selector(explicit)

    ctx_val = _project_ctx.get()
    if ctx_val is _IGNORE_PROJECT:
        return None
    if ctx_val is not _UNSET:
        return _normalize_project_selector(ctx_val)

    env_val = os.environ.get(PROJECT_ENV_VAR)
    if env_val is not None:
        return _normalize_project_selector(env_val)
    return None


def _config_base() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base)
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support"
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base)


def _config_root() -> Path:
    """Per-user config dir for reaper-cli (locator file lives here)."""
    return _config_base() / "reaper-cli"


def _legacy_config_root() -> Path:
    """Legacy config dir used before the rename to reaper-cli."""
    return _config_base() / "reaper-mcp-bridge"


def locator_path() -> Path:
    """The locator file written by `reaper-cli install-bridge`. It records
    which REAPER resource dir the bridge was installed into, so portable
    installs work without setting REAPER_CLI_BRIDGE_DIR by hand."""
    return _config_root() / "config.json"


def read_locator() -> Path | None:
    try:
        data = json.loads(locator_path().read_text(encoding="utf-8"))
        raw = data.get("bridge_dir")
        return Path(raw) if raw else None
    except (OSError, json.JSONDecodeError):
        return None


def read_legacy_locator() -> Path | None:
    """Fallback used by `install-bridge` to rediscover portable REAPER dirs."""
    try:
        data = json.loads((_legacy_config_root() / "config.json").read_text(encoding="utf-8"))
        raw = data.get("bridge_dir")
        return Path(raw) if raw else None
    except (OSError, json.JSONDecodeError):
        return None


def write_locator(bridge_data_dir: Path) -> Path:
    p = locator_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps({"bridge_dir": str(bridge_data_dir)}, indent=2),
        encoding="utf-8",
    )
    return p


def default_resource_dir() -> Path:
    """REAPER's resource path for a standard (non-portable) install. Matches
    what reaper.GetResourcePath() returns on each platform."""
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "REAPER"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "REAPER"
    return Path.home() / ".config" / "REAPER"


def resolve_bridge_dir() -> tuple[Path, str]:
    """Resolve the bridge data dir and say where the answer came from
    (for `doctor` diagnostics). Order: env var > locator file > platform default."""
    env = os.environ.get(BRIDGE_ENV_VAR)
    if env:
        return Path(env), f"env {BRIDGE_ENV_VAR}"
    loc = read_locator()
    if loc is not None:
        return loc, f"locator file {locator_path()}"
    return default_resource_dir() / "Scripts" / BRIDGE_DATA_DIRNAME, "platform default"


def bridge_dir() -> Path:
    return resolve_bridge_dir()[0]


def read_bridge_state(directory: Path | None = None) -> dict[str, Any] | None:
    """Read `bridge_state.json` if present and valid; return None otherwise."""
    target_dir = directory if directory is not None else bridge_dir()
    st_path = target_dir / BRIDGE_STATE_FILENAME
    if not st_path.exists():
        return None
    try:
        raw = st_path.read_text(encoding="utf-8")
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _atomic_write(path: Path, data: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(data, encoding="utf-8")
    # On Windows, os.replace is atomic and overwrites.
    os.replace(tmp, path)


def _cleanup_file(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def call_sync(
    kind: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    wait_if_busy: bool = True,
    max_busy_wait: float = MAX_BUSY_WAIT_SEC,
    fast_fail_stale: bool = True,
    **fields: Any,
) -> BridgeResponse:
    """Send one request to the bridge and block until the response arrives."""
    d = bridge_dir()
    d.mkdir(parents=True, exist_ok=True)

    req_id = uuid.uuid4().hex
    payload = {"id": req_id, "kind": kind, **fields}
    req_path = d / f"{req_id}.req.json"
    res_path = d / f"{req_id}.res.json"

    _atomic_write(req_path, json.dumps(payload, ensure_ascii=False))

    start_mono = time.monotonic()
    own_deadline = start_mono + timeout
    hard_busy_deadline = start_mono + max(timeout, max_busy_wait)
    grace_deadline = start_mono + min(timeout, FAST_FAIL_GRACE_SEC)

    last_state: dict[str, Any] | None = None
    initial_seq: int | None = None
    saw_live_activity = False

    while True:
        if res_path.exists():
            try:
                raw = res_path.read_text(encoding="utf-8")
                data = json.loads(raw)
            except (OSError, json.JSONDecodeError):
                # Half-written; back off one tick and retry.
                time.sleep(POLL_INTERVAL)
                continue
            _cleanup_file(res_path)
            bver = data.get("bridge_version")
            return BridgeResponse(
                ok=bool(data.get("ok")),
                result=data.get("result"),
                error=data.get("error"),
                console=data.get("console") or "",
                bridge_version=bver if isinstance(bver, int) else None,
            )

        cur_state = read_bridge_state(d)
        if cur_state is not None:
            last_state = cur_state
            seq = cur_state.get("seq")
            if isinstance(seq, int):
                if initial_seq is None:
                    initial_seq = seq
                elif seq != initial_seq:
                    saw_live_activity = True

        now_mono = time.monotonic()
        now_wall = time.time()

        # 1. Fast-fail if bridge_state.json proves the bridge is stopped or has
        #    a stale idle heartbeat (REAPER closed, crashed, or paused on a modal
        #    dialog while idle) and showed zero state transitions during grace.
        if (
            fast_fail_stale
            and last_state is not None
            and not saw_live_activity
            and now_mono >= grace_deadline
        ):
            st_name = last_state.get("state")
            if st_name == "stopped":
                _cleanup_file(req_path)
                raise BridgeError(
                    f"REAPER bridge is stopped (REAPER was closed). "
                    f"Launch REAPER and retry. (bridge dir: {d})"
                )
            if st_name == "idle":
                hb = last_state.get("heartbeat")
                if isinstance(hb, (int, float)) and (now_wall - hb) > STALE_HEARTBEAT_SEC:
                    age = now_wall - hb
                    _cleanup_file(req_path)
                    raise BridgeError(
                        f"REAPER bridge heartbeat is stale ({age:.0f}s old). "
                        f"REAPER may be closed, crashed, or paused on a modal dialog. "
                        f"(bridge dir: {d})"
                    )

        # 2. If REAPER's main thread is synchronously busy executing *another*
        #    request (e.g. `42230` rendering), keep our own execution budget
        #    alive while queued, up to `max_busy_wait`.
        busy_on_other = False
        busy_age = 0.0
        busy_label = "another request"
        if last_state is not None and last_state.get("state") == "busy":
            busy_req_id = last_state.get("req_id")
            busy_since = last_state.get("busy_since") or last_state.get("heartbeat")
            if last_state.get("label"):
                busy_label = str(last_state["label"])
            if isinstance(busy_since, (int, float)):
                busy_age = max(0.0, now_wall - busy_since)
            if (
                wait_if_busy
                and busy_req_id
                and busy_req_id != req_id
                and busy_age <= max_busy_wait
                and now_mono <= hard_busy_deadline
            ):
                busy_on_other = True
                own_deadline = max(own_deadline, now_mono + timeout)

        if now_mono > own_deadline and not busy_on_other:
            _cleanup_file(req_path)
            if last_state is not None and last_state.get("state") == "busy":
                if last_state.get("req_id") == req_id:
                    raise BridgeError(
                        f"timeout after {timeout:.1f}s while REAPER was executing "
                        f"{busy_label!r}. Check REAPER for modal dialogs or pass a "
                        f"larger --timeout. (bridge dir: {d})"
                    )
                raise BridgeError(
                    f"timeout waiting for bridge response while REAPER was busy "
                    f"executing {busy_label!r} ({busy_age:.0f}s). (bridge dir: {d})"
                )
            raise BridgeError(
                f"timeout after {timeout:.1f}s waiting for bridge response. "
                f"Is the Lua bridge running inside REAPER? "
                f"(bridge dir: {d})"
            )

        time.sleep(POLL_INTERVAL)


async def call(
    kind: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    wait_if_busy: bool = True,
    max_busy_wait: float = MAX_BUSY_WAIT_SEC,
    fast_fail_stale: bool = True,
    **fields: Any,
) -> BridgeResponse:
    """Async wrapper that runs call_sync in a worker thread."""
    return await asyncio.to_thread(
        call_sync,
        kind,
        timeout=timeout,
        wait_if_busy=wait_if_busy,
        max_busy_wait=max_busy_wait,
        fast_fail_stale=fast_fail_stale,
        **fields,
    )


async def eval_lua(
    code: str,
    *,
    args: Any = None,
    label: str | None = None,
    undo: bool = True,
    timeout: float = DEFAULT_TIMEOUT,
    project: Any = _UNSET,
) -> Any:
    """Run a chunk of Lua inside REAPER. Returns the eval result (already decoded).

    `args` (any JSON-encodable value) is exposed in the Lua chunk as the
    local-ish variable `args` — use this to pass user inputs instead of string
    interpolation.

    When a target project is specified (via `project=...`, `use_project(...)`,
    or `REAPER_CLI_PROJECT`), uses protocol kind `eval_project` so the bridge
    switches to that project tab before opening the undo block, restores the
    prior tab afterwards, and errors out if the target tab is not open.
    """
    target_project = resolve_target_project(project)
    payload: dict[str, Any] = {"code": code, "label": label, "undo": undo}
    if args is not None:
        payload["args"] = args

    if target_project is not None:
        payload["project"] = target_project
        kind = "eval_project"
    else:
        kind = "eval"

    res = await call(kind, timeout=timeout, **payload)
    res.raise_for_error()
    return res.result


async def ping(timeout: float = 5.0, *, wait_if_busy: bool = True) -> dict[str, Any]:
    """Sanity-check the bridge."""
    res = await call("ping", timeout=timeout, wait_if_busy=wait_if_busy)
    res.raise_for_error()
    return res.result


_PROJECT_READINESS_PROBE_LUA = r"""
    local cur_ptr, path = reaper.EnumProjects(-1, "")
    local pid = ""
    if reaper_cli and type(reaper_cli.project_id) == "function" then
        pid = reaper_cli.project_id(cur_ptr)
    else
        pid = tostring(cur_ptr or "")
    end
    return {
        project_id = pid,
        project_path = path or "",
        num_tracks = reaper.CountTracks(0),
        length_sec = reaper.GetProjectLength(0),
        sample_rate = reaper.GetSetProjectInfo(0, "PROJECT_SRATE", 0, false),
    }
"""


def _describe_state_snapshot(st: dict[str, Any] | None) -> dict[str, Any]:
    if not st:
        return {"bridge_state": None, "heartbeat": None, "heartbeat_age_sec": None}
    hb = st.get("heartbeat")
    age: float | None = None
    if isinstance(hb, (int, float)):
        age = round(max(0.0, time.time() - float(hb)), 2)
    return {
        "bridge_state": st,
        "state": st.get("state"),
        "instance_id": st.get("instance_id"),
        "heartbeat": hb,
        "heartbeat_age_sec": age,
    }


def wait_for_bridge_sync(
    timeout: float = 30.0,
    *,
    project: Any = _UNSET,
    poll_interval: float = 0.25,
    fast_fail_stale: bool = False,
) -> dict[str, Any]:
    """Wait until the in-REAPER Lua bridge responds (and, when a target project
    is specified, until that project tab is open and readable).

    Read-only: never mutates project state or creates undo blocks. On timeout,
    preserves last-seen bridge heartbeat metadata and target project info in
    `BridgeError.details` and the error message.
    """
    if timeout <= 0:
        raise BridgeError(f"timeout must be > 0 (got {timeout})")

    d, source = resolve_bridge_dir()
    target_project = resolve_target_project(project)
    start_mono = time.monotonic()
    deadline = start_mono + timeout

    ping_info: dict[str, Any] | None = None
    last_project_err: str | None = None

    while True:
        now_mono = time.monotonic()
        remaining = deadline - now_mono
        if remaining <= 0:
            break

        if ping_info is None:
            try:
                res = call_sync(
                    "ping",
                    timeout=remaining,
                    wait_if_busy=True,
                    max_busy_wait=remaining,
                    fast_fail_stale=fast_fail_stale,
                )
                res.raise_for_error()
                ping_info = res.result if isinstance(res.result, dict) else {"pong": True}
            except BridgeError as e:
                if fast_fail_stale or time.monotonic() >= deadline:
                    snap = _describe_state_snapshot(read_bridge_state(d))
                    details = {
                        "bridge_dir": str(d),
                        "bridge_dir_source": source,
                        "target_project": target_project,
                        "bridge_ready": False,
                        "project_ready": False if target_project else None,
                        **snap,
                    }
                    hb_desc = (
                        f"last heartbeat={snap['heartbeat']} ({snap['heartbeat_age_sec']}s ago, state={snap.get('state')!r})"
                        if snap["heartbeat"] is not None
                        else f"bridge_state={snap.get('state')!r}"
                    )
                    proj_desc = f", target_project={target_project!r}" if target_project else ""
                    raise BridgeError(
                        f"{e} [{hb_desc}{proj_desc}]",
                        details=details,
                    ) from e
                time.sleep(min(poll_interval, max(0.01, deadline - time.monotonic())))
                continue

        if target_project is None:
            return {
                "ready": True,
                "bridge_dir": str(d),
                "bridge_dir_source": source,
                "elapsed_sec": round(time.monotonic() - start_mono, 3),
                "ping": ping_info,
                "target_project": None,
                "project": None,
            }

        rem_proj = max(0.1, deadline - time.monotonic())
        try:
            pres = call_sync(
                "eval_project",
                timeout=min(5.0, rem_proj),
                wait_if_busy=True,
                max_busy_wait=rem_proj,
                fast_fail_stale=fast_fail_stale,
                code=_PROJECT_READINESS_PROBE_LUA,
                label="doctor_project_probe",
                undo=False,
                project=target_project,
            )
        except BridgeError as e:
            last_project_err = str(e)
            if fast_fail_stale or time.monotonic() >= deadline:
                break
            # Main thread may be temporarily blocked loading a large .rpp; re-verify
            # bridge ping on the next iteration and keep waiting until deadline.
            ping_info = None
            time.sleep(min(poll_interval, max(0.01, deadline - time.monotonic())))
            continue

        if pres.ok:
            return {
                "ready": True,
                "bridge_dir": str(d),
                "bridge_dir_source": source,
                "elapsed_sec": round(time.monotonic() - start_mono, 3),
                "ping": ping_info,
                "target_project": target_project,
                "project": pres.result,
            }

        err_msg = pres.error or "unknown project probe error"
        if "target project not found" not in err_msg:
            snap = _describe_state_snapshot(read_bridge_state(d))
            details = {
                "bridge_dir": str(d),
                "bridge_dir_source": source,
                "target_project": target_project,
                "bridge_ready": True,
                "project_ready": False,
                "ping": ping_info,
                "project_error": err_msg,
                **snap,
            }
            try:
                pres.raise_for_error()
            except BridgeError as fatal_err:
                raise BridgeError(str(fatal_err), details=details) from fatal_err

        last_project_err = err_msg
        if fast_fail_stale or time.monotonic() >= deadline:
            break
        time.sleep(min(poll_interval, max(0.01, deadline - time.monotonic())))

    snap = _describe_state_snapshot(read_bridge_state(d))
    details = {
        "bridge_dir": str(d),
        "bridge_dir_source": source,
        "target_project": target_project,
        "bridge_ready": ping_info is not None,
        "project_ready": False if target_project else (ping_info is not None),
        "ping": ping_info,
        "project_error": last_project_err,
        **snap,
    }
    hb_desc = (
        f"last heartbeat={snap['heartbeat']} ({snap['heartbeat_age_sec']}s ago, state={snap.get('state')!r})"
        if snap["heartbeat"] is not None
        else f"bridge_state={snap.get('state')!r}"
    )
    if ping_info is not None and target_project is not None:
        raise BridgeError(
            f"bridge is online, but target project {target_project!r} was not ready "
            f"within {timeout:.1f}s ({last_project_err}) [{hb_desc}]",
            details=details,
        )
    proj_desc = f", target_project={target_project!r}" if target_project else ""
    raise BridgeError(
        f"REAPER bridge not ready after {timeout:.1f}s [{hb_desc}{proj_desc}] (bridge dir: {d})",
        details=details,
    )


async def wait_for_bridge(
    timeout: float = 30.0,
    *,
    project: Any = _UNSET,
    poll_interval: float = 0.25,
    fast_fail_stale: bool = False,
) -> dict[str, Any]:
    """Async wrapper for `wait_for_bridge_sync`."""
    return await asyncio.to_thread(
        wait_for_bridge_sync,
        timeout=timeout,
        project=project,
        poll_interval=poll_interval,
        fast_fail_stale=fast_fail_stale,
    )
