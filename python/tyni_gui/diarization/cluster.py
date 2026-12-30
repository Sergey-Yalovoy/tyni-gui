"""Online cosine speaker clustering and drift-free PCM ring buffer for live subtitles."""

from __future__ import annotations

import threading

import numpy as np


class PcmRingBuffer:
    """Keeps the trailing `max_secs` of 16 kHz mono float32 PCM indexed by total sample count."""

    def __init__(self, max_secs: float = 30.0, sample_rate: int = 16_000) -> None:
        self._sample_rate = int(sample_rate)
        self._max_samples = max(self._sample_rate, int(round(max_secs * self._sample_rate)))
        self._buf = bytearray()
        self._total_samples = 0

    @property
    def total_samples(self) -> int:
        return self._total_samples

    @property
    def start_sample(self) -> int:
        return self._total_samples - (len(self._buf) // 4)

    def reset(self) -> None:
        self._buf.clear()
        self._total_samples = 0

    def append(self, pcm_f32_bytes: bytes) -> None:
        aligned = (len(pcm_f32_bytes) // 4) * 4
        if aligned <= 0:
            return
        self._buf.extend(pcm_f32_bytes[:aligned])
        self._total_samples += aligned // 4
        max_bytes = self._max_samples * 4
        if len(self._buf) > max_bytes:
            del self._buf[: len(self._buf) - max_bytes]

    def slice_since(self, start_sample: int, max_secs: float = 12.0) -> bytes:
        buf_start = self.start_sample
        buf_end = self._total_samples
        max_samples = max(1, int(round(max_secs * self._sample_rate)))
        s = max(int(start_sample), buf_start, buf_end - max_samples)
        if s >= buf_end:
            return b""
        off_start = (s - buf_start) * 4
        return bytes(self._buf[off_start:])


class OnlineSpeakerClusterer:
    """Incremental cosine-similarity speaker clusterer with capped centroid adaptation."""

    def __init__(
        self,
        threshold: float = 0.78,
        max_speakers: int = 8,
        label_prefix: str = "Спикер",
    ) -> None:
        self._threshold = float(threshold)
        self._max_speakers = max(1, int(max_speakers))
        self._label_prefix = label_prefix
        self._labels: list[str] = []
        self._centroids: list[np.ndarray] = []
        self._counts: list[int] = []
        self._last_label: str | None = None
        self._lock = threading.RLock()

    @property
    def num_speakers(self) -> int:
        with self._lock:
            return len(self._labels)

    def update_params(self, threshold: float, max_speakers: int) -> None:
        with self._lock:
            self._threshold = float(threshold)
            self._max_speakers = max(1, int(max_speakers))

    def reset(self) -> None:
        with self._lock:
            self._labels.clear()
            self._centroids.clear()
            self._counts.clear()
            self._last_label = None

    def assign(self, embedding: np.ndarray | list[float] | None) -> str:
        with self._lock:
            if embedding is None:
                if self._last_label is not None:
                    return self._last_label
                label = f"{self._label_prefix} 1"
                self._last_label = label
                return label

            vec = np.asarray(embedding, dtype=np.float32).reshape(-1)
            if vec.size == 0 or not np.all(np.isfinite(vec)):
                return self.assign(None)
            norm = float(np.linalg.norm(vec))
            if norm <= 1e-8:
                return self.assign(None)
            vec = vec / norm

            if not self._centroids:
                label = f"{self._label_prefix} 1"
                self._labels.append(label)
                self._centroids.append(vec.copy())
                self._counts.append(1)
                self._last_label = label
                return label

            sims = [float(np.dot(c, vec)) for c in self._centroids]
            best_idx = int(np.argmax(sims))
            best_sim = sims[best_idx]

            if best_sim >= self._threshold or len(self._labels) >= self._max_speakers:
                weight = min(self._counts[best_idx], 20)
                updated = self._centroids[best_idx] * float(weight) + vec
                u_norm = float(np.linalg.norm(updated))
                if u_norm > 1e-8:
                    self._centroids[best_idx] = updated / u_norm
                self._counts[best_idx] = weight + 1
                label = self._labels[best_idx]
                self._last_label = label
                return label

            label = f"{self._label_prefix} {len(self._labels) + 1}"
            self._labels.append(label)
            self._centroids.append(vec.copy())
            self._counts.append(1)
            self._last_label = label
            return label
