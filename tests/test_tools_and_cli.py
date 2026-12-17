"""Unit tests for zero-dependency ToolRegistry, ToolAnnotations, domain tools, installer, and CLI."""

from __future__ import annotations

import asyncio
import io
import json
import math
import shutil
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

    expected_new = {
        "list_projects",
        "open_project",
        "list_items",
        "rename_regions",
        "measure_items_loudness",
        "insert_audio_items",
        "update_audio_items",
        "delete_items",
        "render_preview",
        "verify_audio_files",
    }
    assert expected_new.issubset(by_name.keys())
    assert len(tools) == 60

    for name, tool in by_name.items():
        assert tool.annotations is not None, f"{name} missing ToolAnnotations"
        assert tool.input_schema["type"] == "object"

    read_only_names = {
        "ping",
        "bridge_status",
        "list_projects",
        "get_project_info",
        "list_tracks",
        "list_regions",
        "list_markers",
        "list_items",
        "list_fx",
        "get_render_settings",
        "measure_items_loudness",
        "verify_audio_files",
    }
    for name in read_only_names:
        assert by_name[name].annotations.read_only_hint is True, f"{name} should be read_only"
        assert by_name[name].annotations.destructive_hint is False, f"{name} should not be destructive"
        assert by_name[name].annotations.tag == "read-only"

    destructive_names = {"delete_track", "remove_fx", "new_project", "open_project", "reaper_eval"}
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
    asyncio.run(
        registry.call_tool(
            "list_items",
            {"track_index": 0, "selected_only": True, "cue_id": "magic_strike", "layer_id": "body"},
        )
    )
    assert calls[0]["undo"] is False
    assert calls[0]["args"] == [0, True, "magic_strike", "body", "", -1, ""]
    assert "GetMediaSourceFileName" in calls[0]["code"]
    assert "P_EXT:reaper_cli.cue_id" in calls[0]["code"]


def test_insert_audio_items_preview_guard_and_allow_override(monkeypatch):
    calls = _capture_eval(monkeypatch, editing, {"inserted": 1})

    for bad_path in (
        "C:/tmp/hit__PREVIEW_24K_DO_NOT_INSERT.wav",
        "D:\\cache\\__preview_whoosh.ogg",
        "/tmp/sfx_do_not_insert.wav",
    ):
        with pytest.raises(ToolError, match="refused preview"):
            asyncio.run(
                registry.call_tool(
                    "insert_audio_items",
                    {"items": [{"file_path": bad_path, "track_index": 0}]},
                )
            )
    assert len(calls) == 0

    asyncio.run(
        registry.call_tool(
            "insert_audio_items",
            {
                "allow_preview": True,
                "items": [
                    {
                        "file_path": "C:/tmp/hit__PREVIEW_24K_DO_NOT_INSERT.wav",
                        "track_index": 0,
                    }
                ],
            },
        )
    )
    assert len(calls) == 1
    assert calls[0]["args"]["allow_preview"] is True


def test_insert_audio_items_contract_validation(monkeypatch):
    calls = _capture_eval(monkeypatch, editing, {})

    # Empty items list
    with pytest.raises(ToolError, match="non-empty"):
        asyncio.run(registry.call_tool("insert_audio_items", {"items": []}))

    # Invalid negative-position policy
    with pytest.raises(ToolError, match="on_negative_pos"):
        asyncio.run(
            registry.call_tool(
                "insert_audio_items",
                {
                    "on_negative_pos": "drop",
                    "items": [{"file_path": "F:/a.wav", "track_index": 0}],
                },
            )
        )

    # Unknown item field (e.g. rejected ambiguous `end_offs_sec`)
    with pytest.raises(ToolError, match="unknown field.*end_offs_sec"):
        asyncio.run(
            registry.call_tool(
                "insert_audio_items",
                {"items": [{"file_path": "F:/a.wav", "track_index": 0, "end_offs_sec": 1.0}]},
            )
        )

    # Mutually exclusive peak_src_sec and peak_rel_sec
    with pytest.raises(ToolError, match="peak_src_sec.*peak_rel_sec"):
        asyncio.run(
            registry.call_tool(
                "insert_audio_items",
                {
                    "sync_at_sec": 1.0,
                    "items": [
                        {
                            "file_path": "F:/a.wav",
                            "track_index": 0,
                            "peak_src_sec": 0.5,
                            "peak_rel_sec": 0.5,
                        }
                    ],
                },
            )
        )

    # Duplicate slice start aliases
    with pytest.raises(ToolError, match="src_start_sec.*start_offs_sec"):
        asyncio.run(
            registry.call_tool(
                "insert_audio_items",
                {
                    "items": [
                        {
                            "file_path": "F:/a.wav",
                            "track_index": 0,
                            "src_start_sec": 0.2,
                            "start_offs_sec": 0.2,
                        }
                    ]
                },
            )
        )

    # Invalid slice bounds & out-of-slice peaks
    with pytest.raises(ToolError, match="src_end_sec.*must be > src_start_sec"):
        asyncio.run(
            registry.call_tool(
                "insert_audio_items",
                {
                    "items": [
                        {
                            "file_path": "F:/a.wav",
                            "track_index": 0,
                            "src_start_sec": 2.0,
                            "src_end_sec": 1.5,
                        }
                    ]
                },
            )
        )

    with pytest.raises(ToolError, match="peak_src_sec.*>= src_start_sec"):
        asyncio.run(
            registry.call_tool(
                "insert_audio_items",
                {
                    "sync_at_sec": 1.0,
                    "items": [
                        {
                            "file_path": "F:/a.wav",
                            "track_index": 0,
                            "src_start_sec": 2.0,
                            "src_end_sec": 3.0,
                            "peak_src_sec": 1.8,
                        }
                    ],
                },
            )
        )

    with pytest.raises(ToolError, match="peak_rel_sec.*exceeds slice duration"):
        asyncio.run(
            registry.call_tool(
                "insert_audio_items",
                {
                    "sync_at_sec": 1.0,
                    "items": [
                        {
                            "file_path": "F:/a.wav",
                            "track_index": 0,
                            "src_start_sec": 2.0,
                            "src_end_sec": 2.5,
                            "peak_rel_sec": 2.1,
                        }
                    ],
                },
            )
        )

    # Track target: must specify exactly one of track_index or track_name
    with pytest.raises(ToolError, match="track_index.*track_name"):
        asyncio.run(
            registry.call_tool("insert_audio_items", {"items": [{"file_path": "F:/a.wav"}]})
        )
    with pytest.raises(ToolError, match="track_index.*track_name"):
        asyncio.run(
            registry.call_tool(
                "insert_audio_items",
                {"items": [{"file_path": "F:/a.wav", "track_index": 0, "track_name": "SFX"}]},
            )
        )

    # pos_sec cannot be mixed with peak alignment
    with pytest.raises(ToolError, match="pos_sec"):
        asyncio.run(
            registry.call_tool(
                "insert_audio_items",
                {
                    "items": [
                        {
                            "file_path": "F:/a.wav",
                            "track_index": 0,
                            "pos_sec": 1.0,
                            "peak_src_sec": 0.2,
                        }
                    ]
                },
            )
        )

    # Bool rejected for numeric field
    with pytest.raises(ToolError, match="gain_db must be a number"):
        asyncio.run(
            registry.call_tool(
                "insert_audio_items",
                {"items": [{"file_path": "F:/a.wav", "track_index": 0, "gain_db": True}]},
            )
        )

    assert len(calls) == 0


def test_insert_audio_items_payload_and_lua_invariants(monkeypatch):
    calls = _capture_eval(monkeypatch, editing, {"inserted": 3})

    asyncio.run(
        registry.call_tool(
            "insert_audio_items",
            {
                "sync_at_sec": 1.25,
                "create_missing_tracks": True,
                "on_negative_pos": "shift_group",
                "items": [
                    {
                        "file_path": "F:/SFX/Metal_Impact_Vars.wav",
                        "track_name": "SFX_Impact",
                        "src_start_sec": 2.40,
                        "src_end_sec": 3.10,
                        "peak_src_sec": 2.42,
                        "gain_db": -1.5,
                        "pitch_semitones": 1.5,
                        "pan": 2.5,  # clamped to 1.0
                        "fade_in_sec": 0.002,
                        "fade_out_sec": 0.15,
                    },
                    {
                        "path": "F:\\SFX\\Whoosh_Heavy_01.wav",
                        "track_name": "SFX_Whoosh",
                        "start_offs_sec": 0.10,
                        "peak_rel_sec": 0.52,
                        "gain_db": -3.0,
                        "pitch_semitones": -2.0,
                        "preserve_pitch": False,
                        "fade_in_sec": 0.05,
                        "fade_out_sec": 0.08,
                    },
                    {
                        "file_path": "F:/SFX/Metal_Sweetener.wav",
                        "track_name": "SFX_Impact",  # reuses SFX_Impact within batch
                        "peak_src_sec": 0.01,
                        "offset_sec": 0.02,
                        "take_name": "Sweetener_Hi",
                    },
                ],
            },
        )
    )

    assert len(calls) == 1
    call = calls[0]
    assert call["undo"] is True
    payload = call["args"]
    assert payload["sync_at_sec"] == 1.25
    assert payload["create_missing_tracks"] is True
    assert payload["on_negative_pos"] == "shift_group"

    items = payload["items"]
    assert len(items) == 3
    assert items[0]["take_name"] == "Metal_Impact_Vars.wav"
    assert items[0]["pan"] == 1.0
    assert items[0]["src_start_sec"] == 2.40
    assert items[0]["src_end_sec"] == 3.10
    assert items[0]["peak_src_sec"] == 2.42
    assert items[1]["take_name"] == "Whoosh_Heavy_01.wav"
    assert items[1]["src_start_sec"] == 0.10  # normalized from start_offs_sec
    assert items[1]["peak_rel_sec"] == 0.52
    assert items[2]["track_name"] == "SFX_Impact"
    assert items[2]["take_name"] == "Sweetener_Hi"

    code = call["code"]
    assert "reaper.PCM_Source_CreateFromFile" in code
    assert "PCM_source_CreateFromFile" not in code
    assert "reaper.PCM_Source_Destroy" in code
    assert '"B_LOOPSRC", 0' in code
    assert "span_src / eff_playrate" in code
    assert "track_cache[spec.track_name]" in code
    assert "if (fi + fo) > item_len then" in code
    assert "group_shift = -min_pos" in code
    assert "__preview_" in code and "do_not_insert" in code
    assert "40047" in code


@pytest.mark.skipif(shutil.which("lua") is None, reason="standalone lua binary not installed")
def test_insert_audio_items_lua_runtime_execution(tmp_path, monkeypatch):
    """Execute the generated Lua chunk inside real Lua + bundled rxi/json.lua
    against a stateful mock `reaper` table to verify math, deduplication,
    fade clamping, negative-position group shift, and atomic handle cleanup."""
    calls = _capture_eval(monkeypatch, editing, {})

    def run_in_lua(tool_kwargs: dict[str, Any], mock_files: dict[str, float]) -> dict[str, Any]:
        calls.clear()
        asyncio.run(registry.call_tool("insert_audio_items", tool_kwargs))
        assert len(calls) == 1
        chunk_code = calls[0]["code"]
        chunk_args = calls[0]["args"]

        harness = tmp_path / "harness.lua"
        payload_path = tmp_path / "payload.json"
        json_lua_dir = (ROOT / "reaper_cli" / "bridge_lua").as_posix()
        payload_path.write_text(
            json.dumps({"code": chunk_code, "args": chunk_args, "files": mock_files}),
            encoding="utf-8",
        )

        harness.write_text(
            f"""
            package.path = "{json_lua_dir}/?.lua;" .. package.path
            local json = require("json")
            local f = assert(io.open({json.dumps(payload_path.as_posix())}, "rb"))
            local payload = json.decode(f:read("*a"))
            f:close()

            local files = payload.files
            local tracks = {{
                {{ name = "Existing_Bus", items = {{}} }},
            }}
            local live_sources = 0
            local destroyed_sources = 0

            local reaper = {{}}
            function reaper.GetCursorPosition() return 0.5 end
            function reaper.CountTracks(_) return #tracks end
            function reaper.GetTrack(_, idx) return tracks[idx + 1] end
            function reaper.GetTrackName(tr) return true, tr.name end
            function reaper.GetSetMediaTrackInfo_String(tr, key, val, is_set)
                if key == "P_NAME" then
                    if is_set then tr.name = val end
                    return true, tr.name
                end
                return false, ""
            end
            function reaper.InsertTrackAtIndex(idx, _)
                table.insert(tracks, idx + 1, {{ name = "", items = {{}} }})
            end
            function reaper.file_exists(p) return files[p] ~= nil end
            function reaper.PCM_Source_CreateFromFile(p)
                local len = files[p]
                if not len then return nil end
                live_sources = live_sources + 1
                return {{ path = p, len = len, alive = true }}
            end
            function reaper.PCM_Source_Destroy(src)
                if src and src.alive then
                    src.alive = false
                    live_sources = live_sources - 1
                    destroyed_sources = destroyed_sources + 1
                end
            end
            function reaper.GetMediaSourceLength(src) return src.len, false end
            function reaper.PreventUIRefresh(_) end
            function reaper.UpdateArrange() end
            function reaper.Main_OnCommand(_, _) end
            function reaper.AddMediaItemToTrack(tr)
                local it = {{ track = tr, info = {{}}, takes = {{}}, selected = false }}
                tr.items[#tr.items + 1] = it
                return it
            end
            function reaper.AddTakeToMediaItem(it)
                local tk = {{ info = {{}}, name = "", src = nil }}
                it.takes[#it.takes + 1] = tk
                return tk
            end
            function reaper.SetMediaItemTake_Source(tk, src) tk.src = src end
            function reaper.SetMediaItemInfo_Value(it, k, v) it.info[k] = v end
            function reaper.SetMediaItemTakeInfo_Value(tk, k, v) tk.info[k] = v end
            function reaper.GetSetMediaItemTakeInfo_String(tk, k, v, is_set)
                if k == "P_NAME" and is_set then tk.name = v end
                return true, tk.name
            end
            function reaper.UpdateItemInProject(it)
                table.sort(it.track.items, function(a, b)
                    return (a.info.D_POSITION or 0) < (b.info.D_POSITION or 0)
                end)
            end
            function reaper.SelectAllMediaItems(_, sel)
                for _, tr in ipairs(tracks) do
                    for _, it in ipairs(tr.items) do it.selected = sel end
                end
            end
            function reaper.SetMediaItemSelected(it, sel) it.selected = sel end
            function reaper.CountTrackMediaItems(tr) return #tr.items end
            function reaper.GetTrackMediaItem(tr, idx) return tr.items[idx + 1] end

            local env = setmetatable({{ reaper = reaper, args = payload.args }}, {{ __index = _G }})
            local chunk = assert(load(payload.code, "=insert_audio_items", "t", env))
            local ok, res = pcall(chunk)
            print(json.encode({{
                ok = ok,
                res = ok and res or nil,
                err = (not ok) and tostring(res) or nil,
                track_count = #tracks,
                live_sources = live_sources,
                destroyed_sources = destroyed_sources,
            }}))
            """,
            encoding="utf-8",
        )
        proc = subprocess.run(
            ["lua", str(harness)],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout)

    files = {
        "F:/SFX/Whoosh.wav": 1.20,
        "F:/SFX/Impacts_Multi.wav": 5.00,
        "F:/SFX/Tick.wav": 0.10,
    }

    # 1) Multi-layer sync with negative-pos group shift, track_name dedup, varispeed, and fade clamp
    out = run_in_lua(
        {
            "sync_at_sec": 0.20,
            "create_missing_tracks": True,
            "on_negative_pos": "shift_group",
            "items": [
                {
                    "file_path": "F:/SFX/Whoosh.wav",
                    "track_name": "SFX_Whoosh",
                    "src_start_sec": 0.0,
                    "src_end_sec": 0.90,
                    "peak_src_sec": 0.60,  # at rate=1.0 -> 0.20 - 0.60 = -0.40 -> group shift +0.40!
                    "gain_db": -6.0,
                },
                {
                    "file_path": "F:/SFX/Impacts_Multi.wav",
                    "track_name": "SFX_Hit",
                    "src_start_sec": 2.00,
                    "src_end_sec": 2.80,
                    "peak_src_sec": 2.10,  # delta_src = 0.10
                    "pitch_semitones": 12.0,  # varispeed playrate = 2.0 -> delta_tl = 0.05, len = 0.40
                },
                {
                    "file_path": "F:/SFX/Tick.wav",
                    "track_name": "SFX_Hit",  # deduplicated onto same SFX_Hit track!
                    "peak_rel_sec": 0.02,
                    "fade_in_sec": 0.05,
                    "fade_out_sec": 0.15,  # sum 0.20 > len 0.10 -> clamped to 0.025 + 0.075
                },
            ],
        },
        files,
    )
    assert out["ok"] is True, out.get("err")
    res = out["res"]
    assert res["inserted"] == 3
    assert out["track_count"] == 3  # Existing_Bus + SFX_Whoosh + SFX_Hit (deduped!)
    assert len(res["created_tracks"]) == 2
    assert math.isclose(res["group_shift_sec"], 0.40, rel_tol=1e-9, abs_tol=1e-9)
    assert math.isclose(res["actual_sync_at_sec"], 0.60, rel_tol=1e-9, abs_tol=1e-9)

    # Every layer's transient peak lands on actual_sync_at_sec (0.60s)!
    for item_rec in res["items"]:
        assert math.isclose(item_rec["peak_timeline_sec"], 0.60, rel_tol=1e-9, abs_tol=1e-9)

    # Impact layer: (2.80 - 2.00) / 2.0 = 0.40s
    assert math.isclose(res["items"][1]["playrate"], 2.0, rel_tol=1e-9)
    assert math.isclose(res["items"][1]["length_sec"], 0.40, rel_tol=1e-9)

    # Tick layer: fades clamped proportionally to 0.10s (0.025 + 0.075), shares track_index with Impact
    assert res["items"][2]["track_index"] == res["items"][1]["track_index"]
    assert res["items"][2]["fades_clamped"] is True
    assert math.isclose(res["items"][2]["fade_in_sec"], 0.025, rel_tol=1e-9)
    assert math.isclose(res["items"][2]["fade_out_sec"], 0.075, rel_tol=1e-9)
    # Out-of-order insertion on SFX_Hit: Impact is at 0.55s, Tick is at 0.58s -> indices 0 and 1
    assert res["items"][1]["item_index"] == 0
    assert res["items"][2]["item_index"] == 1

    # 2) Tweaking src_start_sec while keeping peak_src_sec constant keeps peak_timeline_sec invariant
    out_trim = run_in_lua(
        {
            "sync_at_sec": 1.0,
            "items": [
                {
                    "file_path": "F:/SFX/Impacts_Multi.wav",
                    "track_name": "Existing_Bus",
                    "src_start_sec": 1.85,  # moved 150ms earlier than 2.00
                    "src_end_sec": 2.80,
                    "peak_src_sec": 2.10,   # unchanged absolute peak timestamp
                }
            ],
        },
        files,
    )
    assert out_trim["ok"] is True
    assert out_trim["track_count"] == 1  # reused Existing_Bus
    assert math.isclose(out_trim["res"]["items"][0]["peak_timeline_sec"], 1.0, rel_tol=1e-9)
    assert math.isclose(out_trim["res"]["items"][0]["pos_sec"], 0.75, rel_tol=1e-9)

    # 3) Atomic rollback: item[1] fails (src_start_sec >= src_len) -> item[0]'s PCM_source is destroyed, 0 tracks added
    out_fail = run_in_lua(
        {
            "items": [
                {"file_path": "F:/SFX/Whoosh.wav", "track_name": "New_Track_A"},
                {
                    "file_path": "F:/SFX/Tick.wav",
                    "track_name": "New_Track_B",
                    "src_start_sec": 0.50,  # > Tick.wav 0.10s length
                },
            ]
        },
        files,
    )
    assert out_fail["ok"] is False
    assert "src_start_sec" in (out_fail["err"] or "")
    assert out_fail["track_count"] == 1        # zero tracks created!
    assert out_fail["live_sources"] == 0       # zero leaked PCM_source handles!
    assert out_fail["destroyed_sources"] == 2  # both opened sources cleanly destroyed!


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


def test_list_and_open_projects_tools_and_cli_project_flag(tmp_path, monkeypatch, capsys):
    bdir = tmp_path / "bridge_proj"
    monkeypatch.setenv("REAPER_CLI_BRIDGE_DIR", str(bdir))

    with pytest.raises(ToolError, match="non-empty"):
        asyncio.run(registry.call_tool("open_project", {"path": "   "}))

    recorded: list[dict[str, Any]] = []

    def respond(req):
        recorded.append(req)
        if req["kind"] in ("eval", "eval_project"):
            return {
                "ok": True,
                "result": {
                    "kind": req["kind"],
                    "project": req.get("project"),
                    "label": req.get("label"),
                },
            }
        return {"ok": True, "result": {"pong": True, "time": 1.0}}

    with FakeBridge(bdir, respond):
        # 1. `call ... --project` routes via eval_project
        with pytest.raises(SystemExit) as se:
            cli.main(["call", "list_tracks", "--project", "D:/Work/SFX_A.rpp"])
        assert se.value.code == 0
        out = json.loads(capsys.readouterr().out)
        assert out == {
            "kind": "eval_project",
            "project": "D:/Work/SFX_A.rpp",
            "label": "list_tracks",
        }

        # 2. Top-level `reaper-cli --project ... eval ...` also routes via eval_project
        with pytest.raises(SystemExit) as se:
            cli.main(["--project", "proj:00AA11BB", "eval", "return 42", "--no-undo"])
        assert se.value.code == 0
        out_eval = json.loads(capsys.readouterr().out)
        assert out_eval["kind"] == "eval_project"
        assert out_eval["project"] == "proj:00AA11BB"

        # 3. Conflicting top-level and subcommand --project fails cleanly
        with pytest.raises(SystemExit) as se:
            cli.main(["--project", "proj:AAA", "call", "list_tracks", "--project", "proj:BBB"])
        assert se.value.code == 1
        assert "conflicting --project" in capsys.readouterr().err

        # 4. list_projects and open_project bypass stale REAPER_CLI_PROJECT / --project
        monkeypatch.setenv("REAPER_CLI_PROJECT", "proj:CLOSED_TAB")
        with pytest.raises(SystemExit) as se:
            cli.main(["call", "list_projects"])
        assert se.value.code == 0
        out_lp = json.loads(capsys.readouterr().out)
        assert out_lp["kind"] == "eval"
        assert out_lp["project"] is None

        with pytest.raises(SystemExit) as se:
            cli.main(["call", "open_project", '{"path": "D:/Work/New.rpp"}'])
        assert se.value.code == 0
        out_op = json.loads(capsys.readouterr().out)
        assert out_op["kind"] == "eval"
        assert out_op["project"] is None
        monkeypatch.delenv("REAPER_CLI_PROJECT", raising=False)


@pytest.mark.skipif(shutil.which("lua") is None, reason="standalone lua binary not installed")
def test_lua_bridge_runtime_multiproject_routing_and_instance_lock(tmp_path):
    """Run the real reaper_cli_bridge.lua under Lua 5.4 to verify:
    1) Tab switching order: SelectProjectInstance(target) -> Undo_BeginBlock ->
       chunk -> Undo_EndBlock -> SelectProjectInstance(orig), and no switch when
       target is already foreground.
    2) Missing target project fails immediately with zero mutations or undo blocks.
    3) Errors inside chunk still restore the original foreground tab.
    4) Single-instance lock blocks a competing REAPER process on the same bridge_dir
       while allowing in-process reloads via non-persistent ExtState.
    5) list_projects and open_project Lua chunks work end-to-end against mock tabs.
    """
    bridge_lua_path = (ROOT / "reaper_cli" / "bridge_lua" / "reaper_cli_bridge.lua").as_posix()
    json_lua_dir = (ROOT / "reaper_cli" / "bridge_lua").as_posix()
    bdir = tmp_path / "live_bridge"
    bdir.mkdir(parents=True)

    # Extract actual Lua chunks from project tools to verify them in the same runtime
    tool_Map = {t.name: t for t in registry.list_tools()}
    captured_chunks: dict[str, str] = {}

    async def _grab_chunk(code: str, **_kw: Any) -> Any:
        captured_chunks[_kw.get("label") or "unknown"] = code
        return []

    orig_eval = project.eval_lua
    project.eval_lua = _grab_chunk  # type: ignore[assignment]
    try:
        asyncio.run(tool_Map["list_projects"].fn())
        asyncio.run(tool_Map["open_project"].fn(path="D:/Audio/Third.rpp", in_new_tab=True, activate=False))
    finally:
        project.eval_lua = orig_eval  # type: ignore[assignment]

    chunks_path = tmp_path / "tool_chunks.json"
    chunks_path.write_text(json.dumps(captured_chunks), encoding="utf-8")

    harness = tmp_path / "bridge_harness.lua"
    harness.write_text(
        f"""
        package.path = "{json_lua_dir}/?.lua;" .. package.path
        local json = require("json")
        local bridge_script = {json.dumps(bridge_lua_path)}
        local bdir = {json.dumps(bdir.as_posix())}

        local cf = assert(io.open({json.dumps(chunks_path.as_posix())}, "rb"))
        local tool_chunks = json.decode(cf:read("*a"))
        cf:close()

        local known_files = {{}}
        local function track_file(name)
            for _, existing in ipairs(known_files) do
                if existing == name then return end
            end
            known_files[#known_files + 1] = name
        end

        local function write_req(id, payload)
            local fname = id .. ".req.json"
            local full = bdir .. "/" .. fname
            local f = assert(io.open(full, "wb"))
            f:write(json.encode(payload))
            f:close()
            track_file(fname)
        end

        local function read_res(id)
            local full = bdir .. "/" .. id .. ".res.json"
            local f = io.open(full, "rb")
            if not f then return nil end
            local d = json.decode(f:read("*a"))
            f:close()
            os.remove(full)
            return d
        end

        -- Mock two open tabs: tab 0 (active, saved) and tab 1 (background, unsaved)
        local proj_a = {{ tag = "A", path = "D:\\\\Audio\\\\Main_BGM.rpp", tracks = {{ "A_Master" }}, dirty = 0 }}
        local proj_b = {{ tag = "B", path = "", tracks = {{ "B_SFX_1", "B_SFX_2" }}, dirty = 1 }}
        local tabs = {{ proj_a, proj_b }}
        local active_proj = proj_a
        local disk_rpp = {{ ["D:/Audio/Third.rpp"] = true }}

        local events = {{}}
        local console_logs = {{}}
        local ram_ext = {{}}
        local deferred_fn = nil
        local mono_clock = 100.0

        local function make_reaper(ext_store)
            local r = {{}}
            function r.ShowConsoleMsg(s) console_logs[#console_logs + 1] = s end
            function r.GetResourcePath() return bdir end
            function r.RecursiveCreateDirectory(_, _) end
            function r.time_precise() mono_clock = mono_clock + 0.05; return mono_clock end
            function r.GetExtState(sec, k) return (ext_store[sec] and ext_store[sec][k]) or "" end
            function r.SetExtState(sec, k, v, _)
                ext_store[sec] = ext_store[sec] or {{}}
                ext_store[sec][k] = tostring(v)
            end
            function r.EnumerateFiles(_, idx)
                -- Return live files in bdir among known candidates
                local live = {{}}
                local candidates = {{ "bridge_state.json" }}
                for _, n in ipairs(known_files) do candidates[#candidates + 1] = n end
                for _, n in ipairs(candidates) do
                    local f = io.open(bdir .. "/" .. n, "rb")
                    if f then
                        f:close()
                        live[#live + 1] = n
                    end
                end
                return live[idx + 1]
            end
            function r.EnumProjects(idx, _)
                if idx == -1 then return active_proj, active_proj.path end
                local p = tabs[idx + 1]
                if not p then return nil, "" end
                return p, p.path
            end
            function r.SelectProjectInstance(p)
                events[#events + 1] = "switch:" .. p.tag
                active_proj = p
            end
            function r.Undo_BeginBlock()
                events[#events + 1] = "undo_begin:" .. active_proj.tag
            end
            function r.Undo_EndBlock(label, _)
                events[#events + 1] = "undo_end:" .. active_proj.tag .. ":" .. label
            end
            function r.CountTracks(p)
                local target = (p == 0 or p == nil) and active_proj or p
                return #target.tracks
            end
            function r.GetProjectLength(_) return 12.0 end
            function r.IsProjectDirty(p)
                local target = (p == 0 or p == nil) and active_proj or p
                return target.dirty or 0
            end
            function r.InsertTrackAtIndex(pos, _)
                events[#events + 1] = "insert_track:" .. active_proj.tag
                table.insert(active_proj.tracks, pos + 1, "NewTrack_on_" .. active_proj.tag)
            end
            function r.file_exists(p) return disk_rpp[p] == true end
            function r.Main_OnCommand(cmd, _)
                if cmd == 40859 then
                    local np = {{ tag = "C", path = "", tracks = {{}}, dirty = 0 }}
                    tabs[#tabs + 1] = np
                    active_proj = np
                    events[#events + 1] = "new_tab:C"
                end
            end
            function r.Main_openProject(spec)
                local clean = spec:gsub("^noprompt:", "")
                active_proj.path = clean
                active_proj.tracks = {{ "C_Track1" }}
                events[#events + 1] = "open_proj:" .. clean
            end
            function r.defer(fn) deferred_fn = fn end
            function r.atexit(_) end
            return r
        end

        -- Set env var via package-level bridge_dir override? Lua's os.getenv reads process env,
        -- which Python passes into subprocess!
        _G.reaper = make_reaper(ram_ext)
        dofile(bridge_script)
        assert(deferred_fn ~= nil, "bridge did not schedule defer tick")

        -- 1. List projects
        write_req("req1", {{ id = "req1", kind = "eval", code = tool_chunks.list_projects, label = "list_projects", undo = false }})
        deferred_fn()
        local res1 = assert(read_res("req1"))
        assert(res1.ok == true, tostring(res1.error))
        assert(#res1.result == 2)
        local id_a = res1.result[1].project_id
        local id_b = res1.result[2].project_id
        assert(id_a:sub(1, 5) == "proj:" and id_b:sub(1, 5) == "proj:")

        -- 2. Mutate background unsaved tab B by project_id: verify exact tab-switch & undo ordering
        events = {{}}
        write_req("req2", {{
            id = "req2",
            kind = "eval_project",
            project = id_b,
            code = "reaper.InsertTrackAtIndex(0, true); return reaper.CountTracks(0)",
            label = "add_on_b",
            undo = true,
        }})
        deferred_fn()
        local res2 = assert(read_res("req2"))
        assert(res2.ok == true, tostring(res2.error))
        assert(res2.result == 3)
        assert(active_proj == proj_a, "foreground tab A was not restored")
        local order_b = table.concat(events, " -> ")
        assert(
            order_b == "switch:B -> undo_begin:B -> insert_track:B -> undo_end:B:ReaperCLI: add_on_b -> switch:A",
            "unexpected event order: " .. order_b
        )

        -- 3. Target already-active tab A via normalized forward-slash lowercase path -> NO tab switch!
        events = {{}}
        write_req("req3", {{
            id = "req3",
            kind = "eval_project",
            project = "d:/audio/main_bgm.rpp",
            code = "return reaper.CountTracks(0)",
            label = "read_a",
            undo = false,
        }})
        deferred_fn()
        local res3 = assert(read_res("req3"))
        assert(res3.ok == true, tostring(res3.error))
        assert(res3.result == 1)
        assert(#events == 0, "should not switch when target is already foreground")

        -- 4. Missing project MUST fail without touching active tab A
        events = {{}}
        write_req("req4", {{
            id = "req4",
            kind = "eval_project",
            project = "D:/Audio/NonExistent.rpp",
            code = "reaper.InsertTrackAtIndex(0, true)",
            label = "must_not_run",
            undo = true,
        }})
        deferred_fn()
        local res4 = assert(read_res("req4"))
        assert(res4.ok == false)
        assert(res4.error:find("target project not found", 1, true) ~= nil)
        assert(#events == 0 and #proj_a.tracks == 1, "missing target leaked side effects!")

        -- 5. Error inside chunk on background tab B still restores foreground tab A
        events = {{}}
        write_req("req5", {{
            id = "req5",
            kind = "eval_project",
            project = id_b,
            code = "error('boom on B')",
            label = "fail_b",
            undo = true,
        }})
        deferred_fn()
        local res5 = assert(read_res("req5"))
        assert(res5.ok == false)
        assert(active_proj == proj_a, "foreground tab A must be restored even after error")

        -- 6. open_project opens Third.rpp in new tab C and restores foreground tab A (activate=false)
        write_req("req6", {{
            id = "req6",
            kind = "eval",
            code = tool_chunks.open_project,
            args = {{ "D:/Audio/Third.rpp", true, false }},
            label = "open_project",
            undo = false,
        }})
        deferred_fn()
        local res6 = assert(read_res("req6"))
        assert(res6.ok == true, tostring(res6.error))
        assert(res6.result.already_open == false)
        assert(res6.result.tab_index == 2)
        assert(res6.result.is_active == false)
        assert(active_proj == proj_a)

        -- Calling open_project again on Third.rpp reuses tab 2 (already_open=true)
        write_req("req7", {{
            id = "req7",
            kind = "eval",
            code = tool_chunks.open_project,
            args = {{ "d:\\\\audio\\\\third.rpp", true, false }},
            label = "open_project",
            undo = false,
        }})
        deferred_fn()
        local res7 = assert(read_res("req7"))
        assert(res7.ok == true)
        assert(res7.result.already_open == true)
        assert(#tabs == 3)

        -- 7. Competing REAPER process (separate empty ExtState RAM) is blocked by instance lock!
        local other_process_ext = {{}}
        local prev_defer = deferred_fn
        deferred_fn = nil
        console_logs = {{}}
        _G.reaper = make_reaper(other_process_ext)
        dofile(bridge_script)
        assert(deferred_fn == nil, "competing instance must NOT schedule defer tick")
        local joined_logs = table.concat(console_logs, "\\n")
        assert(joined_logs:find("another active REAPER instance", 1, true) ~= nil, joined_logs)

        -- 8. In-process reload (same ram_ext) succeeds and supersedes old defer loop!
        _G.reaper = make_reaper(ram_ext)
        dofile(bridge_script)
        local new_defer = deferred_fn
        assert(new_defer ~= nil and new_defer ~= prev_defer, "in-process reload should take over")
        deferred_fn = nil
        prev_defer()  -- old loop should detect superseded generation and exit without re-deferring
        assert(deferred_fn == nil, "old defer loop did not exit on supersede")

        print(json.encode({{ all_passed = true }}))
        """,
        encoding="utf-8",
    )

    env = dict(os.environ) if "os" in globals() else dict(__import__("os").environ)
    env["REAPER_CLI_BRIDGE_DIR"] = str(bdir)
    proc = subprocess.run(
        ["lua", str(harness)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, f"Lua harness failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == {"all_passed": True}


# ---------------------------------------------------------------------------
# v0.6.0 tests: UTF-8 stdin pipes, doctor --wait, selective region export,
# offline media preflight, layer tags & update_audio_items, render_preview,
# and verify_audio_files
# ---------------------------------------------------------------------------

def test_cli_stdin_utf8_pipe_matches_utf8_file_under_gbk_codepage(tmp_path, monkeypatch, capsys):
    """Simulate Windows PowerShell piping UTF-8 bytes while sys.stdin defaults
    to GBK (cp936). Pipe and UTF-8 file must decode identically, and invalid
    non-UTF-8 bytes must fail explicitly instead of silently corrupting text."""
    bdir = tmp_path / "bridge_utf8"
    monkeypatch.setenv("REAPER_CLI_BRIDGE_DIR", str(bdir))

    received_args: list[Any] = []

    def respond(req):
        received_args.append(req.get("args"))
        return {"ok": True, "result": {"renamed": 1}}

    payload_obj = {
        "renames": [
            {"region_index": 1, "name": "雷神·施法 50%"},
            {"region_index": 2, "name": "D:/音效输出/魔法打击_02.wav"},
        ]
    }
    raw_utf8 = json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")

    json_file = tmp_path / "utf8_args.json"
    json_file.write_bytes(raw_utf8)

    with FakeBridge(bdir, respond):
        # 1. Read from UTF-8 file
        with pytest.raises(SystemExit) as se_file:
            cli.main(["call", "rename_regions", "--args-file", str(json_file)])
        assert se_file.value.code == 0
        capsys.readouterr()

        # 2. Read identical UTF-8 bytes from a stdin stream configured with GBK encoding
        gbk_stdin = io.TextIOWrapper(io.BytesIO(raw_utf8), encoding="gbk")
        monkeypatch.setattr(sys, "stdin", gbk_stdin)
        with pytest.raises(SystemExit) as se_pipe:
            cli.main(["call", "rename_regions", "--args-file", "-"])
        assert se_pipe.value.code == 0
        capsys.readouterr()

        assert len(received_args) == 2
        assert received_args[0] == received_args[1]
        assert received_args[1][1][0]["name"] == "雷神·施法 50%"
        assert received_args[1][1][1]["name"] == "D:/音效输出/魔法打击_02.wav"

        # 3. Raw GBK bytes (invalid UTF-8) must fail cleanly with exit code 1
        bad_bytes = '{"renames": [{"region_index": 1, "name": "雷神"}]}'.encode("gbk")
        bad_stdin = io.TextIOWrapper(io.BytesIO(bad_bytes), encoding="gbk")
        monkeypatch.setattr(sys, "stdin", bad_stdin)
        with pytest.raises(SystemExit) as se_bad:
            cli.main(["call", "rename_regions", "--args-file", "-"])
        assert se_bad.value.code == 1
        err_text = capsys.readouterr().err
        assert "not valid UTF-8" in err_text
        assert len(received_args) == 2  # never dispatched to bridge


def test_cli_doctor_wait_and_json_output(tmp_path, monkeypatch, capsys):
    import threading
    import time
    from reaper_cli.bridge_client import BRIDGE_STATE_FILENAME

    bdir = tmp_path / "bridge_doc"
    bdir.mkdir(parents=True)
    monkeypatch.setenv("REAPER_CLI_BRIDGE_DIR", str(bdir))

    stale_hb = int(time.time()) - 90
    (bdir / BRIDGE_STATE_FILENAME).write_text(
        json.dumps({"bridge_version": 2, "instance_id": "old", "state": "stopped", "heartbeat": stale_hb, "seq": 1}),
        encoding="utf-8",
    )

    # 1. Timeout when REAPER never starts: preserves heartbeat & target_project in JSON
    with pytest.raises(SystemExit) as se_fail:
        cli.main(["doctor", "--wait", "--timeout", "0.25", "--project", "D:/SFX/Cue.rpp", "--json"])
    assert se_fail.value.code == 1
    fail_json = json.loads(capsys.readouterr().out)
    assert fail_json["ok"] is False
    assert fail_json["target_project"] == "D:/SFX/Cue.rpp"
    assert fail_json["heartbeat"] == stale_hb

    # 2. Succeeds once bridge + target project come online
    def respond(req):
        if req["kind"] == "ping":
            return {"ok": True, "result": {"pong": True, "time": 3.0, "bridge_version": 2, "instance_id": "live1"}}
        if req["kind"] == "eval_project":
            return {
                "ok": True,
                "result": {
                    "project_id": "proj:CAFE",
                    "project_path": "D:/SFX/Cue.rpp",
                    "num_tracks": 12,
                    "length_sec": 8.0,
                    "sample_rate": 48000,
                },
            }
        return {"ok": False, "error": "unexpected"}

    def wake_up():
        time.sleep(0.15)
        (bdir / BRIDGE_STATE_FILENAME).write_text(
            json.dumps({"bridge_version": 2, "instance_id": "live1", "state": "idle", "heartbeat": int(time.time()), "seq": 2}),
            encoding="utf-8",
        )

    t = threading.Thread(target=wake_up, daemon=True)
    t.start()
    with FakeBridge(bdir, respond):
        with pytest.raises(SystemExit) as se_ok:
            cli.main(["doctor", "--wait", "--timeout", "3.0", "--project", "D:/SFX/Cue.rpp", "--json"])
    t.join(timeout=2)
    assert se_ok.value.code == 0
    ok_json = json.loads(capsys.readouterr().out)
    assert ok_json["ok"] is True
    assert ok_json["ready"] is True
    assert ok_json["project"]["project_id"] == "proj:CAFE"


@pytest.mark.skipif(shutil.which("lua") is None, reason="standalone lua binary not installed")
def test_layer_revision_workflow_lua_runtime(tmp_path, monkeypatch):
    """End-to-end Lua 5.4 execution of insert_audio_items -> track reorder &
    take rename & manual timeline nudge -> list_items -> update_audio_items
    (dry_run, idempotent replacement preserving live sync anchor, duplicate tag
    conflict detection, pre-zero lead-in trim) -> delete_items."""
    ins_calls = _capture_eval(monkeypatch, editing, {})
    proj_calls = _capture_eval(monkeypatch, project, [])

    def grab_chunk(mod_calls, tool_name: str, kwargs: dict[str, Any]) -> tuple[str, Any]:
        mod_calls.clear()
        asyncio.run(registry.call_tool(tool_name, kwargs))
        assert len(mod_calls) == 1
        return mod_calls[0]["code"], mod_calls[0]["args"]

    ins_code, ins_args = grab_chunk(
        ins_calls,
        "insert_audio_items",
        {
            "cue_id": "04_magic_strike",
            "sync_at_sec": 2.0,
            "items": [
                {
                    "file_path": "F:/SFX/Impact_Body.wav",
                    "track_name": "Track_Body",
                    "layer_id": "body",
                    "src_start_sec": 0.0,
                    "src_end_sec": 0.60,
                    "peak_src_sec": 0.05,
                    "gain_db": -3.0,
                },
                {
                    "file_path": "F:/SFX/Thunder_Old.wav",
                    "track_name": "Track_Electricity",
                    "layer_id": "electricity",
                    "role": "sweetener",
                    "src_start_sec": 1.00,
                    "src_end_sec": 1.80,
                    "peak_src_sec": 1.20,
                    "gain_db": -1.5,
                    "fade_in_sec": 0.01,
                    "fade_out_sec": 0.12,
                },
            ],
        },
    )

    list_code, list_args = grab_chunk(
        proj_calls,
        "list_items",
        {"cue_id": "04_magic_strike"},
    )

    upd_dry_code, upd_dry_args = grab_chunk(
        ins_calls,
        "update_audio_items",
        {
            "dry_run": True,
            "updates": [
                {
                    "cue_id": "04_magic_strike",
                    "layer_id": "electricity",
                    "file_path": "F:/SFX/Thunder_New.wav",
                    "src_start_sec": 0.20,
                    "src_end_sec": 1.10,
                    "peak_src_sec": 0.50,
                }
            ],
        },
    )

    upd_real_code, upd_real_args = grab_chunk(
        ins_calls,
        "update_audio_items",
        {
            "updates": [
                {
                    "cue_id": "04_magic_strike",
                    "layer_id": "electricity",
                    "file_path": "F:/SFX/Thunder_New.wav",
                    "src_start_sec": 0.20,
                    "src_end_sec": 1.10,
                    "peak_src_sec": 0.50,
                },
                {
                    "cue_id": "04_magic_strike",
                    "layer_id": "body",
                    "gain_delta_db": 2.0,
                },
            ]
        },
    )

    del_code, del_args = grab_chunk(
        ins_calls,
        "delete_items",
        {"cue_id": "04_magic_strike", "layer_id": "body"},
    )

    json_lua_dir = (ROOT / "reaper_cli" / "bridge_lua").as_posix()
    bundle_path = tmp_path / "layer_bundle.json"
    bundle_path.write_text(
        json.dumps({
            "ins": {"code": ins_code, "args": ins_args},
            "list": {"code": list_code, "args": list_args},
            "upd_dry": {"code": upd_dry_code, "args": upd_dry_args},
            "upd_real": {"code": upd_real_code, "args": upd_real_args},
            "del_body": {"code": del_code, "args": del_args},
        }),
        encoding="utf-8",
    )

    harness = tmp_path / "layer_harness.lua"
    harness.write_text(
        f"""
        package.path = "{json_lua_dir}/?.lua;" .. package.path
        local json = require("json")
        local f = assert(io.open({json.dumps(bundle_path.as_posix())}, "rb"))
        local B = json.decode(f:read("*a"))
        f:close()

        local files = {{
            ["F:/SFX/Impact_Body.wav"] = 1.50,
            ["F:/SFX/Thunder_Old.wav"] = 3.00,
            ["F:/SFX/Thunder_New.wav"] = 2.50,
        }}
        local tracks = {{}}
        local guid_seq = 0
        local unowned_live = 0

        local reaper = {{}}
        function reaper.GetCursorPosition() return 0.0 end
        function reaper.CountTracks(_) return #tracks end
        function reaper.GetTrack(_, idx) return tracks[idx + 1] end
        function reaper.GetTrackName(tr) return true, tr.name end
        function reaper.GetSetMediaTrackInfo_String(tr, k, v, is_set)
            if k == "P_NAME" then
                if is_set then tr.name = v end
                return true, tr.name
            elseif k == "GUID" then
                return true, tr.guid
            end
            return false, ""
        end
        function reaper.InsertTrackAtIndex(idx, _)
            guid_seq = guid_seq + 1
            table.insert(tracks, idx + 1, {{
                name = "",
                guid = string.format("{{TRK-%04d}}", guid_seq),
                items = {{}},
            }})
        end
        function reaper.file_exists(p) return files[p] ~= nil end
        function reaper.PCM_Source_CreateFromFile(p)
            local len = files[p]
            if not len then return nil end
            unowned_live = unowned_live + 1
            return {{ path = p, len = len, owned = false, destroyed = false }}
        end
        function reaper.PCM_Source_Destroy(src)
            assert(not src.owned, "CRITICAL: attempted to destroy REAPER-owned take PCM_source!")
            if not src.destroyed then
                src.destroyed = true
                unowned_live = unowned_live - 1
            end
        end
        function reaper.GetMediaSourceLength(src) return src.len, false end
        function reaper.GetMediaSourceFileName(src) return src.path end
        function reaper.PreventUIRefresh(_) end
        function reaper.UpdateArrange() end
        function reaper.Main_OnCommand(_, _) end
        function reaper.AddMediaItemToTrack(tr)
            guid_seq = guid_seq + 1
            local it = {{
                track = tr,
                guid = string.format("{{ITM-%04d}}", guid_seq),
                info = {{ D_VOL = 1.0, B_MUTE = 0, D_FADEINLEN = 0, D_FADEOUTLEN = 0 }},
                ext = {{}},
                takes = {{}},
                selected = false,
            }}
            tr.items[#tr.items + 1] = it
            return it
        end
        function reaper.DeleteTrackMediaItem(tr, target_it)
            for i, it in ipairs(tr.items) do
                if it == target_it then
                    table.remove(tr.items, i)
                    return true
                end
            end
            return false
        end
        function reaper.AddTakeToMediaItem(it)
            local tk = {{ info = {{ D_VOL = 1.0, D_PLAYRATE = 1.0, D_STARTOFFS = 0.0, D_PAN = 0.0, D_PITCH = 0.0, B_PPITCH = 0 }}, name = "", src = nil }}
            it.takes[#it.takes + 1] = tk
            return tk
        end
        function reaper.GetActiveTake(it) return it.takes[1] end
        function reaper.TakeIsMIDI(_) return false end
        function reaper.GetTakeName(tk) return tk.name end
        function reaper.GetMediaItemTake_Source(tk) return tk.src end
        function reaper.SetMediaItemTake_Source(tk, src)
            src.owned = true
            unowned_live = unowned_live - 1
            tk.src = src
        end
        function reaper.GetMediaItemInfo_Value(it, k) return it.info[k] or 0 end
        function reaper.SetMediaItemInfo_Value(it, k, v) it.info[k] = v end
        function reaper.GetMediaItemTakeInfo_Value(tk, k) return tk.info[k] or 0 end
        function reaper.SetMediaItemTakeInfo_Value(tk, k, v) tk.info[k] = v end
        function reaper.GetSetMediaItemTakeInfo_String(tk, k, v, is_set)
            if k == "P_NAME" and is_set then tk.name = v end
            return true, tk.name
        end
        function reaper.GetSetMediaItemInfo_String(it, k, v, is_set)
            if k == "GUID" then return true, it.guid end
            if is_set then
                if v == "" then it.ext[k] = nil else it.ext[k] = v end
            end
            return true, it.ext[k] or ""
        end
        function reaper.UpdateItemInProject(it)
            table.sort(it.track.items, function(a, b)
                return (a.info.D_POSITION or 0) < (b.info.D_POSITION or 0)
            end)
        end
        function reaper.SelectAllMediaItems(_, sel)
            for _, tr in ipairs(tracks) do
                for _, it in ipairs(tr.items) do it.selected = sel end
            end
        end
        function reaper.SetMediaItemSelected(it, sel) it.selected = sel end
        function reaper.IsMediaItemSelected(it) return it.selected == true end
        function reaper.CountTrackMediaItems(tr) return #tr.items end
        function reaper.GetTrackMediaItem(tr, idx) return tr.items[idx + 1] end

        local function run_step(step)
            local env = setmetatable({{ reaper = reaper, args = step.args }}, {{ __index = _G }})
            local fn = assert(load(step.code, "=step", "t", env))
            return pcall(fn)
        end

        -- 1. Insert 2-layer cue aligned at 2.0s
        local ok1, res1 = run_step(B.ins)
        assert(ok1, tostring(res1))
        assert(res1.inserted == 2)
        local body_guid = res1.items[1].item_guid
        local elec_guid = res1.items[2].item_guid
        assert(body_guid ~= "" and elec_guid ~= "" and body_guid ~= elec_guid)

        -- 2. Simulate user reordering tracks, renaming take display names, and nudging both items +0.15s (-> 2.15s sync!)
        tracks[1], tracks[2] = tracks[2], tracks[1]
        for _, tr in ipairs(tracks) do
            for _, it in ipairs(tr.items) do
                it.takes[1].name = "Custom_User_Label"
                it.info.D_POSITION = it.info.D_POSITION + 0.15
            end
        end

        -- 3. list_items by cue_id reflects new track indices and nudged 2.15s peak_timeline_sec
        local ok_l, listed = run_step(B.list)
        assert(ok_l and #listed == 2)
        assert(math.abs(listed[1].peak_timeline_sec - 2.15) < 1e-6)
        assert(math.abs(listed[2].peak_timeline_sec - 2.15) < 1e-6)

        -- 4. dry_run update leaves items unmodified and leaks 0 temporary PCM_sources
        local ok_d, dry_res = run_step(B.upd_dry)
        assert(ok_d and dry_res.dry_run == true and dry_res.planned == 1)
        assert(unowned_live == 0, "dry_run leaked unowned PCM_source")
        assert(tracks[1].items[1].takes[1].src.path == "F:/SFX/Thunder_Old.wav")

        -- 5. Real update replaces electricity layer in-place at live 2.15s sync anchor & boosts body +2dB
        local ok_u1, ures1 = run_step(B.upd_real)
        assert(ok_u1, tostring(ures1))
        assert(ures1.updated == 2)
        assert(ures1.changes[1].item_guid == elec_guid)
        assert(math.abs(ures1.changes[1].after.peak_timeline_sec - 2.15) < 1e-6)
        assert(math.abs(ures1.changes[1].after.pos_sec - 1.85) < 1e-6) -- 2.15 - (0.50 - 0.20) = 1.85
        assert(math.abs(ures1.changes[2].after.gain_db - (-1.0)) < 1e-5) -- -3.0 + 2.0 = -1.0 dB

        -- 6. Re-running update_audio_items is strictly idempotent (does NOT stack another item)
        local ok_u2, ures2 = run_step({{
            code = B.upd_real.code,
            args = {{
                dry_run = false,
                allow_preview = false,
                updates = {{ B.upd_real.args.updates[1] }},
            }},
        }})
        assert(ok_u2 and ures2.updated == 1)
        assert(#tracks[1].items == 1 and #tracks[2].items == 1)

        -- 7. Simulate user duplicating electricity item (new GUID, copied P_EXT tags) -> conflict detected!
        local orig_it = tracks[1].items[1]
        local dup_it = reaper.AddMediaItemToTrack(tracks[1])
        dup_it.info.D_POSITION = orig_it.info.D_POSITION + 1.0
        dup_it.info.D_LENGTH = orig_it.info.D_LENGTH
        for k, v in pairs(orig_it.ext) do dup_it.ext[k] = v end
        local dup_tk = reaper.AddTakeToMediaItem(dup_it)
        dup_tk.src = orig_it.takes[1].src

        local ok_conf, err_conf = run_step({{
            code = B.upd_real.code,
            args = {{
                dry_run = false,
                allow_preview = false,
                updates = {{ B.upd_real.args.updates[1] }},
            }},
        }})
        assert(not ok_conf and tostring(err_conf):find("matched 2 items", 1, true) ~= nil, tostring(err_conf))

        -- 8. delete_items removes body layer cleanly
        local ok_del, del_res = run_step(B.del_body)
        assert(ok_del and del_res.deleted_count == 1)
        assert(#tracks[2].items == 0)

        print(json.encode({{ passed = true }}))
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(["lua", str(harness)], capture_output=True, text=True, check=True)
    assert json.loads(proc.stdout.strip()) == {"passed": True}


@pytest.mark.skipif(shutil.which("lua") is None, reason="standalone lua binary not installed")
def test_selective_batch_export_and_offline_preflight_lua_runtime(tmp_path, monkeypatch):
    """Verify selective region export via Region Render Matrix snapshot/restore,
    hyphen/%-safe region matching, offline media preflight blocking active missing
    files, and muted parent folder tracks bypassing offline media errors."""
    b_calls = _capture_eval(monkeypatch, batch, {})

    def grab_export(kwargs: dict[str, Any]) -> tuple[str, Any]:
        b_calls.clear()
        asyncio.run(registry.call_tool("batch_export_regions", kwargs))
        return b_calls[0]["code"], b_calls[0]["args"]

    c_idx, a_idx = grab_export({
        "output_dir": "D:/Exports",
        "source": "master",
        "region_indices": [1, 4],
    })
    c_glob, a_glob = grab_export({
        "output_dir": "D:/Exports",
        "source": "master",
        "only_matching": "*magic-strike 50%*",
    })

    json_lua_dir = (ROOT / "reaper_cli" / "bridge_lua").as_posix()
    bundle = tmp_path / "export_bundle.json"
    bundle.write_text(
        json.dumps({"by_idx": {"code": c_idx, "args": a_idx}, "by_glob": {"code": c_glob, "args": a_glob}}),
        encoding="utf-8",
    )

    harness = tmp_path / "export_harness.lua"
    harness.write_text(
        f"""
        package.path = "{json_lua_dir}/?.lua;" .. package.path
        local json = require("json")
        local f = assert(io.open({json.dumps(bundle.as_posix())}, "rb"))
        local B = json.decode(f:read("*a"))
        f:close()

        local regions = {{
            {{ idx = 1, pos = 0.0, rgnend = 0.5, name = "01_ui_click" }},
            {{ idx = 3, pos = 2.0, rgnend = 2.8, name = "03_untouched" }},
            {{ idx = 4, pos = 5.0, rgnend = 6.2, name = "04_magic-strike 50%" }},
        }}
        local disk_files = {{
            ["F:/SFX/Click.wav"] = true,
            ["F:/SFX/Magic.wav"] = true,
        }}
        -- Track 0: Muted archive folder containing a missing file @ 5.2s (must NOT trigger offline error!)
        -- Track 1: Child of muted folder containing a missing file @ 5.2s (must NOT trigger offline error!)
        -- Track 2: Active track containing valid files (and later an offline file to test blocking)
        local tracks = {{
            {{ name = "_Archive_Folder", mute = 1, depth = 1, items = {{}} }},
            {{
                name = "Old_Draft",
                mute = 0,
                depth = -1,
                items = {{
                    {{ pos = 5.1, len = 0.5, mute = 0, file = "F:/SFX/Deleted_Old_Draft.wav", sr = 0, nch = 0 }},
                }},
            }},
            {{
                name = "SFX_Main",
                mute = 0,
                depth = 0,
                items = {{
                    {{ pos = 0.0, len = 0.4, mute = 0, file = "F:/SFX/Click.wav", sr = 48000, nch = 2 }},
                    {{ pos = 5.0, len = 1.0, mute = 0, file = "F:/SFX/Magic.wav", sr = 48000, nch = 2 }},
                }},
            }},
        }}

        local master_tr = {{ name = "MASTER" }}
        local matrix = {{}}  -- empty matrix -> uses fast single-pass SetRegionRenderMatrix
        local proj_num = {{ RENDER_SETTINGS = 2048, RENDER_BOUNDSFLAG = 1, RENDER_STARTPOS = 0, RENDER_ENDPOS = 0 }}
        local proj_str = {{ RENDER_FILE = "D:/Orig", RENDER_PATTERN = "$project" }}
        local rendered_snapshots = {{}}

        local reaper = {{}}
        function reaper.GetMasterTrack(_) return master_tr end
        function reaper.GetSetProjectInfo(_, k, v, is_set)
            if is_set then proj_num[k] = v end
            return proj_num[k] or 0
        end
        function reaper.GetSetProjectInfo_String(_, k, v, is_set)
            if is_set then proj_str[k] = v end
            return true, proj_str[k] or ""
        end
        function reaper.RecursiveCreateDirectory(_, _) end
        function reaper.CountProjectMarkers(_) return #regions, 0, #regions end
        function reaper.EnumProjectMarkers3(_, i)
            local r = regions[i + 1]
            if not r then return 0 end
            return 1, true, r.pos, r.rgnend, r.name, r.idx, 0
        end
        function reaper.EnumRegionRenderMatrix(_, rgn_id, k)
            local list = matrix[rgn_id]
            if not list then return nil end
            return list[k + 1]
        end
        function reaper.SetRegionRenderMatrix(_, rgn_id, tr, flag)
            matrix[rgn_id] = matrix[rgn_id] or {{}}
            local list = matrix[rgn_id]
            if flag < 0 then
                for i = #list, 1, -1 do
                    if list[i] == tr then table.remove(list, i) end
                end
                if #list == 0 then matrix[rgn_id] = nil end
            elseif flag > 0 then
                for _, existing in ipairs(list) do
                    if existing == tr then return end
                end
                list[#list + 1] = tr
            end
        end
        function reaper.CountTracks(_) return #tracks end
        function reaper.GetTrack(_, ti) return tracks[ti + 1] end
        function reaper.GetTrackName(tr) return true, tr.name end
        function reaper.GetMediaTrackInfo_Value(tr, k)
            if k == "B_MUTE" then return tr.mute end
            if k == "I_FOLDERDEPTH" then return tr.depth end
            return 0
        end
        function reaper.CountTrackMediaItems(tr) return #tr.items end
        function reaper.GetTrackMediaItem(tr, ii) return tr.items[ii + 1] end
        function reaper.GetMediaItemInfo_Value(it, k)
            if k == "B_MUTE" then return it.mute end
            if k == "D_POSITION" then return it.pos end
            if k == "D_LENGTH" then return it.len end
            return 0
        end
        function reaper.GetActiveTake(it) return it end
        function reaper.TakeIsMIDI(_) return false end
        function reaper.GetTakeName(it) return it.file end
        function reaper.GetMediaItemTake_Source(it) return it end
        function reaper.GetMediaSourceFileName(src) return src.file end
        function reaper.GetMediaSourceSampleRate(src) return src.sr end
        function reaper.GetMediaSourceNumChannels(src) return src.nch end
        function reaper.file_exists(p) return disk_files[p] == true end
        function reaper.Main_OnCommand(cmd, _)
            if cmd == 42230 then
                local active_ids = {{}}
                for id, list in pairs(matrix) do
                    if #list > 0 then active_ids[#active_ids + 1] = id end
                end
                table.sort(active_ids)
                rendered_snapshots[#rendered_snapshots + 1] = {{
                    settings = proj_num.RENDER_SETTINGS,
                    bounds = proj_num.RENDER_BOUNDSFLAG,
                    matrix_ids = active_ids,
                }}
            end
        end

        local function run_step(step)
            local env = setmetatable({{ reaper = reaper, args = step.args }}, {{ __index = _G }})
            local fn = assert(load(step.code, "=export", "t", env))
            return pcall(fn)
        end

        -- 1. Selective export by region_indices = [1, 4] skips region 3 and restores matrix & settings
        local ok1, res1 = run_step(B.by_idx)
        assert(ok1, tostring(res1))
        assert(res1.exported_count == 2)
        assert(#rendered_snapshots == 1)
        assert(rendered_snapshots[1].settings == 8)
        assert(#rendered_snapshots[1].matrix_ids == 2)
        assert(rendered_snapshots[1].matrix_ids[1] == 1 and rendered_snapshots[1].matrix_ids[2] == 4)
        -- Temporary matrix entries cleaned up and project render settings (2048) restored!
        assert(matrix[1] == nil and matrix[4] == nil)
        assert(proj_num.RENDER_SETTINGS == 2048 and proj_str.RENDER_FILE == "D:/Orig")

        -- 2. If project ALREADY has a custom Region Render Matrix entry on region 3,
        --    Master export uses custom-bounds fallback so matrix[3] is NEVER touched!
        matrix[3] = {{ tracks[3] }}
        local ok2, res2 = run_step(B.by_glob)
        assert(ok2, tostring(res2))
        assert(res2.exported_count == 1 and res2.exported_regions[1].region_index == 4)
        assert(#rendered_snapshots == 2 and rendered_snapshots[2].bounds == 0)
        assert(matrix[3] and matrix[3][1] == tracks[3])

        -- 3. Missing file on active track inside region 4 blocks export BEFORE Main_OnCommand(42230)
        disk_files["F:/SFX/Magic.wav"] = nil
        local before_renders = #rendered_snapshots
        local ok3, err3 = run_step(B.by_glob)
        assert(not ok3 and tostring(err3):find("offline or missing media", 1, true) ~= nil, tostring(err3))
        assert(#rendered_snapshots == before_renders, "render must not execute when active media is missing")

        print(json.encode({{ passed = true }}))
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(["lua", str(harness)], capture_output=True, text=True, check=True)
    assert json.loads(proc.stdout.strip()) == {"passed": True}


def _write_test_wav(
    path: Path,
    *,
    samples: list[float],
    sample_rate: int = 48000,
    channels: int = 1,
    bit_depth: int = 24,
    ieee_float: bool = False,
    extensible: bool = False,
    with_junk_chunk: bool = False,
) -> None:
    """Write a real RIFF WAVE file (16/24-bit PCM, 32-bit IEEE float, or
    WAVE_FORMAT_EXTENSIBLE) for testing `_wav_utils`, `render_preview`, and
    `verify_audio_files`."""
    import struct

    bps = bit_depth // 8
    block_align = channels * bps
    byte_rate = sample_rate * block_align

    payload = bytearray()
    for s in samples:
        for _ in range(channels):
            if ieee_float and bit_depth == 32:
                payload.extend(struct.pack("<f", float(s)))
            elif bit_depth == 16:
                iv = max(-32768, min(32767, int(round(s * 32767.0))))
                payload.extend(struct.pack("<h", iv))
            elif bit_depth == 24:
                iv = max(-8388608, min(8388607, int(round(s * 8388607.0))))
                if iv < 0:
                    iv += 0x1000000
                payload.extend(bytes([iv & 0xFF, (iv >> 8) & 0xFF, (iv >> 16) & 0xFF]))
            else:
                raise ValueError(f"unsupported test wav bit_depth={bit_depth}")

    sub_tag = 3 if ieee_float else 1
    if extensible:
        guid_tail = b"\x00\x00\x10\x00\x80\x00\x00\xaa\x00\x38\x9b\x71"
        subformat = struct.pack("<H", sub_tag) + guid_tail
        fmt_body = struct.pack(
            "<HHIIHHHHI16s",
            0xFFFE,
            channels,
            sample_rate,
            byte_rate,
            block_align,
            bit_depth,
            22,
            bit_depth,
            0,
            subformat,
        )
    else:
        fmt_body = struct.pack(
            "<HHIIHH",
            sub_tag,
            channels,
            sample_rate,
            byte_rate,
            block_align,
            bit_depth,
        )

    chunks = bytearray()
    if with_junk_chunk:
        chunks.extend(b"JUNK" + struct.pack("<I", 7) + b"1234567\x00")  # odd size + pad byte
    chunks.extend(b"fmt " + struct.pack("<I", len(fmt_body)) + fmt_body)
    chunks.extend(b"data" + struct.pack("<I", len(payload)) + payload)
    if len(payload) % 2 == 1:
        chunks.append(0)

    riff = b"RIFF" + struct.pack("<I", 4 + len(chunks)) + b"WAVE" + chunks
    path.write_bytes(bytes(riff))


def test_wav_utils_formats_and_verify_audio_files_qc(tmp_path, monkeypatch):
    import time
    from reaper_cli.tools._wav_utils import inspect_wav_file, scale_wav_file_in_place, sha256_file

    # 1. Verify _wav_utils handles 24-bit WAVE_FORMAT_EXTENSIBLE + JUNK chunk and 32-bit IEEE float
    wav_ext = tmp_path / "clean_hit.wav"
    n_frames = 24000  # 0.500s @ 48kHz
    # Smooth sine fade-out to zero at both boundaries
    sine_samples = [
        0.5 * math.sin(2.0 * math.pi * 220.0 * (i / 48000.0)) * (1.0 - i / (n_frames - 1))
        for i in range(n_frames)
    ]
    _write_test_wav(
        wav_ext,
        samples=sine_samples,
        sample_rate=48000,
        channels=2,
        bit_depth=24,
        extensible=True,
        with_junk_chunk=True,
    )
    info_ext = inspect_wav_file(wav_ext)
    assert info_ext["audio_format"] == "pcm"
    assert info_ext["bit_depth"] == 24
    assert info_ext["channels"] == 2
    assert info_ext["num_frames"] == 24000
    assert info_ext["loop_seam_max_delta"] < 1e-4

    # Test constant-gain scaling on 24-bit WAV (+6.0206 dB -> ~2.0x amplitude)
    scaled_copy = tmp_path / "scaled_24.wav"
    scaled_copy.write_bytes(wav_ext.read_bytes())
    scale_wav_file_in_place(scaled_copy, -6.0)
    assert inspect_wav_file(scaled_copy)["num_frames"] == 24000

    # Test 32-bit IEEE float WAV
    wav_flt = tmp_path / "unchanged_ref.wav"
    _write_test_wav(wav_flt, samples=[0.0, 0.25, -0.25, 0.0], sample_rate=48000, channels=1, bit_depth=32, ieee_float=True)
    ref_sha = sha256_file(wav_flt)

    # Test bad loop seam + wrong sample count + hot tail + True Peak overshoot + stale mtime
    wav_bad = tmp_path / "bad_loop.wav"
    _write_test_wav(wav_bad, samples=[0.8, 0.5, -0.4, -0.7], sample_rate=44100, channels=1, bit_depth=16)

    # Mock REAPER decoded metrics returned by verify_audio_files Lua pass
    decoded_mock = [
        {
            "path": str(wav_ext),
            "readable": True,
            "sample_rate": 48000,
            "channels": 2,
            "duration_sec": 0.5,
            "is_silent": False,
            "lufs_i": -16.2,
            "peak_db": -6.0,
            "true_peak_db": -5.8,
            "tail_peak_db": -55.0,
        },
        {
            "path": str(wav_flt),
            "readable": True,
            "sample_rate": 48000,
            "channels": 2,  # wav header says 1 ch -> triggers channels_mismatch if expected=2
            "duration_sec": 4 / 48000.0,
            "is_silent": False,
            "lufs_i": -15.5,
            "peak_db": -12.0,
            "true_peak_db": -11.9,
            "tail_peak_db": -70.0,
        },
        {
            "path": str(wav_bad),
            "readable": True,
            "sample_rate": 44100,
            "channels": 1,
            "duration_sec": 4 / 44100.0,
            "is_silent": True,
            "lufs_i": None,
            "peak_db": None,
            "true_peak_db": 0.4,
            "tail_peak_db": -12.0,
        },
    ]
    _capture_eval(monkeypatch, analysis, decoded_mock)

    # Clean verification pass on clean_hit.wav + unchanged hash check on unchanged_ref.wav
    res_ok = asyncio.run(
        registry.call_tool(
            "verify_audio_files",
            {
                "files": [
                    {
                        "path": str(wav_ext),
                        "expected_samples": 24000,
                        "expected_bit_depth": 24,
                        "expected_channels": 2,
                        "target_lufs": -16.0,
                    },
                    {
                        "path": str(wav_flt),
                        "expected_channels": 1,
                        "expected_bit_depth": 32,
                    },
                ],
                "expected_count": 2,
                "expected_sample_rate": 48000,
                "max_true_peak_db": -1.0,
                "unchanged_hashes": {"unchanged_ref.wav": ref_sha},
            },
        )
    )
    assert res_ok["passed"] is True, res_ok["issues"]
    assert res_ok["passed_count"] == 2

    # Failing verification pass catching missing file, stale mtime, sample rate, bit depth,
    # silence, true peak overshoot, tail truncation, loop seam jump, and hash mismatch
    future_mtime = time.time() + 3600
    res_bad = asyncio.run(
        registry.call_tool(
            "verify_audio_files",
            {
                "files": [
                    str(wav_bad),
                    str(tmp_path / "missing_export.ogg"),
                ],
                "expected_sample_rate": 48000,
                "expected_bit_depth": 24,
                "max_true_peak_db": -1.0,
                "min_mtime": future_mtime,
                "check_silence": True,
                "check_tail_truncation": True,
                "tail_max_db": -35.0,
                "check_loop_seam": True,
                "loop_max_step": 0.05,
                "unchanged_hashes": {"bad_loop.wav": "0" * 64},
            },
        )
    )
    assert res_bad["passed"] is False
    assert res_bad["failed_count"] == 2
    joined = "\n".join(res_bad["issues"])
    for expected_code in (
        "missing_file",
        "stale_mtime",
        "hash_mismatch",
        "sample_rate_mismatch",
        "bit_depth_mismatch",
        "unexpected_silence",
        "true_peak_exceeded",
        "tail_truncated",
        "loop_seam_jump",
    ):
        assert expected_code in joined, f"missing {expected_code} in:\n{joined}"


@pytest.mark.skipif(shutil.which("lua") is None, reason="standalone lua binary not installed")
def test_render_preview_variants_restore_and_loudness_match(tmp_path, monkeypatch):
    """Execute render_preview's Lua chunk under Lua 5.4 for variants
    ['full', 'solo', 'mute'], verifying temporary item mute isolation, full
    restoration of all RENDER_* settings and item mutes, and Python loudness
    matching with True Peak ceiling protection."""
    out_dir = tmp_path / "previews"
    out_dir.mkdir(parents=True)

    # Pre-seed real 24-bit WAV files that the mock REAPER 42230 command will emit,
    # then let render_preview's post-eval Python loudness matcher scale them!
    def run_preview_via_lua(**kwargs: Any) -> dict[str, Any]:
        async def lua_backed_eval(code: str, *, args: Any = None, **_kw: Any) -> Any:
            json_lua_dir = (ROOT / "reaper_cli" / "bridge_lua").as_posix()
            payload_file = tmp_path / "preview_payload.json"
            payload_file.write_text(json.dumps({"code": code, "args": args}), encoding="utf-8")

            # Seed sample WAV bytes inside Lua whenever Main_OnCommand(42230) runs
            sample_wav = tmp_path / "_template.wav"
            _write_test_wav(sample_wav, samples=[0.0, 0.2, -0.2, 0.0], sample_rate=48000, channels=1, bit_depth=24)

            harness = tmp_path / "preview_harness.lua"
            harness.write_text(
                f"""
                package.path = "{json_lua_dir}/?.lua;" .. package.path
                local json = require("json")
                local pf = assert(io.open({json.dumps(payload_file.as_posix())}, "rb"))
                local P = json.decode(pf:read("*a"))
                pf:close()

                local tpl_f = assert(io.open({json.dumps(sample_wav.as_posix())}, "rb"))
                local tpl_bytes = tpl_f:read("*a")
                tpl_f:close()

                local tracks = {{
                    {{
                        name = "SFX_Body",
                        mute = 0,
                        depth = 0,
                        items = {{
                            {{ guid = "{{G-BODY}}", cue = "magic_strike", layer = "body", pos = 1.0, len = 0.5, mute = 0, file = {json.dumps(sample_wav.as_posix())} }},
                        }},
                    }},
                    {{
                        name = "SFX_Elec",
                        mute = 0,
                        depth = 0,
                        items = {{
                            {{ guid = "{{G-ELEC}}", cue = "magic_strike", layer = "electricity", pos = 1.0, len = 0.6, mute = 0, file = {json.dumps(sample_wav.as_posix())} }},
                        }},
                    }},
                }}

                local pnum = {{
                    RENDER_SETTINGS = 8,
                    RENDER_BOUNDSFLAG = 3,
                    RENDER_STARTPOS = 0.0,
                    RENDER_ENDPOS = 0.0,
                    RENDER_SRATE = 44100,
                    RENDER_TAILFLAG = 1,
                    RENDER_ADDTOPROJ = 1,
                    RENDER_NORMALIZE = 9,
                    RENDER_DITHER = 3,
                }}
                local pstr = {{
                    RENDER_FILE = "D:/Delivery",
                    RENDER_PATTERN = "$region",
                    RENDER_FORMAT = "bXAz",
                    RENDER_FORMAT2 = "b2dn",
                }}
                local mute_history = {{}}

                local reaper = {{}}
                function reaper.CountTracks(_) return #tracks end
                function reaper.GetTrack(_, ti) return tracks[ti + 1] end
                function reaper.GetTrackName(tr) return true, tr.name end
                function reaper.GetMediaTrackInfo_Value(tr, k)
                    if k == "B_MUTE" then return tr.mute end
                    if k == "I_FOLDERDEPTH" then return tr.depth end
                    return 0
                end
                function reaper.CountTrackMediaItems(tr) return #tr.items end
                function reaper.GetTrackMediaItem(tr, ii) return tr.items[ii + 1] end
                function reaper.GetMediaItemInfo_Value(it, k)
                    if k == "D_POSITION" then return it.pos end
                    if k == "D_LENGTH" then return it.len end
                    if k == "B_MUTE" then return it.mute end
                    return 0
                end
                function reaper.SetMediaItemInfo_Value(it, k, v)
                    if k == "B_MUTE" then it.mute = v end
                end
                function reaper.GetSetMediaItemInfo_String(it, k, _, _)
                    if k == "GUID" then return true, it.guid end
                    if k == "P_EXT:reaper_cli.cue_id" then return true, it.cue end
                    if k == "P_EXT:reaper_cli.layer_id" then return true, it.layer end
                    return true, ""
                end
                function reaper.GetActiveTake(it) return it end
                function reaper.TakeIsMIDI(_) return false end
                function reaper.GetTakeName(it) return it.layer end
                function reaper.GetMediaItemTake_Source(it) return it end
                function reaper.GetMediaSourceFileName(src) return src.file end
                function reaper.GetMediaSourceSampleRate(_) return 48000 end
                function reaper.GetMediaSourceNumChannels(_) return 1 end
                function reaper.GetMediaSourceLength(_) return 0.75 end
                function reaper.file_exists(p)
                    local f = io.open(p, "rb")
                    if f then f:close(); return true end
                    return false
                end
                function reaper.PCM_Source_CreateFromFile(p)
                    if not reaper.file_exists(p) then return nil end
                    return {{ file = p }}
                end
                function reaper.PCM_Source_Destroy(_) end
                function reaper.CalculateNormalization(_, kind, _, _, _)
                    -- Return -20 dB LUFS-I (gain = 10.0) and -2.0 dBTP True Peak (gain = 10^(2/20))
                    if kind == 0 then return 10.0 end
                    if kind == 2 then return 10.0 ^ (2.5 / 20.0) end
                    if kind == 3 then return 10.0 ^ (2.0 / 20.0) end
                    return 1.0
                end
                function reaper.GetSetProjectInfo(_, k, v, is_set)
                    if is_set then pnum[k] = v end
                    return pnum[k] or 0
                end
                function reaper.GetSetProjectInfo_String(_, k, v, is_set)
                    if is_set then pstr[k] = v end
                    return true, pstr[k] or ""
                end
                function reaper.RecursiveCreateDirectory(_, _) end
                function reaper.PreventUIRefresh(_) end
                function reaper.UpdateArrange() end
                function reaper.Main_OnCommand(cmd, _)
                    if cmd == 42230 then
                        assert(pnum.RENDER_SETTINGS == 0)
                        assert(pnum.RENDER_ADDTOPROJ == 0)
                        assert(pnum.RENDER_NORMALIZE == 0)
                        assert(pnum.RENDER_DITHER == 0)
                        assert(pstr.RENDER_FORMAT2 == "")
                        mute_history[#mute_history + 1] = {{
                            pattern = pstr.RENDER_PATTERN,
                            body_mute = tracks[1].items[1].mute,
                            elec_mute = tracks[2].items[1].mute,
                        }}
                        local out_p = pstr.RENDER_FILE .. "/" .. pstr.RENDER_PATTERN .. ".wav"
                        local wf = assert(io.open(out_p, "wb"))
                        wf:write(tpl_bytes)
                        wf:close()
                    end
                end

                local env = setmetatable({{ reaper = reaper, args = P.args }}, {{ __index = _G }})
                local fn = assert(load(P.code, "=render_preview", "t", env))
                local res = fn()

                -- Assert every render setting & item mute state was restored
                assert(pnum.RENDER_SETTINGS == 8 and pnum.RENDER_BOUNDSFLAG == 3)
                assert(pnum.RENDER_ADDTOPROJ == 1 and pnum.RENDER_TAILFLAG == 1)
                assert(pnum.RENDER_NORMALIZE == 9 and pnum.RENDER_DITHER == 3)
                assert(pstr.RENDER_FORMAT == "bXAz" and pstr.RENDER_FORMAT2 == "b2dn")
                assert(tracks[1].items[1].mute == 0 and tracks[2].items[1].mute == 0)
                res._mute_history = mute_history
                print(json.encode(res))
                """,
                encoding="utf-8",
            )
            proc = subprocess.run(["lua", str(harness)], capture_output=True, text=True, check=True)
            return json.loads(proc.stdout.strip())

        monkeypatch.setattr(render, "eval_lua", lua_backed_eval)
        return asyncio.run(registry.call_tool("render_preview", kwargs))

    res = run_preview_via_lua(
        output_dir=out_dir.as_posix(),
        file_prefix="strike",
        cue_id="magic_strike",
        tail_sec=0.15,
        variants=["full", "solo", "mute"],
        focus_layer_id="electricity",
        match_lufs=-14.0,       # raw is -20.0 LUFS -> wants +6.0 dB
        max_true_peak_db=-0.5,   # raw TP is -2.0 dBTP -> clamps gain to +1.5 dB!
    )

    assert res["bounds_source"] == "cue_items"
    assert math.isclose(res["start_sec"], 1.0, rel_tol=1e-6)
    assert math.isclose(res["end_sec"], 1.75, rel_tol=1e-6)  # 1.60 + 0.15 tail

    hist = res["_mute_history"]
    assert hist == [
        {"pattern": "strike_full", "body_mute": 0, "elec_mute": 0},
        {"pattern": "strike_solo", "body_mute": 1, "elec_mute": 0},
        {"pattern": "strike_mute", "body_mute": 0, "elec_mute": 1},
    ]

    assert len(res["files"]) == 3
    for f_entry in res["files"]:
        assert f_entry["loudness_matched"] is True
        assert f_entry["gain_clamped_by_peak"] is True
        assert math.isclose(f_entry["applied_gain_db"], 1.5, abs_tol=1e-3)
        assert math.isclose(f_entry["true_peak_db"], -0.5, abs_tol=1e-3)
        assert Path(f_entry["file_path"]).is_file()


@pytest.mark.skipif(shutil.which("lua") is None, reason="standalone lua binary not installed")
def test_v060_review_regressions_lua_and_validation(tmp_path, monkeypatch):
    """Regression suite covering all v0.6.0 review findings:
    1) `update_audio_items` `muted: false` unmutes muted items.
    2) `update_audio_items` `rate` & `pitch_semitones` never compound on varispeed items
       (both P_EXT-tagged and untagged legacy items) and `rate: 1.0` resets cleanly.
    3) `update_audio_items` `idempotentHint` is False (`ANNOT_MUTATE_ADDITIVE`).
    4) Replacing `file_path` without `peak_src_sec` preserves `old_pos` + emits warning.
    5) `dry_run` with a new `new_track_name` sets `track_index: None, will_create_track: True`.
    6) `pos_sec + offset_sec < 0` aborts cleanly.
    7) `only_matching` `?` glob matches a single UTF-8 CJK character (`"技能_?"` -> `"技能_魔"`).
    8) `verify_audio_files` rejects unknown per-file spec keys, detects ambiguous basenames
       in `unchanged_hashes`, and defaults `max_true_peak_db` to `None`.
    """
    # Annotation check (#3)
    upd_tool = registry.get_tool("update_audio_items")
    assert upd_tool is not None
    assert upd_tool.annotations.idempotent_hint is False
    assert upd_tool.annotations.tag == "write"

    # UTF-8 '?' glob check (#7)
    mode_q, pat_q = batch._compile_region_matcher("05_技能_?")
    assert mode_q == "glob"

    # verify_audio_files validation checks (#8)
    with pytest.raises(ToolError, match="unknown field.*typo_field"):
        asyncio.run(
            registry.call_tool(
                "verify_audio_files",
                {"files": [{"path": "D:/a.wav", "typo_field": 123}]},
            )
        )

    f1 = tmp_path / "subA" / "dup.wav"
    f2 = tmp_path / "subB" / "dup.wav"
    f1.parent.mkdir()
    f2.parent.mkdir()
    _write_test_wav(f1, samples=[0.0, 0.99, -0.99, 0.0], sample_rate=48000, channels=1, bit_depth=16)
    _write_test_wav(f2, samples=[0.0, 0.50, -0.50, 0.0], sample_rate=48000, channels=1, bit_depth=16)

    with pytest.raises(ToolError, match="matches multiple checked files"):
        asyncio.run(
            registry.call_tool(
                "verify_audio_files",
                {
                    "files": [str(f1), str(f2)],
                    "unchanged_hashes": {"dup.wav": "a" * 64},
                },
            )
        )

    # Default max_true_peak_db is None -> +0.2 dBTP file passes hash-only verification!
    # Also verify N3: unrelated duplicate basenames (subA/dup.wav & subB/dup.wav) do NOT
    # raise ambiguous basename error when unchanged_hashes only targets unique.wav!
    from reaper_cli.tools._wav_utils import sha256_file
    f_unique = tmp_path / "unique.wav"
    _write_test_wav(f_unique, samples=[0.0, 0.25, -0.25, 0.0], sample_rate=48000, channels=1, bit_depth=16)
    unique_sha = sha256_file(f_unique)
    _capture_eval(
        monkeypatch,
        analysis,
        [
            {
                "path": str(p),
                "readable": True,
                "sample_rate": 48000,
                "channels": 1,
                "duration_sec": 4 / 48000.0,
                "is_silent": False,
                "lufs_i": -6.0,
                "peak_db": 0.0,
                "true_peak_db": 0.2,
                "tail_peak_db": None,
            }
            for p in (f1, f2, f_unique)
        ],
    )
    res_hash_only = asyncio.run(
        registry.call_tool(
            "verify_audio_files",
            {
                "files": [str(f1), str(f2), str(f_unique)],
                "unchanged_hashes": {"unique.wav": unique_sha},
            },
        )
    )
    assert res_hash_only["passed"] is True
    assert res_hash_only["passed_count"] == 3

    # Lua 5.4 runtime checks for #1, #2, #4, #5, #6, #7, and N2 (list_items vs update_audio_items untagged varispeed consistency)
    ed_calls = _capture_eval(monkeypatch, editing, {})
    pr_calls = _capture_eval(monkeypatch, project, [])

    def grab_ed(tool_name: str, kw: dict[str, Any]) -> dict[str, Any]:
        ed_calls.clear()
        asyncio.run(registry.call_tool(tool_name, kw))
        return {"code": ed_calls[0]["code"], "args": ed_calls[0]["args"]}

    pr_calls.clear()
    asyncio.run(registry.call_tool("list_items", {}))
    list_all_step = {"code": pr_calls[0]["code"], "args": pr_calls[0]["args"]}

    steps = {
        "ins": grab_ed(
            "insert_audio_items",
            {
                "cue_id": "c1",
                "sync_at_sec": 1.0,
                "items": [
                    {
                        "file_path": "F:/a.wav",
                        "track_name": "T",
                        "layer_id": "L",
                        "src_start_sec": 0.0,
                        "src_end_sec": 1.2,
                        "peak_src_sec": 0.6,  # -> pos_sec = 1.0 - 0.6/1.5 = 0.60s
                        "rate": 1.5,
                        "muted": True,
                    }
                ],
            },
        ),
        "unmute": grab_ed(
            "update_audio_items",
            {"updates": [{"cue_id": "c1", "layer_id": "L", "muted": False}]},
        ),
        "rate_1_5": grab_ed(
            "update_audio_items",
            {"updates": [{"cue_id": "c1", "layer_id": "L", "rate": 1.5}]},
        ),
        "pitch_12": grab_ed(
            "update_audio_items",
            {"updates": [{"cue_id": "c1", "layer_id": "L", "pitch_semitones": 12.0}]},
        ),
        "rate_reset": grab_ed(
            "update_audio_items",
            {"updates": [{"cue_id": "c1", "layer_id": "L", "rate": 1.0, "pitch_semitones": 0.0}]},
        ),
        "swap_no_peak": grab_ed(
            "update_audio_items",
            {"updates": [{"cue_id": "c1", "layer_id": "L", "file_path": "F:/b.wav"}]},
        ),
        "dry_new_track": grab_ed(
            "update_audio_items",
            {
                "dry_run": True,
                "updates": [{"cue_id": "c1", "layer_id": "L", "new_track_name": "Brand_New_Bus"}],
            },
        ),
        "neg_pos_err": grab_ed(
            "update_audio_items",
            {"updates": [{"cue_id": "c1", "layer_id": "L", "pos_sec": 0.2, "offset_sec": -0.5}]},
        ),
        "list_all": list_all_step,
    }

    json_lua_dir = (ROOT / "reaper_cli" / "bridge_lua").as_posix()
    bundle_p = tmp_path / "repro_steps.json"
    bundle_p.write_text(json.dumps({"steps": steps, "utf8_pat": pat_q}), encoding="utf-8")

    harness = tmp_path / "repro_fix_harness.lua"
    harness.write_text(
        f"""
        package.path = "{json_lua_dir}/?.lua;" .. package.path
        local json = require("json")
        local f = assert(io.open({json.dumps(bundle_p.as_posix())}, "rb"))
        local D = json.decode(f:read("*a"))
        f:close()
        local S = D.steps

        -- Verify UTF-8 '?' glob in Lua 5.4 (#7) via actual batch_export_regions sentinel expansion
        local u8_pat = (utf8 and utf8.charpattern) or "."
        local expanded_pat = D.utf8_pat:gsub("__REAPER_CLI_UTF8_Q__", function() return u8_pat end)
        assert(("05_技能_魔"):lower():find(expanded_pat) ~= nil, "UTF-8 single CJK char should match '?'")
        assert(("05_技能_a"):lower():find(expanded_pat) ~= nil, "ASCII single char should match '?'")
        assert(("05_技能_魔法"):lower():find(expanded_pat) == nil, "Two CJK chars must NOT match single '?'")
        assert(("05_技能_"):lower():find(expanded_pat) == nil, "Zero chars must NOT match '?'")

        local files = {{ ["F:/a.wav"] = 2.0, ["F:/b.wav"] = 1.5 }}
        local tracks = {{}}
        local guid_seq = 0
        local reaper = {{}}
        function reaper.GetCursorPosition() return 0.0 end
        function reaper.CountTracks(_) return #tracks end
        function reaper.GetTrack(_, idx) return tracks[idx + 1] end
        function reaper.GetTrackName(tr) return true, tr.name end
        function reaper.GetSetMediaTrackInfo_String(tr, k, v, is_set)
            if k == "P_NAME" then if is_set then tr.name = v end return true, tr.name end
            return true, tr.guid
        end
        function reaper.InsertTrackAtIndex(idx, _)
            guid_seq = guid_seq + 1
            table.insert(tracks, idx + 1, {{ name = "", guid = "{{TRK-" .. guid_seq .. "}}", items = {{}} }})
        end
        function reaper.file_exists(p) return files[p] ~= nil end
        function reaper.PCM_Source_CreateFromFile(p)
            if not files[p] then return nil end
            return {{ path = p, len = files[p] }}
        end
        function reaper.PCM_Source_Destroy(_) end
        function reaper.GetMediaSourceLength(src) return src.len, false end
        function reaper.GetMediaSourceFileName(src) return src.path end
        function reaper.PreventUIRefresh(_) end
        function reaper.UpdateArrange() end
        function reaper.Main_OnCommand(_, _) end
        function reaper.AddMediaItemToTrack(tr)
            guid_seq = guid_seq + 1
            local it = {{
                track = tr,
                guid = "{{ITM-" .. guid_seq .. "}}",
                info = {{ D_VOL = 1.0, B_MUTE = 0, D_FADEINLEN = 0, D_FADEOUTLEN = 0 }},
                ext = {{}},
                takes = {{}},
                selected = false,
            }}
            tr.items[#tr.items + 1] = it
            return it
        end
        function reaper.AddTakeToMediaItem(it)
            local tk = {{ info = {{ D_VOL = 1.0, D_PLAYRATE = 1.0, D_STARTOFFS = 0.0, D_PAN = 0.0, D_PITCH = 0.0, B_PPITCH = 0 }}, name = "" }}
            it.takes[#it.takes + 1] = tk
            return tk
        end
        function reaper.GetActiveTake(it) return it.takes[1] end
        function reaper.TakeIsMIDI(_) return false end
        function reaper.GetTakeName(tk) return tk.name end
        function reaper.GetMediaItemTake_Source(tk) return tk.src end
        function reaper.SetMediaItemTake_Source(tk, src) tk.src = src end
        function reaper.GetMediaItemInfo_Value(it, k) return it.info[k] or 0 end
        function reaper.SetMediaItemInfo_Value(it, k, v) it.info[k] = v end
        function reaper.GetMediaItemTakeInfo_Value(tk, k) return tk.info[k] or 0 end
        function reaper.SetMediaItemTakeInfo_Value(tk, k, v) tk.info[k] = v end
        function reaper.GetSetMediaItemTakeInfo_String(tk, k, v, is_set)
            if k == "P_NAME" and is_set then tk.name = v end
            return true, tk.name
        end
        function reaper.GetSetMediaItemInfo_String(it, k, v, is_set)
            if k == "GUID" then return true, it.guid end
            if is_set then if v == "" then it.ext[k] = nil else it.ext[k] = v end end
            return true, it.ext[k] or ""
        end
        function reaper.UpdateItemInProject(_) end
        function reaper.SelectAllMediaItems(_, _) end
        function reaper.SetMediaItemSelected(it, sel) it.selected = sel end
        function reaper.IsMediaItemSelected(it) return it.selected == true end
        function reaper.CountTrackMediaItems(tr) return #tr.items end
        function reaper.GetTrackMediaItem(tr, idx) return tr.items[idx + 1] end

        local function run(step)
            local env = setmetatable({{ reaper = reaper, args = step.args }}, {{ __index = _G }})
            return pcall(assert(load(step.code, "=step", "t", env)))
        end

        assert(run(S.ins))
        local it = tracks[1].items[1]
        assert(it.info.B_MUTE == 1)
        assert(math.abs(it.takes[1].info.D_PLAYRATE - 1.5) < 1e-9)
        assert(math.abs(it.info.D_POSITION - 0.60) < 1e-9)

        -- #1: muted=false MUST unmute
        assert(run(S.unmute))
        assert(it.info.B_MUTE == 0, "muted=false failed to unmute!")

        -- #2: rate=1.5 twice MUST stay 1.5 (zero compounding)
        assert(run(S.rate_1_5))
        assert(math.abs(it.takes[1].info.D_PLAYRATE - 1.5) < 1e-9)
        assert(run(S.rate_1_5))
        assert(math.abs(it.takes[1].info.D_PLAYRATE - 1.5) < 1e-9)

        -- Updating pitch_semitones=+12 preserves base_rate=1.5 -> playrate=3.0
        assert(run(S.pitch_12))
        assert(math.abs(it.takes[1].info.D_PLAYRATE - 3.0) < 1e-9)

        -- Resetting rate=1.0, pitch_semitones=0.0 resets playrate=1.0 (and peak stays aligned at 1.0 -> pos = 0.40s)
        assert(run(S.rate_reset))
        assert(math.abs(it.takes[1].info.D_PLAYRATE - 1.0) < 1e-9)
        assert(math.abs(it.info.D_POSITION - 0.40) < 1e-9)

        -- #4: Replacing file_path WITHOUT peak_src_sec preserves pos_sec=0.40s and emits warning
        local ok_sw, sw_res = run(S.swap_no_peak)
        assert(ok_sw, tostring(sw_res))
        assert(math.abs(it.info.D_POSITION - 0.40) < 1e-9, "pos_sec drifted on peakless file swap!")
        assert(sw_res.changes[1].after.position_mode == "kept_item_pos")
        assert(type(sw_res.changes[1].warning) == "string")

        -- #5: dry_run with new_track_name reports track_index=nil, will_create_track=true
        local ok_dr, dr_res = run(S.dry_new_track)
        assert(ok_dr)
        assert(dr_res.changes[1].after.track_index == nil)
        assert(dr_res.changes[1].after.will_create_track == true)

        -- #6: pos_sec + negative offset_sec < 0 aborts cleanly
        local ok_neg, err_neg = run(S.neg_pos_err)
        assert(not ok_neg and tostring(err_neg):find("must be >= 0", 1, true) ~= nil)

        -- N2: Manually stretched untagged varispeed item (no P_EXT) reports rate=1.5, pitch_semitones=0.0 in list_items
        it.ext = {{}}
        it.takes[1].info.D_PLAYRATE = 1.5
        it.takes[1].info.B_PPITCH = 0
        local ok_la, la_res = run(S.list_all)
        assert(ok_la and #la_res == 1)
        assert(math.abs(la_res[1].rate - 1.5) < 1e-9 and math.abs(la_res[1].pitch_semitones) < 1e-9)

        print(json.encode({{ all_regressions_fixed = true }}))
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(["lua", str(harness)], capture_output=True, text=True, check=True)
    assert json.loads(proc.stdout.strip()) == {"all_regressions_fixed": True}



