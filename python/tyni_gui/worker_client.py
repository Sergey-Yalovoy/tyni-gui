"""Shared JSON-lines subprocess worker client for isolated Python runtimes."""

from __future__ import annotations

import importlib.util
import json
import os
import select
import signal
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable


def find_venv_python(
    venv_dir: Path | str | None,
    fallback_module: str,
) -> tuple[str, bool]:
    """Return `(python_executable, available)` for an isolated venv or current interpreter."""
    if venv_dir is not None:
        candidate = Path(venv_dir).expanduser() / "bin" / "python"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate), True
    if fallback_module and importlib.util.find_spec(fallback_module) is not None:
        return sys.executable, True
    return "", False


class JsonLinesWorkerClient:
    """Thread-safe JSON-lines RPC client managing a persistent child Python process."""

    def __init__(
        self,
        *,
        venv_dir: Path | str,
        fallback_module: str,
        worker_module: str,
        env_builder: Callable[[], dict[str, str]] | None = None,
        label: str = "worker",
        missing_venv_hint: str = "",
        cancel_exc_cls: type[Exception] | None = None,
    ) -> None:
        self._venv_dir = str(Path(venv_dir).expanduser())
        self._fallback_module = fallback_module
        self._worker_module = worker_module
        self._env_builder = env_builder
        self._label = label
        self._missing_venv_hint = missing_venv_hint
        self._cancel_exc_cls = cancel_exc_cls or RuntimeError
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._stderr_file: Any = None
        self._stdout_buf = bytearray()
        self._seq = 0

    @property
    def lock(self) -> threading.Lock:
        return self._lock

    @property
    def venv_dir(self) -> str:
        return self._venv_dir

    def set_venv_dir_locked(self, venv_dir: Path | str) -> bool:
        new_venv = str(Path(venv_dir).expanduser())
        changed = new_venv != self._venv_dir
        self._venv_dir = new_venv
        return changed

    def is_available(self) -> bool:
        _, ok = find_venv_python(self._venv_dir, self._fallback_module)
        return ok

    def reset_proc_locked(self) -> None:
        self._stop_proc_locked()

    def _ensure_proc_locked(self) -> subprocess.Popen[bytes]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        py_bin, ok = find_venv_python(self._venv_dir, self._fallback_module)
        if not ok or not py_bin:
            msg = f"{self._label} venv not found"
            if self._missing_venv_hint:
                msg = f"{msg}; {self._missing_venv_hint}"
            raise RuntimeError(msg)

        # This module lives in <repo>/python/tyni_gui/worker_client.py -> parents[1] is <repo>/python.
        python_root = str(Path(__file__).resolve().parents[1])
        env = os.environ.copy()
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{python_root}:{existing_pp}" if existing_pp else python_root
        if self._env_builder is not None:
            env.update(self._env_builder())

        stderr_f = tempfile.TemporaryFile()
        try:
            proc = subprocess.Popen(
                [py_bin, "-u", "-m", self._worker_module],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr_f,
                bufsize=0,
                env=env,
                start_new_session=True,
            )
        except Exception:
            try:
                stderr_f.close()
            except Exception:
                pass
            raise
        self._proc = proc
        self._stderr_file = stderr_f
        self._stdout_buf.clear()
        return self._proc

    def _read_stderr_locked(self) -> str:
        stderr_f = self._stderr_file
        if stderr_f is None:
            return ""
        try:
            stderr_f.seek(0)
            data = stderr_f.read()
            if len(data) > 4096:
                data = data[-4096:]
            return data.decode("utf-8", errors="replace").strip()
        except Exception:
            return ""

    def _readline_locked(
        self,
        proc: subprocess.Popen[bytes],
        cancel_event: threading.Event | None,
    ) -> str:
        stdout = proc.stdout
        if stdout is None:
            return ""
        fd = stdout.fileno()
        while True:
            nl = self._stdout_buf.find(b"\n")
            if nl != -1:
                raw = bytes(self._stdout_buf[: nl + 1])
                del self._stdout_buf[: nl + 1]
                return raw.decode("utf-8", errors="replace")
            if cancel_event is not None and cancel_event.is_set():
                self._stop_proc_locked(force=True)
                raise self._cancel_exc_cls(f"cancelled during {self._label}")
            ready, _, _ = select.select([fd], [], [], 0.2)
            if not ready:
                if proc.poll() is not None:
                    if self._stdout_buf:
                        raw = bytes(self._stdout_buf)
                        self._stdout_buf.clear()
                        return raw.decode("utf-8", errors="replace")
                    return ""
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                if self._stdout_buf:
                    raw = bytes(self._stdout_buf)
                    self._stdout_buf.clear()
                    return raw.decode("utf-8", errors="replace")
                return ""
            self._stdout_buf.extend(chunk)

    def request(
        self,
        payload: dict[str, Any],
        on_progress: Callable[[float], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if cancel_event is not None and cancel_event.is_set():
                raise self._cancel_exc_cls(f"cancelled before {self._label}")
            proc = self._ensure_proc_locked()
            self._seq += 1
            req = dict(payload)
            req["id"] = self._seq
            if proc.stdin is None or proc.stdout is None:
                self._stop_proc_locked(force=True)
                raise RuntimeError(f"{self._label} pipes closed")
            try:
                proc.stdin.write((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
                proc.stdin.flush()
            except Exception as exc:
                self._stop_proc_locked(force=True)
                raise RuntimeError(f"{self._label} write error: {exc}") from exc

            while True:
                if cancel_event is not None and cancel_event.is_set():
                    self._stop_proc_locked(force=True)
                    raise self._cancel_exc_cls(f"cancelled during {self._label}")
                try:
                    line = self._readline_locked(proc, cancel_event)
                except self._cancel_exc_cls:
                    raise
                except Exception as exc:
                    self._stop_proc_locked(force=True)
                    raise RuntimeError(f"{self._label} read error: {exc}") from exc
                if not line:
                    err_text = self._read_stderr_locked()
                    self._stop_proc_locked(force=True)
                    raise RuntimeError(err_text or f"{self._label} exited unexpectedly")
                try:
                    resp = json.loads(line)
                except json.JSONDecodeError as exc:
                    self._stop_proc_locked(force=True)
                    raise RuntimeError(f"invalid response from {self._label}: {exc}") from exc
                if resp.get("type") == "progress":
                    if cancel_event is not None and cancel_event.is_set():
                        self._stop_proc_locked(force=True)
                        raise self._cancel_exc_cls(f"cancelled during {self._label}")
                    if on_progress is not None:
                        on_progress(float(resp.get("fraction", 0.0)))
                    continue
                if not resp.get("ok"):
                    raise RuntimeError(str(resp.get("error", f"{self._label} failed")))
                return resp

    def _stop_proc_locked(self, force: bool = False) -> None:
        proc = self._proc
        self._proc = None
        stderr_f = self._stderr_file
        self._stderr_file = None
        self._stdout_buf.clear()
        if proc is not None:
            if proc.poll() is None:
                if not force:
                    try:
                        if proc.stdin is not None:
                            proc.stdin.write((json.dumps({"id": 0, "cmd": "quit"}) + "\n").encode("utf-8"))
                            proc.stdin.flush()
                        proc.wait(timeout=1.5)
                    except Exception:
                        pass
                if proc.poll() is None:
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                    except OSError:
                        try:
                            proc.terminate()
                        except Exception:
                            pass
                    try:
                        proc.wait(timeout=1.0)
                    except Exception:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except OSError:
                            try:
                                proc.kill()
                            except Exception:
                                pass
                        try:
                            proc.wait(timeout=1.0)
                        except Exception:
                            pass
            for pipe in (proc.stdin, proc.stdout):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass
        if stderr_f is not None:
            try:
                stderr_f.close()
            except Exception:
                pass

    def close(self) -> None:
        with self._lock:
            self._stop_proc_locked()
