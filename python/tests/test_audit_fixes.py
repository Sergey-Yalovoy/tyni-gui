from __future__ import annotations

import json
import os
import re
import stat
import sys
import tempfile
import threading
import time
import unittest
import wave
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tyni_gui import app as app_mod
from tyni_gui.app import TyniApp
from tyni_gui.audio import CHUNK_SAMPLES
from tyni_gui.audio_recorder import SubtitlesAudioRecorder, make_recording_path
from tyni_gui.buffer_controller import BufferState
from tyni_gui.config import AppConfig, HistoryStore
from tyni_gui.diarization.cluster import OnlineSpeakerClusterer
from tyni_gui.dictionary import PersonalDictionary
from tyni_gui.hotkeys import PortalGlobalShortcuts
from tyni_gui.insertion.base import InsertionBackend
from tyni_gui.insertion.ibus_backend import IBusBackend
from tyni_gui.insertion.manager import InsertionManager
from tyni_gui.installers import build_installer_env, scripts_dir
from tyni_gui.instant_dictation import InstantDictationController
from tyni_gui.sherpa_asr import SherpaAsrClient
from tyni_gui.transcription_pipeline import run_transcription_job
from tyni_gui.transcription_queue import TranscriptionQueue
from tyni_gui.translation.formats import translate_formatted_output
from tyni_gui.worker_audio import decode_audio_16k_f32


class _FakeBackend(InsertionBackend):
    def __init__(self, supports_preedit: bool) -> None:
        self.supports_preedit = supports_preedit
        self.commits: list[str] = []
        self.preedits: list[str] = []
        self.ended = 0

    def begin_session(self) -> bool:
        return True

    def update_preedit(self, text: str) -> None:
        self.preedits.append(text)

    def commit_text(self, text: str) -> bool:
        self.commits.append(text)
        return True

    def end_session(self) -> None:
        self.ended += 1


class AuditFixTests(unittest.TestCase):
    def test_buffer_state_tracks_edits_after_end_run_and_programmatic_reset(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = PersonalDictionary(Path(td) / "dictionary.txt")
            buf = BufferState()
            buf.begin_run(0)
            buf.on_commit("Привет кубернетис")
            buf.end_run()

            # Editing after stop/final (run_active=False) must still mark run_dirty.
            buf.apply_user_edit("Привет Kubernetes", len("Привет Kubernetes"))
            self.assertTrue(buf.run_dirty)
            self.assertEqual(buf.raw_baseline_text, "Привет кубернетис")

            learned, _promoted = d.record_corrections_with_rules(
                buf.raw_baseline_text,
                buf.text,
                promote_threshold=2,
            )
            self.assertIn("Kubernetes", learned)

            # Programmatic replacement (e.g. manual LLM polish) resets baseline, dirty flag & run_active.
            buf.begin_run(len(buf.text))
            buf.set_programmatic_text("Привет, Kubernetes!")
            self.assertFalse(buf.run_dirty)
            self.assertFalse(buf.run_active)
            self.assertEqual(buf.raw_baseline_text, "Привет, Kubernetes!")
            self.assertIsNone(buf.on_replace("Привет кубернетис"))
            self.assertEqual(buf.text, "Привет, Kubernetes!")

            # Subsequent manual edit after LLM polish marks dirty again against the new baseline.
            buf.apply_user_edit("Привет, K8s!")
            self.assertTrue(buf.run_dirty)
            self.assertEqual(buf.raw_baseline_text, "Привет, Kubernetes!")

    def test_transcription_pipeline_preserves_json_format_and_translates_verbose_json(self) -> None:
        raw_json = json.dumps(
            {
                "task": "transcribe",
                "language": "en",
                "duration": 2.0,
                "text": "Hello world.",
                "words": [{"word": "Hello", "start": 0.0, "end": 0.5}],
            }
        )
        translated_direct = translate_formatted_output(
            "verbose_json",
            raw_json,
            lambda batch: [f"RU:{t}" for t in batch],
            mode="both",
            target_lang="ru",
        )
        direct_data = json.loads(translated_direct)
        self.assertEqual(direct_data["translated_text"], "RU:Hello world.")
        self.assertEqual(direct_data["translated_lang"], "ru")

        with tempfile.TemporaryDirectory() as td:
            audio = Path(td) / "clip.wav"
            audio.write_bytes(b"RIFF")
            queue = TranscriptionQueue()
            (item,) = queue.add_files([audio])
            cfg = AppConfig()

            fake_tx = mock.MagicMock()
            fake_tx.translate_batch.side_effect = lambda batch, **_kw: [f"RU:{t}" for t in batch]

            fake_res = {
                "type": "result",
                "lang": "en",
                "duration": 2.0,
                "format": "verbose_json",
                "content": raw_json,
                "text": "Hello world.",
            }
            with mock.patch("tyni_gui.transcription_pipeline.stream_transcribe_file", return_value=fake_res):
                run_transcription_job(
                    item,
                    cfg,
                    queue,
                    lang="en",
                    engine="tinyasr",
                    fmt="json",
                    prompt=None,
                    diarize_speakers=-1,
                    trans_mode="both",
                    trans_target="ru",
                    cancel_event=threading.Event(),
                    translator=fake_tx,
                )

            self.assertEqual(item.status, "done")
            self.assertEqual(item.output_format, "json")
            parsed = json.loads(item.result_content)
            self.assertEqual(parsed["text"], "Hello world.")
            self.assertEqual(parsed["translated_text"], "RU:Hello world.")
            self.assertEqual(parsed["translated_lang"], "ru")

    def test_instant_dictation_applies_replacements_on_final_and_partial_tail(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = PersonalDictionary(Path(td) / "dictionary.txt")
            d.set_from_text("Tiny ISR => tinyasr\n")
            history = HistoryStore(Path(td) / "history.json", enabled=True, limit=10)
            cfg = AppConfig()

            # Clipboard fallback path (supports_preedit=False): raw `final` text must get replaced.
            clip = _FakeBackend(supports_preedit=False)
            mgr = InsertionManager(mode="clipboard", clipboard=clip)
            ctrl = InstantDictationController(cfg=cfg, history=history, insertion=mgr, dictionary=d)
            ctrl._active = True
            ctrl._supports_preedit = False
            mgr.begin_session(prefer_preedit=False)
            ctrl._on_ws_event({"type": "commit", "text": "Testing Tiny ISR"})
            ctrl._on_ws_event({"type": "final", "text": "Testing Tiny ISR"})
            self.assertEqual(clip.commits, ["Testing tinyasr"])
            self.assertEqual(history.list()[0].text, "Testing tinyasr")

            # IBus preedit path (supports_preedit=True): trailing `_last_partial` must get replaced.
            ibus = _FakeBackend(supports_preedit=True)
            mgr2 = InsertionManager(mode="ibus", ibus=ibus, clipboard=_FakeBackend(False))
            ctrl2 = InstantDictationController(cfg=cfg, history=history, insertion=mgr2, dictionary=d)
            ctrl2._supports_preedit = True
            mgr2.begin_session(prefer_preedit=True)
            ctrl2._on_ws_event({"type": "partial", "text": "Tiny ISR"})
            ctrl2._on_ws_event({"type": "final", "text": "Tiny ISR"})
            self.assertEqual(ibus.commits, ["Tinyasr"])

    def test_sherpa_asr_client_sets_python_dir_not_repo_root(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            venv_bin = d / "venv" / "bin"
            venv_bin.mkdir(parents=True)
            (venv_bin / "python").symlink_to(sys.executable)

            captured_env: dict[str, str] = {}

            def _fake_popen(*_args, **kwargs):
                captured_env.update(kwargs.get("env") or {})
                raise RuntimeError("stop-here")

            client = SherpaAsrClient(models_dir=d / "models", venv_dir=d / "venv")
            with (
                mock.patch.dict(os.environ, {}, clear=False),
                mock.patch("tyni_gui.worker_client.subprocess.Popen", side_effect=_fake_popen),
            ):
                os.environ.pop("PYTHONPATH", None)
                st = client.status()
                self.assertEqual(st["error"], "stop-here")

            expected_py_root = str(Path(__file__).resolve().parents[1])
            self.assertEqual(captured_env["PYTHONPATH"].split(":")[0], expected_py_root)
            self.assertTrue(captured_env["PYTHONPATH"].endswith("/python"))

    def test_portal_subscribes_before_create_session(self) -> None:
        events: list[tuple[str, str]] = []

        class FakeVariant:
            def __init__(self, value):
                self._value = value

            def unpack(self):
                return self._value

        class FakeConn:
            def get_unique_name(self) -> str:
                return ":1.42"

            def signal_subscribe(self, _sender, _iface, member, obj_path, *_args) -> int:
                events.append(("sub", f"{member}:{obj_path}"))
                return len(events)

            def signal_unsubscribe(self, _sub_id: int) -> None:
                pass

            def call_sync(self, _dest, _path, _iface, method, _params, *_args):
                events.append(("call", method))
                return FakeVariant(("/org/freedesktop/portal/desktop/request/1_42/tok",))

        class FakeProxy:
            def call_sync(self, method, params, *_args):
                events.append(("proxy", method))
                handle_token = params.unpack()[0]["handle_token"]
                return FakeVariant((f"/org/freedesktop/portal/desktop/request/1_42/{handle_token}",))

        with (
            mock.patch(
                "tyni_gui.hotkeys.Gio.dbus_address_get_for_bus_sync",
                return_value="unix:path=/tmp/fake-bus",
            ),
            mock.patch(
                "tyni_gui.hotkeys.Gio.DBusConnection.new_for_address_sync",
                return_value=FakeConn(),
            ),
            mock.patch("tyni_gui.hotkeys.Gio.DBusProxy.new_sync", return_value=FakeProxy()),
        ):
            portal = PortalGlobalShortcuts(on_activated=lambda _s: None, on_deactivated=lambda _s: None)
            portal.start()

        sub_idx = next(
            i for i, (kind, val) in enumerate(events) if kind == "sub" and val.startswith("Response:/org/freedesktop/portal/desktop/request/1_42/")
        )
        call_idx = next(i for i, (kind, val) in enumerate(events) if kind == "proxy" and val == "CreateSession")
        self.assertLess(sub_idx, call_idx)

    def test_config_save_sets_0600_when_api_key_present(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.toml"
            cfg = AppConfig()
            cfg.server.api_key = "secret-server-key"
            cfg.save(p)
            mode = stat.S_IMODE(p.stat().st_mode)
            self.assertEqual(mode, 0o600)

            p2 = Path(td) / "config_llm.toml"
            cfg2 = AppConfig()
            cfg2.llm.api_key = "secret-llm-key"
            cfg2.save(p2)
            self.assertEqual(stat.S_IMODE(p2.stat().st_mode), 0o600)

    def test_dictionary_caches_compiled_regexes_and_invalidates_on_change(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = PersonalDictionary(Path(td) / "dictionary.txt")
            d.set_from_text("Tiny ISR => tinyasr\n")
            with mock.patch("tyni_gui.dictionary.re.compile", wraps=re.compile) as spy:
                self.assertEqual(d.apply_replacements("Это Tiny ISR"), "Это tinyasr")
                self.assertEqual(spy.call_count, 1)
                self.assertEqual(d.apply_replacements("Это tiny isr!"), "Это tinyasr!")
                self.assertEqual(spy.call_count, 1)

                d.set_from_text("Tiny ISR => tinyasr\nкубер => Kubernetes\n")
                self.assertEqual(d.apply_replacements("кубер и Tiny ISR"), "Kubernetes и tinyasr")
                self.assertEqual(spy.call_count, 3)

    def test_audio_recorder_stop_async_is_nonblocking(self) -> None:
        t = np.arange(CHUNK_SAMPLES, dtype=np.float32) / 16_000.0
        chunk = (0.2 * np.sin(2.0 * np.pi * 220.0 * t)).astype("<f4").tobytes()
        with tempfile.TemporaryDirectory() as td:
            wav_path = Path(td) / "async.wav"
            rec = SubtitlesAudioRecorder(wav_path, fmt="wav", channels=["system"])
            rec.start()
            for _ in range(3):
                rec.push_chunk("system", chunk)

            done = threading.Event()
            saved_holder: list[Path | None] = []

            t0 = time.monotonic()
            rec.stop_async(on_done=lambda p: (saved_holder.append(p), done.set()))
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.25)

            self.assertTrue(done.wait(timeout=5.0))
            self.assertEqual(saved_holder, [wav_path])
            self.assertTrue(wav_path.exists())
            self.assertEqual(wav_path.read_bytes()[:4], b"RIFF")

    def test_ibus_backend_cools_down_after_activation_timeout(self) -> None:
        backend = IBusBackend()
        fake_bus = mock.MagicMock()
        fake_bus.is_connected.return_value = True
        fake_bus.get_global_engine.return_value.get_name.return_value = "xkb:us::eng"
        fake_bus.set_global_engine.return_value = True
        backend._bus = fake_bus

        disabled_res = mock.MagicMock()
        disabled_res.unpack.return_value = (False,)
        with (
            mock.patch.object(backend, "ping", return_value=True),
            mock.patch.object(backend, "_call", return_value=disabled_res),
        ):
            self.assertFalse(backend.begin_session())
            # Second call immediately returns False without calling ping() again.
            with mock.patch.object(backend, "ping", side_effect=AssertionError("should be cooled down")):
                self.assertFalse(backend.begin_session())

            backend.reset_backoff()
            self.assertFalse(backend.begin_session())

    def test_build_installer_env_uses_config_paths(self) -> None:
        cfg = AppConfig()
        cfg.diarization.venv_dir = "/custom/diar-venv"
        cfg.diarization.models_dir = "/custom/diar-models"
        cfg.asr_refine.models_dir = "/custom/asr-models"
        cfg.translation.venv_dir = "/custom/tx-venv"
        cfg.translation.packages_dir = "/custom/tx-models"

        env = build_installer_env(cfg)
        self.assertEqual(env["TYNI_DIARIZE_VENV"], "/custom/diar-venv")
        self.assertEqual(env["TYNI_DIARIZE_MODELS"], "/custom/diar-models")
        self.assertEqual(env["TYNI_ASR_MODELS"], "/custom/asr-models")
        self.assertEqual(env["TYNI_TRANSLATE_VENV"], "/custom/tx-venv")
        self.assertEqual(env["TYNI_TRANSLATE_MODELS"], "/custom/tx-models")

    def test_scripts_dir_honors_env_override_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            custom = Path(td) / "my-scripts"
            custom.mkdir()
            with mock.patch.dict(os.environ, {"TYNI_SCRIPTS_DIR": str(custom)}, clear=False):
                self.assertEqual(scripts_dir(), custom)
            with mock.patch.dict(os.environ, {"TYNI_SCRIPTS_DIR": str(Path(td) / "missing")}, clear=False):
                self.assertEqual(scripts_dir(), Path(__file__).resolve().parents[2] / "scripts")

    def test_make_recording_path_disambiguates_existing_and_reserved(self) -> None:
        now = datetime(2026, 12, 30, 12, 0, 0)
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            p1 = make_recording_path(d, fmt="wav", now=now)
            self.assertEqual(p1.name, "subtitles_2026-12-30_12-00-00.wav")
            p1.write_bytes(b"existing")
            p2 = make_recording_path(d, fmt="wav", now=now)
            self.assertEqual(p2.name, "subtitles_2026-12-30_12-00-00_2.wav")
            p3 = make_recording_path(d, fmt="wav", now=now, reserved={p2})
            self.assertEqual(p3.name, "subtitles_2026-12-30_12-00-00_3.wav")

    def test_rapid_stop_async_and_restart_does_not_delete_new_recording(self) -> None:
        now = datetime(2026, 12, 30, 12, 0, 5)
        t = np.arange(CHUNK_SAMPLES, dtype=np.float32) / 16_000.0
        chunk = (0.2 * np.sin(2.0 * np.pi * 220.0 * t)).astype("<f4").tobytes()
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            reserved: set[Path] = set()

            p1 = make_recording_path(d, fmt="wav", now=now, reserved=reserved)
            rec1 = SubtitlesAudioRecorder(p1, fmt="wav", channels=["system"])
            rec1.start()
            reserved.add(p1)

            # Stop first recorder with 0 written bytes asynchronously.
            reaper1 = rec1.stop_async(on_done=lambda _p: reserved.discard(p1))

            # Immediately start second recorder within the same second.
            p2 = make_recording_path(d, fmt="wav", now=now, reserved=reserved)
            self.assertNotEqual(p1, p2)
            rec2 = SubtitlesAudioRecorder(p2, fmt="wav", channels=["system"])
            rec2.start()
            reserved.add(p2)
            rec2.push_chunk("system", chunk)

            if reaper1 is not None:
                reaper1.join(timeout=5.0)
            saved2 = rec2.stop()
            reserved.discard(p2)

            self.assertFalse(p1.exists())
            self.assertEqual(saved2, p2)
            self.assertTrue(p2.exists())
            self.assertEqual(p2.read_bytes()[:4], b"RIFF")

    def test_transcription_pipeline_marks_cancelled_if_cancelled_after_asr(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            audio = Path(td) / "clip.wav"
            audio.write_bytes(b"RIFF")
            queue = TranscriptionQueue()
            (item,) = queue.add_files([audio])
            cfg = AppConfig()
            cancel = threading.Event()

            def _fake_stream(**_kw):
                cancel.set()
                return {
                    "type": "result",
                    "lang": "ru",
                    "duration": 1.0,
                    "format": "text",
                    "content": "Привет",
                    "text": "Привет",
                }

            with mock.patch("tyni_gui.transcription_pipeline.stream_transcribe_file", side_effect=_fake_stream):
                run_transcription_job(
                    item,
                    cfg,
                    queue,
                    lang="ru",
                    engine="tinyasr",
                    fmt="txt",
                    prompt=None,
                    diarize_speakers=-1,
                    trans_mode="off",
                    trans_target="ru",
                    cancel_event=cancel,
                )

            self.assertEqual(item.status, "cancelled")

    def test_worker_audio_wav_fast_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wav_path = Path(td) / "sine.wav"
            samples = (np.sin(np.arange(1600, dtype=np.float32) * 0.05) * 16000.0).astype("<i2")
            with wave.open(str(wav_path), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16_000)
                wf.writeframes(samples.tobytes())

            decoded = decode_audio_16k_f32(wav_path)
            self.assertEqual(decoded.dtype, np.float32)
            self.assertEqual(decoded.size, 1600)
            self.assertAlmostEqual(float(decoded[10]), float(samples[10]) / 32768.0, places=4)

    def test_portal_bind_shortcuts_presubscribes_and_cleans_up_on_error(self) -> None:
        unsubscribed: list[int] = []
        sub_calls: list[str] = []

        class FakeConn:
            def get_unique_name(self) -> str:
                return ":1.99"

            def signal_subscribe(self, _sender, _iface, member, obj_path, *_args) -> int:
                sub_calls.append(f"{member}:{obj_path}")
                return len(sub_calls)

            def signal_unsubscribe(self, sub_id: int) -> None:
                unsubscribed.append(sub_id)

        class FailingProxy:
            def call_sync(self, *_args):
                raise RuntimeError("boom")

        portal = PortalGlobalShortcuts(on_activated=lambda _s: None, on_deactivated=lambda _s: None)
        portal._conn = FakeConn()  # type: ignore[assignment]
        portal._proxy = FailingProxy()  # type: ignore[assignment]
        portal._session_handle = "/org/freedesktop/portal/desktop/session/1_99/s1"
        portal._bind_shortcuts()

        self.assertEqual(len(sub_calls), 1)
        self.assertIn("/org/freedesktop/portal/desktop/request/1_99/", sub_calls[0])
        self.assertEqual(unsubscribed, [1])

    def test_buffer_state_current_run_text_prevents_auto_polish_prefix_duplication(self) -> None:
        buf = BufferState(text="Первый абзац.", cursor=len("Первый абзац."))
        buf.begin_run(len("Первый абзац."))
        buf.on_commit("ну второй абзац")
        self.assertEqual(buf.current_run_text, "ну второй абзац")
        self.assertIsNotNone(buf.on_replace("Второй абзац."))
        self.assertEqual(buf.text, "Первый абзац. Второй абзац.")

    def test_online_clusterer_thread_safe_under_concurrent_update_and_assign(self) -> None:
        cl = OnlineSpeakerClusterer(threshold=0.75, max_speakers=4)
        errors: list[Exception] = []
        rng = np.random.default_rng(42)

        def _updater() -> None:
            try:
                for i in range(200):
                    cl.update_params(threshold=0.5 + (i % 5) * 0.08, max_speakers=2 + (i % 4))
            except Exception as exc:
                errors.append(exc)

        def _assigner() -> None:
            try:
                for i in range(200):
                    vec = rng.standard_normal(16).astype(np.float32) if i % 10 != 0 else None
                    label = cl.assign(vec)
                    self.assertTrue(label.startswith("Спикер "))
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=_updater)
        t2 = threading.Thread(target=_assigner)
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        self.assertEqual(errors, [])

    def test_personal_dictionary_saves_atomically_with_0600(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = PersonalDictionary(Path(td) / "dictionary.txt")
            d.record_corrections_with_rules(
                "Привет кубернетис",
                "Привет Kubernetes",
                promote_threshold=2,
            )
            self.assertEqual(stat.S_IMODE(d.path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(d.stats_path.stat().st_mode), 0o600)

    def test_transcription_queue_update_result_content(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "a.wav"
            f.write_bytes(b"")
            q = TranscriptionQueue()
            (item,) = q.add_files([f])
            # Cannot edit pending item.
            self.assertFalse(q.update_result_content(item.item_id, "edited"))
            q.mark_done(item.item_id, "original", fmt="txt")
            self.assertTrue(q.update_result_content(item.item_id, "edited"))
            self.assertEqual(item.result_content, "edited")
            self.assertFalse(q.update_result_content("missing", "x"))

    def test_start_ibus_engine_prepends_python_root_to_pythonpath(self) -> None:
        expected_root = str(Path(app_mod.__file__).resolve().parents[1])
        fake_proc = mock.MagicMock()
        fake_proc.pid = 1234
        fake_proc.poll.return_value = None

        cases = [
            ({}, expected_root),
            ({"PYTHONPATH": "/custom/dir"}, f"{expected_root}{os.pathsep}/custom/dir"),
            (
                {"PYTHONPATH": f"/custom/dir{os.pathsep}{expected_root}"},
                f"/custom/dir{os.pathsep}{expected_root}",
            ),
        ]
        for base_env, expected_pp in cases:
            with self.subTest(base_env=base_env):
                dummy = SimpleNamespace(_cfg=AppConfig(), _ibus_proc=None)
                with (
                    mock.patch.dict(os.environ, base_env, clear=True),
                    mock.patch("tyni_gui.app.subprocess.Popen", return_value=fake_proc) as popen_mock,
                ):
                    TyniApp._start_ibus_engine(dummy)
                self.assertEqual(popen_mock.call_count, 1)
                passed_env = popen_mock.call_args.kwargs["env"]
                self.assertEqual(passed_env["PYTHONPATH"], expected_pp)


if __name__ == "__main__":
    unittest.main()
