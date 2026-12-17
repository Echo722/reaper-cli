"""Time selection, transport, audio item insertion, item move/split/glue/fade, record input."""

from __future__ import annotations

import math
import re
from typing import Any

from reaper_cli.bridge_client import eval_lua
from reaper_cli.registry import ToolRegistry
from reaper_cli.tools._helpers import (
    ANNOT_DESTRUCTIVE,
    ANNOT_MUTATE_ADDITIVE,
    ANNOT_MUTATE_IDEMPOTENT,
    ToolValueError,
)


_PREVIEW_SENTINELS = ("__preview_", "do_not_insert")
_NEGATIVE_POS_POLICIES = frozenset({"shift_group", "clamp", "error"})
_AUDIO_ITEM_KEYS = frozenset({
    "file_path",
    "path",
    "track_index",
    "track_name",
    "pos_sec",
    "sync_at_sec",
    "offset_sec",
    "src_start_sec",
    "start_offs_sec",
    "src_end_sec",
    "peak_src_sec",
    "peak_rel_sec",
    "gain_db",
    "pan",
    "pitch_semitones",
    "rate",
    "preserve_pitch",
    "fade_in_sec",
    "fade_out_sec",
    "fade_in_shape",
    "fade_out_shape",
    "take_name",
    "name",
    "muted",
    "cue_id",
    "layer_id",
    "role",
})

_UPDATE_AUDIO_ITEM_KEYS = frozenset({
    # Selectors
    "item_guid",
    "cue_id",
    "layer_id",
    "track_index",
    "item_index",
    "allow_multiple",
    # Source & slice updates
    "file_path",
    "path",
    "src_start_sec",
    "start_offs_sec",
    "src_end_sec",
    "peak_src_sec",
    "peak_rel_sec",
    "clear_peak",
    # Timeline positioning
    "pos_sec",
    "sync_at_sec",
    "offset_sec",
    # Mix & playback
    "gain_db",
    "gain_delta_db",
    "pan",
    "muted",
    "pitch_semitones",
    "rate",
    "preserve_pitch",
    "fade_in_sec",
    "fade_out_sec",
    "fade_in_shape",
    "fade_out_shape",
    "take_name",
    "name",
    # Track move & metadata tag updates
    "new_track_index",
    "new_track_name",
    "set_cue_id",
    "set_layer_id",
    "set_role",
})


def _item_float(idx: int, field: str, val: Any) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ToolValueError(f"items[{idx}].{field} must be a number, got {type(val).__name__}")
    f = float(val)
    if not math.isfinite(f):
        raise ToolValueError(f"items[{idx}].{field} must be finite, got {val!r}")
    return f


def _item_int(idx: int, field: str, val: Any) -> int:
    if isinstance(val, bool):
        raise ToolValueError(f"items[{idx}].{field} must be an integer, got bool")
    if isinstance(val, int):
        return val
    if isinstance(val, float) and val.is_integer():
        return int(val)
    raise ToolValueError(f"items[{idx}].{field} must be an integer, got {type(val).__name__}")


def _item_bool(idx: int, field: str, val: Any) -> bool:
    if not isinstance(val, bool):
        raise ToolValueError(f"items[{idx}].{field} must be a boolean, got {type(val).__name__}")
    return val


def _item_opt_tag(idx: int, field: str, val: Any, *, prefix: str = "items", allow_empty: bool = False) -> str | None:
    if val is None:
        return None
    if not isinstance(val, str):
        raise ToolValueError(f"{prefix}[{idx}].{field} must be a string, got {type(val).__name__}")
    s = val.strip()
    if not s and not allow_empty:
        raise ToolValueError(f"{prefix}[{idx}].{field} must be a non-empty string")
    return s


def _prepare_audio_item(
    idx: int,
    raw: Any,
    *,
    allow_preview: bool,
    default_cue_id: str | None = None,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ToolValueError(f"items[{idx}] must be an object, got {type(raw).__name__}")

    unknown = set(raw) - _AUDIO_ITEM_KEYS
    if unknown:
        raise ToolValueError(
            f"items[{idx}] has unknown field(s): {', '.join(sorted(unknown))}"
        )

    has_fp = "file_path" in raw and raw["file_path"] is not None
    has_p = "path" in raw and raw["path"] is not None
    if has_fp and has_p:
        raise ToolValueError(f"items[{idx}]: provide either 'file_path' or 'path', not both")
    file_path = raw.get("file_path") if has_fp else raw.get("path")
    if not isinstance(file_path, str) or not file_path.strip():
        raise ToolValueError(f"items[{idx}].file_path must be a non-empty string")

    if not allow_preview:
        lowered = file_path.lower()
        for sentinel in _PREVIEW_SENTINELS:
            if sentinel in lowered:
                raise ToolValueError(
                    f"items[{idx}]: refused preview/temporary audio file {file_path!r} "
                    f"(matched {sentinel!r}); pass the full-quality source file or set "
                    "allow_preview=true"
                )

    has_ti = raw.get("track_index") is not None
    has_tn = raw.get("track_name") is not None
    if has_ti == has_tn:
        raise ToolValueError(
            f"items[{idx}]: provide exactly one of 'track_index' or 'track_name'"
        )
    track_index: int | None = None
    track_name: str | None = None
    if has_ti:
        track_index = _item_int(idx, "track_index", raw["track_index"])
        if track_index < 0:
            raise ToolValueError(f"items[{idx}].track_index must be >= 0 (got {track_index})")
    else:
        raw_tn = raw["track_name"]
        if not isinstance(raw_tn, str) or not raw_tn.strip():
            raise ToolValueError(f"items[{idx}].track_name must be a non-empty string")
        track_name = raw_tn

    if raw.get("src_start_sec") is not None and raw.get("start_offs_sec") is not None:
        raise ToolValueError(
            f"items[{idx}]: provide at most one of 'src_start_sec' or 'start_offs_sec'"
        )
    raw_src_start = (
        raw["src_start_sec"]
        if raw.get("src_start_sec") is not None
        else raw.get("start_offs_sec")
    )
    src_start_sec = 0.0 if raw_src_start is None else _item_float(idx, "src_start_sec", raw_src_start)
    if src_start_sec < 0.0:
        raise ToolValueError(f"items[{idx}].src_start_sec must be >= 0 (got {src_start_sec})")

    src_end_sec: float | None = None
    if raw.get("src_end_sec") is not None:
        src_end_sec = _item_float(idx, "src_end_sec", raw["src_end_sec"])
        if src_end_sec <= src_start_sec:
            raise ToolValueError(
                f"items[{idx}].src_end_sec ({src_end_sec}) must be > src_start_sec ({src_start_sec})"
            )

    peak_src_sec: float | None = None
    if raw.get("peak_src_sec") is not None:
        peak_src_sec = _item_float(idx, "peak_src_sec", raw["peak_src_sec"])
    peak_rel_sec: float | None = None
    if raw.get("peak_rel_sec") is not None:
        peak_rel_sec = _item_float(idx, "peak_rel_sec", raw["peak_rel_sec"])

    if peak_src_sec is not None and peak_rel_sec is not None:
        raise ToolValueError(
            f"items[{idx}]: provide at most one of 'peak_src_sec' or 'peak_rel_sec', not both"
        )
    if peak_src_sec is not None:
        if peak_src_sec < src_start_sec - 1e-6:
            raise ToolValueError(
                f"items[{idx}].peak_src_sec ({peak_src_sec}) must be >= src_start_sec ({src_start_sec})"
            )
        if src_end_sec is not None and peak_src_sec > src_end_sec + 1e-4:
            raise ToolValueError(
                f"items[{idx}].peak_src_sec ({peak_src_sec}) must be <= src_end_sec ({src_end_sec})"
            )
    if peak_rel_sec is not None:
        if peak_rel_sec < 0.0:
            raise ToolValueError(f"items[{idx}].peak_rel_sec must be >= 0 (got {peak_rel_sec})")
        if src_end_sec is not None and peak_rel_sec > (src_end_sec - src_start_sec) + 1e-4:
            raise ToolValueError(
                f"items[{idx}].peak_rel_sec ({peak_rel_sec}) exceeds slice duration "
                f"({src_end_sec - src_start_sec:.6g}s); pass 'peak_src_sec' for absolute source timestamps"
            )

    pos_sec: float | None = None
    if raw.get("pos_sec") is not None:
        pos_sec = _item_float(idx, "pos_sec", raw["pos_sec"])
        if pos_sec < 0.0:
            raise ToolValueError(f"items[{idx}].pos_sec must be >= 0 (got {pos_sec})")

    item_sync_sec: float | None = None
    if raw.get("sync_at_sec") is not None:
        item_sync_sec = _item_float(idx, "sync_at_sec", raw["sync_at_sec"])

    if pos_sec is not None and (
        peak_src_sec is not None or peak_rel_sec is not None or item_sync_sec is not None
    ):
        raise ToolValueError(
            f"items[{idx}]: 'pos_sec' cannot be combined with 'peak_src_sec', 'peak_rel_sec', or 'sync_at_sec'"
        )

    offset_sec = 0.0 if raw.get("offset_sec") is None else _item_float(idx, "offset_sec", raw["offset_sec"])
    gain_db = 0.0 if raw.get("gain_db") is None else _item_float(idx, "gain_db", raw["gain_db"])
    pan_raw = 0.0 if raw.get("pan") is None else _item_float(idx, "pan", raw["pan"])
    pan = max(-1.0, min(1.0, pan_raw))

    pitch_semitones = (
        0.0 if raw.get("pitch_semitones") is None else _item_float(idx, "pitch_semitones", raw["pitch_semitones"])
    )
    rate = 1.0 if raw.get("rate") is None else _item_float(idx, "rate", raw["rate"])
    if rate <= 0.0:
        raise ToolValueError(f"items[{idx}].rate must be > 0 (got {rate})")

    preserve_pitch = (
        False if raw.get("preserve_pitch") is None else _item_bool(idx, "preserve_pitch", raw["preserve_pitch"])
    )

    fade_in_sec = 0.0 if raw.get("fade_in_sec") is None else _item_float(idx, "fade_in_sec", raw["fade_in_sec"])
    fade_out_sec = 0.0 if raw.get("fade_out_sec") is None else _item_float(idx, "fade_out_sec", raw["fade_out_sec"])
    if fade_in_sec < 0.0:
        raise ToolValueError(f"items[{idx}].fade_in_sec must be >= 0 (got {fade_in_sec})")
    if fade_out_sec < 0.0:
        raise ToolValueError(f"items[{idx}].fade_out_sec must be >= 0 (got {fade_out_sec})")

    fade_in_shape: int | None = None
    if raw.get("fade_in_shape") is not None:
        fade_in_shape = _item_int(idx, "fade_in_shape", raw["fade_in_shape"])
        if not (0 <= fade_in_shape <= 6):
            raise ToolValueError(f"items[{idx}].fade_in_shape must be in 0..6 (got {fade_in_shape})")

    fade_out_shape: int | None = None
    if raw.get("fade_out_shape") is not None:
        fade_out_shape = _item_int(idx, "fade_out_shape", raw["fade_out_shape"])
        if not (0 <= fade_out_shape <= 6):
            raise ToolValueError(f"items[{idx}].fade_out_shape must be in 0..6 (got {fade_out_shape})")

    if raw.get("take_name") is not None and raw.get("name") is not None:
        raise ToolValueError(f"items[{idx}]: provide at most one of 'take_name' or 'name'")
    raw_take_name = raw["take_name"] if raw.get("take_name") is not None else raw.get("name")
    if raw_take_name is not None and not isinstance(raw_take_name, str):
        raise ToolValueError(f"items[{idx}].take_name must be a string")
    default_basename = re.split(r"[/\\]", file_path.rstrip("/\\"))[-1] or "Audio"
    take_name = raw_take_name if (raw_take_name and raw_take_name != "") else default_basename

    muted = False if raw.get("muted") is None else _item_bool(idx, "muted", raw["muted"])

    spec: dict[str, Any] = {
        "file_path": file_path,
        "src_start_sec": src_start_sec,
        "offset_sec": offset_sec,
        "gain_db": gain_db,
        "pan": pan,
        "pitch_semitones": pitch_semitones,
        "rate": rate,
        "preserve_pitch": preserve_pitch,
        "fade_in_sec": fade_in_sec,
        "fade_out_sec": fade_out_sec,
        "take_name": take_name,
        "muted": muted,
    }
    if track_index is not None:
        spec["track_index"] = track_index
    if track_name is not None:
        spec["track_name"] = track_name
    if src_end_sec is not None:
        spec["src_end_sec"] = src_end_sec
    if peak_src_sec is not None:
        spec["peak_src_sec"] = peak_src_sec
    if peak_rel_sec is not None:
        spec["peak_rel_sec"] = peak_rel_sec
    if pos_sec is not None:
        spec["pos_sec"] = pos_sec
    if item_sync_sec is not None:
        spec["sync_at_sec"] = item_sync_sec
    if fade_in_shape is not None:
        spec["fade_in_shape"] = fade_in_shape
    if fade_out_shape is not None:
        spec["fade_out_shape"] = fade_out_shape

    item_cue = _item_opt_tag(idx, "cue_id", raw.get("cue_id"))
    eff_cue = item_cue if item_cue is not None else default_cue_id
    item_layer = _item_opt_tag(idx, "layer_id", raw.get("layer_id"))
    item_role = _item_opt_tag(idx, "role", raw.get("role"))
    if eff_cue is not None:
        spec["cue_id"] = eff_cue
    if item_layer is not None:
        spec["layer_id"] = item_layer
    if item_role is not None:
        spec["role"] = item_role
    return spec


def _prepare_update_item(idx: int, raw: Any, *, allow_preview: bool) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ToolValueError(f"updates[{idx}] must be an object, got {type(raw).__name__}")

    unknown = set(raw) - _UPDATE_AUDIO_ITEM_KEYS
    if unknown:
        raise ToolValueError(
            f"updates[{idx}] has unknown field(s): {', '.join(sorted(unknown))}"
        )

    # 1. Selectors
    sel_guid = _item_opt_tag(idx, "item_guid", raw.get("item_guid"), prefix="updates")
    sel_cue = _item_opt_tag(idx, "cue_id", raw.get("cue_id"), prefix="updates")
    sel_layer = _item_opt_tag(idx, "layer_id", raw.get("layer_id"), prefix="updates")

    has_ti = raw.get("track_index") is not None
    has_ii = raw.get("item_index") is not None
    if has_ti != has_ii:
        raise ToolValueError(
            f"updates[{idx}]: 'track_index' and 'item_index' must be provided together when selecting by index"
        )
    sel_ti: int | None = None
    sel_ii: int | None = None
    if has_ti:
        sel_ti = _item_int(idx, "track_index", raw["track_index"])
        sel_ii = _item_int(idx, "item_index", raw["item_index"])
        if sel_ti < 0 or sel_ii < 0:
            raise ToolValueError(f"updates[{idx}]: track_index and item_index must be >= 0")

    if sel_guid is None and sel_cue is None and sel_layer is None and sel_ti is None:
        raise ToolValueError(
            f"updates[{idx}]: provide at least one selector ('item_guid', 'cue_id'/'layer_id', or 'track_index'+'item_index')"
        )

    allow_multiple = (
        False
        if raw.get("allow_multiple") is None
        else _item_bool(idx, "allow_multiple", raw["allow_multiple"])
    )

    # 2. Optional source replacement & slicing
    has_fp = "file_path" in raw and raw["file_path"] is not None
    has_p = "path" in raw and raw["path"] is not None
    if has_fp and has_p:
        raise ToolValueError(f"updates[{idx}]: provide either 'file_path' or 'path', not both")
    file_path: str | None = None
    if has_fp or has_p:
        fp_val = raw.get("file_path") if has_fp else raw.get("path")
        if not isinstance(fp_val, str) or not fp_val.strip():
            raise ToolValueError(f"updates[{idx}].file_path must be a non-empty string")
        file_path = fp_val
        if not allow_preview:
            lowered = file_path.lower()
            for sentinel in _PREVIEW_SENTINELS:
                if sentinel in lowered:
                    raise ToolValueError(
                        f"updates[{idx}]: refused preview/temporary audio file {file_path!r} "
                        f"(matched {sentinel!r}); pass the full-quality source file or set "
                        "allow_preview=true"
                    )

    if raw.get("src_start_sec") is not None and raw.get("start_offs_sec") is not None:
        raise ToolValueError(
            f"updates[{idx}]: provide at most one of 'src_start_sec' or 'start_offs_sec'"
        )
    raw_src_start = (
        raw["src_start_sec"]
        if raw.get("src_start_sec") is not None
        else raw.get("start_offs_sec")
    )
    src_start_sec: float | None = None
    if raw_src_start is not None:
        src_start_sec = _item_float(idx, "src_start_sec", raw_src_start)
        if src_start_sec < 0.0:
            raise ToolValueError(f"updates[{idx}].src_start_sec must be >= 0 (got {src_start_sec})")

    src_end_sec: float | None = None
    if raw.get("src_end_sec") is not None:
        src_end_sec = _item_float(idx, "src_end_sec", raw["src_end_sec"])
        if src_start_sec is not None and src_end_sec <= src_start_sec:
            raise ToolValueError(
                f"updates[{idx}].src_end_sec ({src_end_sec}) must be > src_start_sec ({src_start_sec})"
            )

    peak_src_sec: float | None = None
    if raw.get("peak_src_sec") is not None:
        peak_src_sec = _item_float(idx, "peak_src_sec", raw["peak_src_sec"])
    peak_rel_sec: float | None = None
    if raw.get("peak_rel_sec") is not None:
        peak_rel_sec = _item_float(idx, "peak_rel_sec", raw["peak_rel_sec"])
        if peak_rel_sec < 0.0:
            raise ToolValueError(f"updates[{idx}].peak_rel_sec must be >= 0 (got {peak_rel_sec})")

    if peak_src_sec is not None and peak_rel_sec is not None:
        raise ToolValueError(
            f"updates[{idx}]: provide at most one of 'peak_src_sec' or 'peak_rel_sec', not both"
        )
    clear_peak = (
        False if raw.get("clear_peak") is None else _item_bool(idx, "clear_peak", raw["clear_peak"])
    )
    if clear_peak and (peak_src_sec is not None or peak_rel_sec is not None):
        raise ToolValueError(f"updates[{idx}]: 'clear_peak' cannot be combined with peak_src_sec/peak_rel_sec")

    pos_sec: float | None = None
    if raw.get("pos_sec") is not None:
        pos_sec = _item_float(idx, "pos_sec", raw["pos_sec"])
        if pos_sec < 0.0:
            raise ToolValueError(f"updates[{idx}].pos_sec must be >= 0 (got {pos_sec})")

    sync_at_sec: float | None = None
    if raw.get("sync_at_sec") is not None:
        sync_at_sec = _item_float(idx, "sync_at_sec", raw["sync_at_sec"])

    if pos_sec is not None and (
        peak_src_sec is not None or peak_rel_sec is not None or sync_at_sec is not None
    ):
        raise ToolValueError(
            f"updates[{idx}]: 'pos_sec' cannot be combined with 'peak_src_sec', 'peak_rel_sec', or 'sync_at_sec'"
        )

    offset_sec: float | None = None
    if raw.get("offset_sec") is not None:
        offset_sec = _item_float(idx, "offset_sec", raw["offset_sec"])

    gain_db: float | None = None
    if raw.get("gain_db") is not None:
        gain_db = _item_float(idx, "gain_db", raw["gain_db"])
    gain_delta_db: float | None = None
    if raw.get("gain_delta_db") is not None:
        gain_delta_db = _item_float(idx, "gain_delta_db", raw["gain_delta_db"])
    if gain_db is not None and gain_delta_db is not None:
        raise ToolValueError(f"updates[{idx}]: provide at most one of 'gain_db' or 'gain_delta_db'")

    pan: float | None = None
    if raw.get("pan") is not None:
        pan = max(-1.0, min(1.0, _item_float(idx, "pan", raw["pan"])))

    muted: bool | None = None
    if raw.get("muted") is not None:
        muted = _item_bool(idx, "muted", raw["muted"])

    pitch_semitones: float | None = None
    if raw.get("pitch_semitones") is not None:
        pitch_semitones = _item_float(idx, "pitch_semitones", raw["pitch_semitones"])

    rate: float | None = None
    if raw.get("rate") is not None:
        rate = _item_float(idx, "rate", raw["rate"])
        if rate <= 0.0:
            raise ToolValueError(f"updates[{idx}].rate must be > 0 (got {rate})")

    preserve_pitch: bool | None = None
    if raw.get("preserve_pitch") is not None:
        preserve_pitch = _item_bool(idx, "preserve_pitch", raw["preserve_pitch"])

    fade_in_sec: float | None = None
    if raw.get("fade_in_sec") is not None:
        fade_in_sec = _item_float(idx, "fade_in_sec", raw["fade_in_sec"])
        if fade_in_sec < 0.0:
            raise ToolValueError(f"updates[{idx}].fade_in_sec must be >= 0")

    fade_out_sec: float | None = None
    if raw.get("fade_out_sec") is not None:
        fade_out_sec = _item_float(idx, "fade_out_sec", raw["fade_out_sec"])
        if fade_out_sec < 0.0:
            raise ToolValueError(f"updates[{idx}].fade_out_sec must be >= 0")

    fade_in_shape: int | None = None
    if raw.get("fade_in_shape") is not None:
        fade_in_shape = _item_int(idx, "fade_in_shape", raw["fade_in_shape"])
        if not (0 <= fade_in_shape <= 6):
            raise ToolValueError(f"updates[{idx}].fade_in_shape must be in 0..6")

    fade_out_shape: int | None = None
    if raw.get("fade_out_shape") is not None:
        fade_out_shape = _item_int(idx, "fade_out_shape", raw["fade_out_shape"])
        if not (0 <= fade_out_shape <= 6):
            raise ToolValueError(f"updates[{idx}].fade_out_shape must be in 0..6")

    if raw.get("take_name") is not None and raw.get("name") is not None:
        raise ToolValueError(f"updates[{idx}]: provide at most one of 'take_name' or 'name'")
    raw_take_name = raw["take_name"] if raw.get("take_name") is not None else raw.get("name")
    take_name: str | None = None
    if raw_take_name is not None:
        if not isinstance(raw_take_name, str):
            raise ToolValueError(f"updates[{idx}].take_name must be a string")
        take_name = raw_take_name

    has_nti = raw.get("new_track_index") is not None
    has_ntn = raw.get("new_track_name") is not None
    if has_nti and has_ntn:
        raise ToolValueError(f"updates[{idx}]: provide at most one of 'new_track_index' or 'new_track_name'")
    new_track_index: int | None = None
    new_track_name: str | None = None
    if has_nti:
        new_track_index = _item_int(idx, "new_track_index", raw["new_track_index"])
        if new_track_index < 0:
            raise ToolValueError(f"updates[{idx}].new_track_index must be >= 0")
    elif has_ntn:
        new_track_name = _item_opt_tag(idx, "new_track_name", raw["new_track_name"], prefix="updates")

    set_cue_id = _item_opt_tag(idx, "set_cue_id", raw.get("set_cue_id"), prefix="updates", allow_empty=True)
    set_layer_id = _item_opt_tag(idx, "set_layer_id", raw.get("set_layer_id"), prefix="updates", allow_empty=True)
    set_role = _item_opt_tag(idx, "set_role", raw.get("set_role"), prefix="updates", allow_empty=True)

    spec: dict[str, Any] = {"allow_multiple": allow_multiple}
    for k, v in (
        ("item_guid", sel_guid),
        ("cue_id", sel_cue),
        ("layer_id", sel_layer),
        ("track_index", sel_ti),
        ("item_index", sel_ii),
        ("file_path", file_path),
        ("src_start_sec", src_start_sec),
        ("src_end_sec", src_end_sec),
        ("peak_src_sec", peak_src_sec),
        ("peak_rel_sec", peak_rel_sec),
        ("pos_sec", pos_sec),
        ("sync_at_sec", sync_at_sec),
        ("offset_sec", offset_sec),
        ("gain_db", gain_db),
        ("gain_delta_db", gain_delta_db),
        ("pan", pan),
        ("muted", muted),
        ("pitch_semitones", pitch_semitones),
        ("rate", rate),
        ("preserve_pitch", preserve_pitch),
        ("fade_in_sec", fade_in_sec),
        ("fade_out_sec", fade_out_sec),
        ("fade_in_shape", fade_in_shape),
        ("fade_out_shape", fade_out_shape),
        ("take_name", take_name),
        ("new_track_index", new_track_index),
        ("new_track_name", new_track_name),
        ("set_cue_id", set_cue_id),
        ("set_layer_id", set_layer_id),
        ("set_role", set_role),
    ):
        if v is not None:
            spec[k] = v
    if clear_peak:
        spec["clear_peak"] = True
    if file_path is not None and take_name is None:
        spec["auto_take_name"] = re.split(r"[/\\]", file_path.rstrip("/\\"))[-1] or "Audio"
    return spec


def register(registry: ToolRegistry) -> None:

    # --- transport -----------------------------------------------------------

    @registry.tool(
        description="Start playback from the edit cursor.",
        annotations=ANNOT_MUTATE_IDEMPOTENT,
    )
    async def play() -> dict[str, Any]:
        return await eval_lua(
            "reaper.OnPlayButton(); return { ok = true }",
            label="play", undo=False,
        )

    @registry.tool(
        description="Stop playback or recording.",
        annotations=ANNOT_MUTATE_IDEMPOTENT,
    )
    async def stop() -> dict[str, Any]:
        return await eval_lua(
            "reaper.OnStopButton(); return { ok = true }",
            label="stop", undo=False,
        )

    @registry.tool(
        description="Start recording on all armed tracks.",
        annotations=ANNOT_MUTATE_ADDITIVE,
    )
    async def record() -> dict[str, Any]:
        return await eval_lua(
            "reaper.CSurf_OnRecord(); return { ok = true }",
            label="record", undo=False,
        )

    @registry.tool(
        description="Move the edit cursor to `time_sec`.",
        annotations=ANNOT_MUTATE_IDEMPOTENT,
    )
    async def set_cursor(time_sec: float) -> dict[str, Any]:
        code = r"""
            reaper.SetEditCurPos(args[1], true, false)
            return { cursor = args[1] }
        """
        return await eval_lua(code, args=[time_sec], label="set_cursor", undo=False)

    # --- time selection ------------------------------------------------------

    @registry.tool(
        description="Set the time selection (loop range) in seconds.",
        annotations=ANNOT_MUTATE_IDEMPOTENT,
    )
    async def set_time_selection(start_sec: float, end_sec: float) -> dict[str, Any]:
        code = r"""
            reaper.GetSet_LoopTimeRange(true, false, args[1], args[2], false)
            return { start = args[1], ["end"] = args[2] }
        """
        return await eval_lua(code, args=[start_sec, end_sec], label="set_time_selection")

    @registry.tool(
        description="Clear the time selection.",
        annotations=ANNOT_MUTATE_IDEMPOTENT,
    )
    async def clear_time_selection() -> dict[str, Any]:
        code = "reaper.GetSet_LoopTimeRange(true, false, 0, 0, false); return { cleared = true }"
        return await eval_lua(code, label="clear_time_selection")

    # --- items ---------------------------------------------------------------

    @registry.tool(
        description=(
            "Split every item that crosses `time_sec` at that time. If "
            "`selected_only` is true, only split currently-selected items. "
            "Returns count of items created."
        ),
        annotations=ANNOT_MUTATE_ADDITIVE,
    )
    async def split_items_at_time(time_sec: float, selected_only: bool = False) -> dict[str, Any]:
        code = r"""
            local t = args[1]
            local sel_only = args[2]
            local created = 0
            local n_tracks = reaper.CountTracks(0)
            for ti = 0, n_tracks - 1 do
                local tr = reaper.GetTrack(0, ti)
                local n_items = reaper.CountTrackMediaItems(tr)
                for ii = n_items - 1, 0, -1 do  -- reverse so SplitMediaItem indices remain valid
                    local item = reaper.GetTrackMediaItem(tr, ii)
                    if (not sel_only) or reaper.IsMediaItemSelected(item) then
                        local pos = reaper.GetMediaItemInfo_Value(item, "D_POSITION")
                        local len = reaper.GetMediaItemInfo_Value(item, "D_LENGTH")
                        if pos < t and (pos + len) > t then
                            reaper.SplitMediaItem(item, t)
                            created = created + 1
                        end
                    end
                end
            end
            return { split_count = created, at = t }
        """
        return await eval_lua(code, args=[time_sec, selected_only], label="split_at_cursor")

    @registry.tool(
        description="Shift the position of all currently selected items by `delta_sec` seconds.",
        annotations=ANNOT_MUTATE_ADDITIVE,
    )
    async def move_selected_items(delta_sec: float) -> dict[str, Any]:
        code = r"""
            local d = args[1]
            local n = reaper.CountSelectedMediaItems(0)
            for i = 0, n - 1 do
                local item = reaper.GetSelectedMediaItem(0, i)
                local pos = reaper.GetMediaItemInfo_Value(item, "D_POSITION")
                reaper.SetMediaItemInfo_Value(item, "D_POSITION", pos + d)
            end
            return { moved = n, delta = d }
        """
        return await eval_lua(code, args=[delta_sec], label=f"move_selected {delta_sec}s")

    @registry.tool(
        description=(
            "Set fade-in and fade-out (seconds) on every selected media item. "
            "Pass -1 for either to leave it unchanged."
        ),
        annotations=ANNOT_MUTATE_IDEMPOTENT,
    )
    async def set_selected_item_fades(fade_in_sec: float = -1, fade_out_sec: float = -1) -> dict[str, Any]:
        code = r"""
            local fi, fo = args[1], args[2]
            local n = reaper.CountSelectedMediaItems(0)
            for i = 0, n - 1 do
                local item = reaper.GetSelectedMediaItem(0, i)
                if fi >= 0 then
                    reaper.SetMediaItemInfo_Value(item, "D_FADEINLEN", fi)
                end
                if fo >= 0 then
                    reaper.SetMediaItemInfo_Value(item, "D_FADEOUTLEN", fo)
                end
            end
            return { affected = n }
        """
        return await eval_lua(code, args=[fade_in_sec, fade_out_sec], label="set_fades")

    @registry.tool(
        description=(
            "Glue (consolidate) currently selected items. Each contiguous group "
            "on a track becomes one item. Useful after a lot of editing."
        ),
        annotations=ANNOT_MUTATE_ADDITIVE,
    )
    async def glue_selected_items() -> dict[str, Any]:
        # 41588 = Item: Glue items
        code = r"""
            reaper.Main_OnCommand(41588, 0)
            return { ok = true, selected_count = reaper.CountSelectedMediaItems(0) }
        """
        return await eval_lua(code, label="glue_items")

    @registry.tool(
        description=(
            "Set the record input for a track (`I_RECINPUT` bitmask): "
            "-1 = no input (none), 0..N-1 = mono audio input, "
            "1024+ch = stereo audio pair starting at ch, "
            "6112 (4096 | (63 << 5)) = MIDI all devices / all channels, "
            "4096 | (dev << 5) | ch = specific MIDI device and channel (0 = all channels)."
        ),
        annotations=ANNOT_MUTATE_IDEMPOTENT,
    )
    async def set_record_input(track_index: int, input: int) -> dict[str, Any]:
        code = r"""
            local tr = reaper.GetTrack(0, args[1])
            if not tr then error("no track at " .. args[1]) end
            reaper.SetMediaTrackInfo_Value(tr, "I_RECINPUT", args[2])
            return { track = args[1], input = args[2] }
        """
        return await eval_lua(code, args=[track_index, input], label="set_record_input")

    @registry.tool(
        description=(
            "Select items on a track by index range. Pass start=-1, end=-1 to "
            "select all items on the track. `replace` = clear other selections first."
        ),
        annotations=ANNOT_MUTATE_IDEMPOTENT,
    )
    async def select_items_on_track(
        track_index: int,
        start_item: int = -1,
        end_item: int = -1,
        replace: bool = True,
    ) -> dict[str, Any]:
        code = r"""
            local ti, s, e, rep = args[1], args[2], args[3], args[4]
            local tr = reaper.GetTrack(0, ti)
            if not tr then error("no track at " .. ti) end
            if rep then
                reaper.SelectAllMediaItems(0, false)
            end
            local n = reaper.CountTrackMediaItems(tr)
            if s < 0 then s = 0 end
            if e < 0 or e >= n then e = n - 1 end
            for i = s, e do
                reaper.SetMediaItemSelected(reaper.GetTrackMediaItem(tr, i), true)
            end
            return { selected_range = { s, e }, total_on_track = n }
        """
        return await eval_lua(
            code,
            args=[track_index, start_item, end_item, replace],
            label="select_items",
        )

    @registry.tool(
        description=(
            "Batch-insert one or more audio items onto tracks in a single undo block, "
            "with optional multi-layer transient peak alignment, source sub-clip slicing, "
            "varispeed/preserve-pitch transposition, gain (dB), pan, clamped fades, and "
            "persistent cue/layer metadata tags (`cue_id`, `layer_id`, `role`) saved in `.rpp`. "
            "Each entry in `items`: "
            "{file_path: str, track_index?: int | track_name?: str (exactly one), "
            "cue_id?: str (defaults to top-level `cue_id`), layer_id?: str, role?: str, "
            "src_start_sec?: float (default 0.0; alias start_offs_sec), "
            "src_end_sec?: float (source end timestamp; defaults to source file length; "
            "timeline item length = (src_end_sec - src_start_sec) / playrate), "
            "peak_src_sec?: float (preferred: peak timestamp relative to source 0s, invariant "
            "when tweaking src_start_sec and persisted for future `update_audio_items` layer swaps) | "
            "peak_rel_sec?: float (peak offset relative to src_start_sec; mutually exclusive with peak_src_sec), "
            "pos_sec?: float (explicit timeline start; omit when aligning via sync_at_sec), "
            "sync_at_sec?: float (per-item override of top-level sync_at_sec), "
            "offset_sec?: float (timeline nudge in seconds, default 0.0), "
            "gain_db?: float (default 0.0), pan?: float (-1..1, default 0.0), "
            "pitch_semitones?: float (default 0.0), rate?: float (>0, default 1.0), "
            "preserve_pitch?: bool (default false = clean SFX varispeed resample; "
            "true = Elastique time-stretch pitch shift), "
            "fade_in_sec?: float (default 0.0), fade_out_sec?: float (default 0.0; "
            "proportionally clamped if fade_in_sec + fade_out_sec > item_len), "
            "fade_in_shape?: 0..6, fade_out_shape?: 0..6, take_name?: str, muted?: bool}. "
            "Returns each inserted item's stable `item_guid` alongside timeline metrics. "
            "`create_missing_tracks=true` auto-creates missing `track_name` tracks and "
            "reuses same-named tracks across the batch. `on_negative_pos` ('shift_group' | "
            "'clamp' | 'error') shifts the entire batch right by default if pre-peak layers "
            "would land before 0.0s, preserving inter-layer transient sync. Rejects preview "
            "sentinel files (__PREVIEW_ / DO_NOT_INSERT) unless `allow_preview=true`."
        ),
        annotations=ANNOT_MUTATE_ADDITIVE,
    )
    async def insert_audio_items(
        items: list[dict[str, Any]],
        sync_at_sec: float | None = None,
        create_missing_tracks: bool = True,
        on_negative_pos: str = "shift_group",
        allow_preview: bool = False,
        select_inserted: bool = True,
        cue_id: str | None = None,
    ) -> dict[str, Any]:
        if not items:
            raise ToolValueError("items must be a non-empty list")
        if on_negative_pos not in _NEGATIVE_POS_POLICIES:
            raise ToolValueError(
                f"on_negative_pos must be one of {sorted(_NEGATIVE_POS_POLICIES)} "
                f"(got {on_negative_pos!r})"
            )
        if sync_at_sec is not None and not math.isfinite(sync_at_sec):
            raise ToolValueError(f"sync_at_sec must be finite (got {sync_at_sec!r})")
        top_cue = _item_opt_tag(0, "cue_id", cue_id, prefix="top") if cue_id is not None else None

        prepared = [
            _prepare_audio_item(
                idx,
                raw,
                allow_preview=allow_preview,
                default_cue_id=top_cue,
            )
            for idx, raw in enumerate(items)
        ]

        code = r"""
            local specs          = args.items
            local top_sync       = args.sync_at_sec
            local create_tracks  = args.create_missing_tracks
            local neg_policy     = args.on_negative_pos
            local allow_preview  = args.allow_preview
            local select_new     = args.select_inserted

            local cursor_pos = reaper.GetCursorPosition()
            local n_existing = reaper.CountTracks(0)
            local existing_by_name = {}
            for ti = 0, n_existing - 1 do
                local tr = reaper.GetTrack(0, ti)
                local _, tname = reaper.GetSetMediaTrackInfo_String(tr, "P_NAME", "", false)
                if tname and tname ~= "" and not existing_by_name[tname] then
                    existing_by_name[tname] = { tr = tr, index = ti }
                end
            end

            -- Phase 1: atomic pre-flight (validate files/tracks/slices/peaks before any mutation)
            local plans = {}
            local function destroy_unowned()
                for _, p in ipairs(plans) do
                    if p.src and not p.source_owned then
                        pcall(reaper.PCM_Source_Destroy, p.src)
                        p.src = nil
                    end
                end
            end
            local function abort(msg)
                destroy_unowned()
                error(msg, 0)
            end

            for i, spec in ipairs(specs) do
                local label = string.format("items[%d]", i - 1)
                local fpath = spec.file_path

                if not allow_preview then
                    local low = fpath:lower()
                    if low:find("__preview_", 1, true) or low:find("do_not_insert", 1, true) then
                        abort(label .. ": refused preview/temporary audio file " .. fpath)
                    end
                end

                if spec.track_index ~= nil then
                    if spec.track_index < 0 or spec.track_index >= n_existing then
                        abort(string.format("%s: no track at index %d (project has %d track(s))",
                            label, spec.track_index, n_existing))
                    end
                else
                    if (not existing_by_name[spec.track_name]) and (not create_tracks) then
                        abort(string.format("%s: no track named %q and create_missing_tracks=false",
                            label, spec.track_name))
                    end
                end

                if not reaper.file_exists(fpath) then
                    abort(label .. ": audio file does not exist: " .. fpath)
                end

                local src = reaper.PCM_Source_CreateFromFile(fpath)
                if not src then
                    abort(label .. ": REAPER could not open audio source: " .. fpath)
                end

                local src_len, len_is_qn = reaper.GetMediaSourceLength(src)
                if len_is_qn then
                    src_len = reaper.TimeMap2_QNToTime(0, src_len)
                end
                if not src_len or src_len <= 0 then
                    pcall(reaper.PCM_Source_Destroy, src)
                    abort(label .. ": invalid or zero-length audio source: " .. fpath)
                end

                local src_start = spec.src_start_sec or 0.0
                if src_start < 0 or src_start >= src_len then
                    pcall(reaper.PCM_Source_Destroy, src)
                    abort(string.format("%s: src_start_sec (%.6g) out of range for source length %.6gs",
                        label, src_start, src_len))
                end

                local eff_src_end = src_len
                if spec.src_end_sec ~= nil then
                    eff_src_end = math.min(spec.src_end_sec, src_len)
                end
                if eff_src_end <= src_start then
                    pcall(reaper.PCM_Source_Destroy, src)
                    abort(string.format("%s: effective src_end_sec (%.6g) must be > src_start_sec (%.6g)",
                        label, eff_src_end, src_start))
                end
                local span_src = eff_src_end - src_start

                local eff_playrate, take_pitch, b_ppitch
                if spec.preserve_pitch then
                    eff_playrate = spec.rate
                    take_pitch = spec.pitch_semitones
                    b_ppitch = 1
                else
                    eff_playrate = spec.rate * (2.0 ^ (spec.pitch_semitones / 12.0))
                    take_pitch = 0.0
                    b_ppitch = 0
                end
                if eff_playrate <= 0 then
                    pcall(reaper.PCM_Source_Destroy, src)
                    abort(label .. ": effective playrate must be > 0")
                end

                local item_len = span_src / eff_playrate

                local delta_src = 0.0
                local has_peak = false
                if spec.peak_src_sec ~= nil then
                    if spec.peak_src_sec < src_start - 1e-6 or spec.peak_src_sec > eff_src_end + 1e-4 then
                        pcall(reaper.PCM_Source_Destroy, src)
                        abort(string.format(
                            "%s: peak_src_sec (%.6g) outside slice [%.6g, %.6g]",
                            label, spec.peak_src_sec, src_start, eff_src_end
                        ))
                    end
                    delta_src = math.max(0.0, math.min(span_src, spec.peak_src_sec - src_start))
                    has_peak = true
                elseif spec.peak_rel_sec ~= nil then
                    if spec.peak_rel_sec < -1e-6 or spec.peak_rel_sec > span_src + 1e-4 then
                        pcall(reaper.PCM_Source_Destroy, src)
                        abort(string.format(
                            "%s: peak_rel_sec (%.6g) outside slice length %.6gs",
                            label, spec.peak_rel_sec, span_src
                        ))
                    end
                    delta_src = math.max(0.0, math.min(span_src, spec.peak_rel_sec))
                    has_peak = true
                end

                local pos_sec
                if spec.pos_sec ~= nil then
                    pos_sec = spec.pos_sec + spec.offset_sec
                else
                    local anchor = cursor_pos
                    if spec.sync_at_sec ~= nil then
                        anchor = spec.sync_at_sec
                    elseif top_sync ~= nil then
                        anchor = top_sync
                    end
                    pos_sec = anchor - (delta_src / eff_playrate) + spec.offset_sec
                end

                local fi = spec.fade_in_sec
                local fo = spec.fade_out_sec
                local fades_clamped = false
                if (fi + fo) > item_len then
                    if item_len <= 0 then
                        fi, fo = 0.0, 0.0
                    else
                        local scale = item_len / (fi + fo)
                        fi = fi * scale
                        fo = fo * scale
                        if (fi + fo) > item_len then
                            fo = math.max(0.0, item_len - fi)
                        end
                    end
                    fades_clamped = true
                end

                local db = spec.gain_db
                local amp = (db <= -150) and 0.0 or (10.0 ^ (db / 20.0))

                plans[i] = {
                    spec = spec,
                    src = src,
                    source_owned = false,
                    src_len = src_len,
                    src_start = src_start,
                    eff_src_end = eff_src_end,
                    eff_playrate = eff_playrate,
                    take_pitch = take_pitch,
                    b_ppitch = b_ppitch,
                    item_len = item_len,
                    delta_src = delta_src,
                    has_peak = has_peak,
                    pos_sec = pos_sec,
                    fi = fi,
                    fo = fo,
                    fades_clamped = fades_clamped,
                    amp = amp,
                }
            end

            local min_pos = plans[1].pos_sec
            local min_idx = 0
            for i = 2, #plans do
                if plans[i].pos_sec < min_pos then
                    min_pos = plans[i].pos_sec
                    min_idx = i - 1
                end
            end

            local group_shift = 0.0
            if min_pos < -1e-9 then
                if neg_policy == "error" then
                    abort(string.format(
                        "items[%d] computed negative timeline position %.6gs (increase sync_at_sec or use on_negative_pos='shift_group')",
                        min_idx, min_pos
                    ))
                elseif neg_policy == "shift_group" then
                    group_shift = -min_pos
                    for _, p in ipairs(plans) do
                        p.pos_sec = p.pos_sec + group_shift
                    end
                elseif neg_policy == "clamp" then
                    for _, p in ipairs(plans) do
                        if p.pos_sec < 0.0 then p.pos_sec = 0.0 end
                    end
                end
            end
            for _, p in ipairs(plans) do
                if math.abs(p.pos_sec) < 1e-12 then p.pos_sec = 0.0 end
            end

            -- Phase 2: commit tracks & media items inside PreventUIRefresh
            local created_tracks = {}
            local track_cache = {}
            for tname, entry in pairs(existing_by_name) do
                track_cache[tname] = entry
            end

            reaper.PreventUIRefresh(1)
            local ok_commit, err_commit = xpcall(function()
                for _, p in ipairs(plans) do
                    local spec = p.spec
                    local tr, ti, tname
                    if spec.track_index ~= nil then
                        ti = spec.track_index
                        tr = reaper.GetTrack(0, ti)
                        local _, nm = reaper.GetTrackName(tr)
                        tname = nm
                    else
                        local cached = track_cache[spec.track_name]
                        if cached then
                            tr = cached.tr
                            ti = cached.index
                            tname = spec.track_name
                        else
                            ti = reaper.CountTracks(0)
                            reaper.InsertTrackAtIndex(ti, true)
                            tr = reaper.GetTrack(0, ti)
                            if not tr then error("failed to create track " .. spec.track_name) end
                            reaper.GetSetMediaTrackInfo_String(tr, "P_NAME", spec.track_name, true)
                            tname = spec.track_name
                            local entry = { tr = tr, index = ti }
                            track_cache[tname] = entry
                            created_tracks[#created_tracks + 1] = {
                                track_index = ti,
                                track_name = tname,
                            }
                        end
                    end

                    local item = reaper.AddMediaItemToTrack(tr)
                    if not item then error("failed to create MediaItem on track " .. tostring(ti)) end
                    local take = reaper.AddTakeToMediaItem(item)
                    if not take then error("failed to create MediaItem_Take") end

                    reaper.SetMediaItemTake_Source(take, p.src)
                    p.source_owned = true

                    reaper.SetMediaItemInfo_Value(item, "B_LOOPSRC", 0)
                    reaper.SetMediaItemInfo_Value(item, "D_POSITION", p.pos_sec)
                    reaper.SetMediaItemInfo_Value(item, "D_LENGTH", p.item_len)
                    reaper.SetMediaItemInfo_Value(item, "D_VOL", p.amp)
                    reaper.SetMediaItemInfo_Value(item, "B_MUTE", spec.muted and 1 or 0)
                    reaper.SetMediaItemInfo_Value(item, "D_FADEINLEN", p.fi)
                    reaper.SetMediaItemInfo_Value(item, "D_FADEOUTLEN", p.fo)
                    if spec.fade_in_shape ~= nil then
                        reaper.SetMediaItemInfo_Value(item, "C_FADEINSHAPE", spec.fade_in_shape)
                    end
                    if spec.fade_out_shape ~= nil then
                        reaper.SetMediaItemInfo_Value(item, "C_FADEOUTSHAPE", spec.fade_out_shape)
                    end

                    reaper.SetMediaItemTakeInfo_Value(take, "D_STARTOFFS", p.src_start)
                    reaper.SetMediaItemTakeInfo_Value(take, "D_PLAYRATE", p.eff_playrate)
                    reaper.SetMediaItemTakeInfo_Value(take, "D_PITCH", p.take_pitch)
                    reaper.SetMediaItemTakeInfo_Value(take, "B_PPITCH", p.b_ppitch)
                    reaper.SetMediaItemTakeInfo_Value(take, "D_PAN", spec.pan)
                    reaper.GetSetMediaItemTakeInfo_String(take, "P_NAME", spec.take_name, true)

                    local abs_peak_src = p.has_peak and (p.src_start + p.delta_src) or nil
                    p.abs_peak_src = abs_peak_src
                    if type(reaper.GetSetMediaItemInfo_String) == "function" then
                        if spec.cue_id then
                            reaper.GetSetMediaItemInfo_String(item, "P_EXT:reaper_cli.cue_id", spec.cue_id, true)
                        end
                        if spec.layer_id then
                            reaper.GetSetMediaItemInfo_String(item, "P_EXT:reaper_cli.layer_id", spec.layer_id, true)
                        end
                        if spec.role then
                            reaper.GetSetMediaItemInfo_String(item, "P_EXT:reaper_cli.role", spec.role, true)
                        end
                        reaper.GetSetMediaItemInfo_String(
                            item,
                            "P_EXT:reaper_cli.base_rate",
                            string.format("%.9g", spec.rate),
                            true
                        )
                        reaper.GetSetMediaItemInfo_String(
                            item,
                            "P_EXT:reaper_cli.pitch_semitones",
                            string.format("%.9g", spec.pitch_semitones),
                            true
                        )
                        if abs_peak_src ~= nil then
                            reaper.GetSetMediaItemInfo_String(
                                item,
                                "P_EXT:reaper_cli.peak_src_sec",
                                string.format("%.9f", abs_peak_src),
                                true
                            )
                        end
                    end

                    reaper.UpdateItemInProject(item)

                    p.tr = tr
                    p.track_index = ti
                    p.track_name = tname
                    p.item = item
                end

                if select_new then
                    reaper.SelectAllMediaItems(0, false)
                    for _, p in ipairs(plans) do
                        reaper.SetMediaItemSelected(p.item, true)
                    end
                end
            end, debug.traceback)
            reaper.PreventUIRefresh(-1)
            reaper.UpdateArrange()

            if not ok_commit then
                destroy_unowned()
                error(err_commit, 0)
            end

            -- Build any missing waveform peaks asynchronously (non-blocking)
            pcall(reaper.Main_OnCommand, 40047, 0)

            -- Resolve final per-track item_index after REAPER sorts items by position
            local out_items = {}
            for i, p in ipairs(plans) do
                local spec = p.spec
                local item_idx = -1
                local n_tr_items = reaper.CountTrackMediaItems(p.tr)
                for ii = 0, n_tr_items - 1 do
                    if reaper.GetTrackMediaItem(p.tr, ii) == p.item then
                        item_idx = ii
                        break
                    end
                end
                local iguid = ""
                if type(reaper.GetSetMediaItemInfo_String) == "function" then
                    local _, g = reaper.GetSetMediaItemInfo_String(p.item, "GUID", "", false)
                    iguid = g or ""
                end
                local rec = {
                    item_guid = iguid,
                    track_index = p.track_index,
                    track_name = p.track_name,
                    item_index = item_idx,
                    take_name = spec.take_name,
                    file_path = spec.file_path,
                    pos_sec = p.pos_sec,
                    end_sec = p.pos_sec + p.item_len,
                    length_sec = p.item_len,
                    src_start_sec = p.src_start,
                    src_end_sec = p.eff_src_end,
                    source_length_sec = p.src_len,
                    rate = spec.rate,
                    playrate = p.eff_playrate,
                    pitch_semitones = spec.pitch_semitones,
                    preserve_pitch = spec.preserve_pitch,
                    gain_db = spec.gain_db,
                    pan = spec.pan,
                    fade_in_sec = p.fi,
                    fade_out_sec = p.fo,
                    fades_clamped = p.fades_clamped,
                }
                if spec.cue_id then rec.cue_id = spec.cue_id end
                if spec.layer_id then rec.layer_id = spec.layer_id end
                if spec.role then rec.role = spec.role end
                if p.has_peak then
                    rec.peak_src_sec = p.abs_peak_src
                    rec.peak_timeline_sec = p.pos_sec + (p.delta_src / p.eff_playrate)
                end
                out_items[i] = rec
            end

            local out = {
                inserted = #out_items,
                group_shift_sec = group_shift,
                created_tracks = created_tracks,
                items = out_items,
            }
            if top_sync ~= nil then
                out.sync_at_sec = top_sync
                out.actual_sync_at_sec = top_sync + group_shift
            end
            return out
        """
        return await eval_lua(
            code,
            args={
                "items": prepared,
                "sync_at_sec": sync_at_sec,
                "create_missing_tracks": create_missing_tracks,
                "on_negative_pos": on_negative_pos,
                "allow_preview": allow_preview,
                "select_inserted": select_inserted,
            },
            label=f"insert_audio_items ({len(prepared)})",
        )

    @registry.tool(
        description=(
            "Update or replace existing audio items/layers in-place within a single undo block, "
            "surviving track reordering and take renames via `item_guid` or `cue_id`+`layer_id` "
            "tags without stacking duplicate items. "
            "Each entry in `updates`: "
            "{item_guid?: str, cue_id?: str, layer_id?: str, track_index?: int, item_index?: int "
            "(at least one selector; errors on duplicate matches unless `allow_multiple=true`), "
            "file_path?: str (replace source audio in-place), src_start_sec?: float, src_end_sec?: float, "
            "peak_src_sec?: float | peak_rel_sec?: float, clear_peak?: bool, "
            "pos_sec?: float | sync_at_sec?: float (when replacing `file_path` with a new "
            "`peak_src_sec`/`peak_rel_sec`, aligns the new peak to the item's live timeline sync "
            "anchor; when replacing `file_path` without a peak, preserves existing `pos_sec`), "
            "offset_sec?: float (relative nudge when `pos_sec`/`sync_at_sec` are omitted), "
            "gain_db?: float | gain_delta_db?: float (note: `gain_delta_db` and bare `offset_sec` "
            "are relative adjustments; use `dry_run=true` before retrying), "
            "pan?: float, muted?: bool, pitch_semitones?: float, rate?: float, preserve_pitch?: bool, "
            "fade_in_sec?: float, fade_out_sec?: float, fade_in_shape?: 0..6, fade_out_shape?: 0..6, "
            "take_name?: str, new_track_index?: int | new_track_name?: str, "
            "set_cue_id?: str, set_layer_id?: str, set_role?: str}. "
            "Set `dry_run=true` to preview exact before/after diffs and validate conflicts without "
            "modifying the project."
        ),
        annotations=ANNOT_MUTATE_ADDITIVE,
    )
    async def update_audio_items(
        updates: list[dict[str, Any]],
        dry_run: bool = False,
        allow_preview: bool = False,
    ) -> dict[str, Any]:
        if not updates:
            raise ToolValueError("updates must be a non-empty list")

        prepared = [
            _prepare_update_item(idx, raw, allow_preview=allow_preview)
            for idx, raw in enumerate(updates)
        ]

        code = r"""
            local specs         = args.updates
            local is_dry_run    = args.dry_run
            local allow_preview = args.allow_preview

            local has_item_str = (type(reaper.GetSetMediaItemInfo_String) == "function")
            local function get_item_str(it, key)
                if not has_item_str then return "" end
                local _, val = reaper.GetSetMediaItemInfo_String(it, key, "", false)
                return val or ""
            end
            local function set_item_str(it, key, val)
                if has_item_str then
                    reaper.GetSetMediaItemInfo_String(it, key, val or "", true)
                end
            end

            -- Snapshot all current tracks and items
            local n_tracks = reaper.CountTracks(0)
            local existing_by_name = {}
            local all_entries = {}
            for ti = 0, n_tracks - 1 do
                local tr = reaper.GetTrack(0, ti)
                local _, tname = reaper.GetTrackName(tr)
                if tname and tname ~= "" and not existing_by_name[tname] then
                    existing_by_name[tname] = { tr = tr, index = ti }
                end
                local n_items = reaper.CountTrackMediaItems(tr)
                for ii = 0, n_items - 1 do
                    local it = reaper.GetTrackMediaItem(tr, ii)
                    all_entries[#all_entries + 1] = {
                        item = it,
                        tr = tr,
                        track_index = ti,
                        track_name = tname or "",
                        item_index = ii,
                        item_guid = get_item_str(it, "GUID"),
                        cue_id = get_item_str(it, "P_EXT:reaper_cli.cue_id"),
                        layer_id = get_item_str(it, "P_EXT:reaper_cli.layer_id"),
                        role = get_item_str(it, "P_EXT:reaper_cli.role"),
                        peak_str = get_item_str(it, "P_EXT:reaper_cli.peak_src_sec"),
                        rate_str = get_item_str(it, "P_EXT:reaper_cli.base_rate"),
                        pitch_str = get_item_str(it, "P_EXT:reaper_cli.pitch_semitones"),
                    }
                end
            end

            local plans = {}
            local function destroy_unowned()
                for _, p in ipairs(plans) do
                    if p.new_src and not p.source_owned then
                        pcall(reaper.PCM_Source_Destroy, p.new_src)
                        p.new_src = nil
                    end
                end
            end
            local function abort(msg)
                destroy_unowned()
                error(msg, 0)
            end

            local seen_target_items = {}

            for u_idx, spec in ipairs(specs) do
                local label = string.format("updates[%d]", u_idx - 1)

                if spec.new_track_index ~= nil then
                    if spec.new_track_index < 0 or spec.new_track_index >= n_tracks then
                        abort(string.format(
                            "%s: no target track at new_track_index %d (project has %d track(s))",
                            label, spec.new_track_index, n_tracks
                        ))
                    end
                end

                local matched = {}
                for _, e in ipairs(all_entries) do
                    local ok = true
                    if spec.item_guid and e.item_guid ~= spec.item_guid then ok = false end
                    if ok and spec.cue_id and e.cue_id ~= spec.cue_id then ok = false end
                    if ok and spec.layer_id and e.layer_id ~= spec.layer_id then ok = false end
                    if ok and spec.track_index ~= nil then
                        if e.track_index ~= spec.track_index or e.item_index ~= spec.item_index then
                            ok = false
                        end
                    end
                    if ok then
                        matched[#matched + 1] = e
                    end
                end

                if #matched == 0 then
                    abort(string.format(
                        "%s: no item matched selector (item_guid=%s, cue_id=%s, layer_id=%s, track_index=%s, item_index=%s)",
                        label,
                        tostring(spec.item_guid),
                        tostring(spec.cue_id),
                        tostring(spec.layer_id),
                        tostring(spec.track_index),
                        tostring(spec.item_index)
                    ))
                end

                if (#matched > 1) and (not spec.allow_multiple) then
                    local parts = {}
                    for _, m in ipairs(matched) do
                        parts[#parts + 1] = string.format(
                            "%s on track[%d] %q @ %.3fs",
                            m.item_guid ~= "" and m.item_guid or ("item[" .. m.item_index .. "]"),
                            m.track_index,
                            m.track_name,
                            reaper.GetMediaItemInfo_Value(m.item, "D_POSITION")
                        )
                    end
                    abort(string.format(
                        "%s: selector matched %d items (duplicate cue/layer tag or multi-item layer; target a specific item_guid or set allow_multiple=true): %s",
                        label, #matched, table.concat(parts, "; ")
                    ))
                end

                for _, entry in ipairs(matched) do
                    if seen_target_items[entry.item] then
                        abort(string.format(
                            "%s: item %s is targeted by multiple entries in the same update_audio_items batch",
                            label, entry.item_guid ~= "" and entry.item_guid or tostring(entry.item)
                        ))
                    end
                    seen_target_items[entry.item] = true

                    local it = entry.item
                    local take = reaper.GetActiveTake(it)
                    if not take then
                        abort(label .. ": matched item has no active take")
                    end
                    if reaper.TakeIsMIDI(take) then
                        abort(label .. ": matched item is a MIDI take, expected audio take")
                    end

                    local old_pos = reaper.GetMediaItemInfo_Value(it, "D_POSITION")
                    local old_len = reaper.GetMediaItemInfo_Value(it, "D_LENGTH")
                    local old_item_vol = reaper.GetMediaItemInfo_Value(it, "D_VOL")
                    local old_muted = (reaper.GetMediaItemInfo_Value(it, "B_MUTE") == 1)
                    local old_fi = reaper.GetMediaItemInfo_Value(it, "D_FADEINLEN")
                    local old_fo = reaper.GetMediaItemInfo_Value(it, "D_FADEOUTLEN")
                    local old_fi_shape = math.floor(reaper.GetMediaItemInfo_Value(it, "C_FADEINSHAPE") or 0)
                    local old_fo_shape = math.floor(reaper.GetMediaItemInfo_Value(it, "C_FADEOUTSHAPE") or 0)

                    local old_offs = reaper.GetMediaItemTakeInfo_Value(take, "D_STARTOFFS")
                    local old_rate = reaper.GetMediaItemTakeInfo_Value(take, "D_PLAYRATE")
                    if old_rate <= 0 then old_rate = 1.0 end
                    local old_pan = reaper.GetMediaItemTakeInfo_Value(take, "D_PAN")
                    local old_b_ppitch = (reaper.GetMediaItemTakeInfo_Value(take, "B_PPITCH") == 1)
                    local old_take_pitch = reaper.GetMediaItemTakeInfo_Value(take, "D_PITCH")
                    local old_take_vol = math.abs(reaper.GetMediaItemTakeInfo_Value(take, "D_VOL"))
                    if old_take_vol <= 0 then old_take_vol = 1.0 end
                    local old_eff_vol = old_item_vol * old_take_vol
                    local old_gain_db = (old_eff_vol > 0) and (20.0 * (math.log(old_eff_vol) / math.log(10.0))) or -150.0
                    local old_take_name = reaper.GetTakeName(take) or ""

                    local cur_src = reaper.GetMediaItemTake_Source(take)
                    local old_file = cur_src and (reaper.GetMediaSourceFileName(cur_src) or "") or ""
                    local old_peak_src = tonumber(entry.peak_str)
                    local old_end_offs = old_offs + old_len * old_rate

                    -- Compute current live timeline sync anchor before any changes
                    local live_anchor_sec = old_pos
                    local had_valid_old_peak = false
                    if old_peak_src ~= nil and old_peak_src >= (old_offs - 1e-5) and old_peak_src <= (old_end_offs + 1e-4) then
                        live_anchor_sec = old_pos + ((old_peak_src - old_offs) / old_rate)
                        had_valid_old_peak = true
                    end

                    -- Resolve source (existing vs replaced)
                    local new_src = nil
                    local eff_src = cur_src
                    local eff_file = old_file
                    local replacing_file = (spec.file_path ~= nil)

                    if replacing_file then
                        local fpath = spec.file_path
                        if not allow_preview then
                            local low = fpath:lower()
                            if low:find("__preview_", 1, true) or low:find("do_not_insert", 1, true) then
                                abort(label .. ": refused preview/temporary audio file " .. fpath)
                            end
                        end
                        if not reaper.file_exists(fpath) then
                            abort(label .. ": audio file does not exist: " .. fpath)
                        end
                        new_src = reaper.PCM_Source_CreateFromFile(fpath)
                        if not new_src then
                            abort(label .. ": REAPER could not open audio source: " .. fpath)
                        end
                        eff_src = new_src
                        eff_file = fpath
                    else
                        if not eff_src then
                            abort(label .. ": existing take has no media source and no replacement file_path was given")
                        end
                    end

                    local src_len, len_is_qn = reaper.GetMediaSourceLength(eff_src)
                    if len_is_qn then
                        src_len = reaper.TimeMap2_QNToTime(0, src_len)
                    end
                    if not src_len or src_len <= 0 then
                        if new_src then pcall(reaper.PCM_Source_Destroy, new_src) end
                        abort(label .. ": invalid or zero-length audio source: " .. eff_file)
                    end

                    -- Decompose existing playrate into (old_base_rate, old_pitch_semi) without compounding
                    local ext_rate = tonumber(entry.rate_str)
                    local ext_semi = tonumber(entry.pitch_str)
                    local old_base_rate, old_pitch_semi
                    if old_b_ppitch then
                        old_base_rate = old_rate
                        old_pitch_semi = old_take_pitch
                    elseif ext_rate ~= nil and ext_semi ~= nil and math.abs((ext_rate * (2.0 ^ (ext_semi / 12.0))) - old_rate) < 1e-4 then
                        old_base_rate = ext_rate
                        old_pitch_semi = ext_semi
                    else
                        -- Untagged legacy varispeed item (or manually stretched in REAPER UI):
                        -- treat D_PLAYRATE as pure base_rate with 0 semitones so setting `rate` never compounds
                        old_base_rate = old_rate
                        old_pitch_semi = 0.0
                    end

                    -- Resolve playrate & pitch
                    local eff_ppitch = old_b_ppitch
                    if spec.preserve_pitch ~= nil then
                        eff_ppitch = spec.preserve_pitch
                    end

                    local final_base_rate = (spec.rate ~= nil) and spec.rate or old_base_rate
                    local final_pitch_semi = (spec.pitch_semitones ~= nil) and spec.pitch_semitones or old_pitch_semi

                    local eff_playrate, eff_take_pitch, b_ppitch_num
                    if spec.pitch_semitones == nil and spec.rate == nil and spec.preserve_pitch == nil then
                        eff_playrate = old_rate
                        eff_take_pitch = old_take_pitch
                        b_ppitch_num = old_b_ppitch and 1 or 0
                    elseif eff_ppitch then
                        eff_playrate = final_base_rate
                        eff_take_pitch = final_pitch_semi
                        b_ppitch_num = 1
                    else
                        eff_playrate = final_base_rate * (2.0 ^ (final_pitch_semi / 12.0))
                        eff_take_pitch = 0.0
                        b_ppitch_num = 0
                    end
                    if eff_playrate <= 0 then
                        if new_src then pcall(reaper.PCM_Source_Destroy, new_src) end
                        abort(label .. ": effective playrate must be > 0")
                    end

                    -- Resolve source slice [src_start, eff_src_end]
                    local src_start
                    if spec.src_start_sec ~= nil then
                        src_start = spec.src_start_sec
                    elseif replacing_file then
                        src_start = 0.0
                    else
                        src_start = old_offs
                    end
                    if src_start < 0 or src_start >= src_len then
                        if new_src then pcall(reaper.PCM_Source_Destroy, new_src) end
                        abort(string.format(
                            "%s: src_start_sec (%.6g) out of range for source length %.6gs",
                            label, src_start, src_len
                        ))
                    end

                    local eff_src_end
                    if spec.src_end_sec ~= nil then
                        eff_src_end = math.min(spec.src_end_sec, src_len)
                    elseif replacing_file then
                        eff_src_end = src_len
                    else
                        eff_src_end = math.min(old_end_offs, src_len)
                    end
                    if eff_src_end <= src_start then
                        if new_src then pcall(reaper.PCM_Source_Destroy, new_src) end
                        abort(string.format(
                            "%s: effective src_end_sec (%.6g) must be > src_start_sec (%.6g)",
                            label, eff_src_end, src_start
                        ))
                    end

                    -- Resolve peak timestamp in source coordinates
                    local new_peak_src = nil
                    if spec.clear_peak then
                        new_peak_src = nil
                    elseif spec.peak_src_sec ~= nil then
                        if spec.peak_src_sec < src_start - 1e-6 or spec.peak_src_sec > eff_src_end + 1e-4 then
                            if new_src then pcall(reaper.PCM_Source_Destroy, new_src) end
                            abort(string.format(
                                "%s: peak_src_sec (%.6g) outside slice [%.6g, %.6g]",
                                label, spec.peak_src_sec, src_start, eff_src_end
                            ))
                        end
                        new_peak_src = math.max(src_start, math.min(eff_src_end, spec.peak_src_sec))
                    elseif spec.peak_rel_sec ~= nil then
                        local span_init = eff_src_end - src_start
                        if spec.peak_rel_sec < -1e-6 or spec.peak_rel_sec > span_init + 1e-4 then
                            if new_src then pcall(reaper.PCM_Source_Destroy, new_src) end
                            abort(string.format(
                                "%s: peak_rel_sec (%.6g) outside slice length %.6gs",
                                label, spec.peak_rel_sec, span_init
                            ))
                        end
                        new_peak_src = src_start + math.max(0.0, math.min(span_init, spec.peak_rel_sec))
                    elseif (not replacing_file) and had_valid_old_peak then
                        if old_peak_src >= src_start - 1e-6 and old_peak_src <= eff_src_end + 1e-4 then
                            new_peak_src = math.max(src_start, math.min(eff_src_end, old_peak_src))
                        end
                    end

                    -- Resolve timeline position:
                    --   * explicit `pos_sec`: place item start at `pos_sec + offset_sec`
                    --   * explicit `sync_at_sec`: align peak (or item start if no peak) to `sync_at_sec + offset_sec`
                    --   * replacing `file_path` WITHOUT a new peak: preserve `old_pos + offset_sec` (DAW-standard clip swap)
                    --   * otherwise (new/retained peak present): align peak to `live_anchor_sec + offset_sec`
                    local offset_sec = spec.offset_sec or 0.0
                    local new_pos
                    local pre_zero_trimmed = false
                    local position_mode = "kept_item_pos"
                    local sync_warning = nil

                    if spec.pos_sec ~= nil then
                        new_pos = spec.pos_sec + offset_sec
                        position_mode = "explicit_pos"
                        if new_pos < -1e-9 then
                            if new_src then pcall(reaper.PCM_Source_Destroy, new_src) end
                            abort(string.format(
                                "%s: effective pos_sec + offset_sec (%.6gs) must be >= 0",
                                label, new_pos
                            ))
                        end
                    elseif spec.sync_at_sec ~= nil then
                        position_mode = "explicit_sync"
                        local anchor = spec.sync_at_sec
                        if anchor + offset_sec < -1e-9 then
                            if new_src then pcall(reaper.PCM_Source_Destroy, new_src) end
                            abort(string.format(
                                "%s: effective sync_at_sec + offset_sec (%.6gs) must be >= 0",
                                label, anchor + offset_sec
                            ))
                        end
                        local delta_src = (new_peak_src ~= nil) and (new_peak_src - src_start) or 0.0
                        new_pos = anchor - (delta_src / eff_playrate) + offset_sec
                        if new_pos < -1e-9 then
                            local trim_src = (-new_pos) * eff_playrate
                            src_start = src_start + trim_src
                            if src_start >= eff_src_end then
                                if new_src then pcall(reaper.PCM_Source_Destroy, new_src) end
                                abort(string.format(
                                    "%s: sync anchor %.6gs requires trimming lead-in past src_end_sec",
                                    label, anchor + offset_sec
                                ))
                            end
                            new_pos = 0.0
                            pre_zero_trimmed = true
                        end
                    elseif replacing_file and (new_peak_src == nil) then
                        new_pos = old_pos + offset_sec
                        position_mode = "kept_item_pos"
                        if new_pos < -1e-9 then
                            if new_src then pcall(reaper.PCM_Source_Destroy, new_src) end
                            abort(string.format(
                                "%s: effective item position (%.6gs) must be >= 0",
                                label, new_pos
                            ))
                        end
                        if had_valid_old_peak and (not spec.clear_peak) then
                            sync_warning = (
                                "replaced file_path without peak_src_sec/peak_rel_sec; "
                                .. "preserved existing item start pos_sec and cleared prior peak_src_sec tag"
                            )
                        end
                    elseif new_peak_src ~= nil then
                        position_mode = "peak_to_sync_anchor"
                        local anchor = live_anchor_sec
                        if anchor + offset_sec < -1e-9 then
                            if new_src then pcall(reaper.PCM_Source_Destroy, new_src) end
                            abort(string.format(
                                "%s: effective sync anchor + offset_sec (%.6gs) must be >= 0",
                                label, anchor + offset_sec
                            ))
                        end
                        local delta_src = new_peak_src - src_start
                        new_pos = anchor - (delta_src / eff_playrate) + offset_sec
                        if new_pos < -1e-9 then
                            -- Trim lead-in before 0.0s so the transient peak still lands on anchor without shifting other cues
                            local trim_src = (-new_pos) * eff_playrate
                            src_start = src_start + trim_src
                            if src_start >= eff_src_end then
                                if new_src then pcall(reaper.PCM_Source_Destroy, new_src) end
                                abort(string.format(
                                    "%s: sync anchor %.6gs requires trimming lead-in past src_end_sec",
                                    label, anchor + offset_sec
                                ))
                            end
                            new_pos = 0.0
                            pre_zero_trimmed = true
                        end
                    else
                        new_pos = old_pos + offset_sec
                        position_mode = "kept_item_pos"
                        if new_pos < -1e-9 then
                            if new_src then pcall(reaper.PCM_Source_Destroy, new_src) end
                            abort(string.format(
                                "%s: effective item position (%.6gs) must be >= 0",
                                label, new_pos
                            ))
                        end
                    end
                    if math.abs(new_pos) < 1e-12 then new_pos = 0.0 end

                    local item_len = (eff_src_end - src_start) / eff_playrate

                    local fi = (spec.fade_in_sec ~= nil) and spec.fade_in_sec or old_fi
                    local fo = (spec.fade_out_sec ~= nil) and spec.fade_out_sec or old_fo
                    local fades_clamped = false
                    if (fi + fo) > item_len then
                        if item_len <= 0 then
                            fi, fo = 0.0, 0.0
                        else
                            local scale = item_len / (fi + fo)
                            fi = fi * scale
                            fo = fo * scale
                            if (fi + fo) > item_len then
                                fo = math.max(0.0, item_len - fi)
                            end
                        end
                        fades_clamped = true
                    end

                    local new_gain_db = old_gain_db
                    local new_item_vol = old_item_vol
                    if spec.gain_db ~= nil then
                        new_gain_db = spec.gain_db
                        local eff_amp = (new_gain_db <= -150.0) and 0.0 or (10.0 ^ (new_gain_db / 20.0))
                        new_item_vol = eff_amp / old_take_vol
                    elseif spec.gain_delta_db ~= nil then
                        new_gain_db = (old_gain_db <= -150.0) and spec.gain_delta_db or (old_gain_db + spec.gain_delta_db)
                        local eff_amp = (new_gain_db <= -150.0) and 0.0 or (10.0 ^ (new_gain_db / 20.0))
                        new_item_vol = eff_amp / old_take_vol
                    end

                    local new_pan = old_pan
                    if spec.pan ~= nil then
                        new_pan = spec.pan
                    end
                    local new_muted = old_muted
                    if spec.muted ~= nil then
                        new_muted = spec.muted
                    end
                    local new_take_name = old_take_name
                    if spec.take_name ~= nil then
                        new_take_name = spec.take_name
                    elseif spec.auto_take_name ~= nil then
                        new_take_name = spec.auto_take_name
                    end

                    local final_cue = entry.cue_id
                    if spec.set_cue_id ~= nil then final_cue = spec.set_cue_id end
                    local final_layer = entry.layer_id
                    if spec.set_layer_id ~= nil then final_layer = spec.set_layer_id end
                    local final_role = entry.role
                    if spec.set_role ~= nil then final_role = spec.set_role end

                    plans[#plans + 1] = {
                        spec = spec,
                        entry = entry,
                        item = it,
                        take = take,
                        new_src = new_src,
                        source_owned = false,
                        eff_file = eff_file,
                        src_start = src_start,
                        eff_src_end = eff_src_end,
                        eff_playrate = eff_playrate,
                        eff_take_pitch = eff_take_pitch,
                        b_ppitch_num = b_ppitch_num,
                        final_base_rate = final_base_rate,
                        final_pitch_semi = final_pitch_semi,
                        new_peak_src = new_peak_src,
                        new_pos = new_pos,
                        position_mode = position_mode,
                        sync_warning = sync_warning,
                        item_len = item_len,
                        fi = fi,
                        fo = fo,
                        fades_clamped = fades_clamped,
                        pre_zero_trimmed = pre_zero_trimmed,
                        fi_shape = (spec.fade_in_shape ~= nil) and spec.fade_in_shape or old_fi_shape,
                        fo_shape = (spec.fade_out_shape ~= nil) and spec.fade_out_shape or old_fo_shape,
                        new_item_vol = new_item_vol,
                        new_gain_db = new_gain_db,
                        new_pan = new_pan,
                        new_muted = new_muted,
                        new_take_name = new_take_name,
                        final_cue = final_cue,
                        final_layer = final_layer,
                        final_role = final_role,
                        before = {
                            track_index = entry.track_index,
                            track_name = entry.track_name,
                            take_name = old_take_name,
                            file_path = old_file,
                            pos_sec = old_pos,
                            length_sec = old_len,
                            src_start_sec = old_offs,
                            src_end_sec = old_end_offs,
                            peak_src_sec = had_valid_old_peak and old_peak_src or nil,
                            sync_anchor_sec = live_anchor_sec,
                            gain_db = old_gain_db,
                            pan = old_pan,
                            muted = old_muted,
                            rate = old_base_rate,
                            playrate = old_rate,
                            pitch_semitones = old_pitch_semi,
                        },
                    }
                end
            end

            if is_dry_run then
                destroy_unowned()
                local preview_changes = {}
                for i, p in ipairs(plans) do
                    local dry_ti = p.entry.track_index
                    local will_create_track = false
                    if p.spec.new_track_index ~= nil then
                        dry_ti = p.spec.new_track_index
                    elseif p.spec.new_track_name ~= nil then
                        local ex = existing_by_name[p.spec.new_track_name]
                        if ex then
                            dry_ti = ex.index
                        else
                            dry_ti = nil
                            will_create_track = true
                        end
                    end
                    local after_rec = {
                        track_index = dry_ti,
                        track_name = p.spec.new_track_name or p.entry.track_name,
                        will_create_track = will_create_track or nil,
                        take_name = p.new_take_name,
                        file_path = p.eff_file,
                        pos_sec = p.new_pos,
                        position_mode = p.position_mode,
                        end_sec = p.new_pos + p.item_len,
                        length_sec = p.item_len,
                        src_start_sec = p.src_start,
                        src_end_sec = p.eff_src_end,
                        peak_src_sec = p.new_peak_src,
                        peak_timeline_sec = p.new_peak_src and (p.new_pos + ((p.new_peak_src - p.src_start) / p.eff_playrate)) or nil,
                        gain_db = p.new_gain_db,
                        pan = p.new_pan,
                        muted = p.new_muted,
                        rate = p.final_base_rate,
                        playrate = p.eff_playrate,
                        pitch_semitones = p.final_pitch_semi,
                        fade_in_sec = p.fi,
                        fade_out_sec = p.fo,
                        fades_clamped = p.fades_clamped,
                        pre_zero_trimmed = p.pre_zero_trimmed,
                    }
                    preview_changes[i] = {
                        item_guid = p.entry.item_guid,
                        cue_id = (p.final_cue ~= "") and p.final_cue or nil,
                        layer_id = (p.final_layer ~= "") and p.final_layer or nil,
                        role = (p.final_role ~= "") and p.final_role or nil,
                        warning = p.sync_warning,
                        before = p.before,
                        after = after_rec,
                    }
                end
                return {
                    dry_run = true,
                    updated = 0,
                    planned = #preview_changes,
                    changes = preview_changes,
                }
            end

            -- Phase 2: apply validated updates inside single undo block
            local created_tracks = {}
            local track_cache = {}
            for tname, entry in pairs(existing_by_name) do
                track_cache[tname] = entry
            end

            reaper.PreventUIRefresh(1)
            local ok_commit, err_commit = xpcall(function()
                for _, p in ipairs(plans) do
                    local spec = p.spec
                    local it = p.item
                    local take = p.take
                    local dst_tr = p.entry.tr
                    local dst_ti = p.entry.track_index
                    local dst_tname = p.entry.track_name

                    if spec.new_track_index ~= nil then
                        dst_ti = spec.new_track_index
                        dst_tr = reaper.GetTrack(0, dst_ti)
                        local _, nm = reaper.GetTrackName(dst_tr)
                        dst_tname = nm or ""
                    elseif spec.new_track_name ~= nil then
                        local cached = track_cache[spec.new_track_name]
                        if cached then
                            dst_tr = cached.tr
                            dst_ti = cached.index
                            dst_tname = spec.new_track_name
                        else
                            dst_ti = reaper.CountTracks(0)
                            reaper.InsertTrackAtIndex(dst_ti, true)
                            dst_tr = reaper.GetTrack(0, dst_ti)
                            if not dst_tr then error("failed to create track " .. spec.new_track_name) end
                            reaper.GetSetMediaTrackInfo_String(dst_tr, "P_NAME", spec.new_track_name, true)
                            dst_tname = spec.new_track_name
                            local tentry = { tr = dst_tr, index = dst_ti }
                            track_cache[dst_tname] = tentry
                            created_tracks[#created_tracks + 1] = {
                                track_index = dst_ti,
                                track_name = dst_tname,
                            }
                        end
                    end

                    if dst_tr ~= p.entry.tr and type(reaper.MoveMediaItemToTrack) == "function" then
                        reaper.MoveMediaItemToTrack(it, dst_tr)
                    end

                    if p.new_src then
                        -- SetMediaItemTake_Source transfers ownership to REAPER (do NOT destroy old or new source manually)
                        reaper.SetMediaItemTake_Source(take, p.new_src)
                        p.source_owned = true
                    end

                    reaper.SetMediaItemInfo_Value(it, "B_LOOPSRC", 0)
                    reaper.SetMediaItemInfo_Value(it, "D_POSITION", p.new_pos)
                    reaper.SetMediaItemInfo_Value(it, "D_LENGTH", p.item_len)
                    reaper.SetMediaItemInfo_Value(it, "D_VOL", p.new_item_vol)
                    reaper.SetMediaItemInfo_Value(it, "B_MUTE", p.new_muted and 1 or 0)
                    reaper.SetMediaItemInfo_Value(it, "D_FADEINLEN", p.fi)
                    reaper.SetMediaItemInfo_Value(it, "D_FADEOUTLEN", p.fo)
                    reaper.SetMediaItemInfo_Value(it, "C_FADEINSHAPE", p.fi_shape)
                    reaper.SetMediaItemInfo_Value(it, "C_FADEOUTSHAPE", p.fo_shape)

                    reaper.SetMediaItemTakeInfo_Value(take, "D_STARTOFFS", p.src_start)
                    reaper.SetMediaItemTakeInfo_Value(take, "D_PLAYRATE", p.eff_playrate)
                    reaper.SetMediaItemTakeInfo_Value(take, "D_PITCH", p.eff_take_pitch)
                    reaper.SetMediaItemTakeInfo_Value(take, "B_PPITCH", p.b_ppitch_num)
                    reaper.SetMediaItemTakeInfo_Value(take, "D_PAN", p.new_pan)
                    reaper.GetSetMediaItemTakeInfo_String(take, "P_NAME", p.new_take_name, true)

                    if spec.set_cue_id ~= nil then
                        set_item_str(it, "P_EXT:reaper_cli.cue_id", p.final_cue)
                    end
                    if spec.set_layer_id ~= nil then
                        set_item_str(it, "P_EXT:reaper_cli.layer_id", p.final_layer)
                    end
                    if spec.set_role ~= nil then
                        set_item_str(it, "P_EXT:reaper_cli.role", p.final_role)
                    end
                    set_item_str(it, "P_EXT:reaper_cli.base_rate", string.format("%.9g", p.final_base_rate))
                    set_item_str(it, "P_EXT:reaper_cli.pitch_semitones", string.format("%.9g", p.final_pitch_semi))
                    if p.new_peak_src ~= nil then
                        set_item_str(it, "P_EXT:reaper_cli.peak_src_sec", string.format("%.9f", p.new_peak_src))
                    elseif spec.clear_peak or (p.new_src ~= nil) then
                        set_item_str(it, "P_EXT:reaper_cli.peak_src_sec", "")
                    end

                    reaper.UpdateItemInProject(it)
                    p.final_tr = dst_tr
                    p.final_ti = dst_ti
                    p.final_tname = dst_tname
                end
            end, debug.traceback)
            reaper.PreventUIRefresh(-1)
            reaper.UpdateArrange()

            if not ok_commit then
                destroy_unowned()
                error(err_commit, 0)
            end

            pcall(reaper.Main_OnCommand, 40047, 0)

            local changes = {}
            for i, p in ipairs(plans) do
                local item_idx = -1
                local n_tr_items = reaper.CountTrackMediaItems(p.final_tr)
                for ii = 0, n_tr_items - 1 do
                    if reaper.GetTrackMediaItem(p.final_tr, ii) == p.item then
                        item_idx = ii
                        break
                    end
                end
                local after_rec = {
                    track_index = p.final_ti,
                    track_name = p.final_tname,
                    item_index = item_idx,
                    take_name = p.new_take_name,
                    file_path = p.eff_file,
                    pos_sec = p.new_pos,
                    position_mode = p.position_mode,
                    end_sec = p.new_pos + p.item_len,
                    length_sec = p.item_len,
                    src_start_sec = p.src_start,
                    src_end_sec = p.eff_src_end,
                    peak_src_sec = p.new_peak_src,
                    peak_timeline_sec = p.new_peak_src and (p.new_pos + ((p.new_peak_src - p.src_start) / p.eff_playrate)) or nil,
                    gain_db = p.new_gain_db,
                    pan = p.new_pan,
                    muted = p.new_muted,
                    rate = p.final_base_rate,
                    playrate = p.eff_playrate,
                    pitch_semitones = p.final_pitch_semi,
                    fade_in_sec = p.fi,
                    fade_out_sec = p.fo,
                    fades_clamped = p.fades_clamped,
                    pre_zero_trimmed = p.pre_zero_trimmed,
                }
                changes[i] = {
                    item_guid = p.entry.item_guid,
                    cue_id = (p.final_cue ~= "") and p.final_cue or nil,
                    layer_id = (p.final_layer ~= "") and p.final_layer or nil,
                    role = (p.final_role ~= "") and p.final_role or nil,
                    warning = p.sync_warning,
                    before = p.before,
                    after = after_rec,
                }
            end

            return {
                dry_run = false,
                updated = #changes,
                created_tracks = created_tracks,
                changes = changes,
            }
        """
        return await eval_lua(
            code,
            args={
                "updates": prepared,
                "dry_run": dry_run,
                "allow_preview": allow_preview,
            },
            label=f"update_audio_items ({len(prepared)})",
            undo=not dry_run,
        )

    @registry.tool(
        description=(
            "Delete specific media items by `item_guids`, `cue_id`/`layer_id` tags, or "
            "`selected_only=true` in a single undo block. Requires at least one selector "
            "so an empty call never deletes all items. Set `dry_run=true` to list items "
            "that would be deleted without modifying the project."
        ),
        annotations=ANNOT_DESTRUCTIVE,
    )
    async def delete_items(
        item_guids: list[str] | None = None,
        cue_id: str = "",
        layer_id: str = "",
        selected_only: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        if item_guids is not None and len(item_guids) == 0:
            raise ToolValueError("item_guids must not be empty when provided")
        if item_guids is None and not cue_id.strip() and not layer_id.strip() and not selected_only:
            raise ToolValueError(
                "provide at least one selector: item_guids, cue_id, layer_id, or selected_only=true"
            )

        code = r"""
            local guids      = args[1]
            local filt_cue   = args[2] or ""
            local filt_layer = args[3] or ""
            local sel_only   = args[4]
            local is_dry_run = args[5]

            local has_item_str = (type(reaper.GetSetMediaItemInfo_String) == "function")
            local function get_item_str(it, key)
                if not has_item_str then return "" end
                local _, val = reaper.GetSetMediaItemInfo_String(it, key, "", false)
                return val or ""
            end

            local guid_set = nil
            if guids ~= nil then
                guid_set = {}
                for _, g in ipairs(guids) do guid_set[g] = false end
            end

            local targets = {}
            local n_tracks = reaper.CountTracks(0)
            for ti = 0, n_tracks - 1 do
                local tr = reaper.GetTrack(0, ti)
                local _, tname = reaper.GetTrackName(tr)
                local n_items = reaper.CountTrackMediaItems(tr)
                for ii = 0, n_items - 1 do
                    local it = reaper.GetTrackMediaItem(tr, ii)
                    local iguid = get_item_str(it, "GUID")
                    local icue = get_item_str(it, "P_EXT:reaper_cli.cue_id")
                    local ilayer = get_item_str(it, "P_EXT:reaper_cli.layer_id")

                    local ok = true
                    if guid_set ~= nil then
                        if guid_set[iguid] == nil then
                            ok = false
                        else
                            guid_set[iguid] = true
                        end
                    end
                    if ok and filt_cue ~= "" and icue ~= filt_cue then ok = false end
                    if ok and filt_layer ~= "" and ilayer ~= filt_layer then ok = false end
                    if ok and sel_only and (not reaper.IsMediaItemSelected(it)) then ok = false end

                    if ok then
                        local take = reaper.GetActiveTake(it)
                        targets[#targets + 1] = {
                            tr = tr,
                            item = it,
                            item_guid = iguid,
                            track_index = ti,
                            track_name = tname or "",
                            item_index = ii,
                            name = take and (reaper.GetTakeName(take) or "") or "",
                            pos_sec = reaper.GetMediaItemInfo_Value(it, "D_POSITION"),
                            cue_id = (icue ~= "") and icue or nil,
                            layer_id = (ilayer ~= "") and ilayer or nil,
                        }
                    end
                end
            end

            if guid_set ~= nil then
                local missing = {}
                for _, g in ipairs(guids) do
                    if not guid_set[g] then missing[#missing + 1] = g end
                end
                if #missing > 0 then
                    error("requested item_guids not found in project: " .. table.concat(missing, ", "))
                end
            end

            local report = {}
            for i, t in ipairs(targets) do
                report[i] = {
                    item_guid = t.item_guid,
                    track_index = t.track_index,
                    track_name = t.track_name,
                    item_index = t.item_index,
                    name = t.name,
                    pos_sec = t.pos_sec,
                    cue_id = t.cue_id,
                    layer_id = t.layer_id,
                }
            end

            if not is_dry_run and #targets > 0 then
                reaper.PreventUIRefresh(1)
                for i = #targets, 1, -1 do
                    local t = targets[i]
                    reaper.DeleteTrackMediaItem(t.tr, t.item)
                end
                reaper.PreventUIRefresh(-1)
                reaper.UpdateArrange()
            end

            return {
                dry_run = is_dry_run,
                deleted_count = is_dry_run and 0 or #report,
                matched_count = #report,
                items = report,
            }
        """
        return await eval_lua(
            code,
            args=[item_guids, cue_id.strip(), layer_id.strip(), selected_only, dry_run],
            label="delete_items",
            undo=not dry_run,
        )
