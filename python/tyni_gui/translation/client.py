from __future__ import annotations

from pathlib import Path
from typing import Any

from ..worker_client import JsonLinesWorkerClient, find_venv_python
from .formats import detect_text_lang_heuristic


def find_worker_python(venv_dir: Path | str | None = None) -> tuple[str, bool]:
    """Return `(python_executable, available)` for the Argos Translate worker."""
    return find_venv_python(venv_dir, "argostranslate")


class ArgosTranslationClient:
    """Thread-safe JSON-lines client for the isolated offline Argos Translate worker."""

    def __init__(
        self,
        packages_dir: Path | str,
        venv_dir: Path | str,
        compute_type: str = "int8",
        worker_module: str = "tyni_gui.translation.worker",
        exclude_langs: list[str] | None = None,
    ) -> None:
        self._packages_dir = str(Path(packages_dir).expanduser())
        self._compute_type = compute_type.strip() or "int8"
        self._exclude_langs = [str(x).strip().lower() for x in (exclude_langs or []) if str(x).strip()]
        self._worker = JsonLinesWorkerClient(
            venv_dir=venv_dir,
            fallback_module="argostranslate",
            worker_module=worker_module,
            env_builder=lambda: {
                "ARGOS_PACKAGES_DIR": self._packages_dir,
                "ARGOS_COMPUTE_TYPE": self._compute_type,
                "ARGOS_CHUNK_TYPE": "MINISBD",
                "ARGOS_STANZA_AVAILABLE": "0",
                "ARGOS_DEVICE_TYPE": "cpu",
            },
            label="translation worker",
            missing_venv_hint="run ./scripts/install-translate.sh",
        )

    def update_config(
        self,
        packages_dir: Path | str,
        venv_dir: Path | str,
        compute_type: str = "int8",
        exclude_langs: list[str] | None = None,
    ) -> None:
        new_pkg = str(Path(packages_dir).expanduser())
        new_ct = compute_type.strip() or "int8"
        with self._worker.lock:
            changed = (
                new_pkg != self._packages_dir
                or new_ct != self._compute_type
                or self._worker.set_venv_dir_locked(venv_dir)
            )
            self._packages_dir = new_pkg
            self._compute_type = new_ct
            if exclude_langs is not None:
                self._exclude_langs = [str(x).strip().lower() for x in exclude_langs if str(x).strip()]
            if changed:
                self._worker.reset_proc_locked()

    def is_available(self) -> bool:
        _, ok = find_worker_python(self._worker.venv_dir)
        return ok

    def status(self) -> dict[str, Any]:
        if not self.is_available():
            return {
                "available": False,
                "installed_pairs": [],
                "error": "Офлайн-среда argostranslate не установлена",
            }
        try:
            resp = self._worker.request({"cmd": "ping"})
            return {
                "available": True,
                "installed_pairs": resp.get("installed_pairs", []),
                "error": None,
            }
        except Exception as exc:
            return {
                "available": True,
                "installed_pairs": [],
                "error": str(exc),
            }

    def translate(self, text: str, from_lang: str, to_lang: str) -> str:
        clean = text.strip()
        if not clean:
            return text
        src = self._resolve_source_lang(clean, from_lang, to_lang)
        dst = (to_lang or "ru").strip().lower()
        if src == dst:
            return text
        resp = self._worker.request(
            {
                "cmd": "translate",
                "text": text,
                "from": src,
                "to": dst,
            }
        )
        return str(resp.get("text", text))

    def translate_batch(self, texts: list[str], from_lang: str, to_lang: str) -> list[str]:
        if not texts:
            return []
        sample = " ".join(t for t in texts[:5] if t.strip())
        src = self._resolve_source_lang(sample, from_lang, to_lang)
        dst = (to_lang or "ru").strip().lower()
        if src == dst:
            return list(texts)
        resp = self._worker.request(
            {
                "cmd": "translate_batch",
                "texts": texts,
                "from": src,
                "to": dst,
            }
        )
        return [str(t) for t in resp.get("texts", texts)]

    def install_pair(self, from_lang: str, to_lang: str) -> list[list[str]]:
        resp = self._worker.request(
            {
                "cmd": "install",
                "from": from_lang.strip().lower(),
                "to": to_lang.strip().lower(),
            }
        )
        return list(resp.get("installed", []))

    def _resolve_source_lang(self, sample_text: str, from_lang: str, to_lang: str) -> str:
        src = (from_lang or "auto").strip().lower()
        dst = (to_lang or "ru").strip().lower()
        if src and src != "auto":
            return src
        fallback = "en" if dst != "en" else "ru"
        return detect_text_lang_heuristic(
            sample_text,
            fallback=fallback,
            exclude_langs=self._exclude_langs,
        )

    def close(self) -> None:
        self._worker.close()
