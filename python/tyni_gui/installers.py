"""Helpers for running model/runtime installer scripts with config.toml paths."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from .config import AppConfig


def scripts_dir() -> Path:
    env_dir = os.environ.get("TYNI_SCRIPTS_DIR", "").strip()
    if env_dir:
        candidate = Path(env_dir).expanduser()
        if candidate.is_dir():
            return candidate
    repo_candidate = Path(__file__).resolve().parents[2] / "scripts"
    for candidate in (
        repo_candidate,
        Path("/usr/share/tyni-gui/scripts"),
        Path("/usr/local/share/tyni-gui/scripts"),
    ):
        if candidate.is_dir():
            return candidate
    return repo_candidate


def build_installer_env(cfg: AppConfig) -> dict[str, str]:
    env = os.environ.copy()
    env["TYNI_DIARIZE_VENV"] = str(Path(cfg.diarization.venv_dir).expanduser())
    env["TYNI_DIARIZE_MODELS"] = str(Path(cfg.diarization.models_dir).expanduser())
    env["TYNI_ASR_MODELS"] = str(Path(cfg.asr_refine.models_dir).expanduser())
    env["TYNI_TRANSLATE_VENV"] = str(Path(cfg.translation.venv_dir).expanduser())
    env["TYNI_TRANSLATE_MODELS"] = str(Path(cfg.translation.packages_dir).expanduser())
    return env


def run_install_script(
    script_name: str,
    args: list[str],
    cfg: AppConfig,
    timeout: int = 900,
) -> None:
    script = scripts_dir() / script_name
    if not script.is_file():
        raise RuntimeError(f"Не найден скрипт {script}")
    res = subprocess.run(
        [str(script), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=build_installer_env(cfg),
    )
    if res.returncode != 0:
        tail = (res.stderr or res.stdout).strip().splitlines()
        raise RuntimeError(tail[-1] if tail else f"exit {res.returncode}")
