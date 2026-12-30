"""Thread-safe JSON-lines client for the isolated sherpa-onnx diarization worker."""

from __future__ import annotations

import base64
import threading
from pathlib import Path
from typing import Any, Callable

from ..worker_client import JsonLinesWorkerClient, find_venv_python


class DiarizationCancelledError(Exception):
    """Raised when an active offline diarization run is cancelled by the user."""


def find_diarize_python(venv_dir: Path | str | None = None) -> tuple[str, bool]:
    """Return `(python_executable, available)` for the sherpa-onnx diarization worker."""
    return find_venv_python(venv_dir, "sherpa_onnx")


class DiarizationClient:
    """Thread-safe JSON-lines client for the offline/live sherpa-onnx worker."""

    def __init__(
        self,
        models_dir: Path | str,
        venv_dir: Path | str,
        threads: int = 4,
        worker_module: str = "tyni_gui.diarization.worker",
    ) -> None:
        self._models_dir = str(Path(models_dir).expanduser())
        self._threads = max(1, int(threads))
        self._worker = JsonLinesWorkerClient(
            venv_dir=venv_dir,
            fallback_module="sherpa_onnx",
            worker_module=worker_module,
            env_builder=lambda: {
                "TYNI_DIARIZE_MODELS_DIR": self._models_dir,
                "TYNI_DIARIZE_THREADS": str(self._threads),
            },
            label="diarization worker",
            missing_venv_hint="run ./scripts/install-diarize.sh",
            cancel_exc_cls=DiarizationCancelledError,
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
                "live_ready": False,
                "offline_ready": False,
                "error": "Среда sherpa-onnx не установлена",
            }
        try:
            resp = self._worker.request({"cmd": "ping"})
            return {
                "available": True,
                "live_ready": bool(resp.get("live_ready", False)),
                "offline_ready": bool(resp.get("offline_ready", False)),
                "error": None,
            }
        except Exception as exc:
            return {
                "available": True,
                "live_ready": False,
                "offline_ready": False,
                "error": str(exc),
            }

    def embed_pcm(self, pcm_f32_bytes: bytes, sample_rate: int = 16_000) -> list[float]:
        b64 = base64.b64encode(pcm_f32_bytes).decode("ascii")
        resp = self._worker.request(
            {
                "cmd": "embed",
                "pcm_b64": b64,
                "sample_rate": int(sample_rate),
            }
        )
        return [float(x) for x in resp.get("embedding", [])]

    def diarize_file(
        self,
        path: Path | str,
        num_speakers: int = 0,
        threshold: float = 0.5,
        on_progress: Callable[[float], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> list[dict[str, Any]]:
        if cancel_event is not None and cancel_event.is_set():
            raise DiarizationCancelledError("cancelled before diarization")
        resp = self._worker.request(
            {
                "cmd": "diarize_file",
                "path": str(Path(path).expanduser()),
                "num_speakers": int(num_speakers),
                "threshold": float(threshold),
            },
            on_progress=on_progress,
            cancel_event=cancel_event,
        )
        return list(resp.get("segments", []))

    def close(self) -> None:
        self._worker.close()
