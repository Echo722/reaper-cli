"""Pure-Python RIFF/WAVE header inspection, boundary sample analysis, and
constant-gain scaling (zero external dependencies; compatible with Python 3.12+).

Supports standard integer PCM (8/16/24/32-bit), IEEE float (32/64-bit),
WAVE_FORMAT_EXTENSIBLE (0xFFFE), and extra metadata chunks (bext, JUNK, iXML, smpl).
"""

from __future__ import annotations

import array
import hashlib
import math
import os
import struct
import sys
from pathlib import Path
from typing import Any


def sha256_file(path: Path) -> str:
    """Compute hex SHA-256 digest of a file in streaming 64 KiB chunks."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _decode_frame_floats(
    frame_bytes: bytes,
    channels: int,
    bits_per_sample: int,
    audio_format: str,
) -> list[float] | None:
    """Decode one interleaved PCM or IEEE-float sample frame into [-1.0, 1.0] floats."""
    bps_bytes = bits_per_sample // 8
    if bps_bytes <= 0 or len(frame_bytes) < channels * bps_bytes:
        return None

    out: list[float] = []
    if audio_format == "pcm":
        if bits_per_sample == 8:
            for ch in range(channels):
                out.append((frame_bytes[ch] - 128) / 128.0)
            return out
        if bits_per_sample == 16:
            vals = struct.unpack_from(f"<{channels}h", frame_bytes, 0)
            return [v / 32768.0 for v in vals]
        if bits_per_sample == 24:
            for ch in range(channels):
                off = ch * 3
                raw = frame_bytes[off] | (frame_bytes[off + 1] << 8) | (frame_bytes[off + 2] << 16)
                if raw & 0x800000:
                    raw -= 0x1000000
                out.append(raw / 8388608.0)
            return out
        if bits_per_sample == 32:
            vals = struct.unpack_from(f"<{channels}i", frame_bytes, 0)
            return [v / 2147483648.0 for v in vals]
    elif audio_format == "ieee_float":
        if bits_per_sample == 32:
            vals = struct.unpack_from(f"<{channels}f", frame_bytes, 0)
            return [float(v) for v in vals]
        if bits_per_sample == 64:
            vals = struct.unpack_from(f"<{channels}d", frame_bytes, 0)
            return [float(v) for v in vals]
    return None


def inspect_wav_file(path: Path) -> dict[str, Any]:
    """Parse RIFF/RF64 WAVE chunks and return format metadata, exact sample frame
    count, and first/last frame loop-seam jump without external libraries."""
    file_size = path.stat().st_size
    with path.open("rb") as f:
        hdr = f.read(12)
        if len(hdr) < 12:
            raise ValueError("file too short to be a RIFF WAVE container")
        riff_id, _, wave_id = struct.unpack("<4sI4s", hdr)
        if riff_id not in (b"RIFF", b"RF64") or wave_id != b"WAVE":
            raise ValueError(f"not a RIFF/RF64 WAVE file (magic={riff_id!r}/{wave_id!r})")

        rf64_data_size: int | None = None
        fmt_info: dict[str, Any] | None = None
        data_offset: int | None = None
        data_size: int | None = None

        while True:
            ch_hdr = f.read(8)
            if len(ch_hdr) < 8:
                break
            cid, csize = struct.unpack("<4sI", ch_hdr)
            chunk_start = f.tell()

            if cid == b"ds64" and csize >= 24:
                ds64_raw = f.read(24)
                if len(ds64_raw) == 24:
                    _, rf64_data_size, _ = struct.unpack("<QQQ", ds64_raw)
            elif cid == b"fmt " and csize >= 16:
                fmt_raw = f.read(min(csize, 64))
                if len(fmt_raw) >= 16:
                    tag, nch, sr, byte_rate, block_align, bits = struct.unpack_from(
                        "<HHIIHH", fmt_raw, 0
                    )
                    eff_tag = tag
                    valid_bits = bits
                    if tag == 0xFFFE and len(fmt_raw) >= 40:
                        cb_valid = struct.unpack_from("<H", fmt_raw, 18)[0]
                        if cb_valid > 0:
                            valid_bits = cb_valid
                        eff_tag = struct.unpack_from("<H", fmt_raw, 24)[0]
                    if eff_tag == 1:
                        afmt = "pcm"
                    elif eff_tag == 3:
                        afmt = "ieee_float"
                    else:
                        afmt = f"format_0x{eff_tag:04x}"
                    fmt_info = {
                        "audio_format": afmt,
                        "channels": int(nch),
                        "sample_rate": int(sr),
                        "byte_rate": int(byte_rate),
                        "block_align": int(block_align),
                        "bit_depth": int(valid_bits),
                        "container_bits": int(bits),
                    }
            elif cid == b"data":
                data_offset = chunk_start
                actual_size = rf64_data_size if (csize == 0xFFFFFFFF and rf64_data_size is not None) else csize
                max_avail = max(0, file_size - chunk_start)
                data_size = min(actual_size, max_avail)
                if fmt_info is not None:
                    break

            next_pos = chunk_start + csize + (csize & 1)
            if next_pos > file_size:
                break
            f.seek(next_pos)

        if fmt_info is None or data_offset is None or data_size is None:
            raise ValueError("missing 'fmt ' or 'data' chunk in WAVE file")

        block_align = fmt_info["block_align"]
        if block_align <= 0:
            raise ValueError(f"invalid block_align {block_align} in WAVE header")

        num_frames = data_size // block_align
        sr = fmt_info["sample_rate"]
        dur_sec = (num_frames / sr) if sr > 0 else 0.0

        loop_seam_delta: float | None = None
        first_peak: float | None = None
        last_peak: float | None = None

        if num_frames > 0:
            f.seek(data_offset)
            first_raw = f.read(block_align)
            f.seek(data_offset + (num_frames - 1) * block_align)
            last_raw = f.read(block_align)

            first_f = _decode_frame_floats(
                first_raw,
                fmt_info["channels"],
                fmt_info["container_bits"],
                fmt_info["audio_format"],
            )
            last_f = _decode_frame_floats(
                last_raw,
                fmt_info["channels"],
                fmt_info["container_bits"],
                fmt_info["audio_format"],
            )
            if first_f is not None and last_f is not None:
                first_peak = max((abs(x) for x in first_f), default=0.0)
                last_peak = max((abs(x) for x in last_f), default=0.0)
                loop_seam_delta = max(
                    (abs(a - b) for a, b in zip(first_f, last_f)),
                    default=0.0,
                )

    return {
        "audio_format": fmt_info["audio_format"],
        "sample_rate": fmt_info["sample_rate"],
        "channels": fmt_info["channels"],
        "bit_depth": fmt_info["bit_depth"],
        "container_bits": fmt_info["container_bits"],
        "block_align": block_align,
        "data_offset": data_offset,
        "data_size": data_size,
        "num_frames": num_frames,
        "duration_sec": dur_sec,
        "loop_seam_max_delta": loop_seam_delta,
        "first_frame_peak": first_peak,
        "last_frame_peak": last_peak,
    }


def _scale_pcm_data(
    raw_data: bytes,
    *,
    audio_format: str,
    container_bits: int,
    gain_lin: float,
) -> bytes:
    """Apply uniform linear gain to PCM or IEEE-float audio bytes with saturation."""
    if audio_format == "pcm" and container_bits == 16:
        arr = array.array("h")
        arr.frombytes(raw_data[: len(raw_data) - (len(raw_data) % 2)])
        if sys.byteorder != "little":
            arr.byteswap()
        for i in range(len(arr)):
            v = int(round(arr[i] * gain_lin))
            if v > 32767:
                v = 32767
            elif v < -32768:
                v = -32768
            arr[i] = v
        if sys.byteorder != "little":
            arr.byteswap()
        return arr.tobytes()

    if audio_format == "pcm" and container_bits == 24:
        n_bytes = len(raw_data) - (len(raw_data) % 3)
        out = bytearray(n_bytes)
        mv = memoryview(raw_data)
        for off in range(0, n_bytes, 3):
            v = mv[off] | (mv[off + 1] << 8) | (mv[off + 2] << 16)
            if v & 0x800000:
                v -= 0x1000000
            sv = int(round(v * gain_lin))
            if sv > 8388607:
                sv = 8388607
            elif sv < -8388608:
                sv = -8388608
            if sv < 0:
                sv += 0x1000000
            out[off] = sv & 0xFF
            out[off + 1] = (sv >> 8) & 0xFF
            out[off + 2] = (sv >> 16) & 0xFF
        return bytes(out)

    if audio_format == "pcm" and container_bits == 32:
        arr_i = array.array("i")
        arr_i.frombytes(raw_data[: len(raw_data) - (len(raw_data) % 4)])
        if sys.byteorder != "little":
            arr_i.byteswap()
        for i in range(len(arr_i)):
            v = int(round(arr_i[i] * gain_lin))
            if v > 2147483647:
                v = 2147483647
            elif v < -2147483648:
                v = -2147483648
            arr_i[i] = v
        if sys.byteorder != "little":
            arr_i.byteswap()
        return arr_i.tobytes()

    if audio_format == "ieee_float" and container_bits == 32:
        arr_f = array.array("f")
        arr_f.frombytes(raw_data[: len(raw_data) - (len(raw_data) % 4)])
        if sys.byteorder != "little":
            arr_f.byteswap()
        for i in range(len(arr_f)):
            arr_f[i] = float(arr_f[i] * gain_lin)
        if sys.byteorder != "little":
            arr_f.byteswap()
        return arr_f.tobytes()

    raise ValueError(
        f"unsupported WAV sample format for loudness scaling: {audio_format} {container_bits}-bit"
    )


def scale_wav_file_in_place(path: Path, gain_db: float) -> None:
    """Scale a WAV file's audio payload by `gain_db` dB atomically, preserving all
    other RIFF chunks and internal dynamic contrast."""
    if not math.isfinite(gain_db) or abs(gain_db) < 1e-6:
        return
    info = inspect_wav_file(path)
    gain_lin = 10.0 ** (gain_db / 20.0)

    full = bytearray(path.read_bytes())
    start = info["data_offset"]
    end = start + info["data_size"]
    scaled = _scale_pcm_data(
        bytes(full[start:end]),
        audio_format=info["audio_format"],
        container_bits=info["container_bits"],
        gain_lin=gain_lin,
    )
    full[start : start + len(scaled)] = scaled

    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(full)
    os.replace(tmp, path)
