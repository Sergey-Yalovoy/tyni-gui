from __future__ import annotations

import logging
import math
import re
import shutil
import struct
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from typing import Any, Callable

from gi.repository import GLib

log = logging.getLogger(__name__)

SAMPLE_RATE = 16_000
CHUNK_SAMPLES = 1_600  # 100 ms
CHUNK_BYTES = CHUNK_SAMPLES * 4  # f32 mono

MIC_NOISE_FILTER_OPTIONS: list[tuple[str, str]] = [
    ("webrtc_moderate", "WebRTC: умеренный (вентилятор + авто-громкость)"),
    ("webrtc_low", "WebRTC: лёгкий"),
    ("highpass", "Только срез гула (high-pass 80 Гц)"),
    ("off", "Выключен"),
]
_VALID_NOISE_FILTERS = {code for code, _ in MIC_NOISE_FILTER_OPTIONS}

_WPCTL_NODE_RE = re.compile(r"^[│├└─\s]*(\*)?\s*(\d+)\.\s+(.+?)(?:\s+\[.*\])?\s*$")


@dataclass(frozen=True)
class AudioDevice:
    node_id: str
    name: str
    kind: str  # "sink" | "source"
    is_default: bool = False


def parse_wpctl_status(output: str) -> tuple[list[AudioDevice], list[AudioDevice]]:
    """Parse Audio Sinks and Sources from `wpctl status` output."""
    sinks: list[AudioDevice] = []
    sources: list[AudioDevice] = []
    in_audio = False
    section: str | None = None

    for raw_line in output.splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()
        if not stripped:
            continue
        if line and not line[0].isspace() and line[0] not in "│├└":
            if stripped == "Audio":
                in_audio = True
                section = None
                continue
            if in_audio:
                break
            continue
        if not in_audio:
            continue
        if "Sinks:" in stripped:
            section = "sink"
            continue
        if "Sources:" in stripped:
            section = "source"
            continue
        if any(hdr in stripped for hdr in ("Devices:", "Filters:", "Streams:")):
            section = None
            continue
        if section is None:
            continue
        m = _WPCTL_NODE_RE.match(line)
        if not m:
            continue
        is_default = bool(m.group(1))
        node_id = m.group(2)
        name = m.group(3).strip()
        dev = AudioDevice(node_id=node_id, name=name, kind=section, is_default=is_default)
        if section == "sink":
            sinks.append(dev)
        else:
            sources.append(dev)

    return sinks, sources


def parse_pactl_short(output: str, kind: str) -> list[AudioDevice]:
    """Parse tab-separated output from `pactl list short sinks|sources`."""
    devices: list[AudioDevice] = []
    for raw_line in output.splitlines():
        parts = raw_line.strip().split("\t")
        if len(parts) < 2:
            continue
        node_id, name = parts[0].strip(), parts[1].strip()
        if not node_id or not name:
            continue
        devices.append(AudioDevice(node_id=node_id, name=name, kind=kind, is_default=False))
    return devices


def list_pipewire_devices() -> tuple[list[AudioDevice], list[AudioDevice]]:
    """Enumerate PipeWire audio sinks and sources via `wpctl`, falling back to `pactl`."""
    try:
        res = subprocess.run(
            ["wpctl", "status"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            sinks, sources = parse_wpctl_status(res.stdout)
            if sinks or sources:
                return sinks, sources
    except Exception:
        pass

    sinks: list[AudioDevice] = []
    sources: list[AudioDevice] = []
    for kind, cmd in (
        ("sink", ["pactl", "list", "short", "sinks"]),
        ("source", ["pactl", "list", "short", "sources"]),
    ):
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                parsed = parse_pactl_short(res.stdout, kind)
                if kind == "sink":
                    sinks = parsed
                else:
                    sources = parsed
        except Exception:
            pass
    return sinks, sources


def build_pw_record_cmd(target: str | None = None, capture_sink: bool = False) -> list[str]:
    cmd = [
        "pw-record",
        "--rate",
        str(SAMPLE_RATE),
        "--channels",
        "1",
        "--format",
        "f32",
        "--raw",
    ]
    if capture_sink:
        cmd.extend(["-P", "stream.capture.sink=true"])
    if target:
        cmd.extend(["--target", str(target)])
    cmd.append("-")
    return cmd


def build_capture_cmd(
    target: str | None = None,
    capture_sink: bool = False,
    noise_filter: str = "off",
) -> list[str]:
    """Build audio capture command; applies fan-noise filtering strictly to microphones."""
    mode = (noise_filter or "off").strip().lower()
    if mode not in _VALID_NOISE_FILTERS:
        mode = "off"
    if capture_sink or mode == "off" or shutil.which("gst-launch-1.0") is None:
        return build_pw_record_cmd(target=target, capture_sink=capture_sink)

    cmd = ["gst-launch-1.0", "-q", "pipewiresrc", "do-timestamp=true"]
    if target:
        cmd.append(f"target-object={target}")
    cmd.extend(["!", "audioconvert", "!", "audioresample"])
    if mode == "highpass":
        cmd.extend(
            [
                "!",
                f"audio/x-raw,format=F32LE,layout=interleaved,rate={SAMPLE_RATE},channels=1",
                "!",
                "audiocheblimit",
                "mode=high-pass",
                "cutoff=80",
                "poles=4",
                "!",
                "fdsink",
                "fd=1",
            ]
        )
    else:
        level = "low" if mode == "webrtc_low" else "moderate"
        cmd.extend(
            [
                "!",
                f"audio/x-raw,format=S16LE,layout=interleaved,rate={SAMPLE_RATE},channels=1",
                "!",
                "webrtcdsp",
                "echo-cancel=false",
                "high-pass-filter=true",
                "noise-suppression=true",
                f"noise-suppression-level={level}",
                "gain-control=true",
                "!",
                "audioconvert",
                "!",
                f"audio/x-raw,format=F32LE,layout=interleaved,rate={SAMPLE_RATE},channels=1",
                "!",
                "fdsink",
                "fd=1",
            ]
        )
    return cmd


def compute_rms(pcm_f32_le: bytes) -> float:
    count = len(pcm_f32_le) // 4
    if count == 0:
        return 0.0
    samples = struct.unpack(f"<{count}f", pcm_f32_le[: count * 4])
    acc = 0.0
    for s in samples:
        acc += s * s
    return min(1.0, math.sqrt(acc / count))


class PipeWireRecorder:
    """Captures 16 kHz mono f32 PCM via `pw-record` and delivers chunks on GLib main loop."""

    def __init__(
        self,
        on_chunk: Callable[[bytes, float], None],
        on_error: Callable[[str], None] | None = None,
        target: str | None = None,
        capture_sink: bool = False,
        noise_filter: str = "off",
    ) -> None:
        self._on_chunk = on_chunk
        self._on_error = on_error
        self._target = target
        self._capture_sink = capture_sink
        self._noise_filter = noise_filter
        self._proc: subprocess.Popen[bytes] | None = None
        self._stderr_file: Any = None
        self._stderr_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()

    def set_noise_filter(self, noise_filter: str) -> None:
        self._noise_filter = noise_filter

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self) -> None:
        if self.is_running:
            return
        stop_event = threading.Event()
        self._stop_event = stop_event
        cmd = build_capture_cmd(
            target=self._target,
            capture_sink=self._capture_sink,
            noise_filter=self._noise_filter,
        )

        stderr_f: Any = None
        proc: subprocess.Popen[bytes] | None = None
        try:
            stderr_f = tempfile.TemporaryFile()
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=stderr_f,
                bufsize=0,
            )
            self._proc = proc
            with self._stderr_lock:
                self._stderr_file = stderr_f
        except Exception as exc:
            if stderr_f is not None:
                try:
                    stderr_f.close()
                except Exception:
                    pass
            if self._on_error:
                GLib.idle_add(self._on_error, f"Failed to start pw-record: {exc}")
            return

        thread = threading.Thread(
            target=self._read_loop,
            args=(proc, stop_event, stderr_f),
            name="pw-record-reader",
            daemon=True,
        )
        self._thread = thread
        thread.start()

    def _read_loop(
        self,
        proc: subprocess.Popen[bytes],
        stop_event: threading.Event,
        stderr_f: Any,
    ) -> None:
        if proc.stdout is None:
            return
        buf = bytearray()
        while not stop_event.is_set():
            try:
                data = proc.stdout.read(CHUNK_BYTES)
            except Exception as exc:
                if not stop_event.is_set() and self._on_error:
                    GLib.idle_add(self._on_error, f"Audio read error: {exc}")
                break
            if not data:
                if not stop_event.is_set() and proc.poll() not in (None, 0):
                    stderr = b""
                    with self._stderr_lock:
                        if stderr_f is not None and not getattr(stderr_f, "closed", False):
                            try:
                                stderr_f.seek(0)
                                stderr = stderr_f.read()
                                if len(stderr) > 4096:
                                    stderr = stderr[-4096:]
                            except Exception:
                                pass
                    if self._on_error:
                        msg = stderr.decode("utf-8", errors="replace").strip() or f"pw-record exited ({proc.returncode})"
                        GLib.idle_add(self._on_error, msg)
                break
            buf.extend(data)
            while len(buf) >= CHUNK_BYTES:
                chunk = bytes(buf[:CHUNK_BYTES])
                del buf[:CHUNK_BYTES]
                rms = compute_rms(chunk)
                GLib.idle_add(self._emit_chunk, chunk, rms, stop_event)
        if buf and not stop_event.is_set():
            aligned = (len(buf) // 4) * 4
            if aligned > 0:
                chunk = bytes(buf[:aligned])
                GLib.idle_add(self._emit_chunk, chunk, compute_rms(chunk), stop_event)

    def _emit_chunk(self, chunk: bytes, rms: float, stop_event: threading.Event) -> bool:
        if not stop_event.is_set():
            self._on_chunk(chunk, rms)
        return GLib.SOURCE_REMOVE

    def stop(self) -> None:
        self._stop_event.set()
        proc = self._proc
        self._proc = None
        reader_thread = self._thread
        self._thread = None
        with self._stderr_lock:
            stderr_f = self._stderr_file
            self._stderr_file = None

        if proc is None and stderr_f is None:
            return

        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
            except Exception:
                pass

        def _reap() -> None:
            if proc is not None:
                try:
                    if proc.poll() is None:
                        try:
                            proc.wait(timeout=1.0)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait(timeout=1.0)
                except Exception:
                    pass
            if reader_thread is not None and reader_thread is not threading.current_thread():
                reader_thread.join(timeout=0.5)
            if proc is not None and proc.stdout is not None:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
            if stderr_f is not None:
                try:
                    stderr_f.close()
                except Exception:
                    pass

        threading.Thread(target=_reap, name="pw-record-reaper", daemon=True).start()
