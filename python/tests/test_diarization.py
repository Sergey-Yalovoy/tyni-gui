from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tyni_gui.audio import CHUNK_SAMPLES
from tyni_gui.audio_recorder import SubtitlesAudioRecorder, make_recording_path
from tyni_gui.config import AppConfig
from tyni_gui.diarization import (
    DiarizationCancelledError,
    DiarizationClient,
    OnlineSpeakerClusterer,
    PcmRingBuffer,
    assign_words_to_speakers,
    extract_active_speech_pcm,
    extract_timbre_vector,
    group_speaker_turns,
    render_diarized_output,
)
from tyni_gui.subtitles_model import SubtitlesTranscript
from tyni_gui.transcription_queue import TranscriptionQueue


def _synth_voice(f0: float, harmonics: list[tuple[int, float]], secs: float = 1.6, sr: int = 16_000) -> np.ndarray:
    t = np.arange(int(secs * sr), dtype=np.float32) / float(sr)
    sig = np.zeros_like(t)
    for k, amp in harmonics:
        sig += amp * np.sin(2.0 * np.pi * (f0 * k) * t)
    # Amplitude envelope resembling syllable energy.
    env = 0.55 + 0.45 * np.sin(2.0 * np.pi * 3.0 * t)
    sig = (sig * env).astype(np.float32)
    peak = float(np.max(np.abs(sig))) or 1.0
    return (0.4 * sig / peak).astype(np.float32)


def _synth_realistic_voice(
    f0: float,
    formants: list[tuple[float, float]],
    secs: float = 1.6,
    sr: int = 16_000,
) -> np.ndarray:
    t = np.arange(int(secs * sr), dtype=np.float32) / float(sr)
    sig = np.zeros_like(t)
    for k in range(1, 35):
        freq = f0 * k
        if freq >= sr * 0.5:
            break
        amp = 1.0 / (k ** 1.3)
        for fm, bw in formants:
            amp *= 1.0 + 3.0 / (1.0 + ((freq - fm) / bw) ** 2)
        sig += amp * np.sin(2.0 * np.pi * freq * t)
    env = 0.55 + 0.45 * np.sin(2.0 * np.pi * 3.0 * t)
    sig = (sig * env).astype(np.float32)
    peak = float(np.max(np.abs(sig))) or 1.0
    return (0.35 * sig / peak).astype(np.float32)


class AcousticTimbreTests(unittest.TestCase):
    def test_rejects_short_and_silent_audio(self) -> None:
        self.assertIsNone(extract_timbre_vector(b"", min_speech_secs=0.8))
        short = _synth_voice(120.0, [(1, 1.0), (2, 0.5)], secs=0.3)
        self.assertIsNone(extract_timbre_vector(short, min_speech_secs=0.8))
        silence = np.zeros(16_000 * 2, dtype=np.float32)
        self.assertIsNone(extract_timbre_vector(silence, min_speech_secs=0.8))

    def test_extract_active_speech_pcm_strips_silence(self) -> None:
        silence = np.zeros(16_000, dtype=np.float32)
        speech = _synth_realistic_voice(130.0, [(500, 80), (1400, 120)], secs=1.2)
        padded = np.concatenate([silence, speech, silence])

        stripped = extract_active_speech_pcm(padded, min_speech_secs=0.8)
        assert stripped is not None
        arr = np.frombuffer(stripped, dtype="<f4")
        self.assertGreater(arr.size, int(0.8 * 16_000))
        self.assertLess(arr.size, int(1.4 * 16_000))

        short_padded = np.concatenate([silence, speech[:4800], silence])
        self.assertIsNone(extract_active_speech_pcm(short_padded, min_speech_secs=0.8))

    def test_separates_distinct_synthetic_voices(self) -> None:
        v_low_1 = extract_timbre_vector(_synth_voice(110.0, [(1, 1.0), (2, 0.6), (3, 0.2), (4, 0.1)]))
        v_low_2 = extract_timbre_vector(_synth_voice(114.0, [(1, 1.0), (2, 0.58), (3, 0.22), (4, 0.11)]))
        v_high = extract_timbre_vector(_synth_voice(235.0, [(1, 0.4), (2, 0.8), (4, 0.6), (7, 0.5)]))
        assert v_low_1 is not None and v_low_2 is not None and v_high is not None

        self.assertAlmostEqual(float(np.linalg.norm(v_low_1)), 1.0, places=4)
        sim_same = float(np.dot(v_low_1, v_low_2))
        sim_diff = float(np.dot(v_low_1, v_high))
        self.assertGreater(sim_same, 0.90)
        self.assertLess(sim_diff, sim_same - 0.15)

        m1 = extract_timbre_vector(_synth_realistic_voice(115.0, [(500, 80), (1400, 120), (2500, 180)]))
        m2 = extract_timbre_vector(_synth_realistic_voice(120.0, [(520, 85), (1450, 120), (2550, 180)]))
        f1 = extract_timbre_vector(_synth_realistic_voice(225.0, [(650, 90), (1850, 140), (2950, 200)]))
        assert m1 is not None and m2 is not None and f1 is not None
        self.assertGreater(float(np.dot(m1, m2)), 0.90)
        self.assertLess(float(np.dot(m1, f1)), 0.65)


class ClusterAndRingBufferTests(unittest.TestCase):
    def test_ring_buffer_drift_free_slicing(self) -> None:
        rb = PcmRingBuffer(max_secs=2.0, sample_rate=1000)
        self.assertFalse(hasattr(rb, "update_params"))
        chunk1 = np.arange(1200, dtype="<f4").tobytes()
        chunk2 = np.arange(1200, 2600, dtype="<f4").tobytes()
        rb.append(chunk1)
        rb.append(chunk2)

        self.assertEqual(rb.total_samples, 2600)
        self.assertEqual(rb.start_sample, 600)

        sliced = np.frombuffer(rb.slice_since(400, max_secs=10.0), dtype="<f4")
        self.assertEqual(sliced[0], 600.0)
        self.assertEqual(sliced[-1], 2599.0)

        recent = np.frombuffer(rb.slice_since(2200, max_secs=10.0), dtype="<f4")
        self.assertEqual(len(recent), 400)
        self.assertEqual(recent[0], 2200.0)

    def test_online_clusterer_assigns_reidentifies_caps_and_inherits(self) -> None:
        cl = OnlineSpeakerClusterer(threshold=0.80, max_speakers=2, label_prefix="Спикер")
        a1 = np.array([1.0, 0.0, 0.0], dtype=np.float32)
        b1 = np.array([0.0, 1.0, 0.0], dtype=np.float32)
        a2 = np.array([0.96, 0.1, 0.0], dtype=np.float32)
        c1 = np.array([0.0, 0.0, 1.0], dtype=np.float32)

        self.assertEqual(cl.assign(a1), "Спикер 1")
        self.assertEqual(cl.assign(None), "Спикер 1")
        self.assertEqual(cl.assign(b1), "Спикер 2")
        self.assertEqual(cl.assign(None), "Спикер 2")
        self.assertEqual(cl.assign(a2), "Спикер 1")
        # Respects max_speakers=2 instead of creating Спикер 3.
        self.assertIn(cl.assign(c1), {"Спикер 1", "Спикер 2"})
        self.assertEqual(cl.num_speakers, 2)

        # Raising max_speakers and threshold via update_params takes effect live.
        cl.update_params(threshold=0.95, max_speakers=3)
        self.assertEqual(cl.assign(c1), "Спикер 3")
        self.assertEqual(cl.num_speakers, 3)

        cl.reset()
        self.assertEqual(cl.num_speakers, 0)
        self.assertEqual(cl.assign(None), "Спикер 1")


class AlignmentAndRenderTests(unittest.TestCase):
    def test_assign_smooth_group_and_render_all_formats(self) -> None:
        words = [
            {"text": "Hello", "start": 0.1, "end": 0.5, "join": False},
            {"text": "ok", "start": 0.55, "end": 0.70, "join": False},  # short flicker -> smoothed to Спикер 1
            {"text": "world.", "start": 0.75, "end": 1.2, "join": False},
            {"text": "Hi", "start": 2.0, "end": 2.4, "join": False},
            {"text": "there!", "start": 2.5, "end": 3.0, "join": False},
            {"text": "Tail", "start": 3.2, "end": 3.5, "join": False},  # nearest segment fallback
        ]
        segments = [
            {"start": 0.0, "end": 0.52, "speaker": 7},
            {"start": 0.54, "end": 0.72, "speaker": 3},
            {"start": 0.73, "end": 1.3, "speaker": 7},
            {"start": 1.9, "end": 3.1, "speaker": 3},
        ]
        tagged = assign_words_to_speakers(words, segments)
        self.assertEqual([w["speaker"] for w in tagged[:3]], ["Спикер 1", "Спикер 1", "Спикер 1"])
        self.assertEqual([w["speaker"] for w in tagged[3:]], ["Спикер 2", "Спикер 2", "Спикер 2"])

        turns = group_speaker_turns(tagged)
        self.assertEqual(len(turns), 2)
        self.assertEqual(turns[0].text, "Hello ok world.")
        self.assertEqual(turns[1].text, "Hi there! Tail")

        txt = render_diarized_output("txt", turns)
        self.assertEqual(txt, "[Спикер 1] Hello ok world.\n\n[Спикер 2] Hi there! Tail")

        srt = render_diarized_output("srt", turns)
        self.assertIn("1\n00:00:00,100 --> 00:00:01,200\n[Спикер 1] Hello ok world.\n", srt)
        self.assertIn("2\n00:00:02,000 --> 00:00:03,000\n[Спикер 2] Hi there!\n", srt)
        self.assertIn("3\n00:00:03,200 --> 00:00:03,500\n[Спикер 2] Tail\n", srt)

        vtt = render_diarized_output("vtt", turns)
        self.assertTrue(vtt.startswith("WEBVTT\n"))
        self.assertIn("00:00:00.100 --> 00:00:01.200\n[Спикер 1] Hello ok world.\n", vtt)

        js = render_diarized_output("json", turns, raw_verbose_json={"language": "en", "duration": 3.5})
        data = json.loads(js)
        self.assertEqual(data["speakers"], ["Спикер 1", "Спикер 2"])
        self.assertEqual(len(data["segments"]), 2)
        self.assertEqual(data["words"][0]["speaker"], "Спикер 1")

    def test_assign_two_pointer_gaps_overlaps_zero_dur_and_scale(self) -> None:
        segments = [
            {"start": 0.0, "end": 1.0, "speaker": "A"},
            {"start": 0.8, "end": 2.0, "speaker": "B"},  # overlaps A
            {"start": 3.0, "end": 4.0, "speaker": "C"},  # gap [2.0, 3.0]
            {"start": 8.0, "end": 9.0, "speaker": "D"},  # large gap [4.0, 8.0]
        ]
        words = [
            {"text": "w0", "start": 0.2, "end": 0.7},   # A
            {"text": "w1", "start": 0.9, "end": 1.3},   # overlaps A (0.1) & B (0.4) -> B
            {"text": "w2", "start": 2.1, "end": 2.2},   # gap closer to B -> B
            {"text": "w3", "start": 2.8, "end": 2.9},   # gap closer to C -> C
            {"text": "w4", "start": 3.5, "end": 3.5},   # zero-duration inside C -> C
            {"text": "w5", "start": 5.8, "end": 6.0},   # >1.5s from C and D -> inherits prev C
        ]
        tagged = assign_words_to_speakers(words, segments)
        self.assertEqual(
            [w["speaker"] for w in tagged],
            ["Спикер 1", "Спикер 2", "Спикер 2", "Спикер 3", "Спикер 3", "Спикер 3"],
        )

        # Unsorted word check + linear scale smoke test (5k words, 500 segments).
        big_segs = [{"start": float(i * 2), "end": float(i * 2 + 1.8), "speaker": i % 3} for i in range(500)]
        big_words = [{"text": "a", "start": i * 0.2, "end": i * 0.2 + 0.15} for i in range(5000)]
        out = assign_words_to_speakers(big_words, big_segs)
        self.assertEqual(len(out), 5000)


class DiarizationWorkerProtocolTests(unittest.TestCase):
    def test_client_ping_embed_diarize_progress_and_cancel(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            venv_bin = d / "venv" / "bin"
            venv_bin.mkdir(parents=True)
            (venv_bin / "python").symlink_to(sys.executable)

            fake_mod = d / "fake_diarize_worker.py"
            fake_mod.write_text(
                "\n".join(
                    [
                        "import json, sys, time",
                        "for line in sys.stdin:",
                        "    req = json.loads(line)",
                        "    cmd = req.get('cmd')",
                        "    rid = req.get('id')",
                        "    if cmd == 'ping':",
                        "        print(json.dumps({'id': rid, 'ok': True, 'live_ready': True, 'offline_ready': True}), flush=True)",
                        "    elif cmd == 'embed':",
                        "        print(json.dumps({'id': rid, 'ok': True, 'embedding': [0.5, 0.5]}), flush=True)",
                        "    elif cmd == 'diarize_file':",
                        "        print(json.dumps({'id': rid, 'type': 'progress', 'fraction': 0.5}), flush=True)",
                        "        print(json.dumps({'id': rid, 'type': 'progress', 'fraction': 1.0}), flush=True)",
                        "        print(json.dumps({'id': rid, 'ok': True, 'segments': [{'start': 0.0, 'end': 1.0, 'speaker': 0}]}), flush=True)",
                        "    elif cmd == 'quit':",
                        "        print(json.dumps({'id': rid, 'ok': True}), flush=True)",
                        "        break",
                    ]
                ),
                encoding="utf-8",
            )

            audio_file = d / "sample.wav"
            audio_file.write_bytes(b"0")

            client = DiarizationClient(
                models_dir=d / "models",
                venv_dir=d / "venv",
                worker_module="fake_diarize_worker",
            )
            old_pp = os.environ.get("PYTHONPATH")
            os.environ["PYTHONPATH"] = f"{d}:{old_pp}" if old_pp else str(d)
            try:
                st = client.status()
                self.assertTrue(st["available"])
                self.assertTrue(st["live_ready"])
                self.assertTrue(st["offline_ready"])

                emb = client.embed_pcm(np.zeros(1600, dtype="<f4").tobytes())
                self.assertEqual(emb, [0.5, 0.5])

                progress_seen: list[float] = []
                segs = client.diarize_file(audio_file, num_speakers=2, on_progress=progress_seen.append)
                self.assertEqual(progress_seen, [0.5, 1.0])
                self.assertEqual(segs, [{"start": 0.0, "end": 1.0, "speaker": 0}])

                cancel = threading.Event()
                cancel.set()
                with self.assertRaises(DiarizationCancelledError):
                    client.diarize_file(audio_file, cancel_event=cancel)
            finally:
                client.close()
                if old_pp is None:
                    os.environ.pop("PYTHONPATH", None)
                else:
                    os.environ["PYTHONPATH"] = old_pp

    def test_client_cancels_blocked_worker_and_kills_child_process(self) -> None:
        import time

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            venv_bin = d / "venv" / "bin"
            venv_bin.mkdir(parents=True)
            (venv_bin / "python").symlink_to(sys.executable)

            pid_file = d / "child.pid"
            fake_mod = d / "fake_blocking_diarize_worker.py"
            fake_mod.write_text(
                "\n".join(
                    [
                        "import json, subprocess, sys, time",
                        "from pathlib import Path",
                        f"pid_file = Path({str(pid_file)!r})",
                        "for line in sys.stdin:",
                        "    req = json.loads(line)",
                        "    if req.get('cmd') == 'diarize_file':",
                        "        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])",
                        "        pid_file.write_text(str(child.pid), encoding='utf-8')",
                        "        time.sleep(30)",
                    ]
                ),
                encoding="utf-8",
            )

            audio_file = d / "sample.wav"
            audio_file.write_bytes(b"0")

            client = DiarizationClient(
                models_dir=d / "models",
                venv_dir=d / "venv",
                worker_module="fake_blocking_diarize_worker",
            )
            old_pp = os.environ.get("PYTHONPATH")
            os.environ["PYTHONPATH"] = f"{d}:{old_pp}" if old_pp else str(d)
            cancel = threading.Event()
            timer: threading.Timer | None = None
            try:
                def _trigger_cancel() -> None:
                    deadline = time.monotonic() + 1.0
                    while not pid_file.exists() and time.monotonic() < deadline:
                        time.sleep(0.02)
                    cancel.set()

                timer = threading.Timer(0.05, _trigger_cancel)
                timer.start()
                t0 = time.monotonic()
                with self.assertRaises(DiarizationCancelledError):
                    client.diarize_file(audio_file, cancel_event=cancel)
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 1.5)

                self.assertTrue(pid_file.exists())
                child_pid = int(pid_file.read_text(encoding="utf-8").strip())
                dead = False
                deadline = time.monotonic() + 1.5
                while time.monotonic() < deadline:
                    try:
                        os.kill(child_pid, 0)
                    except ProcessLookupError:
                        dead = True
                        break
                    stat_path = Path(f"/proc/{child_pid}/stat")
                    if stat_path.exists():
                        fields = stat_path.read_text(encoding="utf-8").split()
                        if len(fields) > 2 and fields[2] == "Z":
                            dead = True
                            break
                    time.sleep(0.05)
                self.assertTrue(dead, f"child process {child_pid} still alive after cancel")
            finally:
                if timer is not None:
                    timer.cancel()
                client.close()
                if old_pp is None:
                    os.environ.pop("PYTHONPATH", None)
                else:
                    os.environ["PYTHONPATH"] = old_pp


class AudioRecorderTests(unittest.TestCase):
    def test_make_recording_path(self) -> None:
        p = make_recording_path("/tmp/recs", fmt="ogg", now=datetime(2026, 12, 29, 18, 5, 9))
        self.assertEqual(p, Path("/tmp/recs/subtitles_2026-12-29_18-05-09.ogg"))

    def test_records_ogg_opus_and_wav_dual_mix(self) -> None:
        chunk = _synth_voice(160.0, [(1, 1.0), (2, 0.4)], secs=0.1)[:CHUNK_SAMPLES].astype("<f4").tobytes()
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)

            ogg_path = d / "live.ogg"
            rec_ogg = SubtitlesAudioRecorder(ogg_path, fmt="ogg", channels=["system"])
            rec_ogg.start()
            self.assertTrue(rec_ogg.is_running)
            for _ in range(5):
                rec_ogg.push_chunk("system", chunk)
            saved_ogg = rec_ogg.stop()
            self.assertEqual(saved_ogg, ogg_path)
            self.assertTrue(ogg_path.exists())
            self.assertGreater(ogg_path.stat().st_size, 100)
            self.assertEqual(ogg_path.read_bytes()[:4], b"OggS")

            wav_path = d / "dual.wav"
            rec_wav = SubtitlesAudioRecorder(wav_path, fmt="wav", channels=["system", "mic"])
            rec_wav.start()
            self.assertTrue(rec_wav.is_running)
            for _ in range(4):
                rec_wav.push_chunk("system", chunk)
                rec_wav.push_chunk("mic", chunk)
            saved_wav = rec_wav.stop()
            self.assertEqual(saved_wav, wav_path)
            self.assertTrue(wav_path.exists())
            self.assertGreater(wav_path.stat().st_size, 44)
            self.assertEqual(wav_path.read_bytes()[:4], b"RIFF")


class ConfigModelAndQueueTests(unittest.TestCase):
    def test_config_roundtrip_diarization_and_recording(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.toml"
            cfg = AppConfig()
            cfg.subtitles.record_audio = True
            cfg.subtitles.record_dir = "/tmp/my-recs"
            cfg.subtitles.record_format = "flac"
            cfg.diarization.live_mode = "neural"
            cfg.diarization.timbre_threshold = 0.81
            cfg.diarization.neural_threshold = 0.58
            cfg.diarization.max_speakers = 6
            cfg.diarization.min_segment_secs = 1.1
            cfg.diarization.offline_threshold = 0.48
            cfg.diarization.threads = 6
            cfg.save(p)

            loaded = AppConfig.load(p)
            self.assertTrue(loaded.subtitles.record_audio)
            self.assertEqual(loaded.subtitles.record_dir, "/tmp/my-recs")
            self.assertEqual(loaded.subtitles.record_format, "flac")
            self.assertEqual(loaded.diarization.live_mode, "neural")
            self.assertAlmostEqual(loaded.diarization.timbre_threshold, 0.81, places=2)
            self.assertAlmostEqual(loaded.diarization.neural_threshold, 0.58, places=2)
            self.assertEqual(loaded.diarization.max_speakers, 6)
            self.assertAlmostEqual(loaded.diarization.min_segment_secs, 1.1, places=2)
            self.assertAlmostEqual(loaded.diarization.offline_threshold, 0.48, places=2)
            self.assertEqual(loaded.diarization.threads, 6)

    def test_transcript_set_speaker_and_queue_mark_diarizing(self) -> None:
        tr = SubtitlesTranscript()
        cue = tr.on_commit("system", "Привет всем", speaker="Система", words=[{"start": 0.0, "end": 1.0}])
        assert cue is not None
        self.assertTrue(tr.set_speaker(cue.cue_id, "Спикер 2"))
        self.assertFalse(tr.set_speaker(9999, "Спикер 3"))
        self.assertFalse(tr.set_speaker(cue.cue_id, "   "))
        self.assertEqual(tr.cues()[0].speaker, "Спикер 2")

        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "a.ogg"
            f.write_bytes(b"")
            q = TranscriptionQueue()
            (item,) = q.add_files([f])
            q.mark_diarizing(item.item_id, 0.5)
            self.assertEqual(item.status, "diarizing")
            self.assertGreater(item.progress, 0.80)
            self.assertLess(item.progress, 0.90)
            self.assertEqual(q.clear_all(include_running=False), 0)


if __name__ == "__main__":
    unittest.main()
