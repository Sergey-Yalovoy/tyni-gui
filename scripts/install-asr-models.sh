#!/usr/bin/env bash
set -euo pipefail

DATA_DIR="${XDG_DATA_HOME:-${HOME}/.local/share}/tyni-gui"
VENV_DIR="${TYNI_DIARIZE_VENV:-${DATA_DIR}/diarize-venv}"
ASR_MODELS_DIR="${TYNI_ASR_MODELS:-${DATA_DIR}/asr-models}"

TARGET="${1:-all}"

PARAKEET_DIR="sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8"
PARAKEET_ARCHIVE="${PARAKEET_DIR}.tar.bz2"
PARAKEET_URL="https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/${PARAKEET_ARCHIVE}"

GIGAAM_DIR="sherpa-onnx-nemo-ctc-punct-giga-am-v3-russian-2025-12-16"
GIGAAM_ARCHIVE="${GIGAAM_DIR}.tar.bz2"
GIGAAM_URL="https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/${GIGAAM_ARCHIVE}"

mkdir -p "${DATA_DIR}" "${ASR_MODELS_DIR}"

echo "Using sherpa-onnx venv: ${VENV_DIR}"
echo "ASR models directory: ${ASR_MODELS_DIR}"
echo "Target: ${TARGET}"

if [[ ! -x "${VENV_DIR}/bin/python" ]]; then
    if command -v uv >/dev/null 2>&1; then
        uv venv --python 3.12 "${VENV_DIR}" || uv venv --python 3.11 "${VENV_DIR}" || uv venv "${VENV_DIR}"
        uv pip install --python "${VENV_DIR}/bin/python" "sherpa-onnx" "numpy"
    else
        if command -v python3.12 >/dev/null 2>&1; then
            python3.12 -m venv "${VENV_DIR}"
        elif command -v python3.13 >/dev/null 2>&1; then
            python3.13 -m venv "${VENV_DIR}"
        else
            python3 -m venv "${VENV_DIR}"
        fi
        "${VENV_DIR}/bin/python" -m pip install --upgrade pip
        "${VENV_DIR}/bin/python" -m pip install "sherpa-onnx" "numpy"
    fi
fi

install_archive() {
    local dir_name="$1"
    local archive_name="$2"
    local url="$3"
    local marker_file="$4"

    if [[ -s "${ASR_MODELS_DIR}/${dir_name}/${marker_file}" ]]; then
        echo "Already installed: ${ASR_MODELS_DIR}/${dir_name}/${marker_file}"
        return 0
    fi
    local part="${ASR_MODELS_DIR}/${archive_name}.part"
    echo "Downloading ${archive_name}..."
    curl -fSL --retry 3 -o "${part}" "${url}"
    echo "Extracting ${archive_name}..."
    tar -xjf "${part}" -C "${ASR_MODELS_DIR}"
    rm -f "${part}"
}

case "${TARGET}" in
    parakeet|parakeet_v3)
        install_archive "${PARAKEET_DIR}" "${PARAKEET_ARCHIVE}" "${PARAKEET_URL}" "encoder.int8.onnx"
        ;;
    gigaam|gigaam_v3)
        install_archive "${GIGAAM_DIR}" "${GIGAAM_ARCHIVE}" "${GIGAAM_URL}" "model.int8.onnx"
        ;;
    all)
        install_archive "${PARAKEET_DIR}" "${PARAKEET_ARCHIVE}" "${PARAKEET_URL}" "encoder.int8.onnx"
        install_archive "${GIGAAM_DIR}" "${GIGAAM_ARCHIVE}" "${GIGAAM_URL}" "model.int8.onnx"
        ;;
    *)
        echo "Unknown target '${TARGET}' (expected: parakeet | gigaam | all)" >&2
        exit 2
        ;;
esac

"${VENV_DIR}/bin/python" - "${ASR_MODELS_DIR}" "${TARGET}" "${PARAKEET_DIR}" "${GIGAAM_DIR}" <<'PY'
import sys
from pathlib import Path
import sherpa_onnx

models_dir = Path(sys.argv[1])
target = sys.argv[2]
parakeet_dir = models_dir / sys.argv[3]
gigaam_dir = models_dir / sys.argv[4]

if target in ("parakeet", "parakeet_v3", "all"):
    enc = parakeet_dir / "encoder.int8.onnx"
    dec = parakeet_dir / "decoder.int8.onnx"
    join = parakeet_dir / "joiner.int8.onnx"
    tok = parakeet_dir / "tokens.txt"
    rec = sherpa_onnx.OfflineRecognizer.from_transducer(
        encoder=str(enc),
        decoder=str(dec),
        joiner=str(join),
        tokens=str(tok),
        model_type="nemo_transducer",
        num_threads=2,
        provider="cpu",
    )
    del rec
    print("Verified Parakeet TDT 0.6B v3 OK.")

if target in ("gigaam", "gigaam_v3", "all"):
    mod = gigaam_dir / "model.int8.onnx"
    tok = gigaam_dir / "tokens.txt"
    rec = sherpa_onnx.OfflineRecognizer.from_nemo_ctc(
        model=str(mod),
        tokens=str(tok),
        num_threads=2,
        provider="cpu",
    )
    del rec
    print("Verified GigaAM v3 e2e CTC OK.")
PY

echo "Done."
