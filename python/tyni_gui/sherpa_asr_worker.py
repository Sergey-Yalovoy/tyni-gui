"""Persistent JSON-lines subprocess worker for offline sherpa-onnx ASR models.

Supports:
- `parakeet_v3`: NVIDIA Parakeet TDT 0.6B v3 int8 (RU + EN + 23 EU languages, punctuation)
- `gigaam_v3`: GigaAM v3 e2e CTC int8 (Russian, punctuation)

Intended to run inside the isolated `diarize-venv` (`~/.local/share/tyni-gui/diarize-venv`).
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

PARAKEET_DIR = "sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8"
GIGAAM_DIR = "sherpa-onnx-nemo-ctc-punct-giga-am-v3-russian-2025-12-16"

_MODELS_DIR = Path(os.environ.get("TYNI_ASR_MODELS_DIR", "")).expanduser()
_THREADS = max(1, int(os.environ.get("TYNI_ASR_THREADS", "4") or "4"))

_recognizer: tuple[str, Any] | None = None


def _write_json(payload: dict[str, Any]) -> None:
    _PROTO_OUT.write(json.dumps(payload, ensure_ascii=False) + "\n")
    _PROTO_OUT.flush()


def _find_file(folder: Path, *names: str) -> Path | None:
    for name in names:
        p = folder / name
        if p.is_file():
            return p
    return None


def _engine_ready(engine: str) -> bool:
    if engine == "parakeet_v3":
        d = _MODELS_DIR / PARAKEET_DIR
        return bool(
            _find_file(d, "encoder.int8.onnx", "encoder.onnx")
            and _find_file(d, "decoder.int8.onnx", "decoder.onnx")
            and _find_file(d, "joiner.int8.onnx", "joiner.onnx")
            and (d / "tokens.txt").is_file()
        )
    if engine == "gigaam_v3":
        d = _MODELS_DIR / GIGAAM_DIR
        return bool(
            _find_file(d, "model.int8.onnx", "model.onnx")
            and (d / "tokens.txt").is_file()
        )
    return False


def _get_recognizer(engine: str) -> Any:
    global _recognizer
    if _recognizer is not None and _recognizer[0] == engine:
        return _recognizer[1]

    if _recognizer is not None:
        _recognizer = None
        gc.collect()

    import sherpa_onnx

    if engine == "parakeet_v3":
        d = _MODELS_DIR / PARAKEET_DIR
        enc = _find_file(d, "encoder.int8.onnx", "encoder.onnx")
        dec = _find_file(d, "decoder.int8.onnx", "decoder.onnx")
        join = _find_file(d, "joiner.int8.onnx", "joiner.onnx")
        tok = d / "tokens.txt"
        if not (enc and dec and join and tok.is_file()):
            raise RuntimeError(f"Parakeet v3 model not found in {d}; run ./scripts/install-asr-models.sh parakeet")
        rec = sherpa_onnx.OfflineRecognizer.from_transducer(
            encoder=str(enc),
            decoder=str(dec),
            joiner=str(join),
            tokens=str(tok),
            model_type="nemo_transducer",
            num_threads=_THREADS,
            provider="cpu",
        )
    elif engine == "gigaam_v3":
        d = _MODELS_DIR / GIGAAM_DIR
        mod = _find_file(d, "model.int8.onnx", "model.onnx")
        tok = d / "tokens.txt"
        if not (mod and tok.is_file()):
            raise RuntimeError(f"GigaAM v3 model not found in {d}; run ./scripts/install-asr-models.sh gigaam")
        rec = sherpa_onnx.OfflineRecognizer.from_nemo_ctc(
            model=str(mod),
            tokens=str(tok),
            num_threads=_THREADS,
            provider="cpu",
        )
    else:
        raise RuntimeError(f"Unsupported sherpa ASR engine: {engine}")

    _recognizer = (engine, rec)
    return rec


def tokens_to_words(
    tokens: list[str],
    timestamps: list[float],
    durations: list[float] | None,
    offset_secs: float,
    chunk_dur_secs: float,
    fallback_text: str = "",
) -> list[dict[str, Any]]:
    """Group SentencePiece/BPE tokens into word entries with start/end timestamps."""
    words: list[dict[str, Any]] = []
    if tokens and timestamps and len(tokens) == len(timestamps):
        cur_word = ""
        cur_start = 0.0
        cur_end = 0.0
        durs = durations or []

        for idx, tok_raw in enumerate(tokens):
            tok = str(tok_raw)
            ts = float(timestamps[idx]) + offset_secs
            dur = float(durs[idx]) if idx < len(durs) else 0.08
            end = ts + max(0.02, dur)

            is_new = tok.startswith(("▁", " ")) or not cur_word
            piece = tok.replace("▁", " ").lstrip(" ") if tok.startswith(("▁", " ")) else tok
            if not piece:
                continue

            if is_new and cur_word:
                words.append(
                    {
                        "word": cur_word,
                        "start": round(cur_start, 3),
                        "end": round(max(cur_start + 0.04, cur_end), 3),
                        "join": False,
                    }
                )
                cur_word = piece
                cur_start = ts
                cur_end = end
            elif is_new:
                cur_word = piece
                cur_start = ts
                cur_end = end
            else:
                cur_word += piece
                cur_end = max(cur_end, end)

        if cur_word:
            words.append(
                {
                    "word": cur_word,
                    "start": round(cur_start, 3),
                    "end": round(max(cur_start + 0.04, cur_end), 3),
                    "join": False,
                }
            )
        return words

    # Fallback: distribute words evenly across chunk duration when timestamps are absent.
    parts = [p for p in fallback_text.split() if p]
    if not parts:
        return []
    step = max(0.05, chunk_dur_secs / float(len(parts)))
    for i, part in enumerate(parts):
        s = offset_secs + i * step
        e = s + step
        words.append(
            {
                "word": part,
                "start": round(s, 3),
                "end": round(e, 3),
                "join": False,
            }
        )
    return words


def split_audio_chunks(
    samples: np.ndarray,
    sample_rate: int = 16_000,
    max_chunk_secs: float = 22.0,
    min_chunk_secs: float = 10.0,
) -> list[tuple[float, np.ndarray]]:
    """Split long audio at low-energy pauses so offline models stay fast and bounded in RAM."""
    total = int(samples.size)
    if total == 0:
        return []
    max_len = max(sample_rate, int(round(max_chunk_secs * sample_rate)))
    min_len = min(max_len, max(sample_rate, int(round(min_chunk_secs * sample_rate))))
    if total <= max_len:
        return [(0.0, samples)]

    hop = max(160, sample_rate // 10)  # 100 ms frames
    chunks: list[tuple[float, np.ndarray]] = []
    pos = 0
    while pos < total:
        if total - pos <= max_len:
            chunks.append((pos / float(sample_rate), samples[pos:]))
            break
        search_start = pos + min_len
        search_end = pos + max_len
        window = samples[search_start:search_end]
        n_frames = window.size // hop
        if n_frames > 0:
            framed = window[: n_frames * hop].reshape(n_frames, hop)
            energies = np.mean(framed * framed, axis=1)
            quiet_idx = int(np.argmin(energies))
            cut = search_start + quiet_idx * hop + hop // 2
        else:
            cut = search_end
        if cut <= pos:
            cut = search_end
        chunks.append((pos / float(sample_rate), samples[pos:cut]))
        pos = cut
    return chunks


def _decode_chunk(rec: Any, samples: np.ndarray, sample_rate: int, offset_secs: float) -> tuple[str, list[dict[str, Any]]]:
    stream = rec.create_stream()
    stream.accept_waveform(sample_rate, samples)
    rec.decode_stream(stream)
    res = stream.result
    text = str(getattr(res, "text", "")).strip()
    tokens = list(getattr(res, "tokens", []) or [])
    timestamps = list(getattr(res, "timestamps", []) or [])
    durations = list(getattr(res, "durations", []) or [])
    dur_secs = float(samples.size) / float(sample_rate)
    words = tokens_to_words(
        tokens,
        timestamps,
        durations,
        offset_secs=offset_secs,
        chunk_dur_secs=dur_secs,
        fallback_text=text,
    )
    return text, words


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
                _write_json(
                    {
                        "id": req_id,
                        "ok": True,
                        "parakeet_v3_ready": _engine_ready("parakeet_v3"),
                        "gigaam_v3_ready": _engine_ready("gigaam_v3"),
                        "models_dir": str(_MODELS_DIR),
                    }
                )
            elif cmd == "transcribe_pcm":
                engine = str(req.get("engine", "parakeet_v3")).strip()
                b64 = str(req.get("pcm_b64", ""))
                sr = int(req.get("sample_rate", 16_000))
                raw = base64.b64decode(b64) if b64 else b""
                aligned = (len(raw) // 4) * 4
                samples = np.frombuffer(raw[:aligned], dtype="<f4").copy()
                if samples.size == 0:
                    _write_json({"id": req_id, "ok": True, "text": "", "words": [], "duration": 0.0})
                    continue
                rec = _get_recognizer(engine)
                text_parts: list[str] = []
                all_words: list[dict[str, Any]] = []
                for offset, chunk in split_audio_chunks(samples, sample_rate=sr):
                    t, w = _decode_chunk(rec, chunk, sr, offset)
                    if t:
                        text_parts.append(t)
                    all_words.extend(w)
                _write_json(
                    {
                        "id": req_id,
                        "ok": True,
                        "text": " ".join(text_parts).strip(),
                        "words": all_words,
                        "duration": round(float(samples.size) / float(sr), 3),
                        "lang": "ru" if engine == "gigaam_v3" else "auto",
                    }
                )
            elif cmd == "transcribe_file":
                engine = str(req.get("engine", "parakeet_v3")).strip()
                file_path = Path(str(req.get("path", "")))
                if not file_path.is_file():
                    raise RuntimeError(f"Audio file not found: {file_path}")
                samples = _decode_audio_16k_f32(file_path)
                total_dur = float(samples.size) / 16_000.0
                if samples.size == 0:
                    _write_json(
                        {
                            "id": req_id,
                            "ok": True,
                            "text": "",
                            "words": [],
                            "duration": 0.0,
                            "lang": "ru" if engine == "gigaam_v3" else "auto",
                        }
                    )
                    continue
                rec = _get_recognizer(engine)
                chunks = split_audio_chunks(samples, sample_rate=16_000)
                text_parts = []
                all_words = []
                total_chunks = max(1, len(chunks))
                for idx, (offset, chunk) in enumerate(chunks, start=1):
                    t, w = _decode_chunk(rec, chunk, 16_000, offset)
                    if t:
                        text_parts.append(t)
                    all_words.extend(w)
                    _write_json(
                        {
                            "id": req_id,
                            "type": "progress",
                            "fraction": round(float(idx) / float(total_chunks), 4),
                        }
                    )
                _write_json(
                    {
                        "id": req_id,
                        "ok": True,
                        "text": " ".join(text_parts).strip(),
                        "words": all_words,
                        "duration": round(total_dur, 3),
                        "lang": "ru" if engine == "gigaam_v3" else "auto",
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
