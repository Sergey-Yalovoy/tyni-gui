"""Stdlib + numpy audio decoder shared by isolated Python subprocess workers."""

from __future__ import annotations

import subprocess
import wave
from pathlib import Path

import numpy as np


def _bytes_to_f32(raw: bytes) -> np.ndarray:
    aligned = (len(raw) // 4) * 4
    if aligned == 0:
        return np.empty(0, dtype=np.float32)
    return np.frombuffer(raw[:aligned], dtype="<f4")


def decode_audio_16k_f32(path: Path) -> np.ndarray:
    """Decode arbitrary audio/video file to 16 kHz mono float32 PCM.

    Fast path handles uncompressed 16 kHz mono 16-bit WAV in-process; otherwise
    uses `gst-launch-1.0` with an `ffmpeg` fallback.
    """
    if path.suffix.lower() == ".wav":
        try:
            with wave.open(str(path), "rb") as wf:
                if wf.getnchannels() == 1 and wf.getframerate() == 16_000 and wf.getsampwidth() == 2:
                    raw = wf.readframes(wf.getnframes())
                    return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
        except Exception:
            pass

    gst_err = ""
    try:
        res = subprocess.run(
            [
                "gst-launch-1.0",
                "-q",
                "filesrc",
                f"location={path}",
                "!",
                "decodebin",
                "!",
                "audioconvert",
                "!",
                "audioresample",
                "!",
                "audio/x-raw,format=F32LE,rate=16000,channels=1",
                "!",
                "fdsink",
                "fd=1",
            ],
            capture_output=True,
            check=False,
        )
        if res.returncode == 0:
            return _bytes_to_f32(res.stdout)
        gst_err = res.stderr.decode("utf-8", errors="replace").strip()
    except OSError as exc:
        gst_err = str(exc)

    ffmpeg_err = ""
    try:
        res = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(path),
                "-ac",
                "1",
                "-ar",
                "16000",
                "-f",
                "f32le",
                "-",
            ],
            capture_output=True,
            check=False,
        )
        if res.returncode == 0:
            return _bytes_to_f32(res.stdout)
        ffmpeg_err = res.stderr.decode("utf-8", errors="replace").strip()
    except OSError as exc:
        ffmpeg_err = str(exc)

    detail = gst_err[:120] or ffmpeg_err[:120] or "no decoder succeeded"
    raise RuntimeError(f"Audio decode failed for {path.name}: {detail}")
