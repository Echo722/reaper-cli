"""Unit tests for the file-IPC client. A background thread plays the role of
the in-REAPER Lua bridge (reads *.req.json, writes *.res.json), so no REAPER
is needed."""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from reaper_cli import bridge_client
from reaper_cli.bridge_client import (
    BRIDGE_STATE_FILENAME,
    BridgeError,
    call_sync,
    default_resource_dir,
    eval_lua,
    ignore_project_target,
    locator_path,
    resolve_bridge_dir,
    use_project,
    write_locator,
)


class FakeBridge:
    """Polls a dir like the Lua bridge does and answers every request."""

    def __init__(self, directory: Path, make_response, delay: float = 0.0):
        self.dir = directory
        self.make_response = make_response  # req dict -> res dict (sans id)
        self.delay = delay
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join(timeout=2)

    def _run(self):
        while not self._stop.is_set():
            for req_path in self.dir.glob("*.req.json"):
                try:
                    req = json.loads(req_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if self.delay:
                    time.sleep(self.delay)
                res = {"id": req["id"], **self.make_response(req)}
                res_path = self.dir / f"{req['id']}.res.json"
                res_path.write_text(json.dumps(res), encoding="utf-8")
                req_path.unlink(missing_ok=True)
            time.sleep(0.01)


@pytest.fixture
def bridge_dir(tmp_path, monkeypatch):
    d = tmp_path / "bridge_data"
    monkeypatch.setenv("REAPER_CLI_BRIDGE_DIR", str(d))
    return d


def test_round_trip_ok(bridge_dir):
    def respond(req):
        assert req["kind"] == "ping"
        return {"ok": True, "result": {"pong": True}}

    with FakeBridge(bridge_dir, respond):
        res = call_sync("ping", timeout=5.0)
    assert res.ok
    assert res.result == {"pong": True}
    # response file is consumed
    assert list(bridge_dir.glob("*.res.json")) == []


def test_error_response_raises_with_console(bridge_dir):
    def respond(req):
        return {"ok": False, "error": "boom", "console": "printed stuff"}

    with FakeBridge(bridge_dir, respond):
        res = call_sync("eval", timeout=5.0, code="error('boom')")
    with pytest.raises(BridgeError) as ei:
        res.raise_for_error()
    assert "boom" in str(ei.value)
    assert "printed stuff" in str(ei.value)


def test_timeout_cleans_up_request(bridge_dir):
    with pytest.raises(BridgeError, match="timeout"):
        call_sync("ping", timeout=0.3)
    # the stale request file was removed so it can't pile up
    assert list(bridge_dir.glob("*.req.json")) == []


def test_half_written_response_is_retried(bridge_dir):
    """Client must tolerate reading a response mid-write (invalid JSON) and
    pick up the complete version on a later poll."""

    def respond_eventually(req):
        res_path = bridge_dir / f"{req['id']}.res.json"
        res_path.write_text('{"ok": tr', encoding="utf-8")  # torn write
        time.sleep(0.2)  # let the client read the garbage at least once
        return {"ok": True, "result": 42}

    with FakeBridge(bridge_dir, respond_eventually):
        res = call_sync("ping", timeout=5.0)
    assert res.ok
    assert res.result == 42


def test_args_passed_through(bridge_dir):
    seen = {}

    def respond(req):
        seen.update(req)
        return {"ok": True, "result": None}

    with FakeBridge(bridge_dir, respond):
        call_sync("eval", timeout=5.0, code="return args", args=[1, "x", {"k": 2}])
    assert seen["args"] == [1, "x", {"k": 2}]
    assert seen["code"] == "return args"


# ---------------------------------------------------------------------------
# bridge dir resolution order: env > locator file > platform default
# ---------------------------------------------------------------------------

@pytest.fixture
def isolated_config(tmp_path, monkeypatch):
    """Point the locator config root at a temp dir on every platform."""
    monkeypatch.delenv("REAPER_CLI_BRIDGE_DIR", raising=False)
    monkeypatch.setattr(
        bridge_client, "_config_root", lambda: tmp_path / "config-root"
    )
    return tmp_path


def test_resolution_env_wins(isolated_config, monkeypatch):
    write_locator(isolated_config / "from-locator")
    monkeypatch.setenv("REAPER_CLI_BRIDGE_DIR", str(isolated_config / "from-env"))
    path, source = resolve_bridge_dir()
    assert path == isolated_config / "from-env"
    assert "env" in source


def test_resolution_locator_beats_default(isolated_config):
    write_locator(isolated_config / "from-locator")
    path, source = resolve_bridge_dir()
    assert path == isolated_config / "from-locator"
    assert "locator" in source


def test_resolution_falls_back_to_platform_default(isolated_config):
    path, source = resolve_bridge_dir()
    assert path == default_resource_dir() / "Scripts" / "reaper_cli_bridge_data"
    assert source == "platform default"


def test_locator_round_trip(isolated_config):
    target = isolated_config / "somewhere" / "bridge_data"
    p = write_locator(target)
    assert p == locator_path()
    assert bridge_client.read_locator() == target


def test_corrupt_locator_is_ignored(isolated_config):
    p = locator_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("not json at all", encoding="utf-8")
    path, source = resolve_bridge_dir()
    assert source == "platform default"


# ---------------------------------------------------------------------------
# bridge_state.json: fast-fail, busy-queue extension, and --project protocol
# ---------------------------------------------------------------------------

def test_fast_fail_on_stopped_bridge_state(bridge_dir):
    bridge_dir.mkdir(parents=True, exist_ok=True)
    (bridge_dir / BRIDGE_STATE_FILENAME).write_text(
        json.dumps({
            "bridge_version": 2,
            "instance_id": "deadbeef",
            "state": "stopped",
            "heartbeat": int(time.time()),
            "seq": 10,
        }),
        encoding="utf-8",
    )
    t0 = time.monotonic()
    with pytest.raises(BridgeError, match="stopped"):
        call_sync("ping", timeout=15.0)
    elapsed = time.monotonic() - t0
    assert elapsed < 5.0
    assert list(bridge_dir.glob("*.req.json")) == []


def test_fast_fail_on_stale_idle_heartbeat(bridge_dir):
    bridge_dir.mkdir(parents=True, exist_ok=True)
    (bridge_dir / BRIDGE_STATE_FILENAME).write_text(
        json.dumps({
            "bridge_version": 2,
            "instance_id": "deadbeef",
            "state": "idle",
            "heartbeat": int(time.time()) - 30,
            "seq": 5,
        }),
        encoding="utf-8",
    )
    t0 = time.monotonic()
    with pytest.raises(BridgeError, match="stale"):
        call_sync("ping", timeout=15.0)
    elapsed = time.monotonic() - t0
    assert elapsed < 5.0
    assert list(bridge_dir.glob("*.req.json")) == []


def test_busy_on_other_request_extends_queue_wait(bridge_dir):
    """When REAPER's main thread is blocked on another request (e.g. 42230
    render), heartbeats stop ticking, yet bridge_state.json shows state='busy'
    with another req_id. A queued client with a short timeout must wait until
    the blocking job finishes rather than timing out prematurely."""
    bridge_dir.mkdir(parents=True, exist_ok=True)
    state_file = bridge_dir / BRIDGE_STATE_FILENAME
    now_wall = int(time.time())
    state_file.write_text(
        json.dumps({
            "bridge_version": 2,
            "instance_id": "inst1",
            "state": "busy",
            "heartbeat": now_wall,
            "busy_since": now_wall,
            "req_id": "other_agent_render_req",
            "label": "render -> D:/bounces",
            "seq": 1,
        }),
        encoding="utf-8",
    )

    def delayed_bridge_worker():
        # Simulate main-thread render blocking defer() for 0.75s without heartbeats
        time.sleep(0.75)
        for req_path in bridge_dir.glob("*.req.json"):
            req = json.loads(req_path.read_text(encoding="utf-8"))
            res_path = bridge_dir / f"{req['id']}.res.json"
            res_path.write_text(
                json.dumps({"id": req["id"], "ok": True, "result": {"queued_ok": True}}),
                encoding="utf-8",
            )
            req_path.unlink(missing_ok=True)
        state_file.write_text(
            json.dumps({
                "bridge_version": 2,
                "instance_id": "inst1",
                "state": "idle",
                "heartbeat": int(time.time()),
                "seq": 2,
            }),
            encoding="utf-8",
        )

    t = threading.Thread(target=delayed_bridge_worker, daemon=True)
    t.start()
    # Own timeout is only 0.25s, shorter than the 0.75s render block!
    res = call_sync("ping", timeout=0.25)
    t.join(timeout=2)
    assert res.ok
    assert res.result == {"queued_ok": True}


def test_eval_lua_project_targeting_and_outdated_bridge_guard(bridge_dir, monkeypatch):
    import asyncio

    seen: list[dict] = []

    def respond(req):
        seen.append(req)
        if req.get("project") == "proj:OUTDATED":
            return {"ok": False, "error": "unknown kind: eval_project"}
        return {"ok": True, "result": {"kind": req["kind"], "project": req.get("project")}}

    with FakeBridge(bridge_dir, respond):
        # 1. Context manager routes via eval_project
        with use_project("D:/Work/SFX.rpp"):
            out = asyncio.run(eval_lua("return 1"))
            assert out == {"kind": "eval_project", "project": "D:/Work/SFX.rpp"}

            # 2. ignore_project_target() bypasses active context & env var
            monkeypatch.setenv("REAPER_CLI_PROJECT", "D:/Work/Env.rpp")
            with ignore_project_target():
                out_global = asyncio.run(eval_lua("return 2"))
                assert out_global == {"kind": "eval", "project": None}
            monkeypatch.delenv("REAPER_CLI_PROJECT", raising=False)

        # 3. Empty selector is rejected before hitting the bridge
        with pytest.raises(BridgeError, match="non-empty"):
            with use_project("   "):
                asyncio.run(eval_lua("return 1"))

        # 4. Outdated bridge rejecting eval_project yields actionable upgrade hint
        with pytest.raises(BridgeError, match="install-bridge"):
            asyncio.run(eval_lua("return 1", project="proj:OUTDATED"))


def test_wait_for_bridge_survives_stopped_state_and_waits_for_project(bridge_dir):
    from reaper_cli.bridge_client import wait_for_bridge_sync

    bridge_dir.mkdir(parents=True, exist_ok=True)
    state_file = bridge_dir / BRIDGE_STATE_FILENAME
    old_hb = int(time.time()) - 120
    state_file.write_text(
        json.dumps({
            "bridge_version": 2,
            "instance_id": "old_dead",
            "state": "stopped",
            "heartbeat": old_hb,
            "seq": 9,
        }),
        encoding="utf-8",
    )

    project_opened = threading.Event()
    bridge_started = threading.Event()

    def delayed_startup():
        time.sleep(0.25)
        state_file.write_text(
            json.dumps({
                "bridge_version": 2,
                "instance_id": "fresh_inst",
                "state": "idle",
                "heartbeat": int(time.time()),
                "seq": 1,
            }),
            encoding="utf-8",
        )
        bridge_started.set()
        time.sleep(0.25)
        project_opened.set()

    def respond(req):
        if not bridge_started.is_set():
            time.sleep(0.3)
        if req["kind"] == "ping":
            return {
                "ok": True,
                "result": {"pong": True, "time": 1.5, "bridge_version": 2, "instance_id": "fresh_inst"},
            }
        if req["kind"] == "eval_project":
            assert req.get("undo") is False  # strictly read-only probe
            if not project_opened.is_set():
                return {"ok": False, "error": 'target project not found: "D:/SFX/Main.rpp"'}
            return {
                "ok": True,
                "result": {
                    "project_id": "proj:00AABBCC",
                    "project_path": "D:/SFX/Main.rpp",
                    "num_tracks": 18,
                    "length_sec": 42.0,
                    "sample_rate": 48000,
                },
            }
        return {"ok": False, "error": "unexpected kind"}

    t = threading.Thread(target=delayed_startup, daemon=True)
    t.start()
    with FakeBridge(bridge_dir, respond):
        report = wait_for_bridge_sync(timeout=5.0, project="D:/SFX/Main.rpp", poll_interval=0.05)
    t.join(timeout=2)

    assert report["ready"] is True
    assert report["ping"]["instance_id"] == "fresh_inst"
    assert report["project"]["project_id"] == "proj:00AABBCC"
    assert report["project"]["num_tracks"] == 18


def test_wait_for_bridge_timeout_preserves_heartbeat_and_target_project(bridge_dir):
    from reaper_cli.bridge_client import wait_for_bridge_sync

    bridge_dir.mkdir(parents=True, exist_ok=True)
    stale_hb = int(time.time()) - 45
    (bridge_dir / BRIDGE_STATE_FILENAME).write_text(
        json.dumps({
            "bridge_version": 2,
            "instance_id": "stale_inst",
            "state": "idle",
            "heartbeat": stale_hb,
            "seq": 3,
        }),
        encoding="utf-8",
    )

    with pytest.raises(BridgeError) as ei:
        wait_for_bridge_sync(timeout=0.3, project="D:/SFX/Loading.rpp", poll_interval=0.05)

    err = ei.value
    assert "D:/SFX/Loading.rpp" in str(err)
    assert str(stale_hb) in str(err)
    assert err.details["target_project"] == "D:/SFX/Loading.rpp"
    assert err.details["heartbeat"] == stale_hb
    assert err.details["bridge_ready"] is False


def test_wait_for_bridge_retries_when_project_probe_times_out_mid_load(bridge_dir, monkeypatch):
    """If ping succeeds right after REAPER starts, and loading a large .rpp
    subsequently blocks REAPER's main thread longer than a single project-probe
    sub-timeout, wait_for_bridge_sync must catch BridgeError and keep waiting
    until the overall deadline."""
    from reaper_cli.bridge_client import wait_for_bridge_sync

    orig_call_sync = bridge_client.call_sync
    eval_attempts = 0

    def flaky_call_sync(kind: str, **kwargs):
        nonlocal eval_attempts
        if kind == "ping":
            return bridge_client.BridgeResponse(
                ok=True,
                result={"pong": True, "time": 2.0, "bridge_version": 2, "instance_id": "inst_load"},
                error=None,
                console="",
                bridge_version=2,
            )
        if kind == "eval_project":
            eval_attempts += 1
            if eval_attempts == 1:
                raise BridgeError("timeout after 5.0s waiting for bridge response")
            return bridge_client.BridgeResponse(
                ok=True,
                result={
                    "project_id": "proj:LOADED",
                    "project_path": "D:/SFX/Heavy.rpp",
                    "num_tracks": 113,
                    "length_sec": 90.0,
                    "sample_rate": 48000,
                },
                error=None,
                console="",
                bridge_version=2,
            )
        return orig_call_sync(kind, **kwargs)

    monkeypatch.setattr(bridge_client, "call_sync", flaky_call_sync)
    report = wait_for_bridge_sync(timeout=15.0, project="D:/SFX/Heavy.rpp", poll_interval=0.01)
    assert eval_attempts == 2
    assert report["ready"] is True
    assert report["project"]["num_tracks"] == 113


