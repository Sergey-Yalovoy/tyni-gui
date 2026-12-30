#!/usr/bin/env bash
set -euo pipefail

DATA_DIR="${XDG_DATA_HOME:-${HOME}/.local/share}/tyni-gui"
VENV_DIR="${TYNI_DIARIZE_VENV:-${DATA_DIR}/diarize-venv}"
MODELS_DIR="${TYNI_DIARIZE_MODELS:-${DATA_DIR}/diarize-models}"

LIVE_EMB_FILE="3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx"
LIVE_EMB_URL="https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/${LIVE_EMB_FILE}"

SEG_ARCHIVE="sherpa-onnx-pyannote-segmentation-3-0.tar.bz2"
SEG_DIR="sherpa-onnx-pyannote-segmentation-3-0"
SEG_URL="https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-segmentation-models/${SEG_ARCHIVE}"

OFFLINE_EMB_FILE="nemo_en_titanet_large.onnx"
OFFLINE_EMB_URL="https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/${OFFLINE_EMB_FILE}"

mkdir -p "${DATA_DIR}" "${MODELS_DIR}"

echo "Installing sherpa-onnx diarization runtime into ${VENV_DIR}"
echo "Models directory: ${MODELS_DIR}"

if command -v uv >/dev/null 2>&1; then
    if [[ ! -x "${VENV_DIR}/bin/python" ]]; then
        uv venv --python 3.12 "${VENV_DIR}" || uv venv --python 3.11 "${VENV_DIR}" || uv venv "${VENV_DIR}"
    fi
    uv pip install --python "${VENV_DIR}/bin/python" "sherpa-onnx" "numpy"
else
    if [[ ! -x "${VENV_DIR}/bin/python" ]]; then
        if command -v python3.12 >/dev/null 2>&1; then
            python3.12 -m venv "${VENV_DIR}"
        elif command -v python3.13 >/dev/null 2>&1; then
            python3.13 -m venv "${VENV_DIR}"
        else
            python3 -m venv "${VENV_DIR}"
        fi
    fi
    "${VENV_DIR}/bin/python" -m pip install --upgrade pip
    "${VENV_DIR}/bin/python" -m pip install "sherpa-onnx" "numpy"
fi

download_file() {
    local url="$1"
    local dest="$2"
    if [[ -s "${dest}" ]]; then
        echo "Already installed: ${dest}"
        return 0
    fi
    local part="${dest}.part"
    echo "Downloading $(basename "${dest}")..."
    curl -fSL --retry 3 -o "${part}" "${url}"
    mv "${part}" "${dest}"
}

download_file "${LIVE_EMB_URL}" "${MODELS_DIR}/${LIVE_EMB_FILE}"
download_file "${OFFLINE_EMB_URL}" "${MODELS_DIR}/${OFFLINE_EMB_FILE}"

if [[ ! -s "${MODELS_DIR}/${SEG_DIR}/model.onnx" ]]; then
    part="${MODELS_DIR}/${SEG_ARCHIVE}.part"
    echo "Downloading ${SEG_ARCHIVE}..."
    curl -fSL --retry 3 -o "${part}" "${SEG_URL}"
    echo "Extracting ${SEG_ARCHIVE}..."
    tar -xjf "${part}" -C "${MODELS_DIR}"
    rm -f "${part}"
else
    echo "Already installed: ${MODELS_DIR}/${SEG_DIR}/model.onnx"
fi

"${VENV_DIR}/bin/python" - "${MODELS_DIR}" "${LIVE_EMB_FILE}" "${SEG_DIR}/model.onnx" "${OFFLINE_EMB_FILE}" <<'PY'
import sys
from pathlib import Path
import sherpa_onnx

models_dir = Path(sys.argv[1])
live_emb = models_dir / sys.argv[2]
seg_model = models_dir / sys.argv[3]
off_emb = models_dir / sys.argv[4]

ec = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
    model=str(live_emb), num_threads=1, provider="cpu"
)
assert ec.validate(), f"Invalid live embedding config: {live_emb}"

dc = sherpa_onnx.OfflineSpeakerDiarizationConfig(
    segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
        pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(model=str(seg_model)),
        num_threads=1,
        provider="cpu",
    ),
    embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(
        model=str(off_emb), num_threads=1, provider="cpu"
    ),
    clustering=sherpa_onnx.FastClusteringConfig(num_clusters=-1, threshold=0.5),
)
assert dc.validate(), "Invalid offline diarization config"
print("Verified sherpa-onnx live & offline diarization models OK.")
PY

echo "Done."
