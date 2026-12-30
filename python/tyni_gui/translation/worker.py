"""Persistent JSON-lines subprocess worker for offline Argos Translate (CTranslate2).

Intended to run inside the isolated translate venv (`~/.local/share/tyni-gui/translate-venv`).
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import types
from pathlib import Path
from typing import Any

# Keep real stdout exclusively for JSON-lines protocol messages.
_PROTO_OUT = sys.stdout
sys.stdout = sys.stderr

os.environ.setdefault("ARGOS_CHUNK_TYPE", "MINISBD")
os.environ.setdefault("ARGOS_STANZA_AVAILABLE", "0")
os.environ.setdefault("ARGOS_DEVICE_TYPE", "cpu")
os.environ.setdefault("ARGOS_COMPUTE_TYPE", "int8")
_pkgs_dir = os.environ.get("ARGOS_PACKAGES_DIR")
if _pkgs_dir:
    Path(_pkgs_dir).mkdir(parents=True, exist_ok=True)

# Avoid pulling ~3 GiB of PyTorch/CUDA just for argostranslate/sbd.py's unused top-level import.
if importlib.util.find_spec("stanza") is None:
    sys.modules.setdefault("stanza", types.ModuleType("stanza"))

import argostranslate.package as argos_package  # noqa: E402
import argostranslate.translate as argos_translate  # noqa: E402

_tx_cache: dict[tuple[str, str], Any] = {}


def _write_response(payload: dict[str, Any]) -> None:
    _PROTO_OUT.write(json.dumps(payload, ensure_ascii=False) + "\n")
    _PROTO_OUT.flush()


def _installed_pairs() -> list[dict[str, str]]:
    pairs: list[dict[str, str]] = []
    for pkg in argos_package.get_installed_packages():
        pairs.append(
            {
                "from": str(pkg.from_code),
                "to": str(pkg.to_code),
                "name": str(getattr(pkg, "name", f"{pkg.from_code} -> {pkg.to_code}")),
            }
        )
    return pairs


def _get_translation(from_code: str, to_code: str) -> Any:
    key = (from_code, to_code)
    cached = _tx_cache.get(key)
    if cached is not None:
        return cached

    langs = argos_translate.get_installed_languages()
    src = next((l for l in langs if l.code == from_code), None)
    dst = next((l for l in langs if l.code == to_code), None)
    if src is None or dst is None:
        raise RuntimeError(f"Translation pair {from_code}->{to_code} is not installed")
    tx = src.get_translation(dst)
    if tx is None:
        raise RuntimeError(f"No translation route found for {from_code}->{to_code}")
    _tx_cache[key] = tx
    return tx


def _install_pair(from_code: str, to_code: str) -> list[list[str]]:
    argos_package.update_package_index()
    available = argos_package.get_available_packages()

    direct = [p for p in available if p.from_code == from_code and p.to_code == to_code]
    targets = direct[:1]
    if not targets and from_code != "en" and to_code != "en":
        leg1 = [p for p in available if p.from_code == from_code and p.to_code == "en"]
        leg2 = [p for p in available if p.from_code == "en" and p.to_code == to_code]
        if leg1 and leg2:
            targets = [leg1[0], leg2[0]]
    if not targets:
        raise RuntimeError(f"No Argos package available for {from_code}->{to_code}")

    installed: list[list[str]] = []
    existing = {(p.from_code, p.to_code) for p in argos_package.get_installed_packages()}
    for pkg in targets:
        if (pkg.from_code, pkg.to_code) in existing:
            installed.append([pkg.from_code, pkg.to_code])
            continue
        pkg_path = pkg.download()
        argos_package.install_from_path(pkg_path)
        installed.append([pkg.from_code, pkg.to_code])
    _tx_cache.clear()
    if hasattr(argos_translate.get_installed_languages, "cache_clear"):
        argos_translate.get_installed_languages.cache_clear()
    return installed


def main() -> int:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        req_id: Any = None
        try:
            req = json.loads(line)
            req_id = req.get("id")
            cmd = str(req.get("cmd", "")).strip()

            if cmd == "ping":
                pairs = [[p["from"], p["to"]] for p in _installed_pairs()]
                _write_response({"id": req_id, "ok": True, "installed_pairs": pairs})
            elif cmd == "translate":
                text = str(req.get("text", ""))
                from_code = str(req.get("from", "")).strip().lower()
                to_code = str(req.get("to", "")).strip().lower()
                if not text.strip() or from_code == to_code:
                    _write_response({"id": req_id, "ok": True, "text": text})
                else:
                    tx = _get_translation(from_code, to_code)
                    _write_response({"id": req_id, "ok": True, "text": tx.translate(text)})
            elif cmd == "translate_batch":
                texts = [str(t) for t in req.get("texts", [])]
                from_code = str(req.get("from", "")).strip().lower()
                to_code = str(req.get("to", "")).strip().lower()
                if from_code == to_code:
                    _write_response({"id": req_id, "ok": True, "texts": texts})
                else:
                    tx = _get_translation(from_code, to_code)
                    out = [tx.translate(t) if t.strip() else t for t in texts]
                    _write_response({"id": req_id, "ok": True, "texts": out})
            elif cmd == "install":
                from_code = str(req.get("from", "")).strip().lower()
                to_code = str(req.get("to", "")).strip().lower()
                installed = _install_pair(from_code, to_code)
                _write_response({"id": req_id, "ok": True, "installed": installed})
            elif cmd == "quit":
                _write_response({"id": req_id, "ok": True})
                return 0
            else:
                _write_response({"id": req_id, "ok": False, "error": f"unknown command: {cmd}"})
        except Exception as exc:
            _write_response({"id": req_id, "ok": False, "error": str(exc)})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
