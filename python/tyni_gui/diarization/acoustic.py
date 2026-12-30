"""Pure-numpy acoustic timbre vector extraction for lightweight live speaker clustering."""

from __future__ import annotations

import numpy as np

_N_FFT = 512
_N_MELS = 26
_N_MFCC = 13
_F_MIN = 80.0
_F_MAX = 7600.0
_MIN_F0_HZ = 50.0
_MAX_F0_HZ = 400.0
_FRAME_SECS = 0.025
_HOP_SECS = 0.010

_MEL_CACHE: dict[tuple[int, int, int], np.ndarray] = {}
_DCT_CACHE: dict[tuple[int, int], np.ndarray] = {}


def _hz_to_mel(hz: float | np.ndarray) -> float | np.ndarray:
    return 2595.0 * np.log10(1.0 + np.asarray(hz, dtype=np.float64) / 700.0)


def _mel_to_hz(mel: float | np.ndarray) -> float | np.ndarray:
    return 700.0 * (10.0 ** (np.asarray(mel, dtype=np.float64) / 2595.0) - 1.0)


def _mel_filterbank(sample_rate: int, n_fft: int = _N_FFT, n_mels: int = _N_MELS) -> np.ndarray:
    key = (sample_rate, n_fft, n_mels)
    cached = _MEL_CACHE.get(key)
    if cached is not None:
        return cached
    f_max = min(_F_MAX, sample_rate * 0.5)
    mel_points = np.linspace(_hz_to_mel(_F_MIN), _hz_to_mel(f_max), n_mels + 2)
    hz_points = _mel_to_hz(mel_points)
    bins = np.floor((n_fft + 1) * hz_points / sample_rate).astype(int)
    n_bins = n_fft // 2 + 1
    fb = np.zeros((n_mels, n_bins), dtype=np.float32)
    for m in range(1, n_mels + 1):
        left, center, right = bins[m - 1], bins[m], bins[m + 1]
        if center <= left:
            center = left + 1
        if right <= center:
            right = center + 1
        for k in range(max(0, left), min(n_bins, center)):
            fb[m - 1, k] = (k - left) / float(center - left)
        for k in range(max(0, center), min(n_bins, right)):
            fb[m - 1, k] = (right - k) / float(right - center)
    _MEL_CACHE[key] = fb
    return fb


def _dct_matrix(n_mfcc: int = _N_MFCC, n_mels: int = _N_MELS) -> np.ndarray:
    key = (n_mfcc, n_mels)
    cached = _DCT_CACHE.get(key)
    if cached is not None:
        return cached
    k = np.arange(1, n_mfcc + 1, dtype=np.float64)[:, None]  # skip c0 (energy)
    n = np.arange(n_mels, dtype=np.float64)[None, :]
    mat = np.cos(np.pi * k * (n + 0.5) / n_mels).astype(np.float32) * np.sqrt(2.0 / n_mels)
    _DCT_CACHE[key] = mat
    return mat


def _to_f32_array(pcm_f32: bytes | np.ndarray) -> np.ndarray:
    if isinstance(pcm_f32, np.ndarray):
        return np.asarray(pcm_f32, dtype=np.float32).reshape(-1)
    aligned = (len(pcm_f32) // 4) * 4
    if aligned == 0:
        return np.empty(0, dtype=np.float32)
    return np.frombuffer(pcm_f32[:aligned], dtype="<f4")


def _estimate_pitch_features(active_frames: np.ndarray, sample_rate: int) -> tuple[float, float]:
    min_lag = max(1, int(sample_rate / _MAX_F0_HZ))
    max_lag = int(sample_rate / _MIN_F0_HZ)
    if active_frames.shape[1] <= min_lag + 2:
        return 0.0, 0.0
    max_lag = min(max_lag, active_frames.shape[1] - 1)
    # Sample up to 60 evenly spaced active frames to keep CPU usage tiny.
    if active_frames.shape[0] > 60:
        idxs = np.linspace(0, active_frames.shape[0] - 1, 60, dtype=int)
        frames = active_frames[idxs]
    else:
        frames = active_frames

    f0_logs: list[float] = []
    for frame in frames:
        centered = frame - float(np.mean(frame))
        energy = float(np.dot(centered, centered))
        if energy <= 1e-8:
            continue
        spec = np.fft.rfft(centered, n=_N_FFT)
        ac = np.fft.irfft(spec * np.conj(spec), n=_N_FFT)[: max_lag + 1]
        if ac[0] <= 1e-8:
            continue
        ac /= ac[0]
        window = ac[min_lag : max_lag + 1]
        if window.size == 0:
            continue
        peak_idx = int(np.argmax(window))
        peak_val = float(window[peak_idx])
        if peak_val > 0.35:
            lag = min_lag + peak_idx
            f0 = sample_rate / float(lag)
            if _MIN_F0_HZ <= f0 <= _MAX_F0_HZ:
                f0_logs.append(float(np.log2(f0 / 150.0)))

    if not f0_logs:
        return 0.0, 0.0
    arr = np.asarray(f0_logs, dtype=np.float32)
    return float(np.median(arr)), float(np.std(arr))


def _unit_norm(vec: np.ndarray) -> np.ndarray:
    norm = float(np.linalg.norm(vec))
    if norm <= 1e-8 or not np.isfinite(norm):
        return np.zeros_like(vec, dtype=np.float32)
    return (vec / norm).astype(np.float32)


def _active_speech_frames(
    pcm_f32: bytes | np.ndarray,
    sample_rate: int = 16_000,
    min_speech_secs: float = 0.8,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, int, int] | None:
    samples = _to_f32_array(pcm_f32)
    frame_len = max(64, int(round(sample_rate * _FRAME_SECS)))
    hop_len = max(32, int(round(sample_rate * _HOP_SECS)))
    if samples.size < frame_len:
        return None

    n_frames = 1 + (samples.size - frame_len) // hop_len
    if n_frames <= 0:
        return None

    strides = (samples.strides[0] * hop_len, samples.strides[0])
    frames = np.lib.stride_tricks.as_strided(samples, shape=(n_frames, frame_len), strides=strides)
    rms = np.sqrt(np.mean(frames * frames, axis=1) + 1e-12)
    p95 = float(np.percentile(rms, 95))
    thr = max(0.012, 0.15 * p95)
    active_mask = rms >= thr
    active_count = int(np.count_nonzero(active_mask))
    if active_count * _HOP_SECS < min_speech_secs or active_count < 3:
        return None
    return samples, frames, active_mask, frame_len, hop_len


def extract_active_speech_pcm(
    pcm_f32: bytes | np.ndarray,
    sample_rate: int = 16_000,
    min_speech_secs: float = 0.8,
) -> bytes | None:
    """Strip leading/trailing silence and long pauses from 16 kHz mono float32 PCM.

    Returns contiguous `<f4` bytes of active speech, or `None` if active duration < `min_speech_secs`.
    """
    gated = _active_speech_frames(pcm_f32, sample_rate=sample_rate, min_speech_secs=min_speech_secs)
    if gated is None:
        return None
    samples, _frames, active_mask, frame_len, hop_len = gated
    n_frames = active_mask.shape[0]

    # Expand active mask by 1 hop on each side so plosives and word tails are preserved.
    padded = active_mask.copy()
    if n_frames > 1:
        padded[1:] |= active_mask[:-1]
        padded[:-1] |= active_mask[1:]

    chunks: list[np.ndarray] = []
    idx = 0
    while idx < n_frames:
        if not padded[idx]:
            idx += 1
            continue
        end_idx = idx + 1
        while end_idx < n_frames and padded[end_idx]:
            end_idx += 1
        s_off = idx * hop_len
        e_off = min(samples.size, (end_idx - 1) * hop_len + frame_len)
        if e_off > s_off:
            chunks.append(samples[s_off:e_off])
        idx = end_idx

    if not chunks:
        return None
    out = np.concatenate(chunks).astype("<f4", copy=False)
    return out.tobytes()


def extract_timbre_vector(
    pcm_f32: bytes | np.ndarray,
    sample_rate: int = 16_000,
    min_speech_secs: float = 0.8,
) -> np.ndarray | None:
    """Extract an L2-normalized timbre/voice vector from 16 kHz mono float32 PCM.

    Returns `None` when active speech duration is shorter than `min_speech_secs`.
    """
    gated = _active_speech_frames(pcm_f32, sample_rate=sample_rate, min_speech_secs=min_speech_secs)
    if gated is None:
        return None
    _samples, frames, active_mask, frame_len, _hop_len = gated

    active_frames = frames[active_mask].astype(np.float32, copy=True)

    # Pre-emphasis + Hann window + 512-point power spectrum.
    pre = np.empty_like(active_frames)
    pre[:, 0] = active_frames[:, 0]
    pre[:, 1:] = active_frames[:, 1:] - 0.97 * active_frames[:, :-1]
    hann = np.hanning(frame_len).astype(np.float32)
    windowed = pre * hann[None, :]

    spec = np.fft.rfft(windowed, n=_N_FFT, axis=1)
    power = (spec.real * spec.real + spec.imag * spec.imag) / float(_N_FFT)

    # MFCC 1..13 (skipping c0 energy so volume differences do not split a speaker).
    fb = _mel_filterbank(sample_rate, _N_FFT, _N_MELS)
    mel_e = np.maximum(power @ fb.T, 1e-10)
    log_mel = np.log(mel_e)
    dct = _dct_matrix(_N_MFCC, _N_MELS)
    mfcc = log_mel @ dct.T
    mfcc_mean = np.mean(mfcc, axis=0)
    mfcc_std = np.std(mfcc, axis=0)

    # Pitch (F0) statistics from un-pre-emphasized active frames.
    f0_med, f0_std = _estimate_pitch_features(active_frames, sample_rate)

    # Spectral centroid and 85% rolloff (normalized to Nyquist).
    mag = np.sqrt(power + 1e-12)
    mag_sum = np.sum(mag, axis=1) + 1e-12
    freqs = np.linspace(0.0, 1.0, mag.shape[1], dtype=np.float32)
    centroids = (mag @ freqs) / mag_sum
    centroid_mean = float(np.mean(centroids))
    centroid_std = float(np.std(centroids))

    cum_power = np.cumsum(power, axis=1)
    total_power = cum_power[:, -1:] + 1e-12
    roll_idx = np.argmax(cum_power >= 0.85 * total_power, axis=1)
    rolloff_mean = float(np.mean(roll_idx / float(max(1, power.shape[1] - 1))))

    vec = np.concatenate(
        [
            _unit_norm(mfcc_mean),
            0.35 * _unit_norm(mfcc_std),
            0.75 * np.asarray([f0_med, 0.5 * f0_std], dtype=np.float32),
            0.40 * np.asarray([centroid_mean - 0.2, centroid_std, rolloff_mean - 0.4], dtype=np.float32),
        ]
    ).astype(np.float32)

    if not np.all(np.isfinite(vec)):
        return None
    norm = float(np.linalg.norm(vec))
    if norm <= 1e-8:
        return None
    return vec / norm
