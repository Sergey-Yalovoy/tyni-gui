"""Parallel streaming audio recorder for live subtitles via GStreamer."""

from __future__ import annotations

import logging
import subprocess
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import numpy as np

from .audio import CHUNK_BYTES, SAMPLE_RATE

log = logging.getLogger(__name__)

RECORD_FORMAT_OPTIONS: list[tuple[str, str]] = [
    ("ogg", "OGG (Opus, компактный)"),
    ("mp3", "MP3"),
    ("flac", "FLAC (без потерь)"),
    ("wav", "WAV"),
]

_VALID_FORMATS = {code for code, _ in RECORD_FORMAT_OPTIONS}


def _normalize_format(fmt: str) -> str:
    norm = (fmt or "ogg").strip().lower().lstrip(".")
    return norm if norm in _VALID_FORMATS else "ogg"


def build_gst_record_cmd(
    dest_path: Path,
    fmt: str = "ogg",
    sample_rate: int = SAMPLE_RATE,
) -> list[str]:
    f = _normalize_format(fmt)
    if f == "ogg":
        enc = ["opusenc", "bitrate=32000", "audio-type=voice", "!", "oggmux"]
    elif f == "mp3":
        enc = ["lamemp3enc", "target=bitrate", "bitrate=64", "!", "xingmux"]
    elif f == "flac":
        enc = ["flacenc"]
    else:
        enc = ["wavenc"]

    return [
        "gst-launch-1.0",
        "-q",
        "-e",
        "fdsrc",
        "!",
        "rawaudioparse",
        "format=pcm",
        "pcm-format=f32le",
        f"sample-rate={int(sample_rate)}",
        "num-channels=1",
        "!",
        "audioconvert",
        "!",
        "audioresample",
        "!",
        *enc,
        "!",
        "filesink",
        f"location={dest_path}",
    ]


def make_recording_path(
    record_dir: Path | str,
    fmt: str = "ogg",
    now: datetime | None = None,
    reserved: set[Path] | None = None,
) -> Path:
    f = _normalize_format(fmt)
    ts = (now or datetime.now()).strftime("%Y-%m-%d_%H-%M-%S")
    base = Path(record_dir).expanduser()
    candidate = base / f"subtitles_{ts}.{f}"
    counter = 2
    while candidate.exists() or (reserved is not None and candidate in reserved):
        candidate = base / f"subtitles_{ts}_{counter}.{f}"
        counter += 1
    return candidate


class SubtitlesAudioRecorder:
    """Streams live 16 kHz mono float32 PCM (single or mixed dual channel) into an audio file."""

    def __init__(
        self,
        dest_path: Path,
        fmt: str = "ogg",
        channels: list[str] | None = None,
        sample_rate: int = SAMPLE_RATE,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        self._dest_path = Path(dest_path)
        self._fmt = _normalize_format(fmt)
        self._channels = list(channels) if channels else ["system"]
        self._sample_rate = int(sample_rate)
        self._on_error = on_error
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._stderr_file: Any = None
        self._pending: dict[str, bytearray] = {ch: bytearray() for ch in self._channels}
        self._written_bytes = 0
        self._stopped = False

    @property
    def dest_path(self) -> Path:
        return self._dest_path

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self) -> None:
        with self._lock:
            if self._proc is not None:
                return
            self._stopped = False
            self._written_bytes = 0
            for buf in self._pending.values():
                buf.clear()
            stderr_f: Any = None
            try:
                self._dest_path.parent.mkdir(parents=True, exist_ok=True)
                cmd = build_gst_record_cmd(self._dest_path, fmt=self._fmt, sample_rate=self._sample_rate)
                stderr_f = tempfile.TemporaryFile()
                self._proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=stderr_f,
                    bufsize=0,
                )
                self._stderr_file = stderr_f
            except Exception as exc:
                if stderr_f is not None:
                    try:
                        stderr_f.close()
                    except Exception:
                        pass
                self._proc = None
                self._stderr_file = None
                log.warning("failed to start subtitles audio recorder: %s", exc)
                if self._on_error:
                    self._on_error(f"Запись аудио: {exc}")

    def push_chunk(self, channel: str, pcm_f32_bytes: bytes) -> None:
        aligned = (len(pcm_f32_bytes) // 4) * 4
        if aligned <= 0:
            return
        chunk = pcm_f32_bytes[:aligned]
        with self._lock:
            if self._stopped or self._proc is None or self._proc.stdin is None:
                return
            if len(self._channels) <= 1:
                self._write_locked(chunk)
                return

            if channel not in self._pending:
                self._pending[channel] = bytearray()
            self._pending[channel].extend(chunk)
            self._drain_mixed_locked(flush=False)

    def _drain_mixed_locked(self, flush: bool = False) -> None:
        keys = list(self._pending.keys())
        if len(keys) < 2:
            for k in keys:
                if self._pending[k]:
                    self._write_locked(bytes(self._pending[k]))
                    self._pending[k].clear()
            return

        buf_a = self._pending[keys[0]]
        buf_b = self._pending[keys[1]]

        while len(buf_a) >= CHUNK_BYTES and len(buf_b) >= CHUNK_BYTES:
            a = np.frombuffer(bytes(buf_a[:CHUNK_BYTES]), dtype="<f4")
            b = np.frombuffer(bytes(buf_b[:CHUNK_BYTES]), dtype="<f4")
            del buf_a[:CHUNK_BYTES]
            del buf_b[:CHUNK_BYTES]
            mixed = np.clip(a + b, -1.0, 1.0).astype("<f4").tobytes()
            self._write_locked(mixed)

        # Prevent a stalled/paused channel from blocking recording indefinitely.
        max_lag = CHUNK_BYTES * 4
        if not flush:
            if len(buf_a) > max_lag and len(buf_b) < CHUNK_BYTES:
                self._write_locked(bytes(buf_a[:CHUNK_BYTES]))
                del buf_a[:CHUNK_BYTES]
            elif len(buf_b) > max_lag and len(buf_a) < CHUNK_BYTES:
                self._write_locked(bytes(buf_b[:CHUNK_BYTES]))
                del buf_b[:CHUNK_BYTES]
            return

        max_rem = max(len(buf_a), len(buf_b))
        max_rem = (max_rem // 4) * 4
        if max_rem > 0:
            n_samples = max_rem // 4
            out = np.zeros(n_samples, dtype=np.float32)
            if len(buf_a) >= 4:
                la = (len(buf_a) // 4) * 4
                out[: la // 4] += np.frombuffer(bytes(buf_a[:la]), dtype="<f4")
            if len(buf_b) >= 4:
                lb = (len(buf_b) // 4) * 4
                out[: lb // 4] += np.frombuffer(bytes(buf_b[:lb]), dtype="<f4")
            buf_a.clear()
            buf_b.clear()
            self._write_locked(np.clip(out, -1.0, 1.0).astype("<f4").tobytes())

    def _write_locked(self, data: bytes) -> None:
        if not data or self._proc is None or self._proc.stdin is None:
            return
        try:
            self._proc.stdin.write(data)
            self._written_bytes += len(data)
        except Exception as exc:
            log.warning("audio recorder write failed: %s", exc)
            if self._on_error:
                self._on_error(f"Запись аудио: {exc}")
            self._stopped = True

    def _detach_locked(self) -> tuple[subprocess.Popen[bytes] | None, Any, int]:
        proc = self._proc
        self._proc = None
        stderr_f = self._stderr_file
        self._stderr_file = None
        if proc is None:
            return None, None, 0
        if not self._stopped and len(self._channels) >= 2:
            self._drain_mixed_locked(flush=True)
        self._stopped = True
        return proc, stderr_f, self._written_bytes

    def _finalize_detached(
        self,
        proc: subprocess.Popen[bytes],
        stderr_f: Any,
        written: int,
    ) -> Path | None:
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=1.0)

        stderr_text = ""
        if stderr_f is not None:
            try:
                stderr_f.seek(0)
                stderr_text = stderr_f.read().decode("utf-8", errors="replace").strip()
            except Exception:
                pass
            finally:
                try:
                    stderr_f.close()
                except Exception:
                    pass

        if proc.returncode not in (0, None) and stderr_text:
            log.warning("gst-launch recorder exited %s: %s", proc.returncode, stderr_text[:200])
            if self._on_error:
                self._on_error(f"Запись аудио: {stderr_text[:60]}")

        if written == 0 or not self._dest_path.exists() or self._dest_path.stat().st_size == 0:
            try:
                if self._dest_path.exists():
                    self._dest_path.unlink()
            except OSError:
                pass
            return None
        return self._dest_path

    def _close_stdin(self, proc: subprocess.Popen[bytes]) -> None:
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except Exception:
            pass

    def stop(self) -> Path | None:
        with self._lock:
            proc, stderr_f, written = self._detach_locked()
        if proc is None:
            return None
        self._close_stdin(proc)
        return self._finalize_detached(proc, stderr_f, written)

    def stop_async(self, on_done: Callable[[Path | None], None] | None = None) -> threading.Thread | None:
        with self._lock:
            proc, stderr_f, written = self._detach_locked()
        if proc is None:
            if on_done is not None:
                on_done(None)
            return None
        self._close_stdin(proc)

        def _reap() -> None:
            saved = self._finalize_detached(proc, stderr_f, written)
            if on_done is not None:
                on_done(saved)

        thread = threading.Thread(target=_reap, name="gst-recorder-reaper", daemon=True)
        thread.start()
        return thread
