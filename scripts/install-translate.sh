#!/usr/bin/env bash
set -euo pipefail

DATA_DIR="${XDG_DATA_HOME:-${HOME}/.local/share}/tyni-gui"
VENV_DIR="${TYNI_TRANSLATE_VENV:-${DATA_DIR}/translate-venv}"
MODELS_DIR="${TYNI_TRANSLATE_MODELS:-${DATA_DIR}/translate-models}"

if [[ $# -gt 0 ]]; then
    PAIRS=("$@")
else
    PAIRS=("en:ru" "ru:en")
fi

mkdir -p "${DATA_DIR}" "${MODELS_DIR}"

echo "Installing offline Argos Translate runtime into ${VENV_DIR}"
echo "Language packs directory: ${MODELS_DIR}"
echo "Requested pairs: ${PAIRS[*]}"

if command -v uv >/dev/null 2>&1; then
    if [[ ! -x "${VENV_DIR}/bin/python" ]]; then
        uv venv --python 3.12 "${VENV_DIR}" || uv venv --python 3.11 "${VENV_DIR}"
    fi
    uv pip install --python "${VENV_DIR}/bin/python" \
        "ctranslate2>=4.9.0,<5" \
        "sentencepiece>=0.2.3,<0.3" \
        "minisbd" \
        "onnxruntime" \
        "sacremoses>=0.0.53,<0.2" \
        "packaging" \
        "spacy"
    uv pip install --python "${VENV_DIR}/bin/python" --no-deps argostranslate
else
    if [[ ! -x "${VENV_DIR}/bin/python" ]]; then
        if command -v python3.12 >/dev/null 2>&1; then
            python3.12 -m venv "${VENV_DIR}"
        elif command -v python3.13 >/dev/null 2>&1; then
            python3.13 -m venv "${VENV_DIR}"
        else
            echo "Neither uv nor python3.12/3.13 found." >&2
            exit 1
        fi
    fi
    "${VENV_DIR}/bin/python" -m pip install --upgrade pip
    "${VENV_DIR}/bin/python" -m pip install \
        "ctranslate2>=4.9.0,<5" \
        "sentencepiece>=0.2.3,<0.3" \
        "minisbd" \
        "onnxruntime" \
        "sacremoses>=0.0.53,<0.2" \
        "packaging" \
        "spacy"
    "${VENV_DIR}/bin/python" -m pip install --no-deps argostranslate
fi

ARGOS_PACKAGES_DIR="${MODELS_DIR}" \
ARGOS_CHUNK_TYPE="MINISBD" \
ARGOS_STANZA_AVAILABLE="0" \
ARGOS_DEVICE_TYPE="cpu" \
ARGOS_COMPUTE_TYPE="int8" \
"${VENV_DIR}/bin/python" - "${PAIRS[@]}" <<'PY'
import importlib.util
import sys
import types

if importlib.util.find_spec("stanza") is None:
    sys.modules.setdefault("stanza", types.ModuleType("stanza"))

import argostranslate.package as pkg
import argostranslate.translate as tr

requested = []
for raw in sys.argv[1:]:
    if ":" not in raw:
        raise SystemExit(f"Invalid pair '{raw}', expected format 'from:to'")
    src, dst = raw.split(":", 1)
    requested.append((src.strip().lower(), dst.strip().lower()))

print("Updating Argos package index...")
pkg.update_package_index()
available = pkg.get_available_packages()
installed = {(p.from_code, p.to_code) for p in pkg.get_installed_packages()}

for src, dst in requested:
    targets = [p for p in available if p.from_code == src and p.to_code == dst][:1]
    if not targets and src != "en" and dst != "en":
        leg1 = [p for p in available if p.from_code == src and p.to_code == "en"]
        leg2 = [p for p in available if p.from_code == "en" and p.to_code == dst]
        if leg1 and leg2:
            targets = [leg1[0], leg2[0]]
    if not targets:
        print(f"WARNING: no package found for {src}->{dst}", file=sys.stderr)
        continue
    for p in targets:
        if (p.from_code, p.to_code) in installed:
            print(f"Already installed: {p.from_code}->{p.to_code}")
            continue
        print(f"Downloading & installing: {p.from_code}->{p.to_code} ...")
        path = p.download()
        pkg.install_from_path(path)
        installed.add((p.from_code, p.to_code))

print("Installed packs:", sorted(f"{a}->{b}" for a, b in installed))

# Warm up MiniSBD ONNX sentence splitter cache for each installed direction.
samples = {
    "en": "Hello world.",
    "ru": "Привет, мир.",
    "uk": "Привіт, світ.",
}
for src, dst in sorted(installed):
    sample = samples.get(src, "Hello world.")
    try:
        out = tr.translate(sample, src, dst)
        print(f"Warmed up {src}->{dst}: {sample!r} -> {out!r}")
    except Exception as exc:
        print(f"WARNING: warm-up failed for {src}->{dst}: {exc}", file=sys.stderr)
PY

echo "Done."
