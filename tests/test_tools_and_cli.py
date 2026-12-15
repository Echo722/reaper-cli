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
    }
    assert expected_new.issubset(by_name.keys())
    assert len(tools) == 56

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
    asyncio.run(registry.call_tool("list_items", {"track_index": 0, "selected_only": True}))
    assert calls[0]["undo"] is False
    assert calls[0]["args"] == [0, True]
    assert "GetMediaSourceFileName" in calls[0]["code"]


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

