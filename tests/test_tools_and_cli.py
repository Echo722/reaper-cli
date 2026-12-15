"""Unit tests for zero-dependency ToolRegistry, ToolAnnotations, domain tools, installer, and CLI."""

from __future__ import annotations

import asyncio
import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from reaper_cli import __version__, cli  # noqa: E402
from reaper_cli.app import registry  # noqa: E402
from reaper_cli.bridge_client import BridgeError  # noqa: E402
from reaper_cli.registry import ToolError  # noqa: E402
from reaper_cli.tools import analysis, batch, editing, midi, mixing, project, render, tracks  # noqa: E402
from reaper_cli.tools._helpers import ToolValueError  # noqa: E402
from test_bridge_client import FakeBridge  # noqa: E402


def _capture_eval(monkeypatch, module, return_value: Any = None) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def fake_eval(code: str, *, args: Any = None, label: str | None = None, undo: bool = True, timeout: float = 30.0) -> Any:
        calls.append({
            "code": code,
            "args": args,
            "label": label,
            "undo": undo,
            "timeout": timeout,
        })
        return {} if return_value is None else return_value

    monkeypatch.setattr(module, "eval_lua", fake_eval)
    return calls


# ---------------------------------------------------------------------------
# Tool registration, schemas & annotations
# ---------------------------------------------------------------------------

def test_all_tools_registered_with_annotations():
    tools = registry.list_tools()
    by_name = {t.name: t for t in tools}

    expected_new = {"list_items", "rename_regions", "measure_items_loudness"}
    assert expected_new.issubset(by_name.keys())
    assert len(tools) == 53

    for name, tool in by_name.items():
        assert tool.annotations is not None, f"{name} missing ToolAnnotations"
        assert tool.input_schema["type"] == "object"

    read_only_names = {
        "ping",
        "bridge_status",
        "get_project_info",
        "list_tracks",
        "list_regions",
        "list_markers",
        "list_items",
        "list_fx",
        "get_render_settings",
        "measure_items_loudness",
    }
    for name in read_only_names:
        assert by_name[name].annotations.read_only_hint is True, f"{name} should be read_only"
        assert by_name[name].annotations.destructive_hint is False, f"{name} should not be destructive"
        assert by_name[name].annotations.tag == "read-only"

    destructive_names = {"delete_track", "remove_fx", "new_project", "reaper_eval"}
    for name in destructive_names:
        assert by_name[name].annotations.destructive_hint is True, f"{name} should be destructive"
        assert by_name[name].annotations.tag == "destructive"


def test_registry_argument_validation():
    with pytest.raises(ToolError, match="unknown tool"):
        asyncio.run(registry.call_tool("does_not_exist", {}))

    with pytest.raises(ToolError, match="missing required argument"):
        asyncio.run(registry.call_tool("delete_track", {}))

    with pytest.raises(ToolError, match="unknown argument"):
        asyncio.run(registry.call_tool("ping", {"extra": 1}))

    # bool must NOT be silently accepted as int or float
    with pytest.raises(ToolError, match="must be an integer"):
        asyncio.run(registry.call_tool("delete_track", {"index": True}))

    with pytest.raises(ToolError, match="must be a number"):
        asyncio.run(registry.call_tool("set_cursor", {"time_sec": False}))


# ---------------------------------------------------------------------------
# Domain tool behaviors & ReaScript safety fixes
# ---------------------------------------------------------------------------

def test_normalize_loudness_uses_pcm_source_and_startoffs(monkeypatch):
    calls = _capture_eval(monkeypatch, batch, {"processed": 0, "successful": 0})
    asyncio.run(registry.call_tool("normalize_loudness", {"target_db": -16.0, "kind": "LUFS-I"}))
    assert len(calls) == 1
    code = calls[0]["code"]
    assert "GetActiveTake" in code
    assert "GetMediaItemTake_Source" in code
    assert "D_STARTOFFS" in code
    assert "CalculateNormalization(\n                            source," in code


def test_set_record_input_docstring_fixed():
    tools = {t.name: t for t in registry.list_tools()}
    desc = tools["set_record_input"].description or ""
    assert "-1 to set to MIDI" not in desc
    assert "6112" in desc
    assert "-1 = no input" in desc


def test_track_color_uses_colortonative_and_clamps(monkeypatch):
    calls = _capture_eval(monkeypatch, tracks, {})
    asyncio.run(registry.call_tool("set_track_color", {"index": 0, "r": 300, "g": -5, "b": 128}))
    assert calls[0]["args"] == [0, 255, 0, 128]
    assert "ColorToNative" in calls[0]["code"]

    batch_calls = _capture_eval(monkeypatch, batch, {})
    asyncio.run(registry.call_tool("apply_template", {"tracks": [{"name": "SFX", "color": [999, 10, -2]}]}))
    assert batch_calls[0]["args"][0][0]["color_rgb"] == [255, 10, 0]
    assert "ColorToNative" in batch_calls[0]["code"]


def test_batch_rename_uses_function_callback_gsub(monkeypatch):
    calls = _capture_eval(monkeypatch, batch, {})
    asyncio.run(registry.call_tool("batch_rename_items", {"pattern": "SFX_$num_$name"}))
    assert 'gsub("%$(%a+)", function' in calls[0]["code"]
    assert ':gsub("%$name"' not in calls[0]["code"]

    asyncio.run(registry.call_tool("batch_rename_regions", {"pattern": "R_$num_$name"}))
    assert 'gsub("%$(%a+)", function' in calls[1]["code"]
    assert ':gsub("%$name"' not in calls[1]["code"]


def test_list_fx_defaults_compact_and_supports_formatted_filter(monkeypatch):
    calls = _capture_eval(monkeypatch, mixing, [])
    asyncio.run(registry.call_tool("list_fx", {"track_index": 0}))
    assert calls[0]["args"] == [0, False, "", 100]

    asyncio.run(
        registry.call_tool(
            "list_fx",
            {"track_index": 1, "include_params": True, "param_filter": "Gain", "max_params": 25},
        )
    )
    assert calls[1]["args"] == [1, True, "Gain", 25]
    assert "TrackFX_GetFormattedParamValue" in calls[1]["code"]


def test_quantize_midi_validation_and_lua_guards(monkeypatch):
    calls = _capture_eval(monkeypatch, midi, {})
    with pytest.raises(ToolError) as ei:
        asyncio.run(registry.call_tool("quantize_midi_item", {"track_index": 0, "item_index": 0, "grid_qn": 0}))
    assert "grid_qn" in str(ei.value)

    asyncio.run(registry.call_tool("quantize_midi_item", {"track_index": 0, "item_index": 0, "grid_qn": 0.25}))
    assert "if not tr then error" in calls[0]["code"]
    assert "if not item then error" in calls[0]["code"]


def test_render_timeouts_and_restore_settings(monkeypatch):
    calls = _capture_eval(monkeypatch, render, {})
    asyncio.run(registry.call_tool("render_with_current_settings", {}))
    assert calls[0]["timeout"] >= 300.0

    asyncio.run(
        registry.call_tool(
            "render",
            {"output_dir": "D:/out", "restore_settings": True, "source": "master"},
        )
    )
    assert calls[1]["args"][5] is True
    assert calls[1]["args"][6] == 0
    assert "prev_bounds" in calls[1]["code"]
    assert "prev_settings" in calls[1]["code"]
    assert "EnumRegionRenderMatrix" in calls[1]["code"]
    assert "if restore then" in calls[1]["code"]

    assert issubclass(BridgeError, ToolError) and issubclass(BridgeError, RuntimeError)
    assert issubclass(ToolValueError, ToolError) and issubclass(ToolValueError, ValueError)

    with pytest.raises(ToolError) as ei:
        asyncio.run(registry.call_tool("render", {"output_dir": "D:/out", "source": "bad_source"}))
    assert "source must be one of" in str(ei.value)

    asyncio.run(registry.call_tool("get_render_settings", {}))
    assert "RENDER_SETTINGS" in calls[2]["code"]

    batch_calls = _capture_eval(monkeypatch, batch, {})
    asyncio.run(
        registry.call_tool(
            "batch_export_regions",
            {"output_dir": "D:/out", "restore_settings": True, "source": "master"},
        )
    )
    assert batch_calls[0]["args"][2] is True
    assert batch_calls[0]["args"][3] == 0
    assert "prev_bounds" in batch_calls[0]["code"]
    assert "prev_settings" in batch_calls[0]["code"]
    assert "EnumRegionRenderMatrix" in batch_calls[0]["code"]


def test_rename_regions_validation_and_lua(monkeypatch):
    calls = _capture_eval(monkeypatch, batch, {})

    with pytest.raises(ToolError):
        asyncio.run(registry.call_tool("rename_regions", {}))

    with pytest.raises(ToolError):
        asyncio.run(
            registry.call_tool(
                "rename_regions",
                {"renames": [{"region_index": 1, "name": "A"}], "names_in_order": ["A"]},
            )
        )

    asyncio.run(
        registry.call_tool(
            "rename_regions",
            {"names_in_order": ["Hit_01", "Hit_02"], "only_unnamed": True},
        )
    )
    assert calls[0]["args"] == [False, ["Hit_01", "Hit_02"], True]
    assert "SetProjectMarkerByIndex2" in calls[0]["code"]


def test_measure_items_loudness_read_only_and_safe(monkeypatch):
    calls = _capture_eval(monkeypatch, analysis, {})
    asyncio.run(registry.call_tool("measure_items_loudness", {"check_silence": True}))
    code = calls[0]["code"]
    assert calls[0]["undo"] is False
    assert "RENDER_STATS" not in code
    assert "CalculateNormalization" in code
    assert "math.abs(g - 1.0)" in code
    assert "CreateTakeAudioAccessor" in code
    assert "DestroyAudioAccessor" in code


def test_list_items_read_only(monkeypatch):
    calls = _capture_eval(monkeypatch, project, [])
    asyncio.run(registry.call_tool("list_items", {"track_index": 0, "selected_only": True}))
    assert calls[0]["undo"] is False
    assert calls[0]["args"] == [0, True]
    assert "GetMediaSourceFileName" in calls[0]["code"]


# ---------------------------------------------------------------------------
# CLI subcommands, `-m reaper_cli`, installer migration & Skill packaging
# ---------------------------------------------------------------------------

def test_cli_help_and_version(capsys):
    with pytest.raises(SystemExit) as se_help:
        cli.main([])
    assert se_help.value.code == 0
    assert "reaper-cli" in capsys.readouterr().out

    with pytest.raises(SystemExit) as se_ver:
        cli.main(["--version"])
    assert se_ver.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_cli_tools_list(capsys):
    with pytest.raises(SystemExit) as se:
        cli.main(["tools"])
    assert se.value.code == 0
    out = capsys.readouterr().out
    assert "get_project_info" in out
    assert "[read-only]" in out
    assert "measure_items_loudness" in out

    with pytest.raises(SystemExit) as se2:
        cli.main(["tools", "--json"])
    assert se2.value.code == 0
    data = json.loads(capsys.readouterr().out)
    assert isinstance(data, list)
    assert any(item["name"] == "rename_regions" for item in data)


def test_cli_call_and_eval_with_fake_bridge(tmp_path, monkeypatch, capsys):
    bdir = tmp_path / "bridge"
    monkeypatch.setenv("REAPER_CLI_BRIDGE_DIR", str(bdir))

    def respond(req):
        if req["kind"] == "ping":
            return {"ok": True, "result": {"pong": True, "time": 12.5}}
        if req["kind"] == "eval":
            label = req.get("label") or ""
            if label == "list_tracks":
                return {
                    "ok": True,
                    "result": [{"index": 0, "name": "SFX", "volume_db": 0.0}],
                }
            if label == "cli_eval":
                return {"ok": True, "result": {"tracks": 3, "args": req.get("args")}}
        return {"ok": False, "error": "unexpected request"}

    with FakeBridge(bdir, respond):
        # 1. call ping
        with pytest.raises(SystemExit) as se:
            cli.main(["call", "ping"])
        assert se.value.code == 0
        assert json.loads(capsys.readouterr().out) == {"pong": True, "time": 12.5}

        # 2. call list_tracks returns clean JSON array
        with pytest.raises(SystemExit) as se:
            cli.main(["call", "list_tracks"])
        assert se.value.code == 0
        tracks_out = json.loads(capsys.readouterr().out)
        assert isinstance(tracks_out, list)
        assert tracks_out[0]["name"] == "SFX"

        # 3. call unknown tool -> exit code 1
        with pytest.raises(SystemExit) as se:
            cli.main(["call", "no_such_tool"])
        assert se.value.code == 1
        assert "error:" in capsys.readouterr().err

        # 4. eval inline
        with pytest.raises(SystemExit) as se:
            cli.main(["eval", "return args", "--args", '{"x": 1}', "--no-undo"])
        assert se.value.code == 0
        eval_out = json.loads(capsys.readouterr().out)
        assert eval_out["tracks"] == 3
        assert eval_out["args"] == {"x": 1}

        # 5. eval --file
        lua_file = tmp_path / "script.lua"
        lua_file.write_text("return { ok = true }", encoding="utf-8")
        with pytest.raises(SystemExit) as se:
            cli.main(["eval", "--file", str(lua_file)])
        assert se.value.code == 0
        assert json.loads(capsys.readouterr().out)["tracks"] == 3

        # 6. `python -m reaper_cli call ping`
        proc = subprocess.run(
            [sys.executable, "-m", "reaper_cli", "call", "ping"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0
        assert json.loads(proc.stdout) == {"pong": True, "time": 12.5}

        # 7. UTF-8 BOM tolerance for --args-file (file + stdin) and eval --file (file + stdin)
        args_bom = tmp_path / "args_bom.json"
        args_bom.write_bytes(b"\xef\xbb\xbf{}")
        with pytest.raises(SystemExit) as se:
            cli.main(["call", "list_tracks", "--args-file", str(args_bom)])
        assert se.value.code == 0
        assert json.loads(capsys.readouterr().out)[0]["name"] == "SFX"

        monkeypatch.setattr(sys, "stdin", io.StringIO("\ufeff{}"))
        with pytest.raises(SystemExit) as se:
            cli.main(["call", "ping", "--args-file", "-"])
        assert se.value.code == 0
        assert json.loads(capsys.readouterr().out) == {"pong": True, "time": 12.5}

        lua_bom = tmp_path / "bom.lua"
        lua_bom.write_bytes(b"\xef\xbb\xbfreturn { ok = true }")
        with pytest.raises(SystemExit) as se:
            cli.main(["eval", "--file", str(lua_bom)])
        assert se.value.code == 0
        assert json.loads(capsys.readouterr().out)["tracks"] == 3

        monkeypatch.setattr(sys, "stdin", io.StringIO("\ufeffreturn { ok = true }"))
        with pytest.raises(SystemExit) as se:
            cli.main(["eval", "--file", "-"])
        assert se.value.code == 0
        assert json.loads(capsys.readouterr().out)["tracks"] == 3


def test_install_bridge_migrates_legacy_mcp_bridge(tmp_path, monkeypatch, capsys):
    from reaper_cli import bridge_client
    from reaper_cli.installer import install_bridge

    monkeypatch.setattr(bridge_client, "_config_root", lambda: tmp_path / "cfg")

    res_dir = tmp_path / "REAPER"
    scripts_dir = res_dir / "Scripts"
    scripts_dir.mkdir(parents=True)
    (res_dir / "reaper.ini").write_text("[reaper]\n", encoding="utf-8")

    # Simulate legacy reaper_mcp_bridge setup alongside unrelated startup lines
    legacy_lua = scripts_dir / "reaper_mcp_bridge.lua"
    legacy_lua.write_text("-- old bridge", encoding="utf-8")
    startup = scripts_dir / "__startup.lua"
    startup.write_text(
        'dofile(reaper.GetResourcePath() .. "/Scripts/reaper_mcp_bridge.lua")  -- reaper-mcp\n'
        "-- other custom startup\n",
        encoding="utf-8",
    )

    data_dir = install_bridge(reaper_dir=str(res_dir), autostart=True)
    assert data_dir == scripts_dir / "reaper_cli_bridge_data"
    assert (scripts_dir / "reaper_cli_bridge.lua").is_file()
    assert (scripts_dir / "json.lua").is_file()
    assert not legacy_lua.exists()

    updated_startup = startup.read_text(encoding="utf-8")
    assert "reaper_cli_bridge.lua" in updated_startup
    assert "reaper_mcp_bridge.lua" not in updated_startup
    assert "-- other custom startup" in updated_startup
    capsys.readouterr()


def test_bundled_skill_matches_repo_skill():
    packaged = ROOT / "reaper_cli" / "skill_data" / "SKILL.md"
    repo_skill = ROOT / "skills" / "reaper-cli" / "SKILL.md"
    assert packaged.is_file() and repo_skill.is_file()
    assert packaged.read_bytes() == repo_skill.read_bytes()


def test_install_skill_cli_and_targets(tmp_path, capsys):
    from reaper_cli.installer import InstallError, SKILL_TARGETS, skill_target_dir

    for target in SKILL_TARGETS:
        p = skill_target_dir(target)
        assert p.name == "skills"

    with pytest.raises(InstallError):
        skill_target_dir("unknown_agent")

    skills_root = tmp_path / "custom_skills"
    with pytest.raises(SystemExit) as se:
        cli.main(["install-skill", "--dir", str(skills_root)])
    assert se.value.code == 0

    installed = skills_root / "reaper-cli" / "SKILL.md"
    assert installed.is_file()
    assert installed.read_bytes() == (ROOT / "reaper_cli" / "skill_data" / "SKILL.md").read_bytes()
    assert "installed skill" in capsys.readouterr().out
