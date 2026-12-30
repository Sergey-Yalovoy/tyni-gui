"""Thread-safe JSON-lines client for offline sherpa-onnx ASR (Parakeet v3 / GigaAM v3)."""

from __future__ import annotations

import base64
import json
import threading
from pathlib import Path
from typing import Any, Callable

from .diarization.client import find_diarize_python
from .subtitles_model import format_srt_timestamp
from .worker_client import JsonLinesWorkerClient


class SherpaAsrCancelledError(Exception):
    """Raised when an active sherpa-onnx ASR run is cancelled by the user."""


def _format_vtt_ts(secs: float) -> str:
    return format_srt_timestamp(secs).replace(",", ".")


def format_words_output(
    fmt: str,
    text: str,
    words: list[dict[str, Any]],
    duration: float,
    lang: str = "auto",
) -> str:
    """Render sherpa-onnx ASR result into `txt`, `srt`, `vtt`, or `json` (verbose_json)."""
    norm = (fmt or "txt").strip().lower()
    if norm == "json":
        payload = {
            "task": "transcribe",
            "language": lang,
            "duration": round(float(duration), 3),
            "text": text,
            "words": words,
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)

    if norm in ("srt", "vtt"):
        cues: list[tuple[float, float, str]] = []
        buf: list[dict[str, Any]] = []

        def _flush() -> None:
            if not buf:
                return
            body = " ".join(str(w.get("word", w.get("text", ""))).strip() for w in buf).strip()
            if body:
                s = max(0.0, float(buf[0].get("start", 0.0)))
                e = max(s + 0.1, float(buf[-1].get("end", s)))
                cues.append((s, e, body))
            buf.clear()

        for w in words:
            tok = str(w.get("word", w.get("text", ""))).strip()
            if not tok:
                continue
            if buf:
                fs = float(buf[0].get("start", 0.0))
                ce = float(w.get("end", fs))
                if len(buf) >= 10 or (ce - fs) > 4.0:
                    _flush()
            buf.append(w)
            if tok.endswith((".", "!", "?")):
                _flush()
        _flush()

        if norm == "srt":
            return "\n".join(
                f"{i}\n{format_srt_timestamp(s)} --> {format_srt_timestamp(e)}\n{body}\n"
                for i, (s, e, body) in enumerate(cues, start=1)
            )
        blocks = ["WEBVTT\n"]
        blocks.extend(f"{_format_vtt_ts(s)} --> {_format_vtt_ts(e)}\n{body}\n" for s, e, body in cues)
        return "\n".join(blocks)

    return text


class SherpaAsrClient:
    """Thread-safe JSON-lines client for the isolated sherpa-onnx ASR worker."""

    def __init__(
        self,
        models_dir: Path | str,
        venv_dir: Path | str,
        threads: int = 4,
        worker_module: str = "tyni_gui.sherpa_asr_worker",
    ) -> None:
        self._models_dir = str(Path(models_dir).expanduser())
        self._threads = max(1, int(threads))
        self._worker = JsonLinesWorkerClient(
            venv_dir=venv_dir,
            fallback_module="sherpa_onnx",
            worker_module=worker_module,
            env_builder=lambda: {
                "TYNI_ASR_MODELS_DIR": self._models_dir,
                "TYNI_ASR_THREADS": str(self._threads),
            },
            label="sherpa ASR worker",
            missing_venv_hint="run ./scripts/install-asr-models.sh",
            cancel_exc_cls=SherpaAsrCancelledError,
        )

    def update_config(
        self,
        models_dir: Path | str,
        venv_dir: Path | str,
        threads: int = 4,
    ) -> None:
        new_models = str(Path(models_dir).expanduser())
        new_threads = max(1, int(threads))
        with self._worker.lock:
            changed = (
                new_models != self._models_dir
                or new_threads != self._threads
                or self._worker.set_venv_dir_locked(venv_dir)
            )
            self._models_dir = new_models
            self._threads = new_threads
            if changed:
                self._worker.reset_proc_locked()

    def is_available(self) -> bool:
        _, ok = find_diarize_python(self._worker.venv_dir)
        return ok

    def status(self) -> dict[str, Any]:
        if not self.is_available():
            return {
                "available": False,
                "parakeet_v3_ready": False,
                "gigaam_v3_ready": False,
                "error": "Среда sherpa-onnx не установлена",
            }
        try:
            resp = self._worker.request({"cmd": "ping"})
            return {
                "available": True,
                "parakeet_v3_ready": bool(resp.get("parakeet_v3_ready", False)),
                "gigaam_v3_ready": bool(resp.get("gigaam_v3_ready", False)),
                "error": None,
            }
        except Exception as exc:
            return {
                "available": True,
                "parakeet_v3_ready": False,
                "gigaam_v3_ready": False,
                "error": str(exc),
            }

    def transcribe_pcm(
        self,
        engine: str,
        pcm_f32_bytes: bytes,
        sample_rate: int = 16_000,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        if cancel_event is not None and cancel_event.is_set():
            raise SherpaAsrCancelledError("cancelled before refine")
        b64 = base64.b64encode(pcm_f32_bytes).decode("ascii")
        return self._worker.request(
            {
                "cmd": "transcribe_pcm",
                "engine": engine,
                "pcm_b64": b64,
                "sample_rate": int(sample_rate),
            },
            cancel_event=cancel_event,
        )

    def transcribe_file(
        self,
        engine: str,
        path: Path | str,
        on_progress: Callable[[float], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        if cancel_event is not None and cancel_event.is_set():
            raise SherpaAsrCancelledError("cancelled before transcription")
        return self._worker.request(
            {
                "cmd": "transcribe_file",
                "engine": engine,
                "path": str(Path(path).expanduser()),
            },
            on_progress=on_progress,
            cancel_event=cancel_event,
        )

    def close(self) -> None:
        self._worker.close()
