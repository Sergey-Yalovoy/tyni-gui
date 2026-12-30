"""Persistent JSON-lines subprocess worker for offline sherpa-onnx speaker diarization.

Intended to run inside the isolated diarize venv (`~/.local/share/tyni-gui/diarize-venv`).
"""

from __future__ import annotations

import base64
import gc
import json
import os
import sys
from pathlib import Path
from typing import Any

import numpy as np

from tyni_gui.worker_audio import decode_audio_16k_f32 as _decode_audio_16k_f32

# Keep real stdout exclusively for JSON-lines protocol messages.
_PROTO_OUT = sys.stdout
sys.stdout = sys.stderr

LIVE_EMB_FILE = "3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx"
OFFLINE_SEG_REL = "sherpa-onnx-pyannote-segmentation-3-0/model.onnx"
OFFLINE_EMB_FILE = "nemo_en_titanet_large.onnx"

_MODELS_DIR = Path(os.environ.get("TYNI_DIARIZE_MODELS_DIR", "")).expanduser()
_THREADS = max(1, int(os.environ.get("TYNI_DIARIZE_THREADS", "4") or "4"))

_live_extractor: Any = None
_offline_diarizer: tuple[tuple[int, float], Any] | None = None


def _write_json(payload: dict[str, Any]) -> None:
    _PROTO_OUT.write(json.dumps(payload, ensure_ascii=False) + "\n")
    _PROTO_OUT.flush()


def _model_paths() -> tuple[Path, Path, Path]:
    return (
        _MODELS_DIR / LIVE_EMB_FILE,
        _MODELS_DIR / OFFLINE_SEG_REL,
        _MODELS_DIR / OFFLINE_EMB_FILE,
    )


def _get_live_extractor() -> Any:
    global _live_extractor
    if _live_extractor is not None:
        return _live_extractor
    import sherpa_onnx

    live_emb, _, _ = _model_paths()
    if not live_emb.is_file():
        raise RuntimeError(f"Live embedding model not found: {live_emb}")
    cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
        model=str(live_emb),
        num_threads=min(2, _THREADS),
        debug=False,
        provider="cpu",
    )
    if not cfg.validate():
        raise RuntimeError(f"Invalid SpeakerEmbeddingExtractorConfig for {live_emb}")
    _live_extractor = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
    return _live_extractor


def _get_offline_diarizer(num_speakers: int, threshold: float) -> Any:
    global _offline_diarizer
    import sherpa_onnx

    num_clusters = int(num_speakers) if int(num_speakers) > 0 else -1
    thr = round(float(threshold), 3)
    key = (num_clusters, thr)
    if _offline_diarizer is not None and _offline_diarizer[0] == key:
        return _offline_diarizer[1]

    if _offline_diarizer is not None:
        _offline_diarizer = None
        gc.collect()

    _, seg_model, emb_model = _model_paths()
    if not seg_model.is_file():
        raise RuntimeError(f"Segmentation model not found: {seg_model}")
    if not emb_model.is_file():
        raise RuntimeError(f"Offline embedding model not found: {emb_model}")

    cfg = sherpa_onnx.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
                model=str(seg_model)
            ),
            num_threads=_THREADS,
            provider="cpu",
        ),
        embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=str(emb_model),
            num_threads=_THREADS,
            provider="cpu",
        ),
        clustering=sherpa_onnx.FastClusteringConfig(
            num_clusters=num_clusters,
            threshold=thr,
        ),
        min_duration_on=0.3,
        min_duration_off=0.5,
    )
    if not cfg.validate():
        raise RuntimeError("Invalid OfflineSpeakerDiarizationConfig")
    sd = sherpa_onnx.OfflineSpeakerDiarization(cfg)
    _offline_diarizer = (key, sd)
    return sd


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
                live_emb, seg_model, off_emb = _model_paths()
                _write_json(
                    {
                        "id": req_id,
                        "ok": True,
                        "live_ready": live_emb.is_file(),
                        "offline_ready": seg_model.is_file() and off_emb.is_file(),
                        "models_dir": str(_MODELS_DIR),
                    }
                )
            elif cmd == "embed":
                b64 = str(req.get("pcm_b64", ""))
                sr = int(req.get("sample_rate", 16_000))
                raw = base64.b64decode(b64) if b64 else b""
                aligned = (len(raw) // 4) * 4
                samples = np.frombuffer(raw[:aligned], dtype="<f4").copy()
                if samples.size == 0:
                    raise RuntimeError("Empty audio buffer for embed")
                extractor = _get_live_extractor()
                stream = extractor.create_stream()
                stream.accept_waveform(sample_rate=sr, waveform=samples)
                stream.input_finished()
                if not extractor.is_ready(stream):
                    raise RuntimeError("Speaker embedding stream not ready (audio too short)")
                emb = [float(x) for x in extractor.compute(stream)]
                _write_json({"id": req_id, "ok": True, "embedding": emb})
            elif cmd == "diarize_file":
                file_path = Path(str(req.get("path", "")))
                if not file_path.is_file():
                    raise RuntimeError(f"Audio file not found: {file_path}")
                num_speakers = int(req.get("num_speakers", 0))
                threshold = float(req.get("threshold", 0.5))
                samples = _decode_audio_16k_f32(file_path)
                if samples.size == 0:
                    _write_json({"id": req_id, "ok": True, "segments": [], "num_speakers": 0})
                    continue
                sd = _get_offline_diarizer(num_speakers=num_speakers, threshold=threshold)
                last_pct = -1

                def _cb(processed: int, total: int) -> int:
                    nonlocal last_pct
                    if total > 0:
                        frac = max(0.0, min(1.0, float(processed) / float(total)))
                        pct = int(frac * 100)
                        if pct != last_pct:
                            last_pct = pct
                            _write_json({"id": req_id, "type": "progress", "fraction": round(frac, 4)})
                    return 0

                result = sd.process(samples, callback=_cb)
                segs = [
                    {
                        "start": round(float(s.start), 3),
                        "end": round(float(s.end), 3),
                        "speaker": int(s.speaker),
                    }
                    for s in result.sort_by_start_time()
                ]
                _write_json(
                    {
                        "id": req_id,
                        "ok": True,
                        "segments": segs,
                        "num_speakers": int(getattr(result, "num_speakers", 0)),
                    }
                )
            elif cmd == "quit":
                _write_json({"id": req_id, "ok": True})
                return 0
            else:
                _write_json({"id": req_id, "ok": False, "error": f"unknown command: {cmd}"})
        except Exception as exc:
            _write_json({"id": req_id, "ok": False, "error": str(exc)})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
